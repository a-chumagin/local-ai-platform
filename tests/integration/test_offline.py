"""Offline profile on the running stand (spec.md S12 b, §13 V10, invariant 4).

Every service container is asked, from inside, to reach the internet; none may. The
host ports stay reachable through the ingress proxy (compose.yaml).
"""

from __future__ import annotations

import subprocess

import httpx
import pytest
from _repo import ROOT

from scenarios import stand

# Tries a DNS lookup of an external name and TCP connections to two public addresses
# (by IP, so a missing DNS alone cannot pass it); prints one word per attempt.
PROBE = """
import socket
def attempt(fn):
    try:
        fn()
        return "OPEN"
    except OSError:
        return "blocked"
print(attempt(lambda: socket.getaddrinfo("example.com", 443)),
      attempt(lambda: socket.create_connection(("1.1.1.1", 443), timeout=4).close()),
      attempt(lambda: socket.create_connection(("8.8.8.8", 53), timeout=4).close()))
"""
# Python of each image (Phoenix's image has no `python3` on PATH).
PYTHON = {
    "litellm": "python3",
    "app": "python3",
    "mock-provider": "python3",
    "alert-receiver": "python3",
    "phoenix": "/usr/bin/python3.13",
}


def exec_in(service: str, *command: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "exec", "-T", service, *command],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("service", sorted(PYTHON))
def test_v10_service_has_no_route_to_the_internet(service: str) -> None:
    """S12 (b), V10: from inside the service, an external name does not resolve and no
    public address accepts a connection."""
    result = exec_in(service, PYTHON[service], "-c", PROBE)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["blocked", "blocked", "blocked"], result.stdout


def test_v10_postgres_has_no_route_to_the_internet() -> None:
    """S12 (b), V10: the database container cannot open a connection to a public address
    (its image has no Python; busybox nc instead)."""
    result = exec_in("postgres", "sh", "-c", "nc -z -w 4 1.1.1.1 443 && echo OPEN || echo blocked")
    assert result.stdout.split() == ["blocked"], (result.stdout, result.stderr)


def test_v10_host_ports_reach_every_service() -> None:
    """S12 (c), V10, §2: with the services on the internal network, each host port still
    reaches its service on 127.0.0.1."""
    env = stand.read_env_file(stand.ENV_FILE)
    probes = {
        f"{stand.gateway_url(env)}/health/liveliness": 200,
        f"{stand.app_url(env)}/health": 200,
        f"{stand.mock_url(env)}/health": 200,
        f"{stand.alerts_url(env)}/health": 200,
        f"{stand.phoenix_url(env)}/healthz": 200,
    }
    for url, status in probes.items():
        assert httpx.get(url, timeout=5).status_code == status, url
