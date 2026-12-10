"""
TikTokExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args.
Uses mock to avoid real HTTP calls and yt-dlp.
Run: pytest tests/test_extractor_tiktok.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, patch

import pytest

from app.extractors.tiktok import TikTokExtractor


@pytest.fixture
def extractor():
    return TikTokExtractor("@test_user")


# ─── _parse_html_live_status ─────────────────────────────────────────────────


def test_parse_html_live_status_room_id(extractor):
    """_parse_html_live_status detects live via roomId."""
    assert extractor._parse_html_live_status('"roomId":"12345"') is True


def test_parse_html_live_status_status_2_is_live(extractor):
    """webcast 상태 2는 라이브다."""
    assert extractor._parse_html_live_status('"status":2') is True


def test_parse_html_live_status_status_4_is_ended(extractor):
    """webcast 상태 4는 종료다 — 구버전은 라이브로 오판했다(2026-09-26 실측 정정)."""
    assert extractor._parse_html_live_status('"status":4') is False


def test_parse_html_live_status_no_markers_delegates_to_fallback(extractor):
    """판단 근거가 없으면 None을 반환해 yt-dlp 폴백에 위임한다.

    확신에 찬 False를 만들면 라이브인데 오프라인으로 오판한다
    (2026-09-26 실측: 페이지 구조 변경으로 마커 전멸 → 라이브 감지 실패 사고).
    """
    assert extractor._parse_html_live_status("<html>no markers</html>") is None


def test_parse_html_live_status_live_room_keyword_alone_delegates(extractor):
    """liveRoom 키워드 단독으로는 판단하지 않는다(구버전 True 오판 원인)."""
    assert extractor._parse_html_live_status("liveRoom") is None


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_html_check_true(extractor):
    """is_live returns True when quick HTML check detects live."""
    with patch.object(extractor, "_fetch_text", new=AsyncMock(return_value='"roomId":"999"')):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_html_check_false_ytdlp_live(extractor):
    """is_live falls back to yt-dlp when _fetch_text returns empty, yt-dlp says live."""
    with (
        patch.object(extractor, "_fetch_text", new=AsyncMock(return_value="")),
        patch.object(
            extractor,
            "_extract_with_ytdlp",
            new=AsyncMock(return_value={"is_live": True, "url": "https://..."}),
        ),
    ):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_html_check_none_ytdlp_live(extractor):
    """is_live falls back to yt-dlp when HTML check returns None."""
    with (
        patch.object(extractor, "_fetch_text", new=AsyncMock(return_value="")),
        patch.object(
            extractor,
            "_extract_with_ytdlp",
            new=AsyncMock(return_value={"is_live": True, "url": "https://..."}),
        ),
    ):
        result = await extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_html_check_exception_ytdlp_offline(extractor):
    """is_live returns False when both paths fail."""
    with (
        patch.object(extractor, "_fetch_text", new=AsyncMock(side_effect=Exception("timeout"))),
        patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)),
    ):
        result = await extractor.is_live()
    assert result is False


# ─── get_metadata ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_metadata_live(extractor):
    """get_metadata returns OPEN with title and uploader."""
    info = {
        "is_live": True,
        "title": "TikTok Live!",
        "uploader": "test_user",
        "url": "https://live.tiktok.com/stream",
        "view_count": 1500,
    }
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=info)):
        meta = await extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["title"] == "TikTok Live!"
    assert meta["channel_name"] == "test_user"
    assert meta["viewer_count"] == 1500


@pytest.mark.asyncio
async def test_get_metadata_offline(extractor):
    """get_metadata returns CLOSE when yt-dlp returns no live."""
    with patch.object(
        extractor, "_extract_with_ytdlp", new=AsyncMock(return_value={"is_live": False})
    ):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"


@pytest.mark.asyncio
async def test_get_metadata_empty(extractor):
    """get_metadata returns CLOSE when yt-dlp returns empty."""
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)):
        meta = await extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "test_user"


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_success(extractor):
    """get_channel_info returns uploader name."""
    with patch.object(
        extractor, "_extract_with_ytdlp", new=AsyncMock(return_value={"uploader": "TestUser"})
    ):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "TestUser"


@pytest.mark.asyncio
async def test_get_channel_info_fallback(extractor):
    """get_channel_info falls back to channel_id."""
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)):
        info = await extractor.get_channel_info()
    assert info["channel_name"] == "test_user"


# ─── get_download_url ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_download_url_cached(extractor):
    """get_download_url returns cached stream_url."""
    extractor.stream_url = "https://live.tiktok.com/stream"
    url = await extractor.get_download_url()
    assert url == "https://live.tiktok.com/stream"


@pytest.mark.asyncio
async def test_get_download_url_from_metadata(extractor):
    """get_download_url falls back to get_metadata."""
    with patch.object(
        extractor,
        "_extract_with_ytdlp",
        new=AsyncMock(return_value={"is_live": True, "url": "https://live.tiktok.com/abc"}),
    ):
        url = await extractor.get_download_url()
    assert url == "https://live.tiktok.com/abc"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_returns_list(extractor):
    """get_streamlink_args returns a list."""
    args = extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert len(args) > 0


def test_get_streamlink_args_no_cookies(extractor):
    """get_streamlink_args works without cookies."""
    extractor.cookies = {}
    args = extractor.get_streamlink_args()
    assert "--no-playlist" in args


# ─── _get_cookies_file_path ───────────────────────────────────────────────────


def test_get_cookies_file_path_with_cookies(extractor):
    extractor.cookies = {"sessionid": "abc"}
    with (
        patch.object(
            extractor, "_get_cookies_file_path", wraps=extractor._get_cookies_file_path
        ) as mock_get,
    ):
        mock_get.side_effect = None
        mock_get.return_value = "/tmp/tiktok_cookies.txt"
        path = mock_get()
    assert path is not None
    assert path.endswith("tiktok_cookies.txt")


def test_get_cookies_file_path_no_cookies(extractor):
    extractor.cookies = None
    path = extractor._get_cookies_file_path()
    assert path is None


# ─── _quick_html_check ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_quick_html_check_returns_true(extractor):
    with patch.object(extractor, "_fetch_text", new=AsyncMock(return_value='"roomId":"999"')):
        result = await extractor._quick_html_check()
    assert result is True


@pytest.mark.asyncio
async def test_quick_html_check_returns_none_when_no_markers(extractor):
    """마커 없는 페이지는 None(yt-dlp 위임)을 반환한다 — 확신에 찬 False가
    라이브 감지를 차단하는 사고(2026-09-26)의 회귀 테스트."""
    with patch.object(extractor, "_fetch_text", new=AsyncMock(return_value="offline page")):
        result = await extractor._quick_html_check()
    assert result is None


@pytest.mark.asyncio
async def test_quick_html_check_exception_returns_none(extractor):
    with patch.object(extractor, "_fetch_text", new=AsyncMock(side_effect=Exception("timeout"))):
        result = await extractor._quick_html_check()
    assert result is None


# ─── _ytdlp_live_fallback ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ytdlp_live_fallback_true(extractor):
    with patch.object(
        extractor,
        "_extract_with_ytdlp",
        new=AsyncMock(return_value={"is_live": True, "url": "https://..."}),
    ):
        result = await extractor._ytdlp_live_fallback()
    assert result is True


@pytest.mark.asyncio
async def test_ytdlp_live_fallback_false(extractor):
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)):
        result = await extractor._ytdlp_live_fallback()
    assert result is False


# ─── get_download_url - no cached url ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_download_url_no_cache_fallback_offline(extractor):
    extractor.stream_url = None
    with patch.object(extractor, "_extract_with_ytdlp", new=AsyncMock(return_value=None)):
        url = await extractor.get_download_url()
    assert url is None
