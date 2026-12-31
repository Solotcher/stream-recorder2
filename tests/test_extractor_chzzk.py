"""
ChzzkExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args.
Uses mock to avoid real API calls.
Run: pytest tests/test_extractor_chzzk.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, patch

import pytest

from app.extractors.chzzk import ChzzkExtractor


@pytest.fixture
def extractor():
    return ChzzkExtractor(
        channel_id="abc123", cookies={"NID_AUT": "test_aut", "NID_SES": "test_ses"}
    )


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_returns_true_when_open(extractor):
    """is_live returns True when API response status is OPEN."""
    with patch.object(
        extractor,
        "_fetch_json",
        new=AsyncMock(return_value={"content": {"status": "OPEN", "liveTitle": "Test Stream"}}),
    ):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_returns_false_when_close(extractor):
    """is_live returns False when API response status is CLOSE."""
    with patch.object(
        extractor, "_fetch_json", new=AsyncMock(return_value={"content": {"status": "CLOSE"}})
    ):
        result = await extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_returns_false_on_empty_response(extractor):
    """is_live returns False on empty/error response."""
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value={})):
        result = await extractor.is_live()
    assert result is False


# ─── get_metadata ────────────────────────────────────────────────────────────


async def test_live_probe_keeps_open_when_profile_fails(extractor):
    data = {"content": {"status": "OPEN", "liveId": "stream"}}
    with patch.object(extractor, "_fetch_json", AsyncMock(side_effect=[data, TimeoutError()])):
        meta = await extractor.probe_live()
    assert meta["status"] == "OPEN"
    assert meta["broadcast_id"] == "stream"
    assert meta["channel_name"] == extractor.channel_id


@pytest.mark.asyncio
async def test_get_metadata_returns_title_and_channel_name(extractor):
    """get_metadata returns parsed metadata from API response."""
    with patch.object(
        extractor,
        "_fetch_json",
        new=AsyncMock(
            return_value={
                "content": {
                    "status": "OPEN",
                    "liveTitle": "오늘의 방송",
                    "channelName": "스트리머",
                    "liveCategoryValue": "GAME",
                    "liveImageUrl": "https://thumb.example.com/abc.jpg",
                }
            }
        ),
    ):
        meta = await extractor.get_metadata()
    assert meta["title"] == "오늘의 방송"
    assert meta["channel_name"] == "스트리머"
    assert meta["category"] == "GAME"
    assert meta["status"] == "OPEN"


@pytest.mark.asyncio
async def test_get_metadata_closed_stream(extractor):
    """get_metadata returns CLOSE status when stream is offline."""
    with patch.object(
        extractor, "_fetch_json", new=AsyncMock(return_value={"content": {"status": "CLOSE"}})
    ):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "abc123"  # fallback to channel_id


@pytest.mark.asyncio
async def test_get_metadata_empty_response(extractor):
    """get_metadata handles empty API response gracefully."""
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value={})):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "abc123"


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_resolves_name(extractor):
    """get_channel_info resolves channel_name from live metadata."""
    with patch.object(
        extractor,
        "_fetch_json",
        new=AsyncMock(
            return_value={
                "content": {
                    "status": "OPEN",
                    "channelName": "ChannelName",
                    "liveTitle": "Stream",
                }
            }
        ),
    ):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "ChannelName"


@pytest.mark.asyncio
async def test_get_channel_info_fallback_to_id(extractor):
    """get_channel_info falls back to channel_id when API is offline."""
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value={})):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "abc123"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_contains_cookies(extractor):
    """get_streamlink_args includes cookie header."""
    args = extractor.get_streamlink_args()
    args_str = " ".join(args)
    assert "--http-cookie" in args_str or "NID_AUT" in args_str


def test_get_streamlink_args_returns_list(extractor):
    """get_streamlink_args returns a list."""
    args = extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert len(args) > 0


# ─── _parse_live_status ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_parse_live_status_open(extractor):
    """_parse_live_status extracts OPEN status."""
    with patch.object(extractor, "_resolve_live_channel_name", new=AsyncMock(return_value="Chan")):
        data = {"content": {"status": "OPEN", "liveTitle": "Title", "channelName": "Chan"}}
        result = await extractor._parse_live_status(data)
    assert result["status"] == "OPEN"
    assert result["title"] == "Title"
    assert result["channel_name"] == "Chan"


# ─── _resolve_live_channel_name ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_live_channel_name_live(extractor):
    """_resolve_live_channel_name returns channelName from live metadata."""
    with patch.object(
        extractor,
        "_fetch_json",
        new=AsyncMock(return_value={"content": {"channelName": "LiveChannelName"}}),
    ):
        name = await extractor._resolve_live_channel_name()
    assert name == "LiveChannelName"


@pytest.mark.asyncio
async def test_resolve_live_channel_name_returns_channel_id_on_empty(extractor):
    """_resolve_live_channel_name returns channel_id when no live data."""
    with patch.object(extractor, "_fetch_json", new=AsyncMock(return_value={})):
        name = await extractor._resolve_live_channel_name()
    assert name == "abc123"
