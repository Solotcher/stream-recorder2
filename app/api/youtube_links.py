"""YouTube 영상 링크를 검증하고 채널 등록과 수동 녹화에서 같은 판정을 사용한다."""

import re
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

from app.extractors.youtube import YouTubeExtractor


def _video_id(value: str) -> str:
    """허용한 주소에서 단일 영상 ID만 추출한다."""
    url = urlsplit(value if "://" in value else "https://" + value)
    if url.scheme not in ("http", "https"):
        raise ValueError
    host = url.netloc.lower()
    path = url.path.removesuffix("/")
    if host in ("youtu.be", "www.youtu.be"):
        video = path.removeprefix("/")
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        if path == "/watch":
            (video,) = parse_qs(url.query, keep_blank_values=True, max_num_fields=100).get("v", [])
        else:
            _, kind, video = path.split("/")
            if kind not in ("shorts", "live", "embed"):
                raise ValueError
    else:
        raise ValueError
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError
    return video


async def resolve_video(value: str) -> dict:
    """사용자 주소 대신 검증된 영상 ID로 만든 공개 주소만 조회한다."""
    try:
        video = _video_id(value.strip())
    except ValueError:
        raise HTTPException(400, "YouTube 영상 주소를 확인해 주세요.") from None
    extractor = YouTubeExtractor(video)
    extractor.video_id = video
    meta = await extractor.get_metadata()
    if meta.get("broadcast_id") != video:
        raise HTTPException(
            502, "YouTube 영상 정보를 확인하지 못했습니다. 공개 상태를 확인해 주세요."
        )
    if meta.get("availability") not in (None, "public", "unlisted"):
        raise HTTPException(403, "접근이 제한된 YouTube 영상입니다.")
    return meta


def channel_id(meta: dict) -> str:
    """영상 소유 채널의 고유 ID만 허용한다."""
    value = meta.get("channel_id")
    if not isinstance(value, str) or not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        raise HTTPException(502, "YouTube 채널을 확인하지 못했습니다.")
    return value


def is_vod(meta: dict) -> bool:
    """재생 가능한 라이브와 VOD만 분류하고 나머지는 이유를 안내한다."""
    status = meta.get("live_status")
    if status == "is_upcoming":
        raise HTTPException(409, "아직 시작하지 않은 예약 방송입니다. 녹화가 시작되지 않았습니다.")
    if status == "post_live":
        raise HTTPException(409, "방송이 끝나 YouTube에서 다시보기를 준비 중입니다.")
    if meta.get("playable"):
        if status == "is_live" and meta["status"] == "OPEN":
            return False
        if status in ("not_live", "was_live") and meta["status"] == "CLOSE":
            return True
    raise HTTPException(502, "YouTube 방송 상태나 재생 가능한 화질을 확인하지 못했습니다.")
