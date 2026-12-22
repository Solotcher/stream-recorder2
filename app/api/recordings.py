"""
녹화 제어 API 라우터.
GET /records/active, POST /records/manual/start, POST /channel/{id}/start|stop 엔드포인트를 담당합니다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.schemas import ManualRecordRequest
from app.core.logger import logger
from app.extractors.instagram import has_valid_sessionid
from app.services import recording_dashboard as dashboard
from app.services.recorder import RecorderManager
from app.services.session_manager import SessionManager
from app.services.storage_manager import StorageManager
from app.utils.channel_db import get_channel
from app.utils.cookie_manager import get_platform_cookies
from app.utils.event_bus import broadcast_event
from app.utils.safe_id import sanitize_basic, validate_channel_id
from app.utils.soop_dispatcher import dispatch_soop_stop

router = APIRouter()


@router.get("/records/active")
async def get_active_records() -> dict[str, Any]:
    """현재 녹화 중인 세션 목록 반환 (SessionManager + RecorderManager 조합)"""
    active_jobs = []
    for ch_id, recorder in RecorderManager.get_all_instances().items():
        if recorder.is_recording:
            session = SessionManager.get_session(ch_id)
            started_at = session.started_at.isoformat() if session and session.started_at else None
            active_jobs.append(
                {
                    "id": ch_id,
                    "platform": session.platform if session else "unknown",
                    "name": session.channel_name if session else ch_id,
                    "title": session.title if session else "",
                    "category": session.category if session else "",
                    "record_type": session.record_type if session else "scheduled",
                    "started_at": started_at,
                    "is_recording": True,
                    **dashboard.active(recorder),
                }
            )
    rates = [job["bytes_per_second"] for job in active_jobs]
    free = StorageManager.get_disk_usage().get("free_gb") if rates and all(rates) else None
    return {
        "status": "success",
        "data": active_jobs,
        "recent": await asyncio.to_thread(dashboard.recent),
        "disk_seconds": dashboard.estimate(free, rates),
    }


async def _initiate_recording(
    channel_id: str,
    platform: str,
    ch_name: str,
    resolution: str,
    record_type: str,
    stream_password: str | None = None,
    duration_seconds: int | None = None,
) -> dict[str, Any]:

    channel_id, extractor = _prepare_recording_setup(channel_id, platform, stream_password)
    recorder = RecorderManager.get_instance(channel_id)
    if recorder.is_recording:
        return {
            "status": "success",
            "code": "already_recording",
            "message": "이미 녹화 중입니다.",
        }

    try:
        return await _execute_recording(
            channel_id,
            platform,
            ch_name,
            resolution,
            record_type,
            extractor,
            recorder,
            duration_seconds=duration_seconds,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"녹화 처리 중 에러: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from None


def _prepare_recording_setup(
    channel_id: str, platform: str, stream_password: str | None = None
) -> tuple[str, Any]:
    from app.services.scheduler import EXTRACTOR_MAP

    try:
        channel_id = validate_channel_id(platform, channel_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid channel_id: {e}") from None
    extractor_class = EXTRACTOR_MAP.get(platform)
    if not extractor_class:
        raise HTTPException(status_code=400, detail="Unsupported platform")
    cookies = get_platform_cookies(platform)
    extractor = extractor_class(channel_id=channel_id, cookies=cookies)
    if stream_password:
        extractor.stream_password = stream_password
    return channel_id, extractor


async def _execute_recording(
    channel_id: str,
    platform: str,
    ch_name: str,
    resolution: str,
    record_type: str,
    extractor: Any,
    recorder: RecorderManager,
    duration_seconds: int | None = None,
) -> dict[str, str]:
    from app.services.scheduler import trigger_recording

    if platform == "instagram" and not has_valid_sessionid(extractor.cookies):
        # 미로그인은 오프라인이 아니다 — 로그인 필요를 명확히 안내한다.
        raise HTTPException(
            status_code=400,
            detail="Instagram 로그인이 필요합니다. 유효한 sessionid 쿠키를 설정한 뒤 다시 시도하세요.",
        )
    is_live = await extractor.is_live()
    if not is_live:
        raise HTTPException(
            status_code=400, detail="방송이 오프라인 상태이거나 정보를 가져올 수 없습니다."
        )
    meta = await extractor.get_metadata()
    final_ch_name = meta.get("channel_name", ch_name)
    started = await trigger_recording(
        channel_id,
        platform,
        final_ch_name,
        extractor,
        recorder,
        meta,
        record_type=record_type,
        resolution=resolution,
        duration_seconds=duration_seconds,
        user_requested=True,
    )
    if not started:
        # 디스크 게이트 등으로 미기동 — 성공으로 포장하지 않고 400으로 안내한다.
        raise HTTPException(
            status_code=400,
            detail="녹화를 시작하지 못했습니다. 디스크 여유 공간(최소 5GB) 또는 서버 로그를 확인하세요.",
        )
    if record_type == "manual":
        await broadcast_event(
            "recording_started",
            {
                "id": channel_id,
                "platform": platform,
                "name": final_ch_name,
                "record_type": "manual",
            },
        )
    label = "수동" if record_type == "manual" else "강제"
    return {"status": "success", "code": "started", "message": f"{label} 녹화 시작됨"}


@router.post("/records/manual/start")
async def start_manual_record(request: ManualRecordRequest) -> dict[str, Any]:
    """수동 전용 녹화 시작 (DB 등록 거치지 않음)"""
    channel_id = request.id

    return await _initiate_recording(
        channel_id=channel_id,
        platform=request.platform,
        ch_name=request.name,
        resolution=request.resolution or "best",
        record_type="manual",
        stream_password=getattr(request, "stream_password", None),
        duration_seconds=request.duration_seconds,
    )


@router.post("/channel/{channel_id}/start")
async def start_recording_scheduled_manual(channel_id: str) -> dict[str, Any]:
    """예약 채널의 강제 녹화 요청"""
    logger.info(f"예약 채널의 강제 녹화 요청: {channel_id}")

    ch = get_channel(channel_id)
    if not ch:
        raise HTTPException(status_code=404, detail="Channel not found")

    return await _initiate_recording(
        channel_id=channel_id,
        platform=ch.get("platform"),
        ch_name=ch.get("name", channel_id),
        resolution=ch.get("resolution", "best"),
        record_type="scheduled",
    )


@router.post("/channel/{channel_id}/stop")
async def stop_recording_manual(channel_id: str) -> dict[str, str]:
    """실행 중인 녹화 프로세스 강제 종료"""
    try:
        channel_id = sanitize_basic(channel_id, max_length=64)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid channel_id: {e}") from None

    recorder = RecorderManager.get_instance(channel_id)
    if recorder.is_recording:
        if (
            recorder.process is None
            and getattr(recorder, "recovery", None) is not None
            and not recorder.session_recording_id
        ):
            await recorder.stop_record("사용자 수동 정지")
            return {"status": "stop_requested", "detail": "재연결 중지"}
        if recorder.process is None:
            if getattr(recorder, "restore_pending", False) is True:
                return {"status": "unsupported", "detail": "프로세스 권한 확인 중 — 정지 보류"}
            # 위임 녹화(SOOP 브라우저 워커) — 앱→워커 정지 프로토콜 (P2):
            # 요청 큐에 정지 제어 메시지를 발행한다. 발행은 비동기 요청이며
            # 워커가 마감·변환·병합·텔레그램까지 기존 파이프라인으로 처리한다.
            # 세션 종료/이벤트 방송은 위임 러너가 결과 회수 시 수행(소유권 존중).
            if await dispatch_soop_stop(channel_id, recording_id=recorder.session_recording_id):
                return {
                    "status": "stop_requested",
                    "detail": "정지 요청 전송 — 워커에서 마감 후 자동 변환·병합됩니다",
                }
            return {
                "status": "unsupported",
                "detail": "정지 요청 전달 실패 — 워커 큐에 발행 불가 (워커/Redis 상태 확인)",
            }
        await recorder.stop_record("사용자 강제 종료")
    else:
        # 만약 녹화 중이 아닌데 세션이 꼬여있는 경우 방어
        from app.services.session_manager import SessionManager

        SessionManager.end_session(channel_id)
        await broadcast_event("recording_stopped", {"id": channel_id})

    return {"status": "success"}
