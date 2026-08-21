"""Persistent task runtime for single-process execution."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import sqlite3
import threading
import time

from sqlalchemy.exc import OperationalError

from application.tasks import (
    TASK_STATUS_FAILED,
    TaskLogger,
    claim_next_runnable_task,
    execute_task,
    force_release_task,
    mark_incomplete_tasks_interrupted,
)


@dataclass(slots=True)
class TaskWorkerState:
    thread: threading.Thread
    runtime_lane: str = ""
    account_keys: set[str] = field(default_factory=set)


class TaskRuntime:
    def __init__(
        self,
        *,
        max_parallel_tasks: int = 20,
        max_parallel_per_platform: int = 1,
        max_parallel_at_recovery: int = 2,
        poll_interval: float = 0.5,
        error_backoff_initial: float = 0.25,
        error_backoff_max: float = 5.0,
        stale_after_seconds: float = 60.0,
    ):
        self.max_parallel_tasks = max_parallel_tasks
        self.max_parallel_per_platform = max_parallel_per_platform
        self.max_parallel_at_recovery = max(int(max_parallel_at_recovery), 1)
        self.poll_interval = poll_interval
        self.error_backoff_initial = max(float(error_backoff_initial), 0.01)
        self.error_backoff_max = max(float(error_backoff_max), self.error_backoff_initial)
        self.stale_after_seconds = max(float(stale_after_seconds), self.error_backoff_max)
        self._running = False
        self._dispatcher: threading.Thread | None = None
        self._workers: dict[str, TaskWorkerState] = {}
        self._lock = threading.Lock()
        self._wake_event = threading.Event()
        self._last_loop_at = 0.0
        self._consecutive_errors = 0
        self._last_error_code = ""
        self._last_error_at = ""

    def start(self) -> None:
        with self._lock:
            first_start = not self._running
            self._running = True
            if first_start:
                try:
                    mark_incomplete_tasks_interrupted()
                except Exception:
                    self._running = False
                    raise
            started = self._ensure_dispatcher_locked()
        if started:
            print("[TaskRuntime] 已启动")

    def stop(self) -> None:
        with self._lock:
            self._running = False
            dispatcher = self._dispatcher
        self._wake_event.set()
        if dispatcher and dispatcher is not threading.current_thread():
            dispatcher.join(timeout=min(max(self.poll_interval * 2, 1.0), 5.0))
            if dispatcher.is_alive():
                print("[TaskRuntime] 调度线程未在停止等待期内退出")
        print("[TaskRuntime] 停止中")

    def wake_up(self) -> None:
        with self._lock:
            restarted = self._ensure_dispatcher_locked()
        self._wake_event.set()
        if restarted:
            print("[TaskRuntime] 已恢复退出的调度线程")

    def status(self) -> dict:
        with self._lock:
            dispatcher_alive = bool(self._dispatcher and self._dispatcher.is_alive())
            loop_age = max(time.monotonic() - self._last_loop_at, 0.0) if self._last_loop_at else None
            dispatcher_stale = bool(loop_age is not None and loop_age > self.stale_after_seconds)
            return {
                "running": self._running,
                "dispatcher_alive": dispatcher_alive,
                "dispatcher_stale": dispatcher_stale,
                "ok": self._running and dispatcher_alive and not dispatcher_stale and self._consecutive_errors == 0,
                "worker_count": len(self._workers),
                "loop_age_seconds": round(loop_age, 3) if loop_age is not None else None,
                "consecutive_errors": self._consecutive_errors,
                "last_error_code": self._last_error_code,
                "last_error_at": self._last_error_at,
            }

    def release_task(self, task_id: str) -> dict | None:
        task = force_release_task(task_id)
        if not task:
            return None
        self.wake_up()
        return task

    def _loop(self) -> None:
        backoff = self.error_backoff_initial
        while self._is_running():
            self._record_loop_iteration()
            try:
                self._dispatch_available_tasks()
            except (OperationalError, sqlite3.OperationalError) as exc:
                self._record_dispatch_error("database_operational_error")
                print(f"[TaskRuntime] 数据库暂时不可用，{backoff:.2f}s 后重试: {exc}")
                self._wait_after_error(backoff)
                backoff = min(backoff * 2, self.error_backoff_max)
                continue
            except Exception as exc:
                self._record_dispatch_error("dispatcher_exception")
                print(f"[TaskRuntime] 调度异常，{backoff:.2f}s 后重试: {type(exc).__name__}: {exc}")
                self._wait_after_error(backoff)
                backoff = min(backoff * 2, self.error_backoff_max)
                continue
            self._record_dispatch_success()
            backoff = self.error_backoff_initial
            self._wake_event.wait(self.poll_interval)
            self._wake_event.clear()
        self._reap_workers()

    def _dispatch_available_tasks(self) -> None:
        self._reap_workers()
        with self._lock:
            available_slots = self.max_parallel_tasks - len(self._workers)
            running_platform_counts: dict[str, int] = {}
            busy_account_keys: set[str] = set()
            for state in self._workers.values():
                if state.runtime_lane:
                    running_platform_counts[state.runtime_lane] = running_platform_counts.get(state.runtime_lane, 0) + 1
                busy_account_keys.update(state.account_keys)
        while available_slots > 0 and self._is_running():
            task_info = claim_next_runnable_task(
                running_platform_counts=running_platform_counts,
                busy_account_keys=busy_account_keys,
                max_parallel_per_platform=self.max_parallel_per_platform,
                max_parallel_by_lane={
                    "chatgpt:at_recovery": min(
                        self.max_parallel_at_recovery,
                        self.max_parallel_tasks,
                    ),
                },
            )
            if not task_info:
                break
            task_id = task_info["id"]
            worker = threading.Thread(
                target=self._run_task,
                args=(task_id,),
                daemon=True,
                name=f"task-worker-{task_id}",
            )
            with self._lock:
                runtime_lane = str(
                    task_info.get("runtime_lane") or task_info.get("platform", "") or ""
                )
                self._workers[task_id] = TaskWorkerState(
                    thread=worker,
                    runtime_lane=runtime_lane,
                    account_keys=set(task_info.get("account_keys") or []),
                )
                if runtime_lane:
                    running_platform_counts[runtime_lane] = running_platform_counts.get(runtime_lane, 0) + 1
                busy_account_keys.update(set(task_info.get("account_keys") or []))
            worker.start()
            available_slots -= 1

    def _ensure_dispatcher_locked(self) -> bool:
        if not self._running or (self._dispatcher and self._dispatcher.is_alive()):
            return False
        self._last_loop_at = time.monotonic()
        self._dispatcher = threading.Thread(target=self._loop, daemon=True, name="task-runtime")
        self._dispatcher.start()
        return True

    def _is_running(self) -> bool:
        with self._lock:
            return self._running

    def _record_loop_iteration(self) -> None:
        with self._lock:
            self._last_loop_at = time.monotonic()

    def _record_dispatch_error(self, code: str) -> None:
        with self._lock:
            self._consecutive_errors += 1
            self._last_error_code = code
            self._last_error_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _record_dispatch_success(self) -> None:
        with self._lock:
            self._consecutive_errors = 0

    def _wait_after_error(self, delay: float) -> None:
        deadline = time.monotonic() + delay
        while self._is_running():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._wake_event.wait(min(remaining, 0.1))
            self._wake_event.clear()

    def _run_task(self, task_id: str) -> None:
        try:
            execute_task(task_id)
        except Exception as exc:
            error = f"任务执行异常: {type(exc).__name__}: {exc}"
            print(f"[TaskRuntime] {task_id} {error}")
            try:
                TaskLogger(task_id).finish(TASK_STATUS_FAILED, error=error)
            except Exception as persist_exc:
                print(f"[TaskRuntime] {task_id} 异常终态写入失败: {type(persist_exc).__name__}")
        finally:
            with self._lock:
                self._workers.pop(task_id, None)

    def _reap_workers(self) -> None:
        with self._lock:
            finished = [task_id for task_id, worker in self._workers.items() if not worker.thread.is_alive()]
            for task_id in finished:
                self._workers.pop(task_id, None)


task_runtime = TaskRuntime()
