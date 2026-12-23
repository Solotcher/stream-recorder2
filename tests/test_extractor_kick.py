"""
KickExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args.
Uses mock to avoid real API calls (curl_cffi, yt-dlp).
Run: pytest tests/test_extractor_kick.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.extractors.kick import KickExtractor


@pytest.fixture
def extractor():
    return KickExtractor("test_channel")


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_curl_cffi_live(extractor):
    """is_live returns True when curl_cffi API returns livestream."""
    api_data = {
        "livestream": {"is_live": True, "session_title": "Live!", "viewer_count": 100},
        "user": {"username": "TestUser"},
    }
    with patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=api_data)):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_curl_cffi_offline_fallback_ytdlp_live(extractor):
    """is_live falls back to yt-dlp when curl_cffi returns None and yt-dlp says live."""
    with (
        patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=None)),
        patch.object(
            extractor,
            "_extract_with_ytdlp",
            new=AsyncMock(return_value={"is_live": True, "url": "https://..."}),
        ),
    ):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_both_fail(extractor):
    """is_live returns False when both curl_cffi and yt-dlp fail."""
    with (
        patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=None)),
        patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)),
    ):
        result = await extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_curl_cffi_not_live_fallback_offline(extractor):
    """is_live returns False when curl_cffi returns data but not live, and yt-dlp also offline."""
    api_data = {"livestream": {"is_live": False}}
    with (
        patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=api_data)),
        patch.object(
            extractor, "_extract_with_ytdlp", new=AsyncMock(return_value={"is_live": False})
        ),
    ):
        result = await extractor.is_live()
    assert result is False


# ─── _check_curl_cffi_result ─────────────────────────────────────────────────


def test_check_curl_cffi_result_live(extractor):
    """_check_curl_cffi_result caches info for live stream."""
    api_data = {
        "livestream": {
            "is_live": True,
            "session_title": "Kick Stream",
            "viewer_count": 42,
            "thumbnail": {"url": "https://thumb.example.com/thumb.jpg"},
            "playback_url": "https://kick.com/hls/stream.m3u8",
        },
        "user": {"username": "TestChannel"},
        "playback_url": "https://kick.com/hls/stream.m3u8",
    }
    assert extractor._check_curl_cffi_result(api_data) is True
    assert extractor._cached_info is not None
    assert extractor._cached_info["title"] == "Kick Stream"
    assert extractor.stream_url is not None


def test_check_curl_cffi_result_offline(extractor):
    """_check_curl_cffi_result clears cache for offline stream."""
    api_data = {"livestream": {"is_live": False}}
    assert extractor._check_curl_cffi_result(api_data) is False
    assert extractor._cached_info is None


# ─── get_metadata ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_metadata_live(extractor):
    """get_metadata returns OPEN with title and uploader."""
    info = {
        "is_live": True,
        "title": "Kick Live!",
        "uploader_id": "test_channel",
        "uploader": "TestChannel",
        "view_count": 500,
        "url": "https://kick.com/test_channel",
    }
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=info)):
        meta = await extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["title"] == "Kick Live!"
    assert meta["channel_name"] == "test_channel"


@pytest.mark.asyncio
async def test_get_metadata_offline(extractor):
    """get_metadata returns CLOSE when not live."""
    with patch.object(
        extractor, "_extract_with_ytdlp", new=AsyncMock(return_value={"is_live": False})
    ):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"


@pytest.mark.asyncio
async def test_get_metadata_empty(extractor):
    """get_metadata returns CLOSE on empty response."""
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "test_channel"


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_from_api(extractor):
    """get_channel_info returns username from API data."""
    api_data = {"user": {"username": "TestChannel"}}
    with patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=api_data)):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "TestChannel"


@pytest.mark.asyncio
async def test_get_channel_info_fallback(extractor):
    """get_channel_info falls back to channel_id when API fails."""
    with patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=None)):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "test_channel"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_kick_streamlink_proxy(extractor, monkeypatch):
    proxy = "http://127.0.0.1:8899"
    monkeypatch.setattr("app.extractors.kick.settings.GLOBAL_PROXY", proxy)
    args = extractor.get_streamlink_args()
    assert "--proxy" not in args
    assert args[args.index("--http-proxy") + 1] == proxy


def test_get_streamlink_args_returns_list(extractor):
    """get_streamlink_args returns a list."""
    args = extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert "--hls-live-restart" in args
    assert len(args) > 0


# ─── _fetch_via_curl_cffi ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_via_curl_cffi_not_available():
    """_fetch_via_curl_cffi returns None when CURL_CFFI_AVAILABLE is False."""
    ext = KickExtractor("test_channel")
    with patch("app.extractors.kick.CURL_CFFI_AVAILABLE", False):
        result = await ext._fetch_via_curl_cffi()
    assert result is None


@pytest.mark.asyncio
async def test_fetch_via_curl_cffi_success(extractor):
    """_fetch_via_curl_cffi returns JSON on 200."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"livestream": {"is_live": True}}

    with (
        patch("app.extractors.kick.CURL_CFFI_AVAILABLE", True),
        patch("app.extractors.kick.AsyncSession") as mock_session_cls,
    ):
        mock_session = MagicMock()
        mock_session.get = AsyncMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session_cls.return_value = mock_session
        result = await extractor._fetch_via_curl_cffi()
    assert result == {"livestream": {"is_live": True}}


@pytest.mark.asyncio
async def test_fetch_via_curl_cffi_http_error(extractor):
    """_fetch_via_curl_cffi returns None on non-200."""
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    mock_session = MagicMock()
    mock_session.get = AsyncMock(return_value=mock_resp)
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)

    with (
        patch("app.extractors.kick.CURL_CFFI_AVAILABLE", True),
        patch("app.extractors.kick.AsyncSession", return_value=mock_session),
    ):
        result = await extractor._fetch_via_curl_cffi()
    assert result is None


@pytest.mark.asyncio
async def test_fetch_via_curl_cffi_exception(extractor):
    """_fetch_via_curl_cffi returns None on exception."""
    mock_session = MagicMock()
    mock_session.get = AsyncMock(side_effect=Exception("Connection timeout"))
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)

    with (
        patch("app.extractors.kick.CURL_CFFI_AVAILABLE", True),
        patch("app.extractors.kick.AsyncSession", return_value=mock_session),
    ):
        result = await extractor._fetch_via_curl_cffi()
    assert result is None


# ─── is_live -> curl_cffi_live / offline -> ytdlp_fallback paths ─────────────


@pytest.mark.asyncio
async def test_is_live_curl_cffi_live_offline(extractor):
    """is_live returns False when curl_cffi returns offline data (is_live=False)."""
    api_data = {"livestream": {"is_live": False}}
    with patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=api_data)):
        result = await extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_curl_offline_ytdlp_live(extractor):
    """is_live returns True when curl_cffi is None but yt-dlp returns live."""
    with (
        patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=None)),
        patch.object(extractor, "_ytdlp_fallback", new=AsyncMock(return_value=True)),
    ):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_curl_offline_ytdlp_offline(extractor):
    """is_live returns False when curl_cffi says offline and yt-dlp also offline."""
    api_data = {"livestream": {"is_live": False}}
    with (
        patch.object(extractor, "_fetch_via_curl_cffi", new=AsyncMock(return_value=api_data)),
        patch.object(
            extractor, "_extract_with_ytdlp", new=AsyncMock(return_value={"is_live": False})
        ),
    ):
        result = await extractor.is_live()
    assert result is False
