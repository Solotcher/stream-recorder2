"""앱 내부 변환/병합 작업 상태 보고 (Task 8).

merger.process_remuxing(.ts→.mp4) 등 변환/병합 작업의
진행 상태를 Redis에 기록해, 대시보드가 GET /api/remux/status로 폴링하게 한다.

Redis 구조:
    키: remux_job:{md5(path)} — 값: JSON {kind, path, state, percent, detail, updated_at}
    TTL: running=60초(하트비트), completed/failed=600초(이력 후 자동 소멸)
"""

import hashlib
import json
import threading
import time
from collections.abc import Callable

from app.core.logger import logger, redact

RUNNING_TTL_SECONDS = 60
TERMINAL_TTL_SECONDS = 600
HEARTBEAT_INTERVAL_SECONDS = 20


def _make_redis_key(path: str) -> str:
    """경로의 해시로 Redis 키를 생성한다 — vod_progress와 동일한 특수문자 안전 처리."""
    return f"remux_job:{hashlib.md5(path.encode()).hexdigest()}"


def _get_sync_redis():
    """Redis 동기 클라이언트 (지연 임포트 — 변환 스레드/Celery에서 사용)."""
    import redis as sync_redis

    from app.core.config import settings

    return sync_redis.from_url(
        settings.REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )


def report_job(
    kind: str,
    path: str,
    state: str,
    percent: float = 0.0,
    detail: str = "",
    *,
    phase: str | None = None,
    sample: dict | None = None,
) -> None:
    """변환/병합 작업 상태를 Redis에 기록한다 (동기).

    vod_progress와 동일한 Redis-absorb 패턴: 모든 예외는 warning 로그 후 무시 —
    관측 실패가 변환 파이프라인을 깨지 않는다.
    """
    payload = {
        "kind": kind,
        "path": path,
        "state": state,
        "percent": percent,
        "detail": redact(detail),
        "updated_at": time.time(),
    }
    if phase:
        payload.update(phase=phase, progress_known=False)
    if state == "running" and kind in ("remux", "integrity"):
        from scripts import media_integrity

        try:
            payload["source_identity"] = media_integrity._identity(path)
        except media_integrity.ERRORS as exc:
            logger.debug("작업 파일 식별 실패: %s", type(exc).__name__)
    if sample and kind in ("integrity", "remux") and state == "running":
        from scripts.media_integrity import PROGRESS_FIELDS

        payload.update({k: sample[k] for k in PROGRESS_FIELDS if k in sample})
        payload.update(percent=sample["percent"], progress_known=sample["progress_known"])
    ttl = RUNNING_TTL_SECONDS if state == "running" else TERMINAL_TTL_SECONDS
    try:
        client = _get_sync_redis()
        try:
            client.set(_make_redis_key(path), json.dumps(payload), ex=ttl)
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"[작업상태] Redis 저장 실패 (무시): {exc}")


def _touch_running(kind: str, path: str) -> None:
    """기존 running 키를 GET→병합→SET으로 갱신한다 (하트비트 전용).

    report_job("running") 전면 재기록과 달리 변환 스레드가 보고한
    percent·detail을 보존하고, 키가 없거나 터미널 상태면 되살리지 않는다.
    """
    client = _get_sync_redis()
    try:
        key = _make_redis_key(path)
        raw = client.get(key)
        if raw is None:
            return
        payload = json.loads(raw)
        if payload.get("state") in ("completed", "failed"):
            return
        if kind in ("integrity", "remux"):
            # 검사 단계가 바뀌어도 이전 스냅샷으로 덮어쓰지 않는다.
            client.expire(key, RUNNING_TTL_SECONDS)
            return
        payload["state"] = "running"
        payload["updated_at"] = time.time()
        client.set(key, json.dumps(payload), ex=RUNNING_TTL_SECONDS)
    finally:
        client.close()


def start_job_heartbeat(
    kind: str, path: str, interval: float = HEARTBEAT_INTERVAL_SECONDS
) -> Callable[[], None]:
    """running 키를 주기 연장하는 데몬 하트비트를 시작한다 (Task 2 VOD 하트비트 패턴).

    블로킹 변환 구간(최대 3600초) 동안 running 키(TTL 60초)가 만료되어
    대시보드에서 작업이 사라지는 것을 막는다. 반환된 stop()은 멱등이며,
    터미널 상태(completed/failed) 기록 '전에' 호출해야 한다 — 그렇지 않으면
    하트비트가 완료/실패 키를 running으로 되살린다.
    """
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(interval):
            try:
                _touch_running(kind, path)
            except Exception as exc:  # 루프 사망 방지 — report_job 흡수의 이중 방어
                logger.warning(f"[작업상태] 하트비트 실패 (무시): {exc}")

    thread = threading.Thread(target=_beat, daemon=True)
    thread.start()

    def stop_heartbeat() -> None:
        stop.set()
        thread.join(timeout=2)

    return stop_heartbeat
