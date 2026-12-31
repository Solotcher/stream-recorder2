"""
리먹싱/변환 작업 상태 조회 및 재시도 API 라우터 (Task 8).

GET  /remux/status — 앱 내부 작업(remux_job:*) + 외부 리먹서 현재 작업(remuxer:status)
                     + 실패 이력(remuxer:failures) 통합 조회
POST /remux/retry  — .ts는 리먹서 또는 앱 기본 검사 재시도, .webm은 변환 Celery 태스크로 위임
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.schemas import FailureSelection, RemuxRetryRequest
from app.core.logger import logger
from scripts.media_integrity import PROGRESS_FIELDS

router = APIRouter()

_REMUX_JOB_PREFIX = "remux_job:"
REMUXER_STATUS_KEY = "remuxer:status"
REMUXER_FAILURES_KEY = "remuxer:failures"
REMUXER_COMMANDS_KEY = "remuxer:commands"
_local_retries: set[str] = set()


def _get_redis():
    """Redis 비동기 클라이언트 (지연 임포트 — 테스트 격리)."""
    import redis.asyncio as aioredis

    from app.core.config import settings

    return aioredis.from_url(settings.REDIS_URL, decode_responses=True)


async def _scan_app_jobs() -> list[dict] | None:
    """remux_job:* 키를 스캔해 작업 목록을 반환한다 (장애 시 빈 목록)."""
    try:
        client = _get_redis()
        try:
            cursor, keys = await client.scan(match=f"{_REMUX_JOB_PREFIX}*", count=100)
            while cursor:
                cursor, more = await client.scan(cursor, match=f"{_REMUX_JOB_PREFIX}*", count=100)
                keys.extend(more)
            if not keys:
                return []
            values = await client.mget(keys)
            jobs = []
            for value in values:
                if value:
                    try:
                        jobs.append(json.loads(value))
                    except json.JSONDecodeError:
                        continue
            jobs.sort(key=lambda job: job.get("updated_at", 0), reverse=True)
            return jobs
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning(f"[리먹스현황] 앱 작업 조회 실패 (빈 목록 반환): {exc}")
        return None


async def _scan_remuxer_status() -> list[dict] | None:
    """remuxer:status(JSON 배열 [{file, state, percent}])를 잡 목록 형태로 정규화한다.

    외부 remuxer 프로세스의 현재 작업(queued/remuxing)을 앱 잡과 같은 형태로
    병합하기 위한 어댑터. malformed/missing은 조용히 건너뛴다.
    """
    try:
        client = _get_redis()
        try:
            raw = await client.get(REMUXER_STATUS_KEY)
        finally:
            await client.aclose()
        entries = json.loads(raw) if raw else None
        if not isinstance(entries, list):
            return None
        return [
            {
                "kind": "remuxer",
                "path": entry.get("file", ""),
                "state": entry.get("state", ""),
                "percent": entry.get("percent", 0.0),
                "detail": "",
                "updated_at": entry.get("updated_at"),
                "phase": entry.get("phase"),
                "progress_known": entry.get("progress_known"),
                **{
                    key: entry[key]
                    for key in (*PROGRESS_FIELDS, "started_at", "timings", "source_identity")
                    if key in entry
                },
            }
            for entry in entries
            if isinstance(entry, dict) and entry.get("file")
        ]
    except Exception as exc:
        logger.warning(f"[리먹스현황] 리먹서 상태 조회 실패 (무시): {exc}")
        return None


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


_DISMISS = """
if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
return 1
"""


@router.post("/remux/failures/dismiss")
async def dismiss_failures(items: list[FailureSelection]):
    """확인한 버전만 숨기고 재시도 횟수와 예약은 유지한다."""
    if not items or len(items) > 500:
        raise HTTPException(status_code=422, detail="1~500건을 선택하세요.")
    client = _get_redis()
    dismissed = errors = 0
    try:
        raw = await client.hgetall(REMUXER_FAILURES_KEY)
        paths = {_digest(path): path for path in raw}
        for item in items:
            path = paths.get(item.failure_id)
            if path is None or _digest(raw[path]) != item.version:
                continue
            try:
                record = json.loads(raw[path])
                if not record.get("dismissed"):
                    record["dismissed"] = True
                    dismissed += await client.eval(
                        _DISMISS, 1, REMUXER_FAILURES_KEY, path, raw[path], json.dumps(record)
                    )
            except Exception as exc:
                logger.warning("실패 기록 정리 오류: %s", type(exc).__name__)
                errors += 1
    finally:
        await client.aclose()
    return dict(dismissed=dismissed, skipped=len(items) - dismissed - errors, errors=errors)


async def _scan_remuxer_failures() -> tuple[list[dict], bool]:
    """remuxer:failures 해시를 역직렬화한다 (field=경로 → {retries, ...})."""
    try:
        client = _get_redis()
        try:
            raw = await client.hgetall(REMUXER_FAILURES_KEY)
            schedule = await client.get("remuxer:scheduled") if raw else None
            pending = json.loads(schedule) if isinstance(schedule, str) else {}
            if not isinstance(pending, dict):
                pending = {}
            failures = []
            complete = True
            for field, value in raw.items():
                try:
                    record = json.loads(value)
                except (ValueError, TypeError):
                    complete = False
                    continue
                if not isinstance(record, dict):
                    complete = False
                    continue
                if record.get("dismissed"):
                    continue
                due = pending.get(field)
                record.update(
                    path=field,
                    failure_id=_digest(field),
                    version=_digest(value),
                    next_retry=due if isinstance(due, (int, float)) and due > time.time() else None,
                )
                failures.append(record)
            return failures, complete
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning(f"[리먹스현황] 리먹서 실패 조회 실패 (빈 목록 반환): {exc}")
        return [], False


def _resolve_inside_output_dir(path: str) -> str | None:
    """경로를 정규화하고 OUTPUT_DIR 내부면 realpath, 아니면 None (경로 탈출 차단)."""
    from app.core.config import settings

    if not path:
        return None
    resolved = os.path.realpath(path)
    output_root = os.path.realpath(settings.OUTPUT_DIR)
    if not resolved.startswith(output_root + os.sep):
        return None
    return resolved


@router.get("/remux/status")
async def get_remux_status() -> dict[str, Any]:
    """리먹싱 현황 통합 조회 — Redis 장애 시에도 200 + 빈 배열."""
    app_jobs = await _scan_app_jobs()
    remuxer = await _scan_remuxer_status()
    from app.services.recording_dashboard import attach_recordings, processing_jobs

    jobs = (app_jobs or []) + (remuxer or []) + processing_jobs()
    jobs = await asyncio.to_thread(attach_recordings, jobs)
    # remuxer 항목은 updated_at=None → 0 취급 — 최신 앱 잡 뒤에 정렬
    jobs.sort(key=lambda job: job.get("updated_at") or 0, reverse=True)
    failures, failures_complete = await _scan_remuxer_failures()
    return {
        "status": "success",
        "server_time": time.time(),
        "jobs": jobs,
        "remuxer_failures": failures or [],
        "sources_ok": {
            "app_jobs": app_jobs is not None,
            "remuxer": remuxer is not None,
            "failures": failures_complete,
        },
    }


@router.get("/remux/preserved/preview")
def preview_preserved():
    from app.core.config import settings
    from scripts import preserved

    return list(preserved.preview(settings.OUTPUT_DIR))


@router.post("/remux/preserved/{recording_id}/retry")
async def retry_preserved(recording_id: str):
    import asyncio

    from app.core.config import settings
    from app.services.post_processing import dispatch_preserved
    from app.utils.async_tasks import spawn_background_task
    from scripts import preserved

    try:
        await asyncio.to_thread(preserved.retry, settings.OUTPUT_DIR, recording_id)
    except (ValueError, OSError, KeyError, TypeError):
        raise HTTPException(409, "회차 또는 처리 상태를 확인하세요.") from None
    from app.services import recording_history

    await asyncio.to_thread(recording_history.retry, recording_id)
    if not settings.REMUXER_ENABLED:
        spawn_background_task(dispatch_preserved(recording_id), name=f"retry-{recording_id}")
    return {"status": "queued"}


async def _retry_local_ts(root: str, path: str) -> dict[str, str]:
    """중복 요청의 잠금 획득이 먼저 접수한 작업의 입력 검사를 막지 않게 한다."""
    from app.services.merger import process_remuxing
    from app.utils.async_tasks import spawn_background_task
    from scripts import media_integrity as integrity

    if not integrity.basic_trial():
        raise HTTPException(409, "TS 재시도에 외부 리먹서가 필요합니다.")
    if path in _local_retries:
        raise HTTPException(409, "이미 재시도 중입니다.")
    _local_retries.add(path)
    try:
        identity = await asyncio.to_thread(integrity.retry_source, root, path)
        if not identity:
            raise HTTPException(409, "기본 검사 보류 원본 또는 처리 상태를 확인하세요.")
        task = spawn_background_task(
            process_remuxing(path, "수동 재시도", retry_identity=identity), name="retry-remux"
        )
    except BaseException:
        _local_retries.discard(path)
        raise
    task.add_done_callback(lambda _: _local_retries.discard(path))
    return {"status": "queued", "target": "local"}


@router.post("/remux/retry")
async def retry_remux(req: RemuxRetryRequest) -> dict[str, str]:
    """파일 재시도 접수 — 외부 리먹서가 없으면 보류한 동일 TS만 앱에서 재시도한다."""
    from app.core.config import settings

    resolved = _resolve_inside_output_dir(req.path)
    if resolved is None:
        raise HTTPException(status_code=400, detail="OUTPUT_DIR 내부 경로만 재시도할 수 있습니다")

    ext = os.path.splitext(resolved)[1].lower()
    if ext == ".ts" and not settings.REMUXER_ENABLED:
        if os.path.islink(req.path):
            raise HTTPException(409, "링크는 재시도할 수 없습니다.")
        return await _retry_local_ts(settings.OUTPUT_DIR, resolved)

    if ext == ".ts":
        try:
            client = _get_redis()
            try:
                command = json.dumps({"action": "retry", "path": resolved})
                await client.lpush(REMUXER_COMMANDS_KEY, command)
            finally:
                await client.aclose()
        except Exception as exc:
            logger.error(f"[리먹스재시도] 명령 큐 적재 실패: {exc}")
            raise HTTPException(status_code=503, detail="명령 큐 적재 실패") from None
        return {"status": "queued", "target": "remuxer"}

    if ext == ".webm":
        from app.worker.tasks import retry_conversion_celery_task

        try:
            retry_conversion_celery_task.delay(resolved)
        except Exception as exc:
            logger.error(f"[리먹스재시도] 변환 태스크 디스패치 실패: {exc}")
            raise HTTPException(status_code=503, detail="변환 태스크 디스패치 실패") from None
        return {"status": "queued", "target": "conversion"}

    raise HTTPException(status_code=400, detail=f"재시도 불가 확장자: {ext or '(없음)'}")
