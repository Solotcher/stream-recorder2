"""
리먹싱/변환 작업 상태 조회 및 재시도 API 라우터 (Task 8).

GET  /remux/status — 앱 내부 작업(remux_job:*) + 외부 리먹서 현재 작업(remuxer:status)
                     + 실패 이력(remuxer:failures) 통합 조회
POST /remux/retry  — .ts는 리먹서 명령 큐(LPUSH), .webm은 변환 Celery 태스크로 재시도 위임
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.schemas import RemuxRetryRequest
from app.core.logger import logger
from scripts.media_integrity import PROGRESS_FIELDS

router = APIRouter()

_REMUX_JOB_PREFIX = "remux_job:"
REMUXER_STATUS_KEY = "remuxer:status"
REMUXER_FAILURES_KEY = "remuxer:failures"
REMUXER_COMMANDS_KEY = "remuxer:commands"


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
                **{key: entry[key] for key in PROGRESS_FIELDS if key in entry},
            }
            for entry in entries
            if isinstance(entry, dict) and entry.get("file")
        ]
    except Exception as exc:
        logger.warning(f"[리먹스현황] 리먹서 상태 조회 실패 (무시): {exc}")
        return None


async def _scan_remuxer_failures() -> list[dict] | None:
    """remuxer:failures 해시를 역직렬화한다 (field=경로 → {retries, ...})."""
    try:
        client = _get_redis()
        try:
            raw = await client.hgetall(REMUXER_FAILURES_KEY)
            failures = []
            for field, value in raw.items():
                try:
                    failures.append({**json.loads(value), "path": field})
                except (json.JSONDecodeError, TypeError):
                    continue
            return failures
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning(f"[리먹스현황] 리먹서 실패 조회 실패 (빈 목록 반환): {exc}")
        return None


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
    from app.services.recording_dashboard import processing_jobs

    jobs = (app_jobs or []) + (remuxer or []) + processing_jobs()
    # remuxer 항목은 updated_at=None → 0 취급 — 최신 앱 잡 뒤에 정렬
    jobs.sort(key=lambda job: job.get("updated_at") or 0, reverse=True)
    failures = await _scan_remuxer_failures()
    return {
        "status": "success",
        "server_time": time.time(),
        "jobs": jobs,
        "remuxer_failures": failures or [],
        "sources_ok": {
            "app_jobs": app_jobs is not None,
            "remuxer": remuxer is not None,
            "failures": failures is not None,
        },
    }


@router.post("/remux/retry")
async def retry_remux(req: RemuxRetryRequest) -> dict[str, str]:
    """파일 재시도 접수 — .ts는 리먹서 명령 큐, .webm은 변환 태스크로 분기한다."""
    resolved = _resolve_inside_output_dir(req.path)
    if resolved is None:
        raise HTTPException(status_code=400, detail="OUTPUT_DIR 내부 경로만 재시도할 수 있습니다")

    ext = os.path.splitext(resolved)[1].lower()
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
