import asyncio
import shutil
import time
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.core.logger import logger
from app.utils.alert_suppressor import FailureStreakGate
from app.utils.cookie_manager import (
    get_platform_cookies,
    validate_chzzk_cookie,
)
from app.utils.telegram_bot import send_error_alert

# 모니터 시작 시각 (uptime 계산용)
_startup_time: float = time.time()

# 디스크 critical 진입 시 1회만 알림 — warning 이하 복귀 시 리셋
_disk_alert_gate = FailureStreakGate()

_COOKIE_VALIDATORS = {"chzzk": validate_chzzk_cookie}


def utc_timestamp() -> str:
    """기존 상태 API의 오프셋 없는 UTC 문자열 형식을 유지한다."""
    return datetime.now(UTC).replace(tzinfo=None).isoformat()


def set_startup_time() -> None:
    global _startup_time
    _startup_time = time.time()


def get_uptime() -> float:
    return time.time() - _startup_time


async def check_redis_health() -> dict[str, Any]:
    """
    Redis 연결 상태와 메모리 사용량을 확인한다.
    Celery의 broker connection을 통해 Redis에 접근한다.
    """
    result: dict[str, Any] = {"status": "error", "error": "Redis not available"}

    def _probe() -> dict[str, Any]:
        from app.worker.celery_app import celery_app

        with celery_app.connection() as conn:
            client = conn.channel().client
            client.ping()
            return client.info("memory")

    try:
        info = await asyncio.to_thread(_probe)
        result["status"] = "ok"
        result["error"] = None
        result["used_memory_bytes"] = info.get("used_memory", 0)
        result["used_memory_human"] = info.get("used_memory_human", "?")
        result["maxmemory_human"] = info.get("maxmemory_human", "0")
        result["peak_memory_human"] = info.get("used_memory_peak_human", "?")
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)

    return result


async def check_celery_health() -> dict[str, Any]:
    """
    Celery 워커가 정상 동작 중인지 ping으로 확인한다.
    """
    result: dict[str, Any] = {"status": "error", "error": "Celery not available"}

    def _ping() -> list:
        from app.worker.celery_app import celery_app

        # 가용성 확인용 표본이다. 전체 워커 응답 대기 시간을 소모하지 않는다.
        return celery_app.control.ping(timeout=1.5, limit=1)

    try:
        ping_result = await asyncio.to_thread(_ping)
        if ping_result:
            workers = [list(w.keys())[0] for w in ping_result]
            result["status"] = "ok"
            result["error"] = None
            result["workers"] = workers
        else:
            result["status"] = "error"
            result["error"] = "No workers responded to ping"
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)

    return result


async def check_disk_health() -> dict[str, Any]:
    """
    OUTPUT_DIR과 DATA_DIR의 디스크 사용량을 확인한다.
    """
    result: dict[str, Any] = {"status": "ok"}

    try:
        usage = shutil.disk_usage(settings.OUTPUT_DIR)
        total_gb = usage.total / (1024**3)
        used_gb = usage.used / (1024**3)
        free_gb = usage.free / (1024**3)
        percent_used = (usage.used / usage.total) * 100

        result["total_gb"] = round(total_gb, 2)
        result["used_gb"] = round(used_gb, 2)
        result["free_gb"] = round(free_gb, 2)
        result["percent_used"] = round(percent_used, 2)
        result["recording_space"] = "blocked" if free_gb < 5 else "low" if free_gb < 10 else "ok"

        if percent_used > 95:
            result["status"] = "critical"
        elif percent_used > 80 or free_gb < 10:
            result["status"] = "warning"
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)

    return result


async def check_system_health() -> dict[str, Any]:
    """
    모든 헬스 체크를 통합하여 전체 시스템 상태를 반환한다.
    """
    redis, celery, disk = await asyncio.gather(
        check_redis_health(),
        check_celery_health(),
        check_disk_health(),
        return_exceptions=True,
    )

    components = {
        "redis": redis
        if not isinstance(redis, Exception)
        else {"status": "error", "error": str(redis)},
        "celery": celery
        if not isinstance(celery, Exception)
        else {"status": "error", "error": str(celery)},
        "disk": disk
        if not isinstance(disk, Exception)
        else {"status": "error", "error": str(disk)},
    }

    # 전체 상태 결정 (worst wins)
    status_priority = {
        "healthy": 0,
        "ok": 0,
        "degraded": 1,
        "warning": 1,
        "error": 2,
        "critical": 3,
        "unhealthy": 3,
    }
    overall = "healthy"
    for name, comp in components.items():
        comp_status = comp.get("status", "error")
        if name == "disk" and comp_status == "warning" and comp.get("recording_space") == "ok":
            continue
        if status_priority.get(comp_status, 3) > status_priority.get(overall, 0):
            overall_map = {
                "ok": "healthy",
                "warning": "degraded",
                "error": "degraded",
                "critical": "unhealthy",
            }
            overall = overall_map.get(comp_status, "degraded")

    return {
        "status": overall,
        "timestamp": utc_timestamp(),
        "uptime_seconds": get_uptime(),
        "components": components,
    }


