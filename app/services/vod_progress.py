"""VOD 다운로드 진행률 추적 (2026-10-22).

yt-dlp --newline stderr를 라인 단위로 파싱해 Redis에 저장한다.
대시보드가 GET /api/vod/downloads로 폴링해 진행 바를 표시한다.

Redis 구조:
    키: vod_dl:{url} — 값: JSON (url, platform, title, status, percent, speed, eta, total_size)
    TTL: downloading/merging=30초 (하트비트), completed/failed=600초 (10분 후 자동 소멸)
"""

import hashlib
import json
import re

from app.core.logger import logger

# yt-dlp --newline 진행률 라인 (완전형): speed/ETA는 Unknown 등 자유 서식 허용
# 예: [download]   0.4% of ~ 500.00MiB at Unknown B/s ETA Unknown
_PROGRESS_FULL_RE = re.compile(
    r"\[download\]\s+([\d.]+)%\s+of\s+(~?\s*[\d.]+\w+)\s+at\s+(.+?)\s+ETA\s+(.+)"
)

# 부분형: speed/ETA 미출력 라인 — 예: [download]  12.3% of ~ 120.50MiB
_PROGRESS_PARTIAL_RE = re.compile(r"\[download\]\s+([\d.]+)%\s+of\s+(~?\s*[\d.]+\w+)")

# 완료 요약: [download] 100% of 100.00MiB in 00:40
_COMPLETION_RE = re.compile(r"\[download\]\s+([\d.]+)%\s+of\s+([\d.]+\w+)\s+in\s+([\d:]+)")

# 제목 라인: [info] VIDEO_TITLE: Downloading 1 format(s)
_TITLE_RE = re.compile(r"\[info\]\s+(.+?):\s+Downloading\s+\d+\s+format")


def parse_ytdlp_progress(line: str) -> dict | None:
    """yt-dlp --newline 진행률 라인을 파싱한다 (순수 함수).

    반환: {"percent": float, "total_size": str, "speed": str, "eta": str} | None
    진행률 라인이 아니면 None.
    """
    m = _COMPLETION_RE.search(line)
    if m:
        return {
            "percent": float(m.group(1)),
            "total_size": m.group(2),
            "speed": "",
            "eta": "",
        }
    m = _PROGRESS_FULL_RE.search(line)
    if m:
        return {
            "percent": float(m.group(1)),
            "total_size": m.group(2),
            "speed": m.group(3),
            "eta": m.group(4),
        }
    m = _PROGRESS_PARTIAL_RE.search(line)
    if m:
        return {
            "percent": float(m.group(1)),
            "total_size": m.group(2),
            "speed": "",
            "eta": "",
        }
    return None


def extract_ytdlp_title(line: str) -> str | None:
    """yt-dlp가 출력하는 제목 라인에서 제목을 추출한다 (순수 함수).

    [info] VIDEO_TITLE: Downloading 1 format(s) → VIDEO_TITLE
    """
    m = _TITLE_RE.search(line)
    if m:
        return m.group(1).strip()
    return None


def _make_redis_key(url: str) -> str:
    """URL의 해시로 Redis 키를 생성한다 — 특수문자 안전."""
    return f"vod_dl:{hashlib.md5(url.encode()).hexdigest()}"


def _get_redis():
    """Redis 클라이언트를 반환한다 (지연 임포트 — 테스트 격리)."""
    import redis.asyncio as aioredis

    from app.core.config import settings

    return aioredis.from_url(settings.REDIS_URL, decode_responses=True)


async def update_download_progress(
    url: str,
    platform: str,
    title: str = "",
    status: str = "downloading",
    percent: float = 0.0,
    speed: str = "",
    eta: str = "",
    total_size: str = "",
) -> None:
    """다운로드 진행률을 Redis에 저장한다.

    다운로드 중에는 30초 TTL로 하트비트 역할을 하고,
    완료/실패 시에는 10분 TTL로 이력을 남긴 후 자동 소멸한다.
    """
    import time as _time

    payload = {
        "url": url,
        "platform": platform,
        "title": title,
        "status": status,
        "percent": percent,
        "speed": speed,
        "eta": eta,
        "total_size": total_size,
        "updated_at": _time.time(),
    }
    ttl = 30 if status in ("downloading", "merging") else 600
    try:
        client = _get_redis()
        try:
            await client.set(_make_redis_key(url), json.dumps(payload), ex=ttl)
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning(f"[VOD진행률] Redis 저장 실패 (무시): {exc}")


def _get_sync_redis():
    """Redis 동기 클라이언트 (지연 임포트 — 스레드/Celery에서 사용)."""
    import redis as sync_redis

    from app.core.config import settings

    return sync_redis.from_url(settings.REDIS_URL, decode_responses=True)


def update_download_progress_sync(
    url: str,
    platform: str,
    title: str = "",
    status: str = "downloading",
    percent: float = 0.0,
    speed: str = "",
    eta: str = "",
    total_size: str = "",
) -> None:
    """다운로드 진행률을 Redis에 저장한다 (동기 — 스레드/Celery용).

    subprocess stderr를 읽는 스레드나 Celery 워커에서 호출한다.
    async 버전과 동일한 데이터를 저장한다.
    """
    import time as _time

    payload = {
        "url": url,
        "platform": platform,
        "title": title,
        "status": status,
        "percent": percent,
        "speed": speed,
        "eta": eta,
        "total_size": total_size,
        "updated_at": _time.time(),
    }
    ttl = 30 if status in ("downloading", "merging") else 600
    try:
        client = _get_sync_redis()
        try:
            client.set(_make_redis_key(url), json.dumps(payload), ex=ttl)
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"[VOD진행률] Redis 저장 실패(동기, 무시): {exc}")


def touch_download_progress(url: str) -> bool:
    """기존 진행률 키의 TTL을 30초로 연장한다 (하트비트, payload 보존).

    조용한 구간(진행률 라인이 안 나오는 병합/대기 중)에도 키가
    TTL 만료로 사라지지 않게 한다. 키 없으면 False.
    """
    try:
        client = _get_sync_redis()
        try:
            key = _make_redis_key(url)
            payload = client.get(key)
            if payload is None:
                return False
            client.set(key, payload, ex=30)
            return True
        finally:
            client.close()
    except Exception as exc:
        logger.warning(f"[VOD진행률] TTL 연장 실패(무시): {exc}")
        return False


async def get_active_downloads() -> list[dict]:
    """모든 VOD 다운로드 진행 상황을 조회한다 (활성 + 최근 완료/실패).

    Redis 장애 시 빈 목록을 반환한다 (호출부 크래시 방지).
    """
    try:
        client = _get_redis()
        try:
            _, keys = await client.scan(match="vod_dl:*", count=100)
            if not keys:
                return []
            values = await client.mget(keys)
            downloads = []
            for value in values:
                if value:
                    try:
                        downloads.append(json.loads(value))
                    except json.JSONDecodeError:
                        continue
            downloads.sort(key=lambda d: d.get("updated_at", 0), reverse=True)
            return downloads
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning(f"[VOD진행률] Redis 조회 실패: {exc}")
        return []
