"""
FILENAME_PATTERN 기반 녹화 파일명 생성기.
기존 scheduler.py L73-121의 파일명 생성 로직을 일원화합니다.
"""

import os
from datetime import datetime

from app.core.config import settings
from app.core.logger import logger
from app.utils.stream_quality import format_quality_display, resolve_best_quality

MAX_FILENAME_LENGTH = 200  # 파일 시스템 안전 길이 제한
# ext4 파일명 컴포넌트 상한은 255 '바이트'. 한글은 UTF-8 3바이트/자라
# 문자 수 캡만으론 부족해 바이트 캡이 필수다(2026-09-24 실측: 440바이트 파일명).
MAX_FILENAME_BYTES = 240


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """UTF-8 바이트 기준으로 자르되 멀티바이트 문자 경계에서 끊지 않는다."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def safe_text(text: str) -> str:
    """파일명에 사용할 수 없는 문자를 제거합니다."""
    return "".join(c for c in text if c.isalnum() or c in (" ", "-", "_")).rstrip()


async def resolve_display_quality(
    resolution: str, stream_url: str, streamlink_args: list, platform: str, channel_name: str
) -> str:
    actual_resolution = resolution
    if resolution == "best":
        actual_resolution = await _resolve_best_quality_fallback(
            stream_url, streamlink_args, platform, channel_name
        )
    return format_quality_display(actual_resolution)


async def _resolve_best_quality_fallback(
    stream_url: str, streamlink_args: list, platform: str, channel_name: str
) -> str:
    try:
        actual = await resolve_best_quality(stream_url, streamlink_args, platform=platform)
        logger.info(f"[{channel_name}] best -> 실제 해상도 조회 결과: {actual}")
        return actual
    except Exception as e:
        logger.warning(f"[{channel_name}] 실제 해상도 조회 실패, 폴백 적용: {e}")
        return "best"


def generate_filename(
    started_at: datetime,
    channel_name: str,
    title: str,
    display_quality: str,
    platform: str,
    extension: str,
    session_part: int = 0,
    is_soop: bool = False,
) -> str:
    filename_base = _build_filename_base(started_at, channel_name, title, display_quality, platform)
    if is_soop and session_part > 0:
        return f"{filename_base}_part{session_part}{extension}"
    return f"{filename_base}{extension}"


def _build_filename_base(
    started_at: datetime, channel_name: str, title: str, display_quality: str, platform: str
) -> str:
    safe_name = safe_text(channel_name)
    safe_title = safe_text(title) if title else "제목없음"
    pattern = settings.FILENAME_PATTERN
    base = pattern.format(
        date=started_at.strftime("%Y%m%d"),
        time=started_at.strftime("%H%M%S"),
        streamer=safe_name,
        title=safe_title,
        quality=display_quality,
        platform=platform,
    )
    if len(base) > MAX_FILENAME_LENGTH:
        base = base[:MAX_FILENAME_LENGTH]
    return _truncate_utf8(base, MAX_FILENAME_BYTES)


def build_output_path(channel_name: str, filename: str) -> str:
    """스트리머별 출력 폴더를 생성하고 전체 경로를 반환합니다."""
    safe_name = safe_text(channel_name)
    streamer_dir = os.path.join(settings.OUTPUT_DIR, safe_name)
    os.makedirs(streamer_dir, exist_ok=True)
    return os.path.join(streamer_dir, filename)
