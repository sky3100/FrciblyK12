from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlmodel import Session

from application import tasks as tasks_module
from application.phone_binding import PhoneBindingService
from core.db import TaskModel
from domain.accounts import AccountRecord


PHONE_LINES = "+12025550101----https://relay.example.test/messages?token=relay-secret"


def _payload(*, task_id: str = "ahpb_12345678901234567890", **overrides):
    payload = {
        "task_id": task_id,
        "platform": "chatgpt",
        "ids": [101],
        "fallback_ids": [],
        "phone_lines": PHONE_LINES,
        "browser_mode": "camoufox_headed",
        "bit_profile_id": "",
        "concurrency": 1,
        "sms_wait_seconds": 900,
    }
    payload.update(overrides)
    return payload


@pytest.fixture(autouse=True)
def _clear_phone_bind_vault():
    with tasks_module._phone_bind_secret_lock:
        tasks_module._phone_bind_secrets.clear()
    yield
    with tasks_module._phone_bind_secret_lock:
        tasks_module._phone_bind_secrets.clear()


def _stored_task(task_id: str) -> TaskModel:
    with Session(tasks_module.engine) as session:
        task = session.get(TaskModel, task_id)
        assert task is not None
        session.expunge(task)
        return task


def test_phone_lines_are_vaulted_and_consumed_once():
    created = tasks_module.create_phone_bind_task(_payload())
    task = _stored_task(created["task_id"])
    payload = task.get_payload()

    assert "phone_lines" not in payload
    assert "relay-secret" not in task.payload_json
    assert payload["phone_lines_ref"]
    assert tasks_module._take_phone_bind_secret(payload["phone_lines_ref"]) == PHONE_LINES
    assert tasks_module._take_phone_bind_secret(payload["phone_lines_ref"]) == ""


def test_phone_bind_vault_expires_and_creation_failure_cleans_up(monkeypatch):
    ref = tasks_module._store_phone_bind_secret(PHONE_LINES)
    expires_at = tasks_module._phone_bind_secrets[ref][0]
    tasks_module._prune_phone_bind_secrets(now=expires_at)
    assert tasks_module._take_phone_bind_secret(ref) == ""

    monkeypatch.setattr(
        tasks_module,
        "create_task",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("write failed")),
    )
    with pytest.raises(RuntimeError, match="write failed"):
        tasks_module.create_phone_bind_task(_payload())
    assert tasks_module._phone_bind_secrets == {}


def test_cancel_and_startup_interruption_discard_vault_secret():
    cancelled = tasks_module.create_phone_bind_task(_payload())
    cancelled_ref = _stored_task(cancelled["task_id"]).get_payload()["phone_lines_ref"]
    result = tasks_module.request_cancel(cancelled["task_id"])
    assert result["status"] == tasks_module.TASK_STATUS_CANCELLED
    assert tasks_module._take_phone_bind_secret(cancelled_ref) == ""

    interrupted_id = "ahpb_abcdefghijklmnopqrst"
    interrupted = tasks_module.create_phone_bind_task(
        _payload(task_id=interrupted_id, ids=[202])
    )
    interrupted_ref = _stored_task(interrupted["task_id"]).get_payload()["phone_lines_ref"]
    with Session(tasks_module.engine) as session:
        task = session.get(TaskModel, interrupted["task_id"])
        task.status = tasks_module.TASK_STATUS_CLAIMED
        session.add(task)
        session.commit()

    tasks_module.mark_incomplete_tasks_interrupted()

    assert tasks_module.get_task(interrupted["task_id"])["status"] == tasks_module.TASK_STATUS_INTERRUPTED
    assert tasks_module._take_phone_bind_secret(interrupted_ref) == ""


def test_missing_vault_secret_fails_closed_before_binding(monkeypatch):
    created = tasks_module.create_phone_bind_task(_payload())
    ref = _stored_task(created["task_id"]).get_payload()["phone_lines_ref"]
    tasks_module._discard_phone_bind_secret(ref)
    monkeypatch.setattr(
        tasks_module,
        "PhoneBindingService",
        lambda: (_ for _ in ()).throw(AssertionError("binder must not start")),
    )

    tasks_module.execute_task(created["task_id"])

    result = tasks_module.get_task(created["task_id"])
    assert result["status"] == tasks_module.TASK_STATUS_FAILED
    assert result["error"] == "临时接码凭据已失效，请重新提交任务"


