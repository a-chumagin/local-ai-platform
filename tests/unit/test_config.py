"""Gateway configuration and Compose settings that S1 and S12 rely on."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from _repo import ROOT, repo_files
from _stand import DEFAULT_LITELLM_PORT, DEFAULT_MOCK_PORT

# GHSA-2rwg-2wh4-7c4f affects the pinned gateway only with these providers.
FORBIDDEN_MODEL_PREFIX_RE = re.compile(r"^\s*(azure|azure_ai)/", re.I)


def forbidden_models(document: object) -> list[str]:
    """Every string value in a parsed YAML document naming an azure/ or azure_ai/ model."""
    found: list[str] = []
    if isinstance(document, dict):
        for value in document.values():
            found += forbidden_models(value)
    elif isinstance(document, list):
        for value in document:
            found += forbidden_models(value)
    elif isinstance(document, str) and FORBIDDEN_MODEL_PREFIX_RE.match(document):
        found.append(document)
    return found


def config_files() -> list[Path]:
    config_dir = ROOT / "config"
    return [p for p in repo_files() if config_dir in p.parents and p.suffix in {".yaml", ".yml"}]


@pytest.mark.parametrize(
    "doc",
    [
        {"model_list": [{"litellm_params": {"model": "azure/gpt-4o"}}]},
        {"model_list": [{"litellm_params": {"model": "azure_ai/mistral-large"}}]},
        {"router_settings": {"fallbacks": [{"x": ["AZURE/deploy"]}]}},
    ],
)
def test_s1_azure_checker_detects_azure_models(doc: object) -> None:
    """S1 (GHSA-2rwg-2wh4-7c4f): an azure/ or azure_ai/ model anywhere in a config is found."""
    assert forbidden_models(doc)


def test_s1_azure_checker_accepts_other_providers() -> None:
    """S1: openai/ models and words containing 'azure' elsewhere are not reported."""
    doc = {"model_list": [{"litellm_params": {"model": "openai/support-fast"}}], "x": "my-azure/x"}
    assert forbidden_models(doc) == []


def test_s1_no_azure_models_in_gateway_config() -> None:
    """S1: no file under config/ declares an azure/ or azure_ai/ model.

    GHSA-2rwg-2wh4-7c4f (fixed only in 1.108.6) applies to the pinned
    v1.108.5-lts only with such models; this keeps the advisory not applicable to the stand.
    """
    files = config_files()
    assert ROOT / "config" / "litellm.yaml" in files
    hits = []
    for path in files:
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            hits += [f"{path.relative_to(ROOT)}: {m}" for m in forbidden_models(doc)]
    assert hits == []


def compose_services() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]


def ingress_routes() -> dict[str, str]:
    """Upstream `service:port` -> host side of the published port that reaches it: the
    ports of the ingress service (compose.yaml) joined with its table (config/ingress.conf)."""
    conf = (ROOT / "config" / "ingress.conf").read_text(encoding="utf-8")
    table = dict(re.findall(r"^\s*(\d+)\s+([\w-]+:\d+);", conf, re.M))
    routes: dict[str, str] = {}
    for spec in compose_services()["ingress"]["ports"]:
        host, _, container = spec.rpartition(":")
        routes[table[container]] = host
    return routes


def test_s12c_gateway_port_on_loopback_with_spec_default() -> None:
    """S12 (c), §2, V10: the gateway is published on 127.0.0.1 with the default host port the
    stand guard uses, overridable by LITELLM_PORT, through the ingress proxy only."""
    assert "ports" not in compose_services()["litellm"]
    assert (
        ingress_routes()["litellm:4000"] == f"127.0.0.1:${{LITELLM_PORT:-{DEFAULT_LITELLM_PORT}}}"
    )
    assert DEFAULT_LITELLM_PORT == "4100"


def test_s12c_mock_port_on_loopback_with_spec_default() -> None:
    """S12 (c), §2, V10: the mock provider is published on 127.0.0.1, default host port
    8180, overridable by MOCK_PORT, through the ingress proxy only."""
    assert "ports" not in compose_services()["mock-provider"]
    assert (
        ingress_routes()["mock-provider:8000"] == f"127.0.0.1:${{MOCK_PORT:-{DEFAULT_MOCK_PORT}}}"
    )
    assert DEFAULT_MOCK_PORT == "8180"


def test_v10_every_host_port_is_on_loopback_and_reaches_its_service() -> None:
    """S12 (c), §2, V10: the ingress publishes exactly the five host ports of §2, each on
    127.0.0.1 with its default and override, each to its own service; every port it
    listens on has an upstream."""
    assert ingress_routes() == {
        "litellm:4000": "127.0.0.1:${LITELLM_PORT:-4100}",
        "app:8000": "127.0.0.1:${APP_PORT:-8100}",
        "mock-provider:8000": "127.0.0.1:${MOCK_PORT:-8180}",
        "phoenix:6006": "127.0.0.1:${PHOENIX_PORT:-6006}",
        "alert-receiver:8000": "127.0.0.1:${ALERTS_PORT:-9100}",
    }
    conf = (ROOT / "config" / "ingress.conf").read_text(encoding="utf-8")
    listens = set(re.findall(r"^\s*listen\s+(\d+);", conf, re.M))
    published = {spec.rpartition(":")[2] for spec in compose_services()["ingress"]["ports"]}
    assert listens == published


def test_v10_services_have_no_route_out_and_only_ingress_publishes() -> None:
    """S12 (b), §13 V10: every service but the ingress proxy is only on the internal
    network and publishes no port; the ingress is on the internal network and the edge
    bridge, so it alone has host ports (and a route out)."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    assert compose["networks"]["stand"] == {"internal": True}
    assert compose["networks"]["edge"].get("internal") is not True
    services = compose["services"]
    assert "ingress" in services
    for name, service in services.items():
        if name == "ingress":
            assert sorted(service["networks"]) == ["edge", "stand"]
            continue
        assert service.get("networks") == ["stand"], name
        assert "ports" not in service, name
        assert service.get("network_mode") is None, name


