from typing import Any

from app.core.logger import logger
from app.extractors.base_extractor import BaseExtractor, ProbeError
from app.utils.safe_id import validate_channel_id


class ChzzkExtractor(BaseExtractor):
    """
    치지직 1.1.5b ~ 2508d의 안정적 라이브 채널 검사 API (LiveStatus)를 활용
    """

    BASE_API_URL = "https://api.chzzk.naver.com/polling/v3/channels/{}/live-status"

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        validated = validate_channel_id("chzzk", channel_id)
        super().__init__(validated, cookies)
        self.channel_id = validated

    async def probe_live(self) -> dict[str, Any]:
        """감시 한 회의 확인된 상태와 시작 정보를 함께 반환한다."""
        data = await self._fetch_json(self.BASE_API_URL.format(self.channel_id), strict=True)
        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, dict) or content.get("status") not in ("OPEN", "CLOSE"):
            raise ProbeError()
        if content["status"] == "CLOSE":
            return {"status": "CLOSE", "confirmed_end": True}
        return await self._parse_live_status(data)

    async def get_metadata(self) -> dict[str, Any]:
        url = self.BASE_API_URL.format(self.channel_id)
        try:
            data = await self._fetch_json(url, method="GET", timeout=10)
            if not data:
                return {"status": "CLOSE", "channel_name": self.channel_id}
            return await self._parse_live_status(data)
        except Exception as e:
            logger.error(f"Chzzk API 통신 실패: {str(e)}")
        return {"status": "CLOSE", "channel_name": self.channel_id}

    async def _parse_live_status(self, data: dict) -> dict[str, Any]:
        content = data.get("content", {})
        if not content:
            return {"status": "CLOSE"}
        channel_name = await self._resolve_live_channel_name()
        return {
            "title": content.get("liveTitle", "제목 없음"),
            "channel_name": channel_name,
            "category": content.get("liveCategoryValue", ""),
            "broadcast_id": content.get("liveId") or content.get("openDate"),
            "confirmed_end": content.get("status") == "CLOSE",
            "status": content.get("status", "CLOSE"),
            "thumbnail": content.get("liveImageUrl", ""),
            "stream_url": f"https://chzzk.naver.com/live/{self.channel_id}",
        }

    async def _resolve_live_channel_name(self) -> str:
        try:
            info = await self.get_channel_info()
            return info.get("channel_name", self.channel_id)
        except Exception:
            return self.channel_id

    async def get_channel_info(self) -> dict[str, Any]:
        """치지직 채널 고유 정보(닉네임 등) 조회"""
        url = f"https://api.chzzk.naver.com/service/v1/channels/{self.channel_id}"
        try:
            data = await self._fetch_json(url, method="GET", timeout=10)
            if data:
                content = data.get("content", {})
                if content:
                    return {
                        "channel_name": content.get("channelName", self.channel_id),
                        "thumbnail": content.get("channelImageUrl", ""),
                    }
        except Exception as e:
            logger.error(f"Chzzk Channel API 통신 실패: {str(e)}")

        return {"channel_name": self.channel_id}

    async def is_live(self) -> bool:
        meta = await self.get_metadata()
        return meta.get("status") == "OPEN"

    def get_streamlink_args(self) -> list:
        """기존 2508d와 동일하게 FFmpeg Copy를 유도하는 커맨드 라인 인자 반환"""
        # streamlink --ffmpeg-copyts --ffmpeg-ffmpeg [경로] https://chzzk.naver.com/live/xxx best -o [경로]
        args = [
            "--stream-segment-timeout",
            "15",
            "--stream-segment-attempts",
            "12",
            "--hls-live-restart",
        ]
        cookie_str = self.get_cookie_string()
        if cookie_str:
            args.extend(["--http-header", f"Cookie={cookie_str}"])
        return args