def test_cancel_racing_with_vault_take_finishes_cancelled(monkeypatch):
    created = tasks_module.create_phone_bind_task(_payload(ids=[111]))

    def cancel_while_taking(_ref):
        tasks_module.request_cancel(created["task_id"])
        return ""

    monkeypatch.setattr(tasks_module, "_take_phone_bind_secret", cancel_while_taking)

    tasks_module.execute_task(created["task_id"])

    result = tasks_module.get_task(created["task_id"])
    assert result["status"] == tasks_module.TASK_STATUS_CANCELLED
    assert result["terminal"] is True
    assert result["error"] == "任务已取消"
    assert result["error_count"] == 0


def test_phone_bind_task_id_is_idempotent_even_after_terminal_state():
    first = tasks_module.create_phone_bind_task(_payload())
    replay = tasks_module.create_phone_bind_task(_payload())
    assert replay["task_id"] == first["task_id"]

    with Session(tasks_module.engine) as session:
        task = session.get(TaskModel, first["task_id"])
        task.status = tasks_module.TASK_STATUS_SUCCEEDED
        session.add(task)
        session.commit()

    terminal_replay = tasks_module.create_phone_bind_task(_payload())
    assert terminal_replay["task_id"] == first["task_id"]
    assert terminal_replay["status"] == tasks_module.TASK_STATUS_SUCCEEDED


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ids", [999]),
        ("fallback_ids", [998]),
        ("platform", "other"),
        ("browser_mode", "bitbrowser_headed"),
        ("bit_profile_id", "different-profile"),
        ("sms_wait_seconds", 901),
        ("concurrency", 2),
    ],
)
def test_phone_bind_task_id_rejects_a_different_fingerprint(field, value):
    tasks_module.create_phone_bind_task(_payload())
    with pytest.raises(ValueError, match="different request"):
        tasks_module.create_phone_bind_task(_payload(**{field: value}))


def test_integrity_error_race_rereads_the_winning_task(monkeypatch):
    payload = _payload()
    persisted_payload = dict(payload)
    persisted_payload.pop("task_id")
    persisted_payload.pop("phone_lines")
    persisted_payload["phone_lines_ref"] = "winner-ref"
    existing = tasks_module.create_task(
        task_type=tasks_module.TASK_TYPE_PHONE_BIND,
        platform="chatgpt",
        payload=persisted_payload,
        progress_total=1,
        task_id=payload["task_id"],
    )
    with Session(tasks_module.engine) as session:
        task = session.get(TaskModel, existing["task_id"])
        task.status = tasks_module.TASK_STATUS_SUCCEEDED
        session.add(task)
        session.commit()

    real_find = tasks_module._find_idempotent_phone_bind_task
    calls = 0

    def hide_first_lookup(task_id, request_payload):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return real_find(task_id, request_payload)

    monkeypatch.setattr(tasks_module, "_find_idempotent_phone_bind_task", hide_first_lookup)
    replay = tasks_module.create_phone_bind_task(payload)

    assert calls == 2
    assert replay["task_id"] == existing["task_id"]
    assert replay["status"] == tasks_module.TASK_STATUS_SUCCEEDED
    assert tasks_module._phone_bind_secrets == {}


def test_active_phone_bind_overlap_including_fallback_is_rejected():
    tasks_module.create_phone_bind_task(_payload(ids=[101], fallback_ids=[202]))

    with pytest.raises(ValueError, match="202"):
        tasks_module.create_phone_bind_task(
            _payload(task_id="ahpb_abcdefghijklmnopqrst", ids=[202])
        )


def test_phone_bind_lane_allows_three_and_locks_fallback_accounts():
    first = tasks_module.create_phone_bind_task(
        _payload(ids=[101], fallback_ids=[202])
    )
    assert tasks_module.claim_next_runnable_task(
        busy_account_keys={"account:202"},
        max_parallel_per_platform=1,
    ) is None

    claimed = tasks_module.claim_next_runnable_task(max_parallel_per_platform=1)
    assert claimed["id"] == first["task_id"]
    assert claimed["runtime_lane"] == "chatgpt:phone_bind"
    assert claimed["account_keys"] == ["account:101", "account:202"]

    second = tasks_module.create_phone_bind_task(
        _payload(task_id="ahpb_abcdefghijklmnopqrst", ids=[303])
    )
    allowed = tasks_module.claim_next_runnable_task(
        running_platform_counts={"chatgpt:phone_bind": 2},
        max_parallel_per_platform=1,
    )
    assert allowed["id"] == second["task_id"]

    tasks_module.create_phone_bind_task(
        _payload(task_id="ahpb_zyxwvutsrqponmlkjihg", ids=[404])
    )
    assert tasks_module.claim_next_runnable_task(
        running_platform_counts={"chatgpt:phone_bind": 3},
        max_parallel_per_platform=99,
    ) is None


