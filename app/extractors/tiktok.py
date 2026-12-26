import asyncio
import json
import random
import re
from html import unescape
from typing import Any

import yt_dlp

from app.core.config import settings
from app.core.logger import logger
from app.extractors.base_extractor import BaseExtractor
from app.utils.safe_id import validate_channel_id

FLV_QUALITY_ORDER = ("FULL_HD1", "HD1", "SD2", "SD1")
_WEBCAST_ROOM_INFO = "https://webcast.tiktok.com/webcast/room/info/?aid=1988&room_id={room_id}"
_FLV_URL_RE = re.compile(r"https?://[^\s\"'<>]+\.flv[^\s\"'<>]*")
_ROOM_ID_RE = re.compile(r'["\']roomId["\']\s*:\s*["\']?(\d+)')


class TikTokExtractor(BaseExtractor):
    """
    TikTok Live 스트림 추출기.
    yt-dlp 라이브러리를 활용하여 JSON 메타데이터와 스트림 URL을 획득하며,
    최신 WAF 우회 및 비동기 환경 충돌 방지 로직이 적용되어 있습니다.
    """

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        validated = validate_channel_id("tiktok", channel_id)
        super().__init__(validated, cookies)
        self.channel_id = validated.lstrip("@")
        self.stream_url = None
        self._cached_info = None
        # yt-dlp가 확인한 webcast roomId — info['id']와 동일(2026-09-26 실측).
        self._room_id: str | None = None
        # api-live/user/room이 제공한 메타데이터 캐시 (WAF 우회 — 2026-10-21)
        self._api_live_metadata: dict | None = None

    def _get_cookies_file_path(self) -> str | None:
        if not self.cookies:
            return None
        import os

        from app.core.config import settings

        cookies_dir = settings.DATA_DIR
        os.makedirs(cookies_dir, exist_ok=True)
        cookie_path = os.path.join(cookies_dir, "tiktok_cookies.txt")
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for name, value in self.cookies.items():
                f.write(f".tiktok.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}\n")
        return cookie_path

    async def _extract_with_ytdlp(self) -> dict:
        def extract() -> dict:
            # 틱톡 봇 차단을 우회하고 HLS 404 에러를 피하기 위한 최신 옵션
            ydl_opts = {
                "quiet": True,
                "simulate": True,
                "no_warnings": True,
                "extract_flat": False,
                "format": "best[ext=flv]/best",  # HLS 오류 우회를 위해 FLV 포맷 강제 우선 적용
                "http_headers": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            }

            # 틱톡 전용 또는 글로벌 프록시 적용
            proxy_url = settings.TIKTOK_PROXY or settings.GLOBAL_PROXY
            if proxy_url:
                ydl_opts["proxy"] = proxy_url

            cookie_file = self._get_cookies_file_path()
            if cookie_file:
                ydl_opts["cookiefile"] = cookie_file

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                try:
                    return ydl.extract_info(
                        f"https://www.tiktok.com/@{self.channel_id}/live", download=False
                    )
                except Exception as e:
                    logger.debug(f"[TikTok] yt-dlp 추출 실패 ({self.channel_id}): {e}")
                    return None

        return await asyncio.to_thread(extract)

    async def recovery_metadata(self) -> dict[str, Any]:
        """룸 조회 실패를 종료로 해석하지 않는다."""
        live = await self._api_live_user_room()
        if live is False:
            return {"status": "CLOSE", "confirmed_end": True}
        return await self.get_metadata() if live else {}

    async def is_live(self) -> bool:
        # 주 감지 경로: api-live/user/room (WAF 영향 없음 — 2026-10-21 실측).
        # SlardarWAF가 HTML 스크레이핑을 차단하므로 API를 최우선으로 한다.
        api_result = await self._api_live_user_room()
        if api_result is not None:
            return api_result

        # 폴백 체인: HTML 스크레이핑 → yt-dlp (WAF 완화·API 변경 시 대비)
        result = await self._quick_html_check()
        if result is not None:
            return result
        return await self._ytdlp_live_fallback()

    async def _api_live_user_room(self) -> bool | None:
        """api-live/user/room API로 라이브 감지 + roomId 확보 (주 감지 경로).

        TikTok이 www.tiktok.com/@*/live 페이지에 SlardarWAF를 배포해 HTML
        스크레이핑이 차단됐다 (2026-10-21 실측). 이 API 엔드포인트는
        WAF 영향 없이 username만으로 JSON 응답을 반환한다:
            data.user.status  — 2=라이브, 그 외=종료
            data.user.roomId  — webcast room/info에 쓰이는 식별자
            data.liveRoom.title — 라이브 제목

        실패 시 None을 반환해 HTML/yt-dlp 폴백 체인에 위임한다.
        """
        url = (
            f"https://www.tiktok.com/api-live/user/room"
            f"?aid=1988&app_name=tiktok_web&device_platform=web_pc"
            f"&app_language=ko-KR&browser_language=ko&region=KR"
            f"&user_is_login=false&uniqueId={self.channel_id}"
            f"&sourceType=54&staleTime=600000"
        )
        headers = self.headers.copy()
        headers["Referer"] = "https://www.tiktok.com/"
        proxy_url = settings.TIKTOK_PROXY or settings.GLOBAL_PROXY or None
        try:
            body = await self._fetch_text(url, headers=headers, timeout=10, proxy=proxy_url)
            if not body:
                return None
            data = json.loads(body)
            if data.get("statusCode") != 0:
                return None
            user = data.get("data", {}).get("user", {})
            status = user.get("status")
            if type(status) is not int or status not in (2, 4):
                return None

            room_id = str(user.get("roomId") or "")
            if status == 2 and not room_id:
                return None
            if status == 2 and room_id:
                self._room_id = room_id
                # 메타데이터 캐시 — get_metadata에서 yt-dlp 재호출 방지
                live_room = data.get("data", {}).get("liveRoom", {})
                self._api_live_metadata = {
                    "title": live_room.get("title") or f"{self.channel_id} TikTok Live",
                    "nickname": user.get("nickname") or self.channel_id,
                }
                return True
            return False
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
        except Exception as e:
            logger.warning(f"[TikTok] api-live/user/room 조회 실패 ({e})")
            return None

    async def _quick_html_check(self) -> bool | None:
        play_url = f"https://www.tiktok.com/@{self.channel_id}/live"
        headers = self.headers.copy()
        user_agents = [
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (iPad; CPU OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (Linux; Android 13; SM-S908B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/112.0.0.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Linux; Android 13; Pixel 7 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/112.0.0.0 Mobile Safari/537.36",
        ]
        headers["User-Agent"] = random.choice(user_agents)
        headers["Accept"] = (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8"
        )
        headers["Accept-Language"] = "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"
        cookie_str = self.get_cookie_string()
        if cookie_str:
            headers["Cookie"] = cookie_str
        proxy_url = settings.TIKTOK_PROXY or settings.GLOBAL_PROXY or None
        try:
            html = await self._fetch_text(play_url, headers=headers, timeout=10, proxy=proxy_url)
            if html:
                room_match = _ROOM_ID_RE.search(html)
                if room_match:
                    self._room_id = room_match.group(1)
                return self._parse_html_live_status(html)
        except Exception as e:
            logger.warning(f"[TikTok] 초경량 HTML 조회 실패 ({e})")
        return None

    def _parse_html_live_status(self, html: str) -> bool | None:
        """HTML에서 라이브 여부를 판정한다. 근거가 없으면 None(yt-dlp 폴백에 위임).

        판정 근거(2026-09-26 실측):
        - webcast room status: 2=라이브, 4=종료 — 구버전은 4를 라이브로 오판했다.
        - roomId가 심어진 페이지는 라이브 페이지다.
        - 마커가 전혀 없으면 단정하지 않는다 — 페이지 구조는 시시각각 바뀌므로
          '근거 부재'를 '오프라인'으로 번역하면 라이브를 놓친다.
        """
        status_match = re.search(r'["\']status["\']\s*:\s*(\d+)', html)
        if status_match:
            return status_match.group(1) == "2"
        room_id_match = _ROOM_ID_RE.search(html)
        if room_id_match and room_id_match.group(1) not in ("", "0"):
            return True
        return None

    async def _ytdlp_live_fallback(self) -> bool:
        self._cached_info = await self._extract_with_ytdlp()
        if self._cached_info and self._cached_info.get("is_live"):
            self.stream_url = self._cached_info.get("url")
            # yt-dlp의 TikTok live id는 webcast roomId와 동일하다(2026-09-26 실측).
            self._room_id = str(self._cached_info.get("id") or "")
            return True
        return False

    async def get_metadata(self) -> dict[str, Any]:
        # api-live/user/room 캐시 우선 (WAF 우회 — 2026-10-21)
        # is_live()에서 이미 API로 확인한 경우 yt-dlp 재호출을 생략한다.
        if self._api_live_metadata:
            meta = self._api_live_metadata
            self._api_live_metadata = None
            return {
                "status": "OPEN",
                "title": meta.get("title", f"{self.channel_id} TikTok Live"),
                "channel_name": meta.get("nickname", self.channel_id),
                "nickname": meta.get("nickname", self.channel_id),
                "broadcast_id": self._room_id,
                "stream_url": f"https://www.tiktok.com/@{self.channel_id}/live",
                "viewer_count": 0,
            }

        info = self._cached_info or await self._extract_with_ytdlp()
        self._cached_info = None
        if not info or not info.get("is_live"):
            return {"status": "CLOSE", "channel_name": self.channel_id}

        self.stream_url = info.get("url")

        return {
            "status": "OPEN",
            "title": info.get("title", f"{self.channel_id} TikTok Live"),
            "channel_name": info.get("uploader") or self.channel_id,
            "nickname": info.get("uploader", self.channel_id),
            "broadcast_id": info.get("id"),
            "stream_url": self.stream_url,
            "thumbnail_url": info.get("thumbnail", ""),
            "viewer_count": info.get("view_count", 0),
        }

    async def get_channel_info(self) -> dict[str, Any]:
        info = await self._extract_with_ytdlp()
        if info:
            return {
                "channel_name": info.get("uploader") or self.channel_id,
                "nickname": info.get("uploader", self.channel_id),
            }
        return {"channel_name": self.channel_id}

    def get_streamlink_args(self) -> list:
        args = ["--no-playlist", "--socket-timeout", "15", "--retries", "10"]

        # 틱톡 전용 또는 글로벌 프록시 적용
        proxy_url = settings.TIKTOK_PROXY or settings.GLOBAL_PROXY
        if proxy_url:
            args.extend(["--proxy", proxy_url])

        cookie_file = self._get_cookies_file_path()
        if cookie_file:
            args.extend(["--cookies", cookie_file])
        return args

    async def get_download_url(self) -> str | None:
        """라이브 스트림 URL을 반환합니다 (비동기 환경 대응)."""
        if self.stream_url:
            return self.stream_url

        try:
            meta = await self.get_metadata()
            return meta.get("stream_url", None)
        except Exception as e:
            logger.debug(f"[TikTok] download_url 추출 실패: {e}")
            return None

    def _parse_flv_candidates(self, stream_url: dict) -> list[str]:
        """sdk stream_data(화질 내림차순) → 레거시 flv_pull_url → hls 순으로 중복 제거 후보화."""
        candidates: list[str] = []

        sdk_pull = stream_url.get("live_core_sdk_data", {}).get("pull_data", {})
        sdk_stream = sdk_pull.get("stream_data")
        if sdk_stream:
            try:
                sdk_data = json.loads(sdk_stream).get("data", {})
                qualities = sdk_pull.get("options", {}).get("qualities", [])
                level_map = {q.get("sdk_key"): q.get("level", -1) for q in qualities}
                for key in sorted(sdk_data, key=lambda k: level_map.get(k, -1), reverse=True):
                    flv = (sdk_data.get(key) or {}).get("main", {}).get("flv")
                    if flv and flv not in candidates:
                        candidates.append(flv)
            except (ValueError, AttributeError) as e:
                logger.debug(f"[TikTok] sdk stream_data 파싱 실패: {e}")

        for quality_key in FLV_QUALITY_ORDER:
            url = (stream_url.get("flv_pull_url") or {}).get(quality_key)
            if url and url not in candidates:
                candidates.append(url)

        hls = stream_url.get("hls_pull_url")
        if hls and hls not in candidates:
            candidates.append(hls)
        return candidates

    def _flv_urls_from_html(self, page_html: str) -> list[str]:
        """WAF/API 실패 시 라이브 페이지에서 .flv URL 직접 추출(_or4/_sd 변형 우선)."""
        found: list[str] = []
        for raw in _FLV_URL_RE.findall(page_html):
            url = unescape(raw.rstrip("\\"))
            if url not in found:
                found.append(url)
        preferred = [u for u in found if "_or4" in u or "_sd" in u]
        return preferred + [u for u in found if u not in preferred]

    async def _fetch_webcast_room_info(self, room_id: str) -> dict | None:
        """webcast room/info 조회. 실패/WAF(4003110) 시 None (호출부가 HTML 폴백으로 전환)."""
        body = await self._fetch_text(
            _WEBCAST_ROOM_INFO.format(room_id=room_id),
            headers=self.headers,
            timeout=10,
            proxy=settings.TIKTOK_PROXY or settings.GLOBAL_PROXY or None,
        )
        if not body:
            return None
        try:
            info = json.loads(body)
        except ValueError:
            return None
        if info.get("status_code") == 4003110:
            return None
        return info

    async def get_flv_stream_urls(self) -> list[str]:
        """라이브 roomId → webcast room/info → FLV 후보. 모든 예외는 [] (yt-dlp 강등)."""
        try:
            # 1순위: is_live 단계에서 yt-dlp가 확인한 roomId
            room_id = self._room_id
            page_html = ""

            if not room_id:
                live_url = f"https://www.tiktok.com/@{self.channel_id}/live"
                headers = self.headers.copy()
                headers["User-Agent"] = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
                page_html = await self._fetch_text(
                    live_url,
                    headers=headers,
                    timeout=10,
                    proxy=settings.TIKTOK_PROXY or settings.GLOBAL_PROXY or None,
                )
                if not page_html:
                    return []

                room_match = _ROOM_ID_RE.search(page_html)
                if not room_match:
                    return []

                room_id = room_match.group(1)

            info = await self._fetch_webcast_room_info(room_id)
            if info is None:
                return self._flv_urls_from_html(page_html) if page_html else []

            room_data = info.get("data") or {}
            returned = room_data.get("id_str") or room_data.get("id")
            if returned and str(returned) != str(room_id):
                return []
            if str(room_data.get("status", "2")) != "2":
                return []
            urls = self._parse_flv_candidates(room_data.get("stream_url") or {})
            return urls or self._flv_urls_from_html(page_html)
        except Exception as e:
            logger.warning(f"[TikTok] FLV 후보 조회 실패 ({self.channel_id}): {e}")
            return []
