import threading

from application.tasks import (
    TASK_STATUS_PENDING,
    claim_next_runnable_task,
    create_platform_action_task,
    create_register_task,
    get_task,
)
from services import task_runtime as runtime_module
from services.task_runtime import TaskRuntime, TaskWorkerState


def _refresh_at_task(account_id: int):
    return create_platform_action_task(
        {
            "platform": "chatgpt",
            "account_id": account_id,
            "action_id": "refresh_access_token",
            "params": {},
        }
    )


def test_at_recovery_is_prioritized_and_not_blocked_by_registration_lane():
    registration = create_register_task({"platform": "chatgpt", "count": 1})
    recovery = _refresh_at_task(185)

    claimed = claim_next_runnable_task(
        running_platform_counts={"chatgpt:registration": 1},
        max_parallel_per_platform=1,
    )

    assert claimed["id"] == recovery["task_id"]
    assert claimed["runtime_lane"] == "chatgpt:at_recovery"
    assert claimed["account_keys"] == ["account:185"]
    assert get_task(registration["task_id"])["status"] == TASK_STATUS_PENDING


def test_registration_lane_keeps_its_own_parallel_limit():
    registration = create_register_task({"platform": "chatgpt", "count": 1})

    claimed = claim_next_runnable_task(
        running_platform_counts={"chatgpt:registration": 1},
        max_parallel_per_platform=1,
    )

    assert claimed is None
    assert get_task(registration["task_id"])["status"] == TASK_STATUS_PENDING


def test_registration_batch_uses_requested_parallel_limit_up_to_twenty():
    tasks = [
        create_register_task(
            {
                "platform": "chatgpt",
                "email": f"batch-{index}@example.test",
                "count": 1,
                "extra": {
                    "registration_batch_id": "batch-a",
                    "registration_batch_concurrency": 2,
                },
            }
        )
        for index in range(3)
    ]
    lane = "chatgpt:registration:batch-a"

    first = claim_next_runnable_task(max_parallel_per_platform=1)
    second = claim_next_runnable_task(
        running_platform_counts={lane: 1},
        max_parallel_per_platform=1,
    )
    blocked = claim_next_runnable_task(
        running_platform_counts={lane: 2},
        max_parallel_per_platform=1,
    )

    assert first["id"] == tasks[0]["task_id"]
    assert second["id"] == tasks[1]["task_id"]
    assert first["runtime_lane"] == lane
    assert second["runtime_lane"] == lane
    assert blocked is None
    assert get_task(tasks[2]["task_id"])["status"] == TASK_STATUS_PENDING


def test_registration_batch_limit_is_clamped_and_requires_valid_batch_id():
    valid = create_register_task(
        {
            "platform": "chatgpt",
            "count": 1,
            "extra": {
                "registration_batch_id": "batch-twenty",
                "registration_batch_concurrency": 99,
            },
        }
    )
    invalid = create_register_task(
        {
            "platform": "chatgpt",
            "count": 1,
            "extra": {
                "registration_batch_id": "bad:batch",
                "registration_batch_concurrency": 20,
            },
        }
    )

    assert claim_next_runnable_task(
        running_platform_counts={
            "chatgpt:registration:batch-twenty": 20,
            "chatgpt:registration": 1,
        },
    ) is None
    assert get_task(valid["task_id"])["status"] == TASK_STATUS_PENDING

    claimed = claim_next_runnable_task(
        running_platform_counts={
            "chatgpt:registration:batch-twenty": 19,
            "chatgpt:registration": 1,
        },
    )
    assert claimed["id"] == valid["task_id"]

    assert claim_next_runnable_task(
        running_platform_counts={"chatgpt:registration": 1},
    ) is None
    assert get_task(invalid["task_id"])["status"] == TASK_STATUS_PENDING


def test_task_runtime_has_twenty_global_slots():
    assert TaskRuntime().max_parallel_tasks == 20


def test_register_api_accepts_twenty_workers_and_rejects_twenty_one(client, monkeypatch):
    import api.task_commands as task_commands_api

    class FakeCommandService:
        def create_register_task(self, payload):
            return payload

    monkeypatch.setattr(task_commands_api, "command_service", FakeCommandService())
    payload = {"platform": "chatgpt", "count": 20, "concurrency": 20}

    accepted = client.post("/api/tasks/register", json=payload)
    rejected = client.post("/api/tasks/register", json={**payload, "concurrency": 21})

    assert accepted.status_code == 200
    assert accepted.json()["concurrency"] == 20
    assert rejected.status_code == 422


def test_force_release_keeps_live_worker_counted_until_thread_exits(monkeypatch):
    release_thread = threading.Event()
    thread = threading.Thread(target=release_thread.wait)
    thread.start()
    runtime = TaskRuntime()
    runtime._workers["task-live"] = TaskWorkerState(thread=thread, runtime_lane="chatgpt:registration")
    monkeypatch.setattr(
        runtime_module,
        "force_release_task",
        lambda task_id: {"task_id": task_id, "status": "cancelled"},
    )

    try:
        result = runtime.release_task("task-live")
        assert result["status"] == "cancelled"
        assert "task-live" in runtime._workers
    finally:
        release_thread.set()
        thread.join(timeout=1)
        runtime._reap_workers()

    assert "task-live" not in runtime._workers


def test_at_recovery_still_respects_same_account_lock():
    recovery = _refresh_at_task(185)

    claimed = claim_next_runnable_task(
        busy_account_keys={"account:185"},
        max_parallel_per_platform=1,
    )

    assert claimed is None
    assert get_task(recovery["task_id"])["status"] == TASK_STATUS_PENDING


def test_at_recovery_lane_can_use_its_dedicated_parallel_limit():
    recovery = _refresh_at_task(186)

    claimed = claim_next_runnable_task(
        running_platform_counts={"chatgpt:at_recovery": 1},
        max_parallel_per_platform=1,
        max_parallel_by_lane={"chatgpt:at_recovery": 2},
    )

    assert claimed["id"] == recovery["task_id"]
    assert claimed["runtime_lane"] == "chatgpt:at_recovery"
