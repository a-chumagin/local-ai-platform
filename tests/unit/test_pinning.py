"""Pinned platform (spec.md S1, AGENTS.md "Stack and conventions").

Every image is pinned by tag and digest, never `latest`; every Python
dependency is pinned with `==` and locked in uv.lock.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml
from _repo import ROOT, read_text, repo_files

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PINNED_REQ_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?\s*==\s*[0-9][0-9A-Za-z.+!-]*\s*(;.*)?$"
)
COMPOSE_NAME_RE = re.compile(r"^(docker-)?compose([.-][\w.-]+)?\.ya?ml$")
FROM_RE = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(?P<ref>\S+)(?:\s+AS\s+(?P<alias>\S+))?", re.I)
COPY_FROM_RE = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*?--from=(?P<ref>\S+)", re.I)


def image_problems(ref: str) -> list[str]:
    """What is wrong with an image reference; [] when pinned by tag and digest."""
    name, _, digest = ref.partition("@")
    last = name.rsplit("/", 1)[-1]
    tag = last.partition(":")[2] if ":" in last else ""
    problems = []
    if not tag:
        problems.append(f"{ref}: no tag")
    elif tag == "latest" or "latest" in tag.split("-"):
        problems.append(f"{ref}: 'latest' tag")
    if not DIGEST_RE.match(digest):
        problems.append(f"{ref}: no sha256 digest")
    return problems


def requirement_problems(requirements: list[object]) -> list[str]:
    """Requirements not pinned to one exact version with ==."""
    problems = []
    for req in requirements:
        if isinstance(req, dict):  # {include-group = "..."} in dependency-groups
            continue
        if not isinstance(req, str) or not PINNED_REQ_RE.match(req.strip()):
            problems.append(f"not pinned with ==: {req!r}")
    return problems


def compose_files() -> list[Path]:
    return [p for p in repo_files() if COMPOSE_NAME_RE.match(p.name)]


def dockerfiles() -> list[Path]:
    return [p for p in repo_files() if p.name == "Dockerfile" or p.name.endswith(".Dockerfile")]


def pyprojects() -> list[Path]:
    return [p for p in repo_files() if p.name == "pyproject.toml"]


def compose_images(path: Path) -> list[str]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    services = data.get("services") or {}
    return [svc["image"] for svc in services.values() if isinstance(svc, dict) and "image" in svc]


def dockerfile_images(path: Path) -> list[str]:
    """Images a Dockerfile pulls: FROM bases and COPY --from=<image>, not its own stages."""
    refs, stages = [], set()
    for line in (read_text(path) or "").splitlines():
        if m := COPY_FROM_RE.match(line):
            if m["ref"] not in stages and not m["ref"].isdigit():
                refs.append(m["ref"])
            continue
        m = FROM_RE.match(line)
        if not m:
            continue
        ref = m["ref"]
        if ref.lower() != "scratch" and ref not in stages:
            refs.append(ref)
        if m["alias"]:
            stages.add(m["alias"])
    return refs


def compose_builds(path: Path) -> dict[str, Path | None]:
    """Service name -> Dockerfile of each built service (None when it cannot be found)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    builds: dict[str, Path | None] = {}
    for name, svc in (data.get("services") or {}).items():
        build = svc.get("build") if isinstance(svc, dict) else None
        if build is None:
            continue
        if isinstance(build, str):
            build = {"context": build}
        if "dockerfile_inline" in build:
            builds[name] = None
            continue
        context = path.parent / build.get("context", ".")
        dockerfile = (context / build.get("dockerfile", "Dockerfile")).resolve()
        builds[name] = dockerfile if dockerfile.is_file() else None
    return builds


