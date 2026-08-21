from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from application.health import HealthService

router = APIRouter(tags=["health"])
service = HealthService()


@router.get("/health")
def health():
    return service.health()


@router.get("/ready")
def ready():
    result = service.readiness()
    if not result.get("ok"):
        return JSONResponse(status_code=503, content=result)
    return result
