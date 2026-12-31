"""
Base extractor tests — MetadataCache, BaseExtractor._fetch_json, _fetch_text.
Run: pytest tests/test_base_extractor.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.extractors.base_extractor import _META_CACHE, BaseExtractor, MetadataCache


class _ConcreteExtractor(BaseExtractor):
    """Minimal concrete subclass for testing BaseExtractor."""

    async def is_live(self) -> bool:
        return True

    async def get_metadata(self) -> dict:
        return {}

    async def get_channel_info(self) -> dict:
        return {}

    def get_streamlink_args(self) -> list:
        return []


@pytest.fixture(autouse=True)
def _clear_cache():
    """Clear MetadataCache between tests."""
    _META_CACHE.clear()
    yield


@pytest.fixture
def extractor():
    return _ConcreteExtractor(channel_id="test_ch", cookies={"key": "val"})


# ─── BaseExtractor ───────────────────────────────────────────────────────────


def test_init_sets_channel_id(extractor):
    assert extractor.channel_id == "test_ch"


def test_init_sets_cookies(extractor):
    assert extractor.cookies == {"key": "val"}


def test_init_default_cookies():
    ext = _ConcreteExtractor(channel_id="test2")
    assert ext.cookies == {}


def test_get_cookie_string(extractor):
    s = extractor.get_cookie_string()
    assert "key=val" in s


def test_get_cookie_string_empty():
    ext = _ConcreteExtractor(channel_id="test3")
    assert ext.get_cookie_string() == ""


def test_headers_default(extractor):
    assert "User-Agent" in extractor.headers


# ─── MetadataCache ────────────────────────────────────────────────────────────


def test_metadata_cache_key():
    ext = _ConcreteExtractor(channel_id="ch1")
    key = MetadataCache._key(ext, "live")
    assert "_ConcreteExtractor" in key
    assert "ch1" in key
    assert "live" in key


def test_metadata_cache_invalidate():
    ext = _ConcreteExtractor(channel_id="ch1")
    prefix = MetadataCache._key(ext, "")  # compute actual key prefix
    _META_CACHE[f"{prefix}live"] = {"data": True, "ts": 0}
    _META_CACHE[f"{prefix}meta"] = {"data": {}, "ts": 0}
    _META_CACHE["OtherExtractor:ch2:live"] = {"data": True, "ts": 0}
    MetadataCache.invalidate(ext)
    assert f"{prefix}live" not in _META_CACHE
    assert f"{prefix}meta" not in _META_CACHE
    assert "OtherExtractor:ch2:live" in _META_CACHE


@pytest.mark.asyncio
async def test_metadata_cache_get_or_refresh_hit():
    ext = _ConcreteExtractor(channel_id="ch1")
    key = MetadataCache._key(ext, "live")
    _META_CACHE[key] = {"data": "cached", "ts": 9999999999}
    fetcher = AsyncMock()
    result = await MetadataCache.get_or_refresh(ext, "live", fetcher, is_live=False)
    assert result == "cached"
    fetcher.assert_not_called()


@pytest.mark.asyncio
async def test_metadata_cache_get_or_refresh_miss():
    ext = _ConcreteExtractor(channel_id="ch1")
    fetcher = AsyncMock(return_value="fresh_data")
    result = await MetadataCache.get_or_refresh(ext, "live", fetcher, is_live=False)
    assert result == "fresh_data"
    fetcher.assert_called_once()


@pytest.mark.asyncio
async def test_metadata_cache_get_or_refresh_fallback_on_error():
    ext = _ConcreteExtractor(channel_id="ch1")
    key = MetadataCache._key(ext, "live")
    _META_CACHE[key] = {"data": "stale", "ts": 0}
    fetcher = AsyncMock(side_effect=ValueError("API error"))
    result = await MetadataCache.get_or_refresh(ext, "live", fetcher, is_live=False)
    assert result == "stale"  # fallback to stale


# ─── _fetch_json ─────────────────────────────────────────────────────────────


def _mock_async_session(mock_resp):
    """Create a mock session that properly supports async context manager protocol.
    aiohttp.ClientSession.request() returns a context manager (not a coroutine)
    that is entered via 'async with'."""
    async_cm = AsyncMock()
    async_cm.__aenter__ = AsyncMock(return_value=mock_resp)
    async_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = AsyncMock()
    mock_session.request = Mock(
        return_value=async_cm
    )  # NOT AsyncMock — sync call returns context manager
    return mock_session


@pytest.mark.asyncio
async def test_fetch_json_success(extractor):
    """_fetch_json returns parsed JSON on 200."""
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.json = AsyncMock(return_value={"key": "value"})

    mock_session = _mock_async_session(mock_resp)

    with patch(
        "app.extractors.base_extractor.get_shared_session", new=AsyncMock(return_value=mock_session)
    ):
        result = await extractor._fetch_json("https://api.example.com/data")
    assert result == {"key": "value"}


@pytest.mark.asyncio
async def test_fetch_json_non_200(extractor):
    """Non-200 status returns empty dict."""
    mock_resp = AsyncMock()
    mock_resp.status = 404

    mock_session = _mock_async_session(mock_resp)

    with patch(
        "app.extractors.base_extractor.get_shared_session", new=AsyncMock(return_value=mock_session)
    ):
        result = await extractor._fetch_json("https://api.example.com/data")
    assert result == {}


@pytest.mark.parametrize(
    "value,seconds",
    [("60", 60), ("-2", 0), ("not-a-date", 0), (None, 0), ("Thu, 01 Jan 1970 00:02:00 GMT", 60)],
)
async def test_strict_rate_limit_has_safe_delay(extractor, value, seconds):
    from app.extractors import base_extractor as base

    response = Mock(status=429, headers={"Retry-After": value})
    session = _mock_async_session(response)
    with (
        patch.object(base, "get_shared_session", AsyncMock(return_value=session)),
        patch.object(base._time, "time", return_value=60),
        pytest.raises(base.ProbeError) as exc,
    ):
        await extractor._fetch_json("https://example.invalid/private", strict=True)
    assert exc.value.retry_after == seconds
    assert str(exc.value) == "요청 제한"


@pytest.mark.asyncio
async def test_fetch_json_timeout(extractor):
    """Timeout returns empty dict."""
    async_cm = AsyncMock()
    async_cm.__aenter__ = AsyncMock(side_effect=TimeoutError)
    async_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = AsyncMock()
    mock_session.request = Mock(return_value=async_cm)

    with patch(
        "app.extractors.base_extractor.get_shared_session", new=AsyncMock(return_value=mock_session)
    ):
        result = await extractor._fetch_json("https://api.example.com/data", timeout=1)
    assert result == {}


# ─── _fetch_text ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fetch_text_success(extractor):
    """_fetch_text returns body text on 200."""
    mock_resp = AsyncMock()
    mock_resp.status = 200
    mock_resp.text = AsyncMock(return_value="<html>ok</html>")

    mock_session = _mock_async_session(mock_resp)

    with patch(
        "app.extractors.base_extractor.get_shared_session", new=AsyncMock(return_value=mock_session)
    ):
        result = await extractor._fetch_text("https://example.com")
    assert result == "<html>ok</html>"


@pytest.mark.asyncio
async def test_fetch_text_non_200(extractor):
    """Non-200 returns empty string."""
    mock_resp = AsyncMock()
    mock_resp.status = 403

    mock_session = _mock_async_session(mock_resp)

    with patch(
        "app.extractors.base_extractor.get_shared_session", new=AsyncMock(return_value=mock_session)
    ):
        result = await extractor._fetch_text("https://example.com")
    assert result == ""
