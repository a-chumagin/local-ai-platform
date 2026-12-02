"""Gateway readiness on the running stand (spec.md S1, §10 healthchecks)."""

import httpx


def test_s1_gateway_readiness_healthy_with_database_connected(gateway: str) -> None:
    """S1, §10: the pinned gateway is healthy and connected to its PostgreSQL."""
    response = httpx.get(f"{gateway}/health/readiness", timeout=10)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["db"] == "connected"
