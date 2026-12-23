"""
시스템 설정 및 쿠키 관리 API 라우터.
GET/POST /config, POST/GET /cookies/* 엔드포인트를 담당합니다.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.schemas import ConfigRequest, CookieRequest
from app.core.config import settings
from app.core.logger import logger
from app.utils.cookie_manager import (
    get_platform_cookies,
    parse_raw_cookie,
    update_platform_cookies,
    validate_chzzk_cookie,
)
from app.utils.safe_id import get_all_supported_platforms

router = APIRouter()


@router.post("/cookies/{platform}")
async def update_cookie(platform: str, req: CookieRequest) -> dict[str, Any]:
    """플랫폼별 쿠키 업데이트"""
    if platform not in get_all_supported_platforms():
        raise HTTPException(400, "지원하지 않는 플랫폼입니다.")
    try:
        parsed = parse_raw_cookie(req.raw_cookie)
        update_platform_cookies(platform, parsed)
        return {
            "status": "success",
            "message": f"{platform} 쿠키 적용 완료",
            "parsed_keys": list(parsed.keys()),
            "key_count": len(parsed),
        }
    except OSError:
        raise HTTPException(500, "쿠키 저장 실패: 기존 파일과 폴더 권한을 확인하세요.") from None
    except Exception as e:
        logger.error(f"쿠키 파싱 실패: {e}")
        raise HTTPException(status_code=400, detail="Invalid cookie format") from None


@router.get("/cookies/status")
async def get_cookies_status() -> dict[str, Any]:
    """각 플랫폼별 쿠키 적용 상태를 조회합니다."""
    platforms = get_all_supported_platforms()
    status = {}
    for p in platforms:
        cookies = get_platform_cookies(p)
        status[p] = {
            "applied": bool(cookies and len(cookies) > 0),
            "key_count": len(cookies) if cookies else 0,
        }
    return {"status": "success", "data": status}


@router.post("/cookies/{platform}/validate")
async def validate_cookie(platform: str) -> dict[str, Any]:
    """저장된 플랫폼 쿠키의 유효성을 검사한다.

    chzzk: Naver 유저 API로 로그인 세션 확인. 미지원 플랫폼은 400.
    """
    # 호출 시점 조회 — 테스트 패치 호환(모듈 전역을 늦게 읽는다)
    validators = {
        "chzzk": validate_chzzk_cookie,
    }
    validator = validators.get(platform)
    if validator is None:
        raise HTTPException(status_code=400, detail=f"{platform} 쿠키 검증 미지원")
    try:
        # 동기 httpx/urlopen 검증이 루프를 최대 5~10초 봉쇄한다 — 워커 스레드로(검수 I5)
        return await asyncio.to_thread(validator)
    except Exception as exc:
        logger.error(f"쿠키 검증 실패({platform}): {exc}")
        return {"ok": False, "status": "network_error", "message": f"검증 중 오류: {exc}"}


def _mask_secret(value: str, visible: int = 10) -> str:
    """시크릿 값을 마스킹한다. 빈 값은 그대로, 짧은 값은 통째로 *** 처리."""
    if not value:
        return ""
    if len(value) <= visible:
        return "***"
    return value[:visible] + "***"


@router.get("/config")
async def get_system_config() -> dict[str, Any]:
    """현재 시스템 설정 조회 (모든 시크릿 마스킹 — D-12 일관화)"""

    return {
        "status": "success",
        "data": {
            "TELEGRAM_BOT_TOKEN": _mask_secret(getattr(settings, "TELEGRAM_BOT_TOKEN", "")),
            "TELEGRAM_CHAT_ID": _mask_secret(getattr(settings, "TELEGRAM_CHAT_ID", "")),
            "OUTPUT_DIR": getattr(settings, "OUTPUT_DIR", ""),
            "RCLONE_PATH": getattr(settings, "RCLONE_PATH", "rclone"),
            "RCLONE_REMOTE": _mask_secret(getattr(settings, "RCLONE_REMOTE", "")),
            "FILENAME_PATTERN": getattr(
                settings, "FILENAME_PATTERN", "{date}_{streamer}_{title}_{quality}"
            ),
        },
    }


@router.post("/config")
async def update_system_config(req: ConfigRequest) -> dict[str, str]:
    """시스템 설정 업데이트 (.env 파일 반영)"""
    import os

    from app.utils.env_manager import update_env_file

    updates = {k: v for k, v in req.model_dump().items() if v is not None}

    # 마스킹값("***" 포함)/빈 시크릿은 원본 보존을 위해 기록 대상에서 제외
    for secret_field in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "RCLONE_REMOTE"):
        val = updates.get(secret_field)
        if val is not None and (not val or "***" in val):
            del updates[secret_field]

    if "OUTPUT_DIR" in updates and updates["OUTPUT_DIR"]:
        os.makedirs(updates["OUTPUT_DIR"], exist_ok=True)

    update_env_file(updates)
    return {"status": "success", "message": "시스템 설정이 업데이트되었습니다."}