def test_executor_passes_cancel_and_wait_and_preserves_successes_on_cancel(monkeypatch):
    seen = {}

    class FakePhoneBindingService:
        def bind(self, **kwargs):
            seen.update(kwargs)
            tasks_module.request_cancel(created["task_id"])
            return {
                "cancelled": True,
                "success_count": 2,
                "failure_count": 0,
                "total": 2,
                "results": [],
            }

    monkeypatch.setattr(tasks_module, "PhoneBindingService", FakePhoneBindingService)
    created = tasks_module.create_phone_bind_task(_payload(ids=[101, 102]))

    tasks_module.execute_task(created["task_id"])

    task = tasks_module.get_task(created["task_id"])
    assert callable(seen["cancel_check"])
    assert seen["sms_wait_seconds"] == 900
    assert task["status"] == tasks_module.TASK_STATUS_CANCELLED
    assert task["success"] == 2
    assert task["data"]["cancelled"] is True


def test_force_release_race_fences_phone_binding_account_update():
    created = tasks_module.create_phone_bind_task(
        _payload(task_id="ahpb_guardedsideeffect12345", ids=[707])
    )
    logger = tasks_module.TaskLogger(created["task_id"])
    logger.mark_running()
    account = AccountRecord(
        id=707,
        platform="chatgpt",
        email="guarded@test.com",
        password="Secret123!",
    )

    class TrackingRepository:
        def __init__(self):
            self.updates = []

        def get(self, account_id):
            return account if account_id == account.id else None

        def update(self, account_id, command):
            self.updates.append((account_id, command))

    repository = TrackingRepository()

    def successful_remote_bind_then_release(_account, _entry):
        tasks_module.force_release_task(created["task_id"])
        return {
            "ok": True,
            "access_token": "at-should-not-persist",
            "account_id": "acct-should-not-persist",
        }

    service = PhoneBindingService(
        repository=repository,
        binder=successful_remote_bind_then_release,
    )

    result = service.bind(
        ids=[account.id],
        phone_lines=PHONE_LINES,
        log_fn=logger.log,
        cancel_check=logger.is_cancel_requested,
    )

    assert tasks_module.get_task(created["task_id"])["status"] == tasks_module.TASK_STATUS_CANCELLED
    assert repository.updates == []
    assert result["cancelled"] is True
    assert result["results"][0]["cancelled"] is True


def test_phone_bind_api_bounds_and_maps_business_conflict(monkeypatch):
    from api import task_commands as api_module

    with pytest.raises(ValidationError):
        api_module.PhoneBindTaskRequest(phone_lines=PHONE_LINES, concurrency=4)
    with pytest.raises(ValidationError):
        api_module.PhoneBindTaskRequest(phone_lines=PHONE_LINES, sms_wait_seconds=29)
    with pytest.raises(ValidationError):
        api_module.PhoneBindTaskRequest(phone_lines=PHONE_LINES, ids=list(range(101)))

    class ConflictingCommands:
        def create_phone_bind_task(self, _payload):
            raise ValueError("conflict")

    monkeypatch.setattr(api_module, "command_service", ConflictingCommands())
    body = api_module.PhoneBindTaskRequest(**_payload())
    with pytest.raises(HTTPException) as exc_info:
        api_module.create_phone_bind_task(body)
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "conflict"


def test_persisted_phone_bind_payload_is_valid_json_without_relay_data():
    created = tasks_module.create_phone_bind_task(_payload())
    task = _stored_task(created["task_id"])

    decoded = json.loads(task.payload_json)
    assert decoded["phone_lines_ref"]
    assert "phone_lines" not in decoded
    assert "https://" not in task.payload_json
    assert "relay-secret" not in task.payload_json
