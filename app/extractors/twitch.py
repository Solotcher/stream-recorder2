from typing import Any

import aiohttp

from app.core.logger import logger
from app.extractors.base_extractor import BaseExtractor
from app.utils.safe_id import validate_channel_id


def _parse_twitch_gql_response(data: dict, channel_id: str) -> dict:
    user_data = data.get("data", {}).get("user")
    if (
        user_data
        and "stream" in user_data
        and user_data["stream"] is None
        and not data.get("errors")
    ):
        return {"status": "CLOSE", "confirmed_end": True}
    if not user_data or not user_data.get("stream"):
        return {"status": "CLOSE"}
    stream_info = user_data["stream"]
    game_data = stream_info.get("game") or {}
    return {
        "title": stream_info.get("title", "제목 없음"),
        "channel_name": channel_id,
        "category": game_data.get("name", ""),
        "status": "OPEN",
        "start_time": stream_info.get("createdAt"),
        "stream_url": f"https://twitch.tv/{channel_id}",
    }


class TwitchExtractor(BaseExtractor):
    """
    무거운 Streamlink를 계속 폴링하지 않도록 Twitch의 자체 GQL 또는 HTTP API를 가볍게 체크하는 클래스.
    """

    # Twitch GQL endpoint for fast status check
    GQL_URL = "https://gql.twitch.tv/gql"
    CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # Twitch Web Common Client ID

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        validated = validate_channel_id("twitch", channel_id)
        super().__init__(validated, cookies)
        self.channel_id = validated
        self.headers.update({"Client-ID": self.CLIENT_ID})

    async def get_metadata(self) -> dict[str, Any]:
        query = {
            "query": """
            query($login: String!) {
                user(login: $login) { stream { id title type viewersCount createdAt game { name } } }
            }
            """,
            "variables": {"login": self.channel_id},
        }
        try:
            async with (
                aiohttp.ClientSession(headers=self.headers) as session,
                session.post(self.GQL_URL, json=query, timeout=10) as response,
            ):
                if response.status != 200:
                    logger.warning(f"Twitch GQL 에러 ({response.status}): {self.channel_id}")
                    return {"status": "CLOSE", "channel_name": self.channel_id}
                data = await response.json()
                return _parse_twitch_gql_response(data, self.channel_id)
        except Exception as e:
            logger.error(f"Twitch 통신 실패: {e}")
        return {"status": "CLOSE", "channel_name": self.channel_id}

    async def get_channel_info(self) -> dict[str, Any]:
        """트위치 GQL을 통해 라이브여부와 상관없이 스트리머 공식 명칭(displayName) 조회"""
        query = {
            "query": """
            query($login: String!) {
                user(login: $login) {
                    displayName
                }
            }
            """,
            "variables": {"login": self.channel_id},
        }
        try:
            async with (
                aiohttp.ClientSession(headers=self.headers) as session,
                session.post(self.GQL_URL, json=query, timeout=10) as response,
            ):
                if response.status == 200:
                    data = await response.json()
                    user_data = data.get("data", {}).get("user")
                    if user_data:
                        return {"channel_name": user_data.get("displayName", self.channel_id)}
        except Exception as e:
            logger.error(f"Twitch GQL 통신 실패 (채널조회): {str(e)}")

        return {"channel_name": self.channel_id}

    async def is_live(self) -> bool:
        meta = await self.get_metadata()
        return meta.get("status") == "OPEN"

    def get_streamlink_args(self) -> list:
        """Twitch 특화 Streamlink 인자 (광고 우회 등 추가 가능)"""
        args = ["--twitch-disable-ads", "--twitch-disable-hosting", "--twitch-disable-reruns"]
        # 트위치 OAuth 토큰이나 auth가 들어있다면 주입
        if "auth-token" in self.cookies:
            args.extend(
                ["--twitch-api-header", f"Authorization=OAuth {self.cookies['auth-token']}"]
            )
        return args
