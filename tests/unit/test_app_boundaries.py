"""What the app may know and what it is built from (spec.md §2 layer boundaries, §4,
§7.1, §9 invariant 1, S1, S6, S12)."""

from __future__ import annotations

import json
import re

import yaml
from _repo import ROOT, repo_files
from _stand import DEFAULT_APP_PORT
from support_assistant.context import load_context
from test_config import ingress_routes
from test_pinning import dockerfile_images, image_problems, install_problems

APP_DIR = ROOT / "app"
FIXTURES = ROOT / "scenarios" / "fixtures" / "requests.json"
# Settings the app may read (spec.md §2: the gateway URL and its virtual keys;
# §10: the OTLP endpoint of Phoenix; §9: the content policy of its spans).
ALLOWED_SETTINGS = {
    "LITELLM_BASE_URL",
    "VIRTUAL_KEYS_FILE",
    "LLM_TIMEOUT_S",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "TRACE_CONTENT",
    # spec.md §7.3: the workflow configurations file.
    "APP_WORKFLOWS_FILE",
    # The active release (§7.3, step 16).
    "APP_RELEASE_FILE",
}


def compose_app() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]["app"]


def app_files() -> list:
    return [p for p in repo_files() if APP_DIR in p.parents]


def fixture_requests() -> list[dict]:
    return json.loads(FIXTURES.read_text(encoding="utf-8"))["requests"]


def test_inv1_app_service_gets_only_gateway_url_and_virtual_keys() -> None:
    """Invariant 1, §2, S6, §9, §10: the app container's environment holds the gateway
    URL, the path of the virtual keys file, Phoenix's OTLP endpoint and the trace content
    policy (`full` unless .env says otherwise) and the path of the workflow
    configurations and of the active release (§7.3), nothing else from .env (no provider
    or master key, no mock URL, no prices); its only mounts are the keys file,
    config/app-workflows.yaml and .app-release, all read-only (not the gateway's config
    directory)."""
    app = compose_app()
    assert app["environment"] == {
        "LITELLM_BASE_URL": "http://litellm:4000",
        "VIRTUAL_KEYS_FILE": "/run/keys/virtual-keys.env",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://phoenix:6006/v1/traces",
        "TRACE_CONTENT": "${TRACE_CONTENT:-full}",
        "APP_WORKFLOWS_FILE": "/run/config/app-workflows.yaml",
        "APP_RELEASE_FILE": "/run/config/app-release",
    }
    assert "env_file" not in app
    assert app["volumes"] == [
        "./config/app-workflows.yaml:/run/config/app-workflows.yaml:ro",
        {
            "type": "bind",
            "source": "./.env.keys",
            "target": "/run/keys/virtual-keys.env",
            "read_only": True,
            "bind": {"create_host_path": False},
        },
        {
            "type": "bind",
            "source": "./.app-release",
            "target": "/run/config/app-release",
            "read_only": True,
            "bind": {"create_host_path": False},
        },
    ]
    assert list(app["depends_on"]) == ["litellm"]


def test_s12c_app_port_on_loopback_with_spec_default() -> None:
    """S12 (c), §2, V10: the app is published on 127.0.0.1, default host port 8100,
    overridable by APP_PORT, through the ingress proxy only."""
    assert "ports" not in compose_app()
    assert ingress_routes()["app:8000"] == f"127.0.0.1:${{APP_PORT:-{DEFAULT_APP_PORT}}}"
    assert DEFAULT_APP_PORT == "8100"


def test_inv1_app_code_names_no_provider_mock_or_price() -> None:
    """Invariant 1, §2, S6, S12 (d): app/ never names the provider key, the master key,
    the mock service, a price setting or the litellm package, and reads no setting but
    the gateway URL, the keys file, the workflow configurations and release files and its
    timeout."""
    forbidden = re.compile(
        r"MOCK_PROVIDER_KEY|LITELLM_MASTER_KEY|LITELLM_SALT_KEY|mock[-_]provider|:8180\b"
        r"|cost_per_token|^\s*(import|from)\s+litellm\b",
        re.I | re.M,
    )
    env_read = re.compile(r"os\.environ(?:\.get)?\(\s*\"(\w+)\"|os\.environ\[\"(\w+)\"\]")
    files = [p for p in app_files() if p.suffix in {".py", ".json"} or p.name == "Dockerfile"]
    assert any(p.name == "api.py" for p in files)
    hits, settings = [], set()
    for path in files:
        text = path.read_text(encoding="utf-8")
        hits += [f"{path.relative_to(ROOT)}: {m.group(0)}" for m in forbidden.finditer(text)]
        settings |= {a or b for a, b in env_read.findall(text)}
    assert hits == []
    assert settings == ALLOWED_SETTINGS


def test_inv1_app_code_holds_no_test_price() -> None:
    """S6: the test prices of config/litellm.yaml appear nowhere in app/."""
    config = yaml.safe_load((ROOT / "config" / "litellm.yaml").read_text(encoding="utf-8"))
    prices = {
        repr(float(m["model_info"][k]))
        for m in config["model_list"]
        for k in ("input_cost_per_token", "output_cost_per_token")
    }
    prices |= {f"{float(p):.10f}".rstrip("0") for p in prices}
    texts = [p.read_text(encoding="utf-8") for p in app_files() if p.suffix == ".py"]
    assert [p for p in prices for t in texts if p in t] == []


def test_s1_app_image_is_pinned_and_installs_from_the_lock() -> None:
    """S1: app/Dockerfile is walked by the pinning checks, pulls only images pinned by tag
    and digest, installs only the `app` group from uv.lock, and its build context
    leaves out .env and .env.keys."""
    dockerfile = APP_DIR / "Dockerfile"
    assert dockerfile in repo_files()
    images = dockerfile_images(dockerfile)
    assert any(ref.startswith("python:3.12.") for ref in images)
    assert [p for ref in images for p in image_problems(ref)] == []
    assert install_problems(dockerfile) == []
    assert "--only-group app" in dockerfile.read_text(encoding="utf-8")
    ignore = (APP_DIR / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
    assert ignore[[line.startswith("#") for line in ignore].index(False)] == "*"
    assert not any(line.startswith("!") and ".env" in line for line in ignore)


def test_s7_1_context_maps_every_fixture_ticket_to_its_customer() -> None:
    """§4, §7.1: the app's own context data maps each ticket of requests.json to the
    same customer, and each customer has history in every category."""
    context = load_context()
    assert context["tickets"] == {r["ticket_id"]: r["customer_id"] for r in fixture_requests()}
    categories = {"booking", "payment", "account", "technical"}
    for customer_id in set(context["tickets"].values()):
        history = context["customers"][customer_id]["history"]
        assert {r["category"] for r in history} == categories


def test_fr07_full_history_clearly_larger_than_trimmed() -> None:
    """§7.1, FR-07: for every fixture ticket the full history is at least three times the
    size of the records of its category, so `optimized` visibly cuts prompt tokens."""
    context = load_context()
    for request in fixture_requests():
        history = context["customers"][request["customer_id"]]["history"]
        full = sum(len(r["note"]) for r in history)
        trimmed = sum(len(r["note"]) for r in history if r["category"] == request["category"])
        assert full >= 3 * trimmed, request["ticket_id"]
