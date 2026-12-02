"""No secrets and no corporate information in the repository (invariant 2, spec.md §9).

Tree walk over the files Git would commit: no secret patterns, no
denylisted internal hostnames (kept as hashes), local secret files ignored,
the env template holds placeholders only.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from _repo import ROOT, is_git_ignored, read_text, repo_files

DENYLIST_FILE = Path(__file__).with_name("denylisted_hosts.sha256")

SECRET_PATTERNS = {
    "sk- key": re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\b(ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
}
# Lookarounds instead of \b: a host glued to "_" (an env name such as
# X_host.example or host.example_URL) is still a host.
HOST_RE = re.compile(
    r"(?<![a-z0-9-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}(?![a-z0-9-])",
    re.I,
)
HASH_LINE_RE = re.compile(r"^[0-9a-f]{64}$")


def secret_hits(text: str) -> list[str]:
    return [name for name, pattern in SECRET_PATTERNS.items() if pattern.search(text)]


def load_denylist(path: Path = DENYLIST_FILE) -> set[str]:
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
    return {ln for ln in lines if ln and not ln.startswith("#")}


def host_suffixes(host: str) -> list[str]:
    """host.a.example -> [host.a.example, a.example, example]."""
    parts = host.lower().split(".")
    return [".".join(parts[i:]) for i in range(len(parts))]


def denylisted_hosts(text: str, denylist: set[str]) -> set[str]:
    if not denylist:
        return set()
    found = set()
    for host in {m.group(0) for m in HOST_RE.finditer(text)}:
        for suffix in host_suffixes(host):
            if hashlib.sha256(suffix.encode()).hexdigest() in denylist:
                found.add(host)
    return found


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --- the scanners themselves: they must catch what they guard against


@pytest.mark.parametrize(
    "sample",
    [
        "OPENAI_API_KEY=" + "sk-" + "proj-" + "A1b2C3d4E5f6G7h8I9j0K",
        "-----BEGIN " + "RSA PRIVATE KEY-----",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "aws=" + "AKIA" + "ABCDEFGHIJKLMNOP",
        "token: " + "ghp_" + "a" * 36,
        "slack " + "xoxb-" + "1234567890-abcdef",
    ],
)
def test_invariant2_scanner_detects_secret_samples(sample: str) -> None:
    """Invariant 2: each secret pattern catches a synthetic sample."""
    assert secret_hits(sample)


def test_invariant2_scanner_ignores_short_or_placeholder_values() -> None:
    """Invariant 2: placeholders and short prefixes are not reported as secrets."""
    assert secret_hits("LITELLM_MASTER_KEY=\nkey starts with sk- and is generated") == []


def test_invariant2_hostname_denylist_matches_host_and_subdomains_by_hash() -> None:
    """Invariant 2: a hashed denylisted domain is found as itself and as a parent domain."""
    denylist = {_sha("corp.internal.test")}
    text = "see https://git.corp.internal.test/x and corp.internal.test:8443, not other.test"
    assert denylisted_hosts(text, denylist) == {"git.corp.internal.test", "corp.internal.test"}
    assert denylisted_hosts("CORP.Internal.Test", denylist) == {"CORP.Internal.Test"}
    assert denylisted_hosts(text, set()) == set()


@pytest.mark.parametrize(
    "text",
    [
        "base_url: https://gw.acme-made-up.test/v1",
        "HTTPS://GW.ACME-MADE-UP.TEST:4000/path?q=1",
        "Acme-Made-Up.Test",
        "anything.acme-made-up.test",
        "deep.sub.acme-made-up.test",
        "GATEWAY_HOST=gw.acme-made-up.test",
        "X_acme-made-up.test_URL",
        "git@gw.acme-made-up.test:group/repo.git",
        "(see gw.acme-made-up.test).",
        "user@acme-made-up.test",
    ],
)
def test_invariant2_hostname_denylist_catches_host_in_any_context(text: str) -> None:
    """Invariant 2: a denylisted host or a subdomain of a denylisted parent is found inside a
    URL, an e-mail, an env assignment, next to "_" and in any letter case."""
    denylist = {_sha("acme-made-up.test")}
    assert denylisted_hosts(text, denylist), text


@pytest.mark.parametrize(
    "text",
    [
        "acme-made-up.testing",
        "notacme-made-up.test",
        "acme-made-up-test.example",
        "the Acme rule: do not use its services",
    ],
)
def test_invariant2_hostname_denylist_ignores_other_domains(text: str) -> None:
    """Invariant 2 (D18): a different domain sharing letters, or the company short name without a
    domain, is not a hit."""
    denylist = {_sha("acme-made-up.test")}
    assert denylisted_hosts(text, denylist) == set(), text


# --- the repository


def test_invariant2_denylist_file_is_well_formed() -> None:
    """Invariant 2: every denylist entry is a lowercase SHA-256 hex digest."""
    assert all(HASH_LINE_RE.match(h) for h in load_denylist())


def test_invariant2_denylist_is_not_empty() -> None:
    """Invariant 2, §9: the denylist holds the internal hosts and their parent domains (at least
    four entries), so the tree-walk check below is not vacuous."""
    assert len(load_denylist()) >= 4


def test_invariant2_walk_covers_the_repository() -> None:
    """Invariant 2: the walk sees committed and new files, so the scans below bite."""
    files = set(repo_files())
    assert {ROOT / "README.md", ROOT / "compose.yaml", Path(__file__)} <= files


def test_invariant2_no_secret_patterns_in_repository_files() -> None:
    """Invariant 2: no tracked or new file matches a secret pattern."""
    hits = []
    for path in repo_files():
        text = read_text(path)
        if text is not None:
            hits += [f"{path.relative_to(ROOT)}: {name}" for name in secret_hits(text)]
    assert hits == []


def test_invariant2_no_denylisted_internal_hostnames_in_repository_files() -> None:
    """Invariant 2: no tracked or new file names a denylisted internal hostname."""
    denylist = load_denylist()
    hits = []
    for path in repo_files():
        text = read_text(path)
        if text is not None:
            hits += [f"{path.relative_to(ROOT)}: {h}" for h in denylisted_hosts(text, denylist)]
    assert hits == []


@pytest.mark.parametrize("name", [".env", ".env.keys", ".env.prod"])
def test_invariant2_local_secret_files_are_git_ignored(name: str) -> None:
    """Invariant 2, spec.md §10: generated .env, .env.keys and .env.prod never reach Git."""
    assert is_git_ignored(name)


def test_invariant2_env_example_is_tracked_and_holds_placeholders_only() -> None:
    """Invariant 2, spec.md §10: .env.example is committed and every value in it is empty."""
    example = ROOT / ".env.example"
    assert not is_git_ignored(".env.example")
    assignments = [
        line
        for line in example.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert assignments, ".env.example declares no variables"
    assert [a for a in assignments if a.partition("=")[2].strip()] == []


# --- added by the stage A tester ------------------------------------------------

PRIVATE_IPV4_RE = re.compile(
    r"(?<![\w.])(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\w.])"
)
INTERNAL_TLD_RE = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:corp|internal|intranet|lan|home\.arpa|local)\b(?![\w.-])", re.I
)


def test_invariant2_denylist_is_not_the_only_guard_against_internal_addresses() -> None:
    """Invariant 2, §9: the hashed hostname denylist covers only the hosts listed in it, so no
    tracked or new file may carry a private IPv4
    address or a hostname under an internal-only suffix (.corp, .internal, .intranet, .lan,
    .local); the machine-local settings file name `settings.local.json` is the one exception."""
    hits = []
    for path in repo_files():
        text = read_text(path)
        if text is None or path.name == "uv.lock" or path == Path(__file__):
            continue  # this file holds the patterns' own samples
        text = text.replace("settings.local.json", "")
        hits += [f"{path.relative_to(ROOT)}: {m.group(0)}" for m in PRIVATE_IPV4_RE.finditer(text)]
        hits += [f"{path.relative_to(ROOT)}: {m.group(0)}" for m in INTERNAL_TLD_RE.finditer(text)]
    assert hits == []


def test_invariant2_internal_address_patterns_catch_samples() -> None:
    """Invariant 2: the patterns above find private addresses and internal suffixes and leave
    public-looking and version-like strings alone."""
    for sample in (
        "10.20.30.40",
        "http://192.168.1.5:8000",
        "172.20.0.1",
        "git.corp",
        "db.x.internal",
    ):
        assert PRIVATE_IPV4_RE.search(sample) or INTERNAL_TLD_RE.search(sample), sample
    for sample in ("1.10.20.30.40", "172.32.0.1", "version 3.12.4", "example.com", "127.0.0.1"):
        assert not (PRIVATE_IPV4_RE.search(sample) or INTERNAL_TLD_RE.search(sample)), sample
