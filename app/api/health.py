"""
시스템 상태 조회(Health Check) 및 메트릭 API 엔드포인트.
"""

import asyncio
from time import monotonic as _monotonic

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.core.logger import logger
from app.db.session import DB_PATH
from app.services.monitor_service import check_system_health, get_metrics, utc_timestamp
from app.utils.event_bus import ws_manager

router = APIRouter(tags=["Monitoring"])

# kombu ping 브로드캐스트가 요청당 2~6초 걸린다(2026-11-13 실측) —
# 대시보드 폴링마다 프로브를 반복하지 않도록 짧은 TTL 캐시를 둔다.
_HEALTH_CACHE_TTL_SECONDS = 8.0
_health_cache: dict | None = None
_health_cached_at: float = 0.0
_health_lock = asyncio.Lock()


@router.get("/health")
async def health_check():
    """동시 대시보드 조회만 묶고 준비 상태 검사는 독립 실행한다."""
    async with _health_lock:
        return await _cached_health()


async def _cached_health():
    global _health_cache, _health_cached_at
    now = _monotonic()
    if _health_cache is not None and (now - _health_cached_at) < _HEALTH_CACHE_TTL_SECONDS:
        return _health_cache
    try:
        health = await check_system_health()
    except Exception as exc:
        logger.error(f"Health check failed: {exc}")
        # 에러 응답은 캐시하지 않는다 — 다음 호출이 회복을 재확인한다
        return _error_health_response(str(exc))

    if "components" not in health:
        return health

    _add_websocket_status(health)
    _add_database_status(health)
    _health_cache = health
    _health_cached_at = now
    return health


def _error_health_response(error: str) -> dict:
    return {
        "status": "unhealthy",
        "timestamp": utc_timestamp(),
        "error": error,
    }


@router.get("/health/ready")
async def health_ready():
    """Docker HEALTHCHECK용 배포 준비 상태 — 준비 실패 시 503 (티켓 A2).

    대시보드 /api/health는 정보용 200 본문을 유지한다(계약 변경 없음).
    여기서는 판정만 하고 예외 원문은 노출하지 않는다. 응답을 캐시하지
    않는다 — 컨테이너 복구가 다음 probe로 즉시 반영되어야 한다.
    """
    try:
        health = await check_system_health()
    except Exception as exc:
        logger.error(f"Readiness check failed: {exc}")
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "timestamp": utc_timestamp()},
        )

    overall = health.get("status", "unhealthy")
    if _readiness_blocked(health):
        return JSONResponse(
            status_code=503,
            content={
                "status": overall,
                "timestamp": utc_timestamp(),
            },
        )
    return {"status": overall, "timestamp": utc_timestamp()}


# 전체 라벨(worst wins)로는 원인을 알 수 없다 — redis 오류도 "degraded"가
# 나온다. 준비성은 구성요소별 실패로 판정한다 (2026-12-15 배포 실측):
# 디스크 warning(80~95%)은 녹화 서버의 정상 상태이므로 준비성을 유지하고,
# 필수 구성요소(redis/celery) 실패와 디스크 critical만 실패로 본다.
_FAILURE_STATUSES = frozenset({"error", "critical", "unhealthy"})
_REQUIRED_COMPONENTS = ("redis", "celery")


def _readiness_blocked(health: dict) -> bool:
    """필수 구성요소 실패 또는 디스크 critical 시에만 준비성 실패로 본다."""
    if health.get("status") == "unhealthy":
        return True
    components = health.get("components", {})
    for name in _REQUIRED_COMPONENTS:
        if components.get(name, {}).get("status") in _FAILURE_STATUSES:
            return True
    return components.get("disk", {}).get("status") == "critical"


def _add_websocket_status(health: dict) -> None:
    health["components"]["websocket"] = {
        "status": "ok",
        "connections": len(ws_manager._connections),
    }


def _add_database_status(health: dict) -> None:
    # 실제 DB 세션 모듈(app/db/session.py)의 경로를 재사용한다 —
    # STREAMREC_DB_DIR 격리 시에도 health가 같은 DB를 가리키도록 한다.
    import os

    db_path = DB_PATH
    db_ok = os.path.exists(db_path)
    health["components"]["database"] = {
        "status": "ok" if db_ok else "error",
        "details": {
            "engine": "sqlite",
            "path": db_path,
            "exists": db_ok,
        },
    }


@router.get("/metrics")
async def metrics():
    """
    가벼운 시스템 메트릭 (외부 네트워크 호출 없음).
    """
    try:
        return await get_metrics()
    except Exception as exc:
        logger.error(f"Metrics fetch failed: {exc}")
        return {"error": str(exc)}
