"""
Startup validation for settings, external dependencies, and channel configuration.
"""

import os
import shutil
from typing import Any

from app.core.config import settings
from app.core.logger import logger


def _check_executable(name: str, path: str) -> str:
    """Return OK / warning message for an executable path."""
    if not path:
        return f"{name} 경로가 설정되지 않았습니다."
    resolved = shutil.which(path)
    if resolved:
        return f"{name} OK: {resolved}"
    if os.path.isfile(path):
        return f"{name} OK: {path}"
    return f"{name} 실행 파일을 찾을 수 없습니다: {path}"


def _check_redis(url: str) -> str:
    """Try connecting to Redis. Returns OK / error message."""
    if not url:
        return "Redis URL이 설정되지 않았습니다."
    try:
        import redis.asyncio as aredis
    except ImportError:
        return "Redis 라이브러리(redis-py)가 설치되지 않아 연결을 확인할 수 없습니다."
    import asyncio

    async def _probe():
        try:
            r = aredis.from_url(url, socket_connect_timeout=3)
            await r.ping()
            await r.aclose()
            return f"Redis OK: {url}"
        except Exception:
            from urllib.parse import urlparse

            parsed = urlparse(url)
            return f"Redis 연결 실패: {parsed.hostname}:{parsed.port}"

    return asyncio.run(_probe())


def validate_runtime_environment(mode: str = "app", print_result: bool = True) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []

    _validate_settings(errors, warnings, info)
    _validate_dependencies(warnings, info)
    _validate_redis(warnings, info)
    channel_count = _validate_channels(warnings, info)

    return _build_report(mode, errors, warnings, info, channel_count, print_result)


def _validate_settings(errors: list[str], warnings: list[str], info: list[str]) -> None:
    if not settings.OUTPUT_DIR:
        errors.append("OUTPUT_DIR이 설정되지 않았습니다.")
    elif not os.path.isdir(settings.OUTPUT_DIR):
        warnings.append(f"OUTPUT_DIR이 존재하지 않습니다: {settings.OUTPUT_DIR}")
    else:
        info.append(f"OUTPUT_DIR OK: {settings.OUTPUT_DIR}")

    if not settings.TELEGRAM_BOT_TOKEN:
        warnings.append("TELEGRAM_BOT_TOKEN이 설정되지 않아 텔레그램 알림이 비활성화됩니다.")
    if not settings.TELEGRAM_CHAT_ID:
        warnings.append("TELEGRAM_CHAT_ID가 설정되지 않아 텔레그램 알림이 비활성화됩니다.")
    if not settings.API_KEY:
        # 보안 검수 H-1 (2026-10-21): API 키 미설정 시 인증 미들웨어가 조용히
        # 무력화되고 8000 포트가 호스트에 발행되므로 — 경고가 아니라 기동 차단.
        # 인증 없이 운영하려면 의도적으로 빈 값 대신 명시적 값을 설정해야 한다.
        errors.append(
            "API_KEY가 설정되지 않았습니다 — API가 인증 없이 노출됩니다. data/.env에 API_KEY를 설정하세요."
        )


def _validate_dependencies(warnings: list[str], info: list[str]) -> None:
    for label, path in [
        ("FFmpeg", settings.FFMPEG_PATH),
        ("Streamlink", settings.STREAMLINK_PATH),
        ("yt-dlp", settings.YTDLP_PATH),
        ("rclone", settings.RCLONE_PATH),
    ]:
        if label == "rclone" and not settings.RCLONE_REMOTE.strip():
            continue
        result = _check_executable(label, path)
        if not path or "찾을 수 없습니다" in result:
            warnings.append(result)
        else:
            info.append(result)


def _validate_redis(warnings: list[str], info: list[str]) -> None:
    redis_msg = _check_redis(settings.REDIS_URL)
    if "OK" in redis_msg:
        info.append(redis_msg)
    else:
        warnings.append(redis_msg)


def _validate_channels(warnings: list[str], info: list[str]) -> int:
    channel_count = 0
    try:
        from app.utils.channel_db import get_all_channels
        from app.utils.safe_id import get_all_supported_platforms

        supported = get_all_supported_platforms()
        seen = set()
        for ch in get_all_channels():
            platform = str(ch.get("platform") or "").strip().lower()
            if platform and platform not in supported:
                continue
            channel_count += 1
            cid = str(ch.get("id") or "").strip()
            if not cid:
                warnings.append("채널 중 id가 비어 있는 항목이 있습니다.")
            elif cid in seen:
                warnings.append(f"중복 채널 id 감지: {cid}")
            else:
                seen.add(cid)
            if not platform:
                warnings.append(f"{cid or '?'}: platform 필드가 없습니다.")
        if channel_count:
            info.append(f"채널 {channel_count}개 로드 완료")
        else:
            info.append("등록된 채널이 없습니다.")
    except ImportError as e:
        warnings.append(f"channel_db 모듈 임포트 실패: {e}")
    except Exception as e:
        warnings.append(f"채널 검증 중 오류: {e}")
    return channel_count


def _build_report(
    mode: str,
    errors: list[str],
    warnings: list[str],
    info: list[str],
    channel_count: int,
    print_result: bool,
) -> dict[str, Any]:
    report = {
        "mode": mode,
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "info": info,
        "channel_count": channel_count,
        "settings_validated": True,
    }

    if print_result:
        prefix = "[VALIDATE]"
        logger.info(
            f"{prefix} {mode} — 채널 {channel_count}개, "
            f"errors={len(errors)}, warnings={len(warnings)}"
        )
        for msg in errors:
            logger.error(f"{prefix}[ERROR] {msg}")
        for msg in warnings[:20]:
            logger.warning(f"{prefix}[WARN] {msg}")
        if len(warnings) > 20:
            logger.warning(f"{prefix}[WARN] ... 외 {len(warnings) - 20}개")

    return report
