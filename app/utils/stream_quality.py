"""
Streamlink/yt-dlp를 통해 실제 가용 스트림 해상도를 조회하는 유틸리티.
'best' 키워드가 실제로 어떤 해상도에 매핑되는지 파악합니다.
"""

import asyncio
import json
import re

from app.core.config import settings
from app.core.logger import logger


async def resolve_best_quality(
    stream_url: str, extractor_args: list, platform: str = "chzzk"
) -> str:
    """
    'best' 키워드가 실제로 매핑되는 스트림 해상도를 조회합니다.

    Args:
        stream_url: 스트림 URL
        extractor_args: extractor에서 제공하는 Streamlink/yt-dlp 추가 인자
        platform: 플랫폼 식별자

    Returns:
        실제 해상도 문자열 (예: "1080p60", "720p30"), 실패 시 "best"
    """
    if platform == "youtube":
        return await _resolve_ytdlp_quality(stream_url, extractor_args)
    return await _resolve_streamlink_quality(stream_url, extractor_args)


async def _resolve_streamlink_quality(stream_url: str, extractor_args: list) -> str:
    cmd = [settings.STREAMLINK_PATH, *extractor_args, stream_url, "--json"]
    output = await _run_stream_tool(cmd, "Streamlink", stream_url)
    if output is None:
        return "best"
    return _parse_streamlink_json(output)


async def _resolve_ytdlp_quality(stream_url: str, extractor_args: list) -> str:
    cmd = [settings.YTDLP_PATH, *extractor_args, "--dump-json", stream_url]
    output = await _run_stream_tool(cmd, "yt-dlp", stream_url)
    if output is None:
        return "best"
    return _parse_ytdlp_json(output)


async def _run_stream_tool(cmd: list, tool: str, stream_url: str) -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        return stdout.decode("utf-8", errors="replace")
    except TimeoutError:
        logger.warning(f"[stream_quality] {tool} 타임아웃: {stream_url}")
    except FileNotFoundError:
        logger.error(f"[stream_quality] {tool} 실행 파일 없음")
    except Exception as e:
        logger.warning(f"[stream_quality] {tool} 조회 실패: {e}")
    return None


def _parse_streamlink_json(output: str) -> str:
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        logger.warning("[stream_quality] Streamlink JSON 파싱 실패")
        return "best"
    streams = data.get("streams", {})
    if not streams:
        return "best"

    best_stream = streams.get("best")
    if best_stream:
        best_url = best_stream.get("url", "")
        for name, info in streams.items():
            if name not in ("best", "worst") and info.get("url", "") == best_url:
                return name

    resolution_keys = [k for k in streams if k not in ("best", "worst")]
    if resolution_keys:
        return _select_highest_resolution(resolution_keys)
    return "best"


def _parse_ytdlp_json(output: str) -> str:
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        logger.warning("[stream_quality] yt-dlp JSON 파싱 실패")
        return "best"
    height = data.get("height")
    fps = data.get("fps")
    if not height:
        return "best"
    fps_suffix = f"{int(fps)}" if fps and fps > 30 else ""
    quality = f"{height}p{fps_suffix}"
    return quality


def _select_highest_resolution(keys: list) -> str:
    """
    해상도 키 목록에서 가장 높은 해상도를 선택합니다.
    예: ["480p", "720p", "720p60", "1080p", "1080p60"] → "1080p60"
    """

    def _parse_resolution(key: str):
        match = re.match(r"(\d+)p(\d*)", key)
        if match:
            height = int(match.group(1))
            fps = int(match.group(2)) if match.group(2) else 30
            return (height, fps)
        return (0, 0)

    sorted_keys = sorted(keys, key=_parse_resolution, reverse=True)
    return sorted_keys[0] if sorted_keys else "best"


def format_quality_display(resolution: str) -> str:
    """
    해상도 문자열을 UI 표시용으로 포맷합니다.
    예: "1080p60" → "1080P60", "best" → "최고 화질"
    """
    if resolution == "best":
        return "최고 화질"
    if resolution == "worst":
        return "최저 화질"
    return resolution.upper()
