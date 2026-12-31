from __future__ import annotations

import asyncio
import time as _time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import aiohttp

from app.core.config import settings
from app.core.logger import logger

if TYPE_CHECKING:
    pass

_global_session: aiohttp.ClientSession | None = None
_session_lock = asyncio.Lock()


class ProbeError(Exception):
    """방송 미진행과 구분할 조회 오류. 주소·응답 원문은 포함하지 않는다."""

    def __init__(self, message: str = "방송 정보 확인 실패", retry_after: float = 0):
        super().__init__(message)
        self.retry_after = retry_after


def _retry_seconds(value: str | None) -> float:
    """Retry-After의 초 또는 HTTP 날짜를 남은 초로 변환한다."""
    value = (value or "").strip()
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        return max(0, when.timestamp() - _time.time()) if when.tzinfo else 0
    except (ValueError, OverflowError, OSError):
        return 0


async def get_shared_session() -> aiohttp.ClientSession:
    global _global_session
    async with _session_lock:
        if _global_session is None or _global_session.closed:
            connector = aiohttp.TCPConnector(limit=50, keepalive_timeout=60)
            _global_session = aiohttp.ClientSession(connector=connector)
    return _global_session


# ─── TTL Metadata Cache ──────────────────────────────────────────────────────

_META_CACHE: dict[str, dict] = {}
LIVE_TTL = 20  # 라이브 상태 메타 TTL (초)
OFFLINE_TTL = 90  # 오프라인 메타 TTL (초)


class MetadataCache:
    """TTL 기반 메타데이터 캐시. extractor.get_metadata() 등의 API 호출을 캐싱한다."""

    @staticmethod
    def _key(extractor: BaseExtractor, suffix: str) -> str:
        return f"{extractor.__class__.__name__}:{extractor.channel_id}:{suffix}"

    @staticmethod
    def invalidate(extractor: BaseExtractor) -> None:
        """특정 extractor의 모든 캐시를 무효화."""
        prefix = MetadataCache._key(extractor, "")
        for k in list(_META_CACHE.keys()):
            if k.startswith(prefix):
                _META_CACHE.pop(k, None)

    @staticmethod
    async def get_or_refresh(
        extractor: BaseExtractor,
        suffix: str,
        fetcher: Callable[[], Awaitable],
        *,
        is_live: bool = False,
        ttl_override: int | None = None,
    ) -> Any:
        """캐시 조회, 없거나 TTL 만료 시 fetcher 호출.
        is_live=True → LIVE_TTL, False → OFFLINE_TTL
        ttl_override가 있으면 우선 적용.
        """
        key = MetadataCache._key(extractor, suffix)
        now = _time.time()
        ttl = ttl_override if ttl_override is not None else (LIVE_TTL if is_live else OFFLINE_TTL)

        entry = _META_CACHE.get(key)
        if entry and (now - entry["ts"] < ttl):
            return entry["data"]

        try:
            data = await fetcher()
            _META_CACHE[key] = {"data": data, "ts": now}
            return data
        except Exception as e:
            logger.error(f"MetadataCache fetch error [{key}]: {e}")
            return entry["data"] if entry else None


class BaseExtractor(ABC):
    """
    모든 스트리밍 플랫폼(치지직, 소프, 유튜브, 트위치 등) 추출을 위한 기본 추상 클래스
    SRP 원칙: 각 플랫폼의 메타데이터 조회, 생방송 상태 판별 기능만 담당함 (실제 녹화는 Recorder 서비스가 담당)
    """

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        self.channel_id = channel_id
        self.cookies = cookies or {}
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
        }

    @abstractmethod
    async def is_live(self) -> bool:
        """현재 생방송 진행 여부를 반환 (빠른 폴링용 API 호출 권장)"""
        pass

    @abstractmethod
    async def get_metadata(self) -> dict[str, Any]:
        """
        방송 메타데이터 반환
        Expected keys: 'title', 'channel_name', 'start_time', 'thumbnail_url', 'stream_url'
        """
        pass

    @abstractmethod
    async def get_channel_info(self) -> dict[str, Any]:
        """
        방송/생방송 여부와 무관하게 해당 채널(스트리머)의 고유 정보(예: 닉네임) 반환
        Expected keys: 'channel_name'
        """
        pass

    @abstractmethod
    def get_streamlink_args(self) -> list:
        """
        각 Extract 클래스 특성에 따른 Streamlink 혹은 yt-dlp, wget 등의 프로세스를 위한 인수를 정의
        """
        pass

    def get_cookie_string(self) -> str:
        """딕셔너리 형태의 쿠키를 Cookie 문자열 헤더용으로 반환"""
        if not self.cookies:
            return ""
        return "; ".join([f"{k}={v}" for k, v in self.cookies.items()])

    async def _fetch_json(
        self,
        url: str,
        method: str = "GET",
        headers: dict = None,
        data=None,
        json_body=None,
        timeout: int = 10,
        proxy: str | None = None,
        *,
        strict: bool = False,
    ) -> dict:
        """
        공통 HTTP JSON 요청 유틸리티. 전역 세션을 재사용하여 오버헤드를 낮추고, Request Timeout을 제한합니다.
        """
        req_headers = headers or self.headers.copy()
        client_timeout = aiohttp.ClientTimeout(total=timeout)

        # 명시적 프록시가 없으면 글로벌 프록시 사용
        target_proxy = proxy or settings.GLOBAL_PROXY or None

        try:
            session = await get_shared_session()
            request_kwargs = {"headers": req_headers, "timeout": client_timeout}
            if data is not None:
                request_kwargs["data"] = data
            if json_body is not None:
                request_kwargs["json"] = json_body
            if target_proxy:
                request_kwargs["proxy"] = target_proxy

            async with session.request(method.upper(), url, **request_kwargs) as response:
                if response.status == 200:
                    return await response.json(content_type=None)
                if strict:
                    if response.status == 429:
                        raise ProbeError(
                            "요청 제한", _retry_seconds(response.headers.get("Retry-After"))
                        )
                    raise ProbeError()
                logger.warning(f"HTTP {response.status} from {url}")
        except ProbeError:
            raise
        except TimeoutError:
            if strict:
                raise ProbeError("응답 시간 초과") from None
            logger.warning(f"HTTP 통신 타임아웃 ({url}) - {timeout}초 초과, 폴백 적용")
        except Exception as e:
            if strict:
                raise ProbeError() from None
            logger.error(f"HTTP 통신 실패 ({url}): {e}")
        return {}

    async def _fetch_text(
        self,
        url: str,
        method: str = "GET",
        headers: dict = None,
        data=None,
        timeout: int = 10,
        proxy: str | None = None,
    ) -> str:
        req_headers = headers or self.headers.copy()
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        target_proxy = proxy or settings.GLOBAL_PROXY or None

        try:
            session = await get_shared_session()
            request_kwargs = {"headers": req_headers, "timeout": client_timeout}
            if data is not None:
                request_kwargs["data"] = data
            if target_proxy:
                request_kwargs["proxy"] = target_proxy

            async with session.request(method.upper(), url, **request_kwargs) as response:
                if response.status == 200:
                    return await response.text()
                logger.warning(f"HTTP {response.status} from {url}")
        except TimeoutError:
            logger.warning(f"HTTP 통신 타임아웃 ({url}) - {timeout}초 초과, 폴백 적용")
        except Exception as e:
            logger.error(f"HTTP 통신 실패 ({url}): {e}")
        return ""
