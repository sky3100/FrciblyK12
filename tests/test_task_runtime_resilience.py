from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError

from application.tasks import TASK_STATUS_FAILED, create_register_task, get_task
from services import task_runtime as runtime_module
from services.task_runtime import TaskRuntime


def _wait_until(predicate, *, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail("condition was not met before timeout")


def _stop_runtime(runtime: TaskRuntime) -> None:
    runtime.stop()
    dispatcher = runtime._dispatcher
    if dispatcher:
        dispatcher.join(timeout=1)
        assert not dispatcher.is_alive()


@pytest.mark.parametrize(
    ("failure", "error_code"),
    [
        (
            OperationalError(
                "SELECT tasks.id FROM tasks",
                {},
                sqlite3.OperationalError("database is locked"),
            ),
            "database_operational_error",
        ),
        (RuntimeError("unexpected scheduler failure"), "dispatcher_exception"),
    ],
)
def test_dispatcher_retries_after_transient_failures(monkeypatch, failure, error_code):
    calls = 0

    def claim_next(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise failure
        return None

    monkeypatch.setattr(runtime_module, "claim_next_runnable_task", claim_next)
    monkeypatch.setattr(runtime_module, "mark_incomplete_tasks_interrupted", lambda: None)
    runtime = TaskRuntime(
        poll_interval=0.01,
        error_backoff_initial=0.01,
        error_backoff_max=0.02,
    )

    try:
        runtime.start()
        _wait_until(lambda: calls >= 2)
        status = runtime.status()
        assert status["dispatcher_alive"] is True
        assert status["consecutive_errors"] == 0
        assert status["last_error_code"] == error_code
    finally:
        _stop_runtime(runtime)


@pytest.mark.parametrize("trigger_name", ["start", "wake_up"])
def test_start_and_wake_up_replace_a_dead_dispatcher_once(monkeypatch, trigger_name):
    monkeypatch.setattr(runtime_module, "claim_next_runnable_task", lambda **_kwargs: None)
    runtime = TaskRuntime(poll_interval=0.01)
    dead_dispatcher = threading.Thread(target=lambda: None)
    dead_dispatcher.start()
    dead_dispatcher.join(timeout=1)
    runtime._running = True
    runtime._dispatcher = dead_dispatcher

    try:
        getattr(runtime, trigger_name)()
        _wait_until(lambda: runtime.status()["dispatcher_alive"])
        replacement = runtime._dispatcher
        assert replacement is not dead_dispatcher

        getattr(runtime, trigger_name)()
        assert runtime._dispatcher is replacement
        assert runtime.status()["ok"] is True
    finally:
        _stop_runtime(runtime)


def test_runtime_is_unhealthy_until_dispatch_recovers():
    runtime = TaskRuntime(stale_after_seconds=60)
    runtime._running = True
    runtime._dispatcher = SimpleNamespace(is_alive=lambda: True)
    runtime._last_loop_at = time.monotonic()
    runtime._record_dispatch_error("database_operational_error")

    assert runtime.status()["ok"] is False
    assert runtime.status()["consecutive_errors"] == 1

    runtime._record_dispatch_success()

    assert runtime.status()["ok"] is True


def test_startup_recovery_failure_is_fail_fast_and_retried(monkeypatch):
    attempts = 0

    def recover_incomplete_tasks():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError(
                "UPDATE tasks",
                {},
                sqlite3.OperationalError("database is locked"),
            )

    monkeypatch.setattr(runtime_module, "mark_incomplete_tasks_interrupted", recover_incomplete_tasks)
    monkeypatch.setattr(runtime_module, "claim_next_runnable_task", lambda **_kwargs: None)
    runtime = TaskRuntime(poll_interval=0.01)

    with pytest.raises(OperationalError):
        runtime.start()
    assert runtime.status()["running"] is False
    assert runtime.status()["dispatcher_alive"] is False

    try:
        runtime.start()
        _wait_until(lambda: runtime.status()["dispatcher_alive"])
        assert attempts == 2
    finally:
        _stop_runtime(runtime)


def test_unhandled_worker_exception_is_persisted_as_failed(monkeypatch):
    task = create_register_task({"platform": "chatgpt", "count": 1})
    runtime = TaskRuntime()

    def fail_execution(_task_id):
        raise RuntimeError("worker crashed")

    monkeypatch.setattr(runtime_module, "execute_task", fail_execution)

    runtime._run_task(task["task_id"])

    current = get_task(task["task_id"])
    assert current["status"] == TASK_STATUS_FAILED
    assert "RuntimeError: worker crashed" in current["error"]
