"""
채널 CRUD API 라우터.
GET/POST/DELETE /channels 엔드포인트를 담당합니다.
"""

from fastapi import APIRouter, HTTPException

from app.api.schemas import ChannelCreateRequest, ChannelPatchRequest
from app.core.logger import logger
from app.services.recorder import RecorderManager
from app.utils.channel_db import (
    add_channel,
    delete_channel,
    get_all_channels,
    get_channel,
    update_channel,
)
from app.utils.cookie_manager import get_platform_cookies
from app.utils.event_bus import broadcast_event
from app.utils.safe_id import validate_channel_id

router = APIRouter()


@router.get("/channels")
async def get_channels_list():
    """현재 등록된 채널 목록 및 레코더 상태 반환"""
    from app.services.scheduler import scheduled_check_state

    channels = get_all_channels()
    last_checks = scheduled_check_state()
    for ch in channels:
        recorder = RecorderManager.get_instance(ch.get("id"))
        ch["is_recording"] = recorder.is_recording
        ch["last_check"] = last_checks.get(ch.get("id"))
    return {"status": "success", "data": channels}


@router.post("/channels")
async def register_channel(request: ChannelCreateRequest):
    from app.services.scheduler import EXTRACTOR_MAP

    _sanitize_channel_id(request)
    _validate_and_set_id(request)

    platform = request.platform
    await _resolve_channel_name(request, platform, EXTRACTOR_MAP)

    logger.info(f"신규 채널 추가: [{request.platform}] {request.name} ({request.id})")
    success = add_channel(request.model_dump())
    if not success:
        raise HTTPException(status_code=400, detail="Channel already exists or error occurs")
    await broadcast_event(
        "channel_added", {"id": request.id, "platform": request.platform, "name": request.name}
    )
    return {"status": "success"}


def _sanitize_channel_id(request: ChannelCreateRequest) -> str:
    real_id = request.id
    if "/" in real_id:
        real_id = real_id.split("/")[0]
        request.id = real_id
    return real_id


def _validate_and_set_id(request: ChannelCreateRequest) -> None:
    try:
        request.id = validate_channel_id(request.platform, request.id)
    except ValueError as e:
        logger.warning(f"채널 입력 검증 실패: {e}")
        raise HTTPException(status_code=400, detail=f"Invalid channel_id: {e}") from None


async def _resolve_channel_name(
    request: ChannelCreateRequest, platform: str, extractor_map: dict
) -> None:
    extractor_class = extractor_map.get(platform)
    if not extractor_class:
        return
    cookies = get_platform_cookies(platform)
    extractor = extractor_class(channel_id=request.id, cookies=cookies)
    try:
        info = await extractor.get_channel_info()
        parsed_name = info.get("channel_name")
        if parsed_name:
            request.name = parsed_name
    except Exception as e:
        logger.error(f"채널명 자동 파싱 실패: {e}")


@router.delete("/channels/{channel_id}")
async def remove_channel(channel_id: str):
    """채널 삭제"""
    logger.info(f"채널 삭제 요청: {channel_id}")
    delete_channel(channel_id)
    await broadcast_event("channel_deleted", {"id": channel_id})
    return {"status": "success"}


@router.patch("/channels/{channel_id}")
async def patch_channel(channel_id: str, request: ChannelPatchRequest):
    """채널 설정 부분 갱신 (예약 체크 토글, 주기/길이 변경 등)."""
    if not get_channel(channel_id):
        raise HTTPException(status_code=404, detail="Channel not found")

    updates = {k: v for k, v in request.model_dump().items() if v is not None}
    if not updates:
        return {"status": "success", "message": "변경 사항 없음"}

    if not update_channel(channel_id, updates):
        raise HTTPException(status_code=500, detail="Channel update failed")
    await broadcast_event("channel_updated", {"id": channel_id, **updates})
    return {"status": "success", "data": get_channel(channel_id)}
