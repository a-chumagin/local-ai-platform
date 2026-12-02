"""The scenario guide docs/scenarios.md.

Every scenario of the registry and of the demo page is described; every `make` command
in the guide is a Makefile target, every `S=<ID>` a registered scenario, every
`V=<name>` a workflow configuration; links into docs/alternatives.md point at an
existing heading; the seeded usage history is named as seeded; the master key is never
printed.
"""

from __future__ import annotations

import re

import yaml
from _repo import ROOT

from scenarios import panel, run

GUIDE = ROOT / "docs" / "scenarios.md"
ALTERNATIVES = ROOT / "docs" / "alternatives.md"
MAKE_RE = re.compile(r"`make ([^`]+)`")
TARGET_RE = re.compile(r"^([a-z][a-z0-9-]*):", re.M)
ID_RE = re.compile(r"\b[DR]\d{2}\b")
ANCHOR_RE = re.compile(r"\]\(alternatives\.md#([^)]+)\)")


def text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def slug(heading: str) -> str:
    """GitHub-style anchor of a Markdown heading."""
    kept = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return kept.replace(" ", "-")


def test_every_scenario_is_described() -> None:
    panel_ids = {sid for _, items in panel.SESSIONS for sid, _ in items}
    described = set(ID_RE.findall(text()))
    missing = (set(run.REGISTRY) | set(run.OPTIONAL) | panel_ids) - described
    assert not missing, missing


def test_every_command_exists() -> None:
    targets = set(TARGET_RE.findall((ROOT / "Makefile").read_text(encoding="utf-8")))
    workflows = set(
        yaml.safe_load((ROOT / "config" / "app-workflows.yaml").read_text())["workflows"]
    )
    allowed = {"S": set(run.REGISTRY), "V": workflows, "PROFILE": {"offline", "real"}}
    cmds = [cmd.strip() for cmd in MAKE_RE.findall(text())]
    assert len(cmds) >= 15
    bad = []
    for cmd in cmds:
        target, *args = cmd.split()
        pairs = [arg.partition("=")[::2] for arg in args]
        if target not in targets or any(value not in allowed.get(k, ()) for k, value in pairs):
            bad.append(cmd)
    assert not bad, bad


def test_internal_anchors_point_at_headings() -> None:
    body = text()
    alt_headings = re.findall(r"^#{2,3} (.+)$", ALTERNATIVES.read_text(encoding="utf-8"), re.M)
    alt_used = set(ANCHOR_RE.findall(body))
    assert alt_used, "the guide links into alternatives.md"
    assert alt_used <= {slug(h) for h in alt_headings}, alt_used - {slug(h) for h in alt_headings}
    own = {slug(h) for h in re.findall(r"^#{2,3} (.+)$", body, re.M)}
    used = set(re.findall(r"\]\(#([^)]+)\)", body))
    assert used <= own, used - own


def test_seeded_history_and_master_key() -> None:
    body = text()
    if "Usage" in body:
        assert "засеянн" in body and "50.00" in body
    assert not re.search(r"LITELLM_MASTER_KEY=\S", body)
