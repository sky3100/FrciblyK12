from __future__ import annotations

from sqlalchemy import text
from sqlmodel import Session

from core.db import engine
from core.registry import list_platforms
from services.solver_manager import is_running
from services.task_runtime import task_runtime


class HealthRuntime:
    def health(self) -> dict:
        runtime_status = task_runtime.status()
        return {
            "ok": runtime_status["ok"],
            "service": "account-manager-v2",
            "task_runtime": runtime_status,
        }

    def readiness(self) -> dict:
        db_ok = False
        db_error = ""
        registry_ok = False
        registry_error = ""
        try:
            with Session(engine) as session:
                session.exec(text("SELECT 1"))
            db_ok = True
        except Exception as exc:
            db_error = str(exc)

        try:
            platforms = list_platforms()
            platform_count = len(platforms)
            registry_ok = True
        except Exception as exc:
            platforms = []
            platform_count = 0
            registry_error = str(exc)

        runtime_status = task_runtime.status()
        return {
            "ok": db_ok and registry_ok and runtime_status["ok"],
            "database": {"ok": db_ok, "error": db_error},
            "registry": {"ok": registry_ok, "platform_count": platform_count, "error": registry_error},
            "solver": {"running": is_running()},
            "task_runtime": runtime_status,
        }
