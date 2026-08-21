"""Health / readiness endpoint tests."""
from __future__ import annotations

from types import SimpleNamespace

from infrastructure import health_runtime as health_runtime_module


def _runtime_status(*, ok: bool) -> dict:
    return {
        "running": ok,
        "dispatcher_alive": ok,
        "dispatcher_stale": False,
        "ok": ok,
        "worker_count": 0,
        "loop_age_seconds": 0.0,
        "consecutive_errors": 0,
        "last_error_code": "",
        "last_error_at": "",
    }


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("ok") is True
    assert data["task_runtime"]["dispatcher_alive"] is True


def test_ready(client):
    resp = client.get("/api/ready")
    assert resp.status_code == 200


def test_dead_dispatcher_is_reported_and_makes_readiness_fail(client, monkeypatch):
    monkeypatch.setattr(
        health_runtime_module,
        "task_runtime",
        SimpleNamespace(status=lambda: _runtime_status(ok=False)),
    )

    health_response = client.get("/api/health")
    ready_response = client.get("/api/ready")

    assert health_response.status_code == 200
    assert health_response.json()["task_runtime"]["dispatcher_alive"] is False
    assert ready_response.status_code == 503
    assert ready_response.json()["ok"] is False
