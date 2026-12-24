"""TikTok api-live/user/room 감지 계약 검증 (WAF 우회 — 2026-10-21).

배경: TikTok이 www.tiktok.com/@*/live 페이지에 SlardarWAF 배포 → HTML 스크레이핑
전면 차단. api-live/user/room 엔드포인트는 WAF 영향 없이 username만으로
roomId·status·title을 JSON으로 반환한다 (실측 2026-10-21).
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from app.extractors.tiktok import TikTokExtractor


def _api_live_response(status: int = 2, room_id: str = "7699020043635460872") -> str:
    """api-live/user/room API 응답 시뮬레이션."""
    return json.dumps(
        {
            "data": {
                "user": {
                    "roomId": room_id,
                    "status": status,
                    "nickname": "테스트채널",
                    "uniqueId": "test_user",
                    "id": "7462295957872886791",
                },
                "liveRoom": {
                    "title": "라이브 제목",
                    "status": status,
                    "startTime": 1792567825,
                },
            },
            "statusCode": 0,
        }
    )


class TestApiLiveUserRoom:
    """api-live/user/room 기반 라이브 감지 (주 감지 경로)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["2", True, 9, "4"])
    async def test_unknown_status_not_confirmed_end(self, status):
        ex = TikTokExtractor("test_user")
        with patch.object(ex, "_fetch_text", AsyncMock(return_value=_api_live_response(status))):
            assert await ex.recovery_metadata() == {}

    @pytest.mark.asyncio
    async def test_api_live_detects_live_channel(self):
        """status=2 → 라이브 감지 + roomId 확보."""
        ex = TikTokExtractor("test_user")
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(return_value=_api_live_response(status=2)),
        ):
            live = await ex._api_live_user_room()
        assert live is True
        assert ex._room_id == "7699020043635460872"

    @pytest.mark.asyncio
    async def test_api_live_detects_offline_channel(self):
        """status != 2 → 오프라인 판정."""
        ex = TikTokExtractor("test_user")
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(return_value=_api_live_response(status=4)),
        ):
            live = await ex._api_live_user_room()
        assert live is False

    @pytest.mark.asyncio
    async def test_api_live_failure_returns_none(self):
        """API 호출 실패 → None (HTML 폴백에 위임)."""
        ex = TikTokExtractor("test_user")
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(side_effect=Exception("timeout")),
        ):
            result = await ex._api_live_user_room()
        assert result is None

    @pytest.mark.asyncio
    async def test_api_live_invalid_json_returns_none(self):
        """WAF 챌린지 HTML(비-JSON) → None (폴백)."""
        ex = TikTokExtractor("test_user")
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(return_value="<!DOCTYPE html><html>WAF challenge</html>"),
        ):
            result = await ex._api_live_user_room()
        assert result is None

    @pytest.mark.asyncio
    async def test_api_live_error_status_code_returns_none(self):
        """statusCode != 0 → None (폴백)."""
        ex = TikTokExtractor("test_user")
        error_response = json.dumps({"statusCode": 10201, "message": "user not found"})
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(return_value=error_response),
        ):
            result = await ex._api_live_user_room()
        assert result is None

    @pytest.mark.asyncio
    async def test_api_live_stashes_metadata(self):
        """라이브 시 제목·닉네임을 캐시에 저장 (get_metadata 재호출 방지)."""
        ex = TikTokExtractor("test_user")
        with patch.object(
            ex,
            "_fetch_text",
            new=AsyncMock(return_value=_api_live_response(status=2)),
        ):
            await ex._api_live_user_room()
        cached = ex._api_live_metadata
        assert cached is not None
        assert cached["title"] == "라이브 제목"
        assert cached["nickname"] == "테스트채널"


class TestIsLivePriority:
    """is_live() 우선순위 — API가 주 경로, HTML이 폴백."""

    @pytest.mark.asyncio
    async def test_is_live_uses_api_first(self):
        """api-live가 성공하면 HTML을 호출하지 않는다."""
        ex = TikTokExtractor("test_user")
        html_check = AsyncMock(return_value=None)
        ytdlp_check = AsyncMock(return_value=False)

        with (
            patch.object(ex, "_api_live_user_room", new=AsyncMock(return_value=True)),
            patch.object(ex, "_quick_html_check", new=html_check),
            patch.object(ex, "_ytdlp_live_fallback", new=ytdlp_check),
        ):
            live = await ex.is_live()

        assert live is True
        html_check.assert_not_awaited()
        ytdlp_check.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_is_live_falls_back_to_html_on_api_none(self):
        """API 실패(None) → HTML 폴백 시도."""
        ex = TikTokExtractor("test_user")
        with (
            patch.object(ex, "_api_live_user_room", new=AsyncMock(return_value=None)),
            patch.object(ex, "_quick_html_check", new=AsyncMock(return_value=False)),
            patch.object(ex, "_ytdlp_live_fallback", new=AsyncMock(return_value=False)),
        ):
            live = await ex.is_live()
        assert live is False

    @pytest.mark.asyncio
    async def test_get_metadata_uses_api_live_cache(self):
        """api-live 캐시가 있으면 yt-dlp를 호출하지 않고 메타데이터 반환."""
        ex = TikTokExtractor("test_user")
        ex._api_live_metadata = {
            "title": "API 제목",
            "nickname": "API 채널명",
        }
        with patch.object(ex, "_extract_with_ytdlp", new=AsyncMock()) as mock_ytdlp:
            meta = await ex.get_metadata()

        assert meta["status"] == "OPEN"
        assert meta["title"] == "API 제목"
        assert meta["channel_name"] == "API 채널명"
        mock_ytdlp.assert_not_awaited()