def install_problems(path: Path) -> list[str]:
    """Package installs in a Dockerfile that do not come from a lock or an exact pin.

    Python packages come only from uv.lock (`uv sync --frozen` or `--locked`);
    pip installs are not allowed; system packages need `name=version`.
    """
    problems = []
    text = re.sub(r"\\\n", " ", read_text(path) or "")
    for line in text.splitlines():
        if not re.match(r"^\s*RUN\b", line, re.I):
            continue
        if re.search(r"\bpip3?\s+install\b|\buv\s+pip\s+install\b|\buv\s+add\b", line):
            problems.append(f"Python install outside uv.lock: {line.strip()}")
        if re.search(r"\buv\s+sync\b", line) and not re.search(r"--(frozen|locked)\b", line):
            problems.append(f"uv sync without --frozen/--locked: {line.strip()}")
        for m in re.finditer(r"\b(?:apt-get|apt|apk)\s+(?:install|add)\b([^&;|]*)", line):
            packages = [w for w in m.group(1).split() if not w.startswith("-")]
            problems += [f"system package not pinned: {p}" for p in packages if "=" not in p]
    return problems


def all_requirements(pyproject: dict) -> list[object]:
    project = pyproject.get("project", {})
    reqs: list[object] = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        reqs += group
    for group in pyproject.get("dependency-groups", {}).values():
        reqs += group
    return reqs


# --- the checkers themselves (S1): they must reject what they guard against


@pytest.mark.parametrize(
    "ref",
    [
        "postgres",
        "postgres:latest",
        "postgres:17.11-alpine",
        "ghcr.io/berriai/litellm:main-latest@sha256:" + "a" * 64,
        "postgres@sha256:" + "a" * 64,
        "localhost:5000/img@sha256:" + "a" * 64,
        "postgres:17@sha256:abc",
    ],
)
def test_s1_image_checker_rejects_unpinned_reference(ref: str) -> None:
    """S1: an image without tag, without digest, or tagged latest is reported."""
    assert image_problems(ref)


def test_s1_image_checker_accepts_tag_and_digest() -> None:
    """S1: tag plus sha256 digest, including a registry with a port, passes."""
    assert image_problems("localhost:5000/team/img:1.2.3@sha256:" + "0" * 64) == []


@pytest.mark.parametrize(
    "req", ["httpx", "httpx>=0.28", "httpx~=0.28.1", "httpx==0.28.*", "httpx==0.28.1,<1"]
)
def test_s1_dependency_checker_rejects_unpinned_requirement(req: str) -> None:
    """S1 / AGENTS.md: a Python dependency without one exact == version is reported."""
    assert requirement_problems([req])


def test_s1_dependency_checker_accepts_exact_pins() -> None:
    """S1 / AGENTS.md: exact pins, extras and markers pass; include-group is skipped."""
    reqs = ["httpx==0.28.1", "uvicorn[standard]==0.30.0", "x==1.0 ; python_version<'4'"]
    assert requirement_problems([*reqs, {"include-group": "dev"}]) == []


def test_s1_dockerfile_parser_skips_build_stages(tmp_path: Path) -> None:
    """S1: FROM of an earlier build stage is not an image to pin; the base is."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.12 AS build\nFROM build\nFROM scratch\n")
    assert dockerfile_images(dockerfile) == ["python:3.12"]


def test_s1_dockerfile_parser_reports_copy_from_external_image(tmp_path: Path) -> None:
    """S1: COPY --from=<image> pulls an image that must be pinned; --from=<stage> does not."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM python:3.12 AS build\n"
        "COPY --from=ghcr.io/astral-sh/uv:0.1 /uv /bin/\n"
        "COPY --chown=1:1 --from=build /a /a\n"
        "COPY --from=0 /b /b\n"
    )
    assert dockerfile_images(dockerfile) == ["python:3.12", "ghcr.io/astral-sh/uv:0.1"]


