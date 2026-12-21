import re
from typing import Any

from app.core.logger import logger
from app.extractors.base_extractor import BaseExtractor
from app.utils.safe_id import validate_channel_id, validate_clean_id


class SoopExtractor(BaseExtractor):
    """
    숲(SOOP) FHD 자동 녹화를 위한 모듈.
    URL 입력을 자동으로 분석하여 LIVE와 VOD를 식별합니다.
    일반적인 m3u8 방식 외에, soop-streamer-alert처럼 웹소켓 및 chunk 다운로드 병합 방식을
    옵셔널하게 선택할 수 있도록 구현.
    """

    BASE_API_URL = "https://live.sooplive.co.kr/afreeca/player_live_api.php"

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        # SOOP은 URL 또는 clean ID 양쪽 입력을 받으므로 URL-permissive validator 적용.
        # 파라미터명은 전 extractor 공통 인터페이스(channel_id=)와 정합해야 한다 —
        # recordings.py/scheduler.py의 extractor_class(channel_id=...) 팩토리 호출이
        # kwarg 불일치로 TypeError(500)를 일으킨 것이 Task 8 실측에서 발견됨(D-2).
        validated = validate_channel_id("soop", channel_id)
        super().__init__(validated, cookies)
        self.channel_id_or_url = validated
        # 마지막 get_metadata 결과 — 스케줄러가 ADULT_GATE 등 특수 상태를 판독한다
        self.last_metadata: dict[str, Any] = {}

        # 1. 입력받은 문자열이 URL인지 ID인지 판단하여 분류합니다.
        self.stream_type, self.clean_id = self._parse_target(channel_id)

        # 2. 파싱 후 추출된 clean_id를 strict regex로 재검증 (URL segment만 허용)
        self.channel_id = validate_clean_id("soop", self.clean_id)

    def _parse_target(self, target: str) -> tuple[str, str]:
        """주소 또는 ID를 분석하여 (타입, 순수ID)를 반환합니다."""

        # VOD 패턴 검사 (예: vod.sooplive.com/player/12345, /vods/12345)
        vod_match = re.search(
            r"(?:vod\.sooplive\.(?:co\.kr|com)/player/|/vods?/|/vod/)(\d+)", target
        )
        if vod_match:
            return "VOD", vod_match.group(1)

        # Live 패턴 검사 (예: play.sooplive.co.kr/bjid, station/bjid)
        live_match = re.search(
            r"(?:ch\.sooplive\.(?:co\.kr|com)/|play\.sooplive\.(?:co\.kr|com)/|sooplive\.(?:co\.kr|com)/|station/)(\w+)",
            target,
        )
        if live_match:
            return "LIVE", live_match.group(1)

        # URL 형태가 아닌 단순 문자열일 경우 기본적으로 LIVE ID로 간주합니다.
        if not target.startswith("http"):
            return "LIVE", target

        return "UNKNOWN", target

    async def get_metadata(self) -> dict[str, Any]:
        if self.stream_type == "VOD":
            return {
                "title": f"VOD 영상 ({self.clean_id})",
                "channel_name": self.clean_id,
                "category": "VOD",
                "status": "VOD",
                "stream_url": f"https://vod.sooplive.co.kr/player/{self.clean_id}",
            }

        metadata = await self._fetch_api_metadata()
        if metadata and metadata["status"] != "CLOSE":
            return metadata
        fallback = await self._fetch_html_metadata()
        if fallback["status"] == "CLOSE" and metadata is None:
            return {"status": "ERROR"}
        return fallback

    async def recovery_metadata(self) -> dict[str, Any]:
        """HTML 파싱 실패가 아닌 API의 종료 판정만 신뢰한다."""
        result = await self._fetch_api_metadata()
        if result and result.get("status") == "CLOSE":
            return {"status": "CLOSE", "confirmed_end": True}
        return result or {}

    async def _fetch_api_metadata(self) -> dict[str, Any] | None:
        url = self.BASE_API_URL
        try:
            req_headers = self.headers.copy()
            req_headers.update(
                {
                    "Origin": "https://play.sooplive.co.kr",
                    "Referer": "https://play.sooplive.co.kr/",
                    "Content-Type": "application/x-www-form-urlencoded",
                }
            )
            cookie_str = self.get_cookie_string()
            if cookie_str:
                # 19+ 방송은 로그인(성인 인증) 쿠키 없이 RESULT=-6으로 숨겨진다
                req_headers["Cookie"] = cookie_str
            payload = f"bid={self.channel_id}&bno=&type=live&player_type=html5"
            data = await self._fetch_json(
                url, method="POST", headers=req_headers, data=payload, timeout=10
            )

            if data and data.get("CHANNEL"):
                channel = data["CHANNEL"]
                if channel.get("RESULT") == 1:
                    return {
                        "title": channel.get("TITLE", "제목 없음"),
                        "channel_name": channel.get("BJNICK", self.channel_id),
                        "category": channel.get("CATE", ""),
                        "broadcast_id": channel.get("BNO"),
                        "status": "OPEN",
                        "stream_url": f"https://play.sooplive.co.kr/{self.channel_id}",
                    }
                if channel.get("RESULT") == -6:
                    # 19+ 성인 게이트 — 로그인(성인 인증) 쿠키 없이는 방송이
                    # RESULT=-6으로 숨겨진다(2026-11-17 실측: 19+ 프로브 채널
                    # 쿠키 없이 -6, 있고 1). HTML 폴백도 게이트 페이지라
                    # 판별 불가 — API 판정을 그대로 노출한다.
                    return {"status": "ADULT_GATE"}
                if channel.get("RESULT") == 0:
                    return {"status": "CLOSE"}
            else:
                logger.warning(f"[SOOP] API 응답 비정상 ({self.channel_id}) - HTML 폴백")
        except Exception as e:
            logger.error(f"[SOOP] API 통신 실패: {e} - HTML 폴백")
        return None

    async def _fetch_html_metadata(self) -> dict[str, Any]:
        try:
            play_url = f"https://play.sooplive.co.kr/{self.channel_id}"
            html_headers = self.headers.copy()
            html_headers.update(
                {"Origin": "https://play.sooplive.co.kr", "Referer": "https://play.sooplive.co.kr/"}
            )
            html_cookie = self.get_cookie_string()
            if html_cookie:
                html_headers["Cookie"] = html_cookie
            html = await self._fetch_text(play_url, headers=html_headers, timeout=10)
            if not html:
                logger.warning(f"[SOOP] HTML 폴백 응답 없음 ({self.channel_id})")
                return {"status": "ERROR"}

            broad_no_match = re.search(
                r'(?:var\s+szBroadNo\s*=\s*|broad_no\s*[:=]\s*)["\']?(\d+)["\']?', html
            )
            if not broad_no_match:
                logger.info(f"[SOOP] HTML 폴백 broad_no 미검출 ({self.channel_id})")
                return {"status": "CLOSE"}

            logger.info(f"[SOOP] HTML 폴백 broad_no={broad_no_match.group(1)} ({self.channel_id})")
            nick_match = re.search(r'(?:var\s+szBjNick\s*=\s*)["\']?([^"\'\r\n;]+)["\']?', html)
            bj_nick = nick_match.group(1) if nick_match else self.channel_id

            title_match = re.search(
                r'<meta\s+property=["\']og:title["\']\s+content=["\']([^"\']+)["\']', html
            )
            title = "제목 없음"
            if title_match:
                raw = title_match.group(1)
                title = raw.split(" - ", 1)[-1] if " - " in raw else raw

            return {
                "title": title,
                "channel_name": bj_nick,
                "category": "",
                "status": "OPEN",
                "stream_url": play_url,
            }
        except Exception as e:
            logger.error(f"[SOOP] HTML 스크레이핑 폴백 실패: {e}")
            return {"status": "ERROR"}

    async def get_channel_info(self) -> dict[str, Any]:
        if self.stream_type == "VOD":
            return {"channel_name": self.channel_id}

        result = await self._fetch_api_channel_name()
        if result:
            return result

        result = await self._scrape_channel_name_from_html()
        if result:
            return result

        return {"channel_name": self.channel_id}

    async def _fetch_api_channel_name(self) -> dict[str, Any] | None:
        url = self.BASE_API_URL
        try:
            req_headers = self.headers.copy()
            req_headers.update(
                {
                    "Origin": "https://play.sooplive.co.kr",
                    "Referer": "https://play.sooplive.co.kr/",
                    "Content-Type": "application/x-www-form-urlencoded",
                }
            )
            cookie_str = self.get_cookie_string()
            if cookie_str:
                req_headers["Cookie"] = cookie_str
            payload = f"bid={self.channel_id}&bno=&type=live&player_type=html5"
            data = await self._fetch_json(
                url, method="POST", headers=req_headers, data=payload, timeout=10
            )
            if data and data.get("CHANNEL"):
                return {"channel_name": data["CHANNEL"].get("BJNICK", self.channel_id)}
        except Exception as e:
            logger.warning(f"[SOOP] API 통신 실패 (채널조회): {e} - HTML 폴백")
        return None

    async def _scrape_channel_name_from_html(self) -> dict[str, Any] | None:
        try:
            play_url = f"https://play.sooplive.co.kr/{self.channel_id}"
            html = await self._fetch_text(play_url, timeout=10)
            if html:
                nick_match = re.search(r'(?:var\s+szBjNick\s*=\s*)["\']?([^"\'\r\n;]+)["\']?', html)
                if nick_match:
                    return {"channel_name": nick_match.group(1)}
        except Exception as e:
            logger.error(f"[SOOP] HTML 닉네임 파싱 실패: {e}")
        return None

    async def is_live(self) -> bool:
        meta = await self.get_metadata()
        self.last_metadata = meta or {}  # 스케줄러가 ADULT_GATE 등 특수 상태를 판독

        # VOD 타입인 경우 생방송이 아니므로 False를 반환하여 메인 로직에서 VOD 다운로드로 넘어가게 유도
        if meta.get("status") == "VOD":
            return False

        if meta.get("status") == "ERROR":
            # API 일시 오류 시: 이미 녹화가 진행 중이면 True(세션 보존), 아니면 False(새 녹화 시도 안 함)
            from app.services.recorder import RecorderManager

            recorder = RecorderManager.get_instance(self.channel_id)
            if recorder.is_recording:
                logger.warning(
                    f"[{self.channel_id}] API 오류이나 녹화 중이므로 라이브 상태를 보존합니다."
                )
                return True
            logger.warning(
                f"[{self.channel_id}] API 오류. 녹화 중이 아니므로 라이브 판단을 보류합니다."
            )
            return False
        return meta.get("status") == "OPEN"

    def get_streamlink_args(self) -> list:
        """
        SOOP 녹화용 Streamlink 인자.
        Streamlink soop 플러그인의 title-change 이슈(GitHub #6703) 대응으로
        --hls-live-reload, --retry-open 플래그를 포함하여 즉시 종료를 방지합니다.
        """
        args = [
            "--stream-segment-timeout",
            "30",
            "--stream-timeout",
            "120",
            "--retry-streams",
            "15",
            "--retry-open",
            "5",
            "--hls-live-restart",
            "--hls-segment-stream-data",
            "--http-header",
            "Origin=https://play.sooplive.co.kr",
            "--http-header",
            "Referer=https://play.sooplive.co.kr/",
        ]
        cookie_str = self.get_cookie_string()
        if cookie_str:
            args.extend(["--http-header", f"Cookie={cookie_str}"])

        # 수동 녹화 등으로 주입된 일회성 비밀번호 처리
        stream_pw = getattr(self, "stream_password", None)
        if stream_pw:
            args.extend(["--soop-stream-password", stream_pw])

        return args
