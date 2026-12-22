"""
InstagramExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args.
Uses mock to avoid real API calls.
Run: pytest tests/test_extractor_instagram.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, patch

import pytest

from app.extractors.instagram import InstagramExtractor


@pytest.fixture
def extractor():
    return InstagramExtractor("test_user", cookies={"sessionid": "test123", "ds_user_id": "456"})


@pytest.fixture
def extractor_no_cookies():
    return InstagramExtractor("test_user", cookies=None)


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_returns_true_when_active(extractor):
    """is_live returns True when broadcast is active."""
    broadcast = {"broadcast_status": "active", "broadcast_owner": {"username": "test_user"}}
    with patch.object(extractor, "_get_broadcast_info", new=AsyncMock(return_value=broadcast)):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_returns_false_when_idle(extractor):
    """is_live returns False when broadcast is not active."""
    broadcast = {"broadcast_status": "idle"}
    with patch.object(extractor, "_get_broadcast_info", new=AsyncMock(return_value=broadcast)):
        result = await extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_returns_false_on_empty(extractor):
    """is_live returns False when broadcast info is empty."""
    with patch.object(extractor, "_get_broadcast_info", new=AsyncMock(return_value={})):
        result = await extractor.is_live()
    assert result is False


# ─── get_metadata ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cookies",
    [None, {}, {"ds_user_id": "456"}, {"sessionid": ""}, {"sessionid": "   "}],
)
async def test_get_metadata_without_valid_sessionid_is_login_required(cookies):
    """미로그인(sessionid 누락·빈 값·공백)은 방송 종료(CLOSE)가 아닌 LOGIN_REQUIRED."""
    ext = InstagramExtractor("test_user", cookies=cookies)
    with patch.object(
        ext, "_fetch_json", new=AsyncMock(side_effect=AssertionError("네트워크 호출 금지"))
    ):
        meta = await ext.get_metadata()
    assert meta["status"] == "LOGIN_REQUIRED"
    assert meta["channel_name"] == "test_user"
    assert ext.last_metadata["status"] == "LOGIN_REQUIRED"


@pytest.mark.asyncio
async def test_is_live_without_valid_sessionid_skips_network():
    """미로그인 감지는 네트워크 없이 False를 반환하고 스케줄러가 종료 오판하지 않게 한다."""
    ext = InstagramExtractor("test_user", cookies={"sessionid": " "})
    with patch.object(
        ext, "_get_broadcast_info", new=AsyncMock(side_effect=AssertionError("네트워크 호출 금지"))
    ):
        assert await ext.is_live() is False
    assert ext.last_metadata["status"] == "LOGIN_REQUIRED"


@pytest.mark.asyncio
async def test_recovery_metadata_without_valid_sessionid_confirms_nothing():
    """미로그인 복구 판정은 네트워크 없이 미확정({}) — 종료 오판 금지."""
    ext = InstagramExtractor("test_user", cookies=None)
    with (
        patch.object(ext, "_get_broadcast_info", new=AsyncMock(side_effect=AssertionError)),
        patch.object(ext, "_get_user_id", new=AsyncMock(side_effect=AssertionError)),
    ):
        assert await ext.recovery_metadata() == {}


@pytest.mark.asyncio
async def test_recovery_metadata_with_valid_sessionid_preserves_end_confirmation():
    """유효 세션 경로 보존: 종료 명시 응답은 기존대로 confirmed_end로 확정한다."""
    ext = InstagramExtractor("test_user", cookies={"sessionid": "test123"})
    with patch.object(
        ext, "_get_broadcast_info", new=AsyncMock(return_value={"broadcast_status": "ended"})
    ):
        meta = await ext.recovery_metadata()
    assert meta == {"status": "CLOSE", "confirmed_end": True}


@pytest.mark.asyncio
async def test_get_metadata_live(extractor):
    """get_metadata returns OPEN with broadcast data."""
    broadcast = {
        "broadcast_status": "active",
        "broadcast_owner": {"username": "insta_user"},
        "dash_abr_playback_url": "https://instagram.com/dash/playlist.mpd",
        "cover_frame_url": "https://instagram.com/cover.jpg",
        "viewer_count": 123,
    }
    with patch.object(extractor, "_get_broadcast_info", new=AsyncMock(return_value=broadcast)):
        meta = await extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["channel_name"] == "insta_user"
    assert meta["viewer_count"] == 123
    assert "playlist.mpd" in meta["stream_url"]


@pytest.mark.asyncio
async def test_get_metadata_offline(extractor):
    """get_metadata returns CLOSE when no active broadcast."""
    with patch.object(extractor, "_get_broadcast_info", new=AsyncMock(return_value={})):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"


# ─── _get_broadcast_info ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_broadcast_info_success(extractor):
    """_get_broadcast_info returns broadcast data when user_id is resolved."""
    with (
        patch.object(extractor, "_get_user_id", new=AsyncMock(return_value="789")),
        patch.object(
            extractor,
            "_fetch_json",
            new=AsyncMock(return_value={"broadcast": {"broadcast_status": "active"}}),
        ),
    ):
        info = await extractor._get_broadcast_info()
    assert info.get("broadcast_status") == "active"


@pytest.mark.asyncio
async def test_get_broadcast_info_empty_when_no_user_id(extractor):
    """_get_broadcast_info returns empty dict when user_id cannot be resolved."""
    with patch.object(extractor, "_get_user_id", new=AsyncMock(return_value="")):
        info = await extractor._get_broadcast_info()
    assert info == {}


# ─── _get_user_id ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_user_id_returns_cached(extractor):
    """_get_user_id returns cached user_id."""
    extractor.user_id = "cached_789"
    uid = await extractor._get_user_id()
    assert uid == "cached_789"


@pytest.mark.asyncio
async def test_get_user_id_resolves_from_api(extractor):
    """_get_user_id fetches user_id from API."""
    api_response = {"data": {"user": {"id": "new_id_123"}}}
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value=api_response)):
        uid = await extractor._get_user_id()
    assert uid == "new_id_123"
    assert extractor.user_id == "new_id_123"


@pytest.mark.asyncio
async def test_get_user_id_returns_empty_on_failure(extractor):
    """_get_user_id returns empty string on API failure."""
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value={})):
        uid = await extractor._get_user_id()
    assert uid == ""


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_returns_channel_id(extractor):
    """get_channel_info returns channel_id directly."""
    info = await extractor.get_channel_info()
    assert info["channel_name"] == "test_user"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_returns_list(extractor):
    """get_streamlink_args returns a list with cookie header."""
    args = extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert "--stream-segment-timeout" in args


def test_get_streamlink_args_no_cookies(extractor_no_cookies):
    """get_streamlink_args works without cookies."""
    args = extractor_no_cookies.get_streamlink_args()
    assert "--stream-segment-timeout" in args
    assert len(args) == 4  # 2 pairs of (flag, value)
