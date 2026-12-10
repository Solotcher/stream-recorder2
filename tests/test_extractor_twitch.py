"""
TwitchExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args.
Uses mock to avoid real API calls via aiohttp.
Run: pytest tests/test_extractor_twitch.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.extractors.twitch import TwitchExtractor, _parse_twitch_gql_response


@pytest.fixture
def extractor():
    return TwitchExtractor(channel_id="shroud", cookies=None)


def _mock_aiohttp_post(status: int, json_data: dict):
    """Create a mock aiohttp.ClientSession.post context manager.

    aiohttp uses async context managers at two levels:
      1. async with ClientSession(...) as session:  → __aenter__ returns session
      2. async with session.post(...) as response:   → __aenter__ returns response
    """
    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.json = AsyncMock(return_value=json_data)

    mock_post_cm = MagicMock()
    mock_post_cm.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_post_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.post.return_value = mock_post_cm
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    return mock_session


# ─── _parse_twitch_gql_response ─────────────────────────────────────────────


def test_parse_gql_response_live():
    """_parse_twitch_gql_response returns OPEN status for live stream."""
    data = {
        "data": {
            "user": {
                "stream": {
                    "id": "12345",
                    "title": "Live Now!",
                    "type": "live",
                    "viewersCount": 500,
                    "createdAt": "2026-07-17T10:00:00Z",
                    "game": {"name": "Just Chatting"},
                }
            }
        }
    }
    result = _parse_twitch_gql_response(data, "shroud")
    assert result["status"] == "OPEN"
    assert result["title"] == "Live Now!"
    assert result["channel_name"] == "shroud"
    assert result["category"] == "Just Chatting"
    assert "twitch.tv/shroud" in result["stream_url"]


def test_parse_gql_response_offline():
    """_parse_twitch_gql_response returns CLOSE when no stream."""
    data = {"data": {"user": {"stream": None}}}
    result = _parse_twitch_gql_response(data, "shroud")
    assert result["status"] == "CLOSE"


def test_parse_gql_response_no_user():
    """_parse_twitch_gql_response returns CLOSE when user not found."""
    data = {"data": {"user": None}}
    result = _parse_twitch_gql_response(data, "shroud")
    assert result["status"] == "CLOSE"


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_returns_true_when_live(extractor):
    """is_live returns True when GQL returns live stream data."""
    gql_response = {
        "data": {
            "user": {
                "stream": {
                    "id": "1",
                    "title": "Stream",
                    "type": "live",
                    "viewersCount": 100,
                    "createdAt": "...",
                    "game": None,
                }
            }
        }
    }
    mock_session = _mock_aiohttp_post(200, gql_response)
    with patch("aiohttp.ClientSession", return_value=mock_session):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_returns_false_when_offline(extractor):
    """is_live returns False when GQL returns no stream."""
    gql_response = {"data": {"user": {"stream": None}}}
    mock_session = _mock_aiohttp_post(200, gql_response)
    with patch("aiohttp.ClientSession", return_value=mock_session):
        result = await extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_returns_false_on_http_error(extractor):
    """is_live returns False when GQL returns non-200."""
    mock_session = _mock_aiohttp_post(500, {})
    with patch("aiohttp.ClientSession", return_value=mock_session):
        result = await extractor.is_live()
    assert result is False


# ─── get_metadata ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_metadata_returns_title_and_category(extractor):
    """get_metadata returns parsed metadata from GQL response."""
    gql_response = {
        "data": {
            "user": {
                "stream": {
                    "id": "42",
                    "title": "Test Title",
                    "type": "live",
                    "viewersCount": 999,
                    "createdAt": "2026-07-17T00:00:00Z",
                    "game": {"name": "Games"},
                }
            }
        }
    }
    mock_session = _mock_aiohttp_post(200, gql_response)
    with patch("aiohttp.ClientSession", return_value=mock_session):
        meta = await extractor.get_metadata()
    assert meta["title"] == "Test Title"
    assert meta["category"] == "Games"
    assert meta["status"] == "OPEN"
    assert meta["channel_name"] == "shroud"


@pytest.mark.asyncio
async def test_get_metadata_returns_close_on_error(extractor):
    """get_metadata returns CLOSE on HTTP error."""
    mock_session = _mock_aiohttp_post(503, {})
    with patch("aiohttp.ClientSession", return_value=mock_session):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "shroud"


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_returns_display_name(extractor):
    """get_channel_info returns displayName from GQL."""
    gql_response = {"data": {"user": {"displayName": "ShroudOfficial"}}}
    mock_session = _mock_aiohttp_post(200, gql_response)
    with patch("aiohttp.ClientSession", return_value=mock_session):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "ShroudOfficial"


@pytest.mark.asyncio
async def test_get_channel_info_fallback_to_channel_id(extractor):
    """get_channel_info falls back to channel_id on error."""
    mock_session = _mock_aiohttp_post(500, {})
    with patch("aiohttp.ClientSession", return_value=mock_session):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "shroud"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_contains_disable_ads(extractor):
    """get_streamlink_args includes twitch-specific flags."""
    args = extractor.get_streamlink_args()
    assert "--twitch-disable-ads" in args
    assert "--twitch-disable-hosting" in args
    assert "--twitch-disable-reruns" in args


def test_get_streamlink_args_returns_list(extractor):
    """get_streamlink_args returns a list."""
    args = extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert len(args) >= 3