def test_step11_make_up_recreates_a_service_whose_config_file_changed() -> None:
    """plan.md step 11: a bind-mounted config never makes Compose recreate a container, so
    the Makefile exports the sha256 of config/litellm.yaml and config/ingress.conf and
    compose.yaml puts each into a label of the service that mounts the file; an edited
    file changes the label and `make up` recreates that service."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    services = compose_services()
    for variable, path, service in (
        ("LITELLM_CONFIG_SHA256", "config/litellm.yaml", "litellm"),
        ("INGRESS_CONFIG_SHA256", "config/ingress.conf", "ingress"),
    ):
        assert re.search(
            rf"^export {variable} := \$\(shell openssl dgst -sha256 -r {re.escape(path)} ",
            makefile,
            re.M,
        ), variable
        labels = services[service]["labels"]
        assert labels["local-ai-platform.config-sha256"] == f"${{{variable}:-unknown}}"
        assert any(v.startswith(f"./{path}:") for v in services[service]["volumes"]), service


def test_s2_mock_service_knows_only_its_provider_key() -> None:
    """§2 layer boundary, §3: the mock gets only MOCK_PROVIDER_KEY from .env, nothing about
    the gateway or the app, and depends on no other service."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    mock = compose["services"]["mock-provider"]
    assert mock["environment"] == {
        "MOCK_PROVIDER_KEY": "${MOCK_PROVIDER_KEY:?run make up to generate .env}"
    }
    assert "depends_on" not in mock
    assert "env_file" not in mock


def test_s2_mock_code_reads_only_its_key_and_names_no_other_service() -> None:
    """§2 layer boundary: mock-provider/ code reads no setting but MOCK_PROVIDER_KEY and
    names neither the gateway service nor the app (their names, ports, packages)."""
    mock_dir = ROOT / "mock-provider"
    other_service = re.compile(r"litellm|support_assistant|\bapp:8000|:4000\b|:4100\b", re.I)
    env_read = re.compile(r"os\.environ|os\.getenv|getenv\(")
    files = [p for p in repo_files() if mock_dir in p.parents and p.suffix == ".py"]
    assert files
    hits = []
    for path in files:
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if other_service.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}: names another service")
            if env_read.search(line) and "KEY_ENV" not in line:
                hits.append(f"{path.relative_to(ROOT)}:{n}: reads another setting")
    assert hits == []


def test_v7_gateway_exports_no_raw_provider_payload_span() -> None:
    """§9, §13 V7: the gateway's OpenTelemetry callback does not capture message
    content in its raw_gen_ai_request span; the per-request redaction header does not
    reach that span, so it is turned off for every request."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    env = compose["services"]["litellm"]["environment"]
    assert env["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "false"


def test_s3_phoenix_agent_assistant_and_server_bash_are_off() -> None:
    """S3, §9: Phoenix's agent assistant and its server-side bash tool are disabled, so
    the trace store holding ticket text runs no agent and no shell for a visitor."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    env = compose["services"]["phoenix"]["environment"]
    assert env["PHOENIX_DISABLE_AGENT_ASSISTANT"] == "true"
    assert env["PHOENIX_AGENTS_DISABLE_BASH"] == "true"


def test_s9_gateway_cache_is_in_memory_and_off_unless_a_request_asks() -> None:
    """S9, S2, §13 V9: the response cache for D09 is the gateway's in-memory cache, and
    `default_off`: only a request with `cache: {"use-cache": true}` reads or fills it, so
    the app's calls and every other scenario reach the provider as before."""
    config = yaml.safe_load((ROOT / "config" / "litellm.yaml").read_text(encoding="utf-8"))
    settings = config["litellm_settings"]
    assert settings["cache"] is True
    assert settings["cache_params"] == {"type": "local", "mode": "default_off"}
