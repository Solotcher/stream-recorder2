"""
Prometheus 메트릭 익스포터 서비스.
Stream Recorder의 주요 지표를 Prometheus exposition format으로 노출한다.
의존성: pip install prometheus-client
"""

import asyncio
import time

from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from app.core.logger import logger

# === 레코딩 메트릭 ===
RECORDINGS_ACTIVE = Gauge("streamrecorder_active_recordings", "현재 활성화된 녹화 수")
RECORDINGS_TOTAL = Counter("streamrecorder_recordings_total", "누적 녹화 완료 수", ["platform"])
RECORDINGS_FAILED = Counter(
    "streamrecorder_recordings_failed_total", "누적 녹화 후처리 실패 수", ["platform"]
)

# === 채널 모니터링 메트릭 ===
CHANNEL_CHECK_DURATION = Histogram(
    "streamrecorder_channel_check_seconds",
    "채널 라이브 상태 확인 소요 시간 (초)",
    buckets=(0.1, 0.5, 1.0, 2.0, 5.0, 10.0, float("inf")),
)
CHANNELS_TOTAL = Gauge("streamrecorder_channels_total", "등록된 총 채널 수", ["platform"])

# === 시스템 메트릭 ===
DISK_USAGE_PERCENT = Gauge("streamrecorder_disk_usage_percent", "OUTPUT_DIR 디스크 사용률 (%)")
DISK_FREE_GB = Gauge("streamrecorder_disk_free_gb", "OUTPUT_DIR 남은 용량 (GB)")
REDIS_MEMORY_BYTES = Gauge("streamrecorder_redis_memory_bytes", "Redis 메모리 사용량 (bytes)")
CELERY_QUEUE_DEPTH = Gauge("streamrecorder_celery_queue_depth", "Celery 작업 큐 깊이")
UPTIME_SECONDS = Gauge("streamrecorder_uptime_seconds", "서비스 가동 시간 (초)")

# === 액티브 세션 메트릭 ===
ACTIVE_SESSIONS = Gauge("streamrecorder_active_sessions", "현재 활성화된 녹화 세션 수")

_startup_time: float = time.time()


async def get_metrics_response() -> Response:
    """FastAPI /metrics 엔드포인트용 응답을 생성한다.

    수집기는 블로킹 I/O(디스크·Redis)를 포함하므로 루프가 아닌
    워커 스레드에서 실행한다(검수 I13 — 루프 위 asyncio.run 즉사 + 무음 실패 수정).
    """
    await _collect_metrics()
    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)


async def _collect_metrics() -> None:
    from app.services.recorder import RecorderManager
    from app.services.session_manager import SessionManager

    active_count = sum(1 for m in RecorderManager.get_all_instances().values() if m.is_recording)
    RECORDINGS_ACTIVE.set(active_count)

    active_sessions = len(SessionManager.get_all_active_sessions())
    ACTIVE_SESSIONS.set(active_sessions)

    UPTIME_SECONDS.set(time.time() - _startup_time)
    await asyncio.to_thread(_collect_disk_metrics)
    await asyncio.to_thread(_collect_redis_metrics)


def _collect_disk_metrics() -> None:
    try:
        from app.services.monitor_service import check_disk_health

        disk_info = asyncio.run(check_disk_health())
        if disk_info.get("status") != "error":
            DISK_USAGE_PERCENT.set(disk_info.get("percent_used", 0))
            DISK_FREE_GB.set(disk_info.get("free_gb", 0))
    except Exception as exc:
        logger.debug(f"디스크 메트릭 수집 실패(무시): {exc}")


def _collect_redis_metrics() -> None:
    try:
        from app.worker.celery_app import celery_app

        with celery_app.connection() as conn:
            client = conn.channel().client
            info = client.info("memory")
            REDIS_MEMORY_BYTES.set(info.get("used_memory", 0))
            queue_len = client.llen("celery")
            CELERY_QUEUE_DEPTH.set(queue_len if queue_len else 0)
    except Exception as exc:
        logger.debug(f"Redis/Celery 메트릭 수집 실패(무시): {exc}")