@pytest.mark.parametrize(
    "run",
    [
        "RUN pip install fastapi",
        "RUN python -m pip install -r requirements.txt",
        "RUN uv pip install fastapi==1.0",
        "RUN uv sync --only-group x",
        "RUN apt-get update && apt-get install -y curl",
        "RUN apk add --no-cache \\\n    curl",
    ],
)
def test_s1_install_checker_rejects_unlocked_installs(tmp_path: Path, run: str) -> None:
    """S1 / AGENTS.md: a Dockerfile install not taken from uv.lock or an exact pin is found."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(f"FROM python:3.12\n{run}\n")
    assert install_problems(dockerfile)


def test_s1_install_checker_accepts_locked_installs(tmp_path: Path) -> None:
    """S1: uv sync from the lock and exactly pinned system packages pass."""
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM python:3.12\n"
        "RUN uv sync --frozen --only-group mock-provider\n"
        "RUN apt-get install -y --no-install-recommends curl=8.0.1-1\n"
    )
    assert install_problems(dockerfile) == []


# --- the repository


def test_s1_mock_provider_image_is_covered_by_the_checks() -> None:
    """S1: the mock's Dockerfile is found by the walk and pulls only pinned images."""
    dockerfile = ROOT / "mock-provider" / "Dockerfile"
    assert dockerfile in dockerfiles()
    images = dockerfile_images(dockerfile)
    assert any(ref.startswith("python:3.12.") for ref in images)
    assert [p for ref in images for p in image_problems(ref)] == []


def test_s1_every_built_compose_service_uses_a_checked_dockerfile() -> None:
    """S1: each Compose service has a pinned image or builds from a Dockerfile in the
    repository that the image and install checks walk (no inline Dockerfiles)."""
    problems = []
    walked = set(dockerfiles())
    for path in compose_files():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        builds = compose_builds(path)
        for name, svc in (data.get("services") or {}).items():
            if name in builds:
                if builds[name] not in walked:
                    problems.append(f"{name}: Dockerfile {builds[name]} not in the repository")
            elif "image" not in svc:
                problems.append(f"{name}: neither image nor build")
    assert compose_builds(ROOT / "compose.yaml")["mock-provider"] == (
        ROOT / "mock-provider" / "Dockerfile"
    )
    assert problems == []


def test_s1_dockerfiles_install_only_locked_dependencies() -> None:
    """S1 / AGENTS.md: every Dockerfile installs Python packages from uv.lock only and
    pins system packages exactly."""
    problems = [
        f"{path.relative_to(ROOT)}: {p}" for path in dockerfiles() for p in install_problems(path)
    ]
    assert problems == []


def test_s1_compose_exists_and_declares_images() -> None:
    """S1: the stand's compose file is found by the walk, so the checks below bite."""
    assert ROOT / "compose.yaml" in compose_files()
    assert compose_images(ROOT / "compose.yaml")


def test_s1_every_image_pinned_by_tag_and_digest_no_latest() -> None:
    """S1: every image in compose files and Dockerfiles has a tag and a digest, no latest."""
    problems = []
    for path in compose_files():
        problems += [
            f"{path.relative_to(ROOT)}: {p}"
            for r in compose_images(path)
            for p in image_problems(r)
        ]
    for path in dockerfiles():
        problems += [
            f"{path.relative_to(ROOT)}: {p}"
            for r in dockerfile_images(path)
            for p in image_problems(r)
        ]
    assert problems == []


def test_s1_no_latest_tag_anywhere_in_container_files() -> None:
    """S1: no ':latest' reference in compose files or Dockerfiles, even outside image keys."""
    hits = [
        str(p.relative_to(ROOT))
        for p in [*compose_files(), *dockerfiles()]
        if re.search(r":latest\b", read_text(p) or "")
    ]
    assert hits == []


def test_s1_every_python_dependency_pinned() -> None:
    """S1 / AGENTS.md: every dependency of every pyproject.toml is pinned with ==."""
    assert pyprojects(), "no pyproject.toml found"
    problems = []
    for path in pyprojects():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        problems += [
            f"{path.relative_to(ROOT)}: {p}" for p in requirement_problems(all_requirements(data))
        ]
    assert problems == []


def test_s1_dependencies_locked_in_uv_lock() -> None:
    """S1 / PL1: uv.lock sits next to the root pyproject.toml and is part of the repository."""
    assert ROOT / "uv.lock" in repo_files()
