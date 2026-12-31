"""
녹화 제어 API 라우터.
GET /records/active, POST /records/manual/start, POST /channel/{id}/start|stop 엔드포인트를 담당합니다.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query

from app.api import vod, youtube_links
from app.api.schemas import ManualRecordRequest, VodDownloadRequest
from app.core.logger import logger
from app.services import recording_dashboard as dashboard
from app.services import recording_history as history
from app.services.recorder import RecorderManager
from app.services.session_manager import SessionManager
from app.services.storage_manager import StorageManager
from app.utils.channel_db import channel_key, get_channel
from app.utils.cookie_manager import get_platform_cookies
from app.utils.event_bus import broadcast_event
from app.utils.safe_id import external_channel_id, validate_channel_id, validate_channel_key

router = APIRouter()


@router.get("/records/history")
def get_history(
    channel: str = Query("", max_length=240),
    start: int | None = Query(None, ge=0, le=253402300799),
    end: int | None = Query(None, ge=0, le=253402300799),
    state: Literal[
        "unknown", "checking", "pending", "partial", "basic_ok", "ok", "damaged", "failed"
    ]
    | None = None,
    page: int = Query(1, ge=1, le=100000000),
    limit: int = Query(20, ge=1, le=50),
):
    """종료 시각 기준 UTC 초 [start,end), 회차별 최신순."""
    if start is not None and end is not None and start >= end:
        raise HTTPException(422, "종료일을 확인하세요.")
    try:
        return history.search(channel.strip(), start, end, state, page, limit)
    except history.ERRORS as exc:
        logger.warning("녹화 이력 조회 실패: %s", type(exc).__name__)
        raise HTTPException(503, "녹화 이력을 불러올 수 없습니다.") from None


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
                    "recording_id": recorder.recording_id,
                    "capture_state": recorder.capture_state,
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
    duration_seconds: int | None = None,
    video_meta: dict | None = None,
) -> dict[str, Any]:

    if record_type == "scheduled":
        try:
            external_id = external_channel_id(platform, channel_id)
        except ValueError:
            raise HTTPException(404, "지원하지 않는 채널입니다.") from None
        _, extractor = _prepare_recording_setup(external_id, platform)
    else:
        external_id, extractor = _prepare_recording_setup(channel_id, platform)
        channel_id = channel_key(platform, external_id)
    if video_meta:
        extractor.video_id = video_meta["broadcast_id"]
    recorder = RecorderManager.get_instance(channel_id)
    if recorder.is_recording:
        if video_meta and recorder.session_broadcast_id != video_meta["broadcast_id"]:
            raise HTTPException(
                409, "이 채널은 녹화 중입니다. 요청한 영상은 새로 시작하지 않았습니다."
            )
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
            meta=video_meta,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"녹화 처리 중 에러: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from None


def _prepare_recording_setup(channel_id: str, platform: str) -> tuple[str, Any]:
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
    return channel_id, extractor


async def _start_metadata(extractor: Any, recorder: RecorderManager, meta: dict | None) -> dict:
    """회차 선점 전의 방송 조회도 중지할 수 있게 요청별 소유권을 확인한다."""
    if recorder.pending_start is not None:
        raise HTTPException(409, "이미 녹화 시작을 준비 중입니다.")
    recorder.start_generation += 1
    owner = recorder.start_generation
    recorder.pending_start = owner
    try:
        if meta is None and await extractor.is_live() and recorder.pending_start == owner:
            meta = await extractor.get_metadata()
    except Exception as exc:
        if recorder.pending_start != owner:
            raise HTTPException(409, "녹화 준비를 취소했습니다.") from exc
        raise
    finally:
        owned = recorder.pending_start == owner
        if owned:
            recorder.pending_start = None
    if not owned:
        raise HTTPException(409, "녹화 준비를 취소했습니다.")
    if meta is None:
        raise HTTPException(400, "방송이 오프라인 상태이거나 정보를 가져올 수 없습니다.")
    return meta


async def _execute_recording(
    channel_id: str,
    platform: str,
    ch_name: str,
    resolution: str,
    record_type: str,
    extractor: Any,
    recorder: RecorderManager,
    duration_seconds: int | None = None,
    meta: dict | None = None,
) -> dict[str, str]:
    from app.services.scheduler import trigger_recording

    meta = await _start_metadata(extractor, recorder, meta)
    if platform == "youtube" and RecorderManager.recording_youtube_video(meta.get("broadcast_id")):
        return {
            "status": "success",
            "code": "already_recording",
            "message": "이미 녹화 중인 영상입니다.",
        }
    choices = meta.get("available_qualities", [])
    if platform == "youtube" and resolution not in ("best", "worst") and resolution not in choices:
        detail = (
            f"확인된 화질: {', '.join(choices)}." if choices else "제공 화질을 확인할 수 없습니다."
        )
        raise HTTPException(
            400,
            f"선택한 화질로 녹화를 시작할 수 없습니다. {detail} 최고 화질(자동)을 선택해 주세요.",
        )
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
        if recorder._stop_requested is True:
            raise HTTPException(409, "녹화 준비를 취소했습니다.")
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
async def start_manual_record(
    request: ManualRecordRequest, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    """수동 전용 녹화 시작 (DB 등록 거치지 않음)"""
    channel_id = request.id
    meta = None
    if request.platform == "youtube" and "/" in channel_id:
        meta = await youtube_links.resolve_video(channel_id)
        if youtube_links.is_vod(meta):
            result = await vod.trigger_vod_download(
                VodDownloadRequest(url=meta["stream_url"]), background_tasks
            )
            return {**result, "code": "vod_queued"}
        channel_id = youtube_links.channel_id(meta)

    return await _initiate_recording(
        channel_id=channel_id,
        platform=request.platform,
        ch_name=request.name,
        resolution=request.resolution or "best",
        record_type="manual",
        duration_seconds=request.duration_seconds,
        video_meta=meta,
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
        duration_seconds=ch.get("duration_seconds"),
    )


@router.post("/channel/{channel_id}/stop")
async def stop_recording_manual(channel_id: str, recording_id: str | None = None) -> dict[str, str]:
    """실행 중인 녹화 프로세스 강제 종료"""
    try:
        channel_id = validate_channel_key(channel_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid channel_id: {e}") from None

    recorder = RecorderManager.get_instance(channel_id)
    if not recorder.is_recording and recorder.pending_start is not None:
        if recording_id is not None:
            raise HTTPException(409, "녹화 회차를 다시 확인하세요.")
        recorder.pending_start = None
        return {"status": "stop_requested", "detail": "녹화 시작 요청을 취소했습니다."}
    if recorder.is_recording:
        if not recording_id or recording_id != recorder.recording_id:
            raise HTTPException(status_code=409, detail="녹화 회차를 다시 확인하세요.")
        if recorder.capture_state == "stopping":
            return {"status": "stop_requested", "detail": "종료 중"}
        if recorder.process is None:
            if getattr(recorder, "restore_pending", False) is True:
                return {"status": "unsupported", "detail": "프로세스 권한 확인 중 — 정지 보류"}
            await recorder.stop_record("사용자 정지")
            return {
                "status": "stop_requested",
                "detail": "녹화 준비 또는 재연결 중지를 요청했습니다.",
            }
        await recorder.stop_record("사용자 강제 종료")
        if recorder.recording_id == recording_id and recorder.stop_failed is True:
            return {
                "status": "stop_failed",
                "detail": (
                    "생성 시각 기록이 없어 안전하게 중지할 수 없습니다. 녹화 프로세스를 확인해 주세요."
                    if recorder.process_created is None
                    else "종료를 확인하지 못했습니다. 다시 중지해 주세요."
                ),
            }
        return {"status": "stop_requested", "detail": "종료 중"}
    else:
        # 만약 녹화 중이 아닌데 세션이 꼬여있는 경우 방어
        from app.services.session_manager import SessionManager

        SessionManager.end_session(channel_id)
        await broadcast_event("recording_stopped", {"id": channel_id})
        return {"status": "success", "code": "already_stopped"}