async def get_metrics() -> dict[str, Any]:
    """
    빠른 시스템 메트릭을 반환한다 (외부 네트워크 호출 없음).
    """
    from app.services.recorder import RecorderManager
    from app.services.session_manager import SessionManager

    active_recordings = sum(
        1 for m in RecorderManager.get_all_instances().values() if m.is_recording
    )
    active_sessions = len(SessionManager.get_all_active_sessions())

    disk = await check_disk_health()
    disk_free = disk.get("free_gb", 0)
    disk_total = disk.get("total_gb", 0)

    return {
        "active_recordings": active_recordings,
        "active_sessions": active_sessions,
        "uptime_seconds": get_uptime(),
        "disk_free_gb": disk_free,
        "disk_total_gb": disk_total,
    }


async def check_redis_memory_and_alert() -> None:
    health = await check_redis_health()
    if health.get("status") != "ok":
        logger.warning(f"[Monitor] Redis 상태 이상: {health.get('error')}")
        return

    used = health.get("used_memory_bytes", 0)
    max_mem = 0
    max_human = health.get("maxmemory_human", "0")
    if max_human and max_human != "0":
        max_mem = int(health.get("maxmemory_bytes", 0)) if "maxmemory_bytes" in health else 0

    # maxmemory 미설정 시 500MB 기준
    threshold = max_mem if max_mem > 0 else (500 * 1024 * 1024)
    percent = (used / threshold) * 100 if threshold > 0 else 0

    if percent > 80:
        msg = (
            f"Redis 메모리 사용량 주의: {percent:.1f}% "
            f"({health.get('used_memory_human', '?')} / {max_human or '500MB'})"
        )
        await send_error_alert("System", "Redis Memory Monitor", msg)
        logger.warning(f"[Monitor] {msg}")


async def check_disk_usage_and_alert() -> None:
    """디스크 critical(>95%) 진입 시 1회 알림 — warning 이하 복귀 시 gate 리셋."""
    try:
        health = await check_disk_health()
    except Exception as exc:
        logger.warning(f"[Monitor] 디스크 상태 확인 실패(무시): {exc}")
        return
    status = health.get("status")
    if status == "critical":
        if _disk_alert_gate.should_alert("disk_critical"):
            await send_error_alert(
                "System",
                "Disk Monitor",
                f"디스크 사용률 {health.get('percent_used')}% "
                f"(여유 {health.get('free_gb')}GB) — 녹화 실패 위험",
            )
            logger.warning("[Monitor] 디스크 임계치 초과 알림 발송")
    elif status in ("ok", "warning"):
        _disk_alert_gate.reset("disk_critical")


async def check_cookie_expiry() -> None:
    """등록 쿠키를 하루 1회 검증 — 만료는 '조용한 녹화 누락'의 원인."""
    for platform, validator in _COOKIE_VALIDATORS.items():
        cookies = get_platform_cookies(platform)
        if not cookies:
            continue
        try:
            result = await asyncio.to_thread(validator, cookies)
        except Exception as exc:
            logger.warning(f"[Monitor] {platform} 쿠키 검증 실패(무시): {exc}")
            continue
        if result.get("ok") is False and result.get("status") != "unverifiable":
            await send_error_alert(
                "System",
                "Cookie Monitor",
                f"{platform} 쿠키 만료/무효({result.get('status')}) — 재등록 필요",
            )


def init_monitor_scheduler(scheduler: Any) -> None:  # type: ignore[explicit-any]
    scheduler.add_job(
        check_redis_memory_and_alert,
        trigger="interval",
        minutes=5,
        id="redis_memory_monitor",
        name="Redis Memory Usage Monitor",
        replace_existing=True,
    )
    scheduler.add_job(
        check_disk_usage_and_alert,
        trigger="interval",
        minutes=30,
        id="disk_usage_monitor",
        name="Disk Usage Monitor",
        replace_existing=True,
    )
    scheduler.add_job(
        check_cookie_expiry,
        trigger="interval",
        hours=24,
        id="cookie_expiry_check",
        name="Cookie Expiry Check",
        replace_existing=True,
    )
    logger.info("[Monitor] Redis 메모리(5분)·디스크(30분)·쿠키(24시간) 모니터링이 시작되었습니다.")
