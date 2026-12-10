"""
Rate Limiter 단위 테스트 (Mock 기반)

Run: pytest tests/test_rate_limiter.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.rate_limiter import (
    InMemoryRateLimiter,
    RateLimitMiddleware,
    _limiter,
    get_limiter,
)

# ═══════════════════════════════════════════════════════════════════════════
# InMemoryRateLimiter
# ═══════════════════════════════════════════════════════════════════════════


class TestInMemoryRateLimiter:
    def make_limiter(self, max_requests=5, window=60):
        return InMemoryRateLimiter(max_requests=max_requests, window_seconds=window)

    @pytest.mark.asyncio
    async def test_is_allowed_returns_true_first_request(self):
        limiter = self.make_limiter()
        assert await limiter.is_allowed("1.2.3.4") is True

    @pytest.mark.asyncio
    async def test_is_allowed_allows_up_to_max(self):
        limiter = self.make_limiter(max_requests=3)
        assert await limiter.is_allowed("ip") is True
        assert await limiter.is_allowed("ip") is True
        assert await limiter.is_allowed("ip") is True

    @pytest.mark.asyncio
    async def test_is_allowed_rejects_when_exceeded(self):
        limiter = self.make_limiter(max_requests=3)
        for _ in range(3):
            await limiter.is_allowed("ip")
        assert await limiter.is_allowed("ip") is False

    @pytest.mark.asyncio
    async def test_different_ips_have_separate_buckets(self):
        limiter = self.make_limiter(max_requests=2)
        assert await limiter.is_allowed("ip_a") is True
        assert await limiter.is_allowed("ip_a") is True
        assert await limiter.is_allowed("ip_a") is False
        assert await limiter.is_allowed("ip_b") is True
        assert await limiter.is_allowed("ip_b") is True

    @pytest.mark.asyncio
    async def test_sliding_window_expires_old_entries(self):
        limiter = self.make_limiter(max_requests=2, window=60)

        with patch("app.utils.rate_limiter.time.time", return_value=1000.0):
            assert await limiter.is_allowed("ip") is True
            assert await limiter.is_allowed("ip") is True

        with patch("app.utils.rate_limiter.time.time", return_value=1000.0):
            assert await limiter.is_allowed("ip") is False

        with patch("app.utils.rate_limiter.time.time", return_value=1061.0):
            assert await limiter.is_allowed("ip") is True

    @pytest.mark.asyncio
    async def test_reset_clears_all_buckets(self):
        limiter = self.make_limiter(max_requests=2)
        await limiter.is_allowed("ip")
        await limiter.is_allowed("ip")
        assert await limiter.is_allowed("ip") is False

        await limiter.reset()
        assert await limiter.is_allowed("ip") is True

    @pytest.mark.asyncio
    async def test_reset_on_empty_limiter_no_error(self):
        limiter = self.make_limiter()
        await limiter.reset()


# ═══════════════════════════════════════════════════════════════════════════
# get_limiter
# ═══════════════════════════════════════════════════════════════════════════


class TestGetLimiter:
    def test_returns_singleton(self):
        assert get_limiter() is _limiter

    def test_is_in_memory_rate_limiter_instance(self):
        assert isinstance(get_limiter(), InMemoryRateLimiter)


# ═══════════════════════════════════════════════════════════════════════════
# RateLimitMiddleware
# ═══════════════════════════════════════════════════════════════════════════
#
# NOTE: The production EXEMPT_PREFIXES includes "/", which effectively
# exempts all paths. A test-only subclass removes "/" so rate-limit logic
# can actually be exercised.
# ═══════════════════════════════════════════════════════════════════════════


class _TestMiddleware(RateLimitMiddleware):
    """Subclass that removes "/" from EXEMPT_PREFIXES for testability."""

    EXEMPT_PREFIXES = ("/api/health", "/api/metrics", "/api/ws", "/static")


def _make_request(path, client_host="1.2.3.4", xff=None):
    req = MagicMock()
    req.url.path = path
    req.client.host = client_host
    if xff:
        req.headers.get.side_effect = lambda key, *a: (
            xff if key.lower() == "x-forwarded-for" else (None if not a else a[0])
        )
    else:
        req.headers.get.return_value = None
    return req


class TestRateLimitMiddleware:
    def make_middleware(self):
        return _TestMiddleware(MagicMock())

    @pytest.mark.asyncio
    async def test_exempt_health_path(self):
        mw = self.make_middleware()
        req = _make_request("/api/health")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock
        ) as mock_allowed:
            result = await mw.dispatch(req, call_next)
        assert result == "ok"
        mock_allowed.assert_not_called()

    @pytest.mark.asyncio
    async def test_exempt_metrics_path(self):
        mw = self.make_middleware()
        req = _make_request("/api/metrics")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_not_called()

    @pytest.mark.asyncio
    async def test_exempt_ws_path(self):
        mw = self.make_middleware()
        req = _make_request("/api/ws")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_not_called()

    @pytest.mark.asyncio
    async def test_exempt_static_path(self):
        mw = self.make_middleware()
        req = _make_request("/static/js/app.js")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_api_path_bypasses(self):
        mw = self.make_middleware()
        req = _make_request("/docs")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_not_called()

    @pytest.mark.asyncio
    async def test_api_path_checks_rate_limit(self):
        mw = self.make_middleware()
        req = _make_request("/api/channels")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock, return_value=True
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_429_when_rate_limited(self):
        mw = self.make_middleware()
        req = _make_request("/api/channels")
        call_next = AsyncMock()
        with patch("app.utils.rate_limiter._limiter") as mock_limiter:
            mock_limiter.is_allowed = AsyncMock(return_value=False)
            mock_limiter.max_requests = 60
            mock_limiter.window = 60
            response = await mw.dispatch(req, call_next)
        assert response.status_code == 429

    @pytest.mark.asyncio
    async def test_429_response_has_retry_after_header(self):
        mw = self.make_middleware()
        req = _make_request("/api/channels")
        call_next = AsyncMock()
        with patch("app.utils.rate_limiter._limiter") as mock_limiter:
            mock_limiter.is_allowed = AsyncMock(return_value=False)
            mock_limiter.max_requests = 60
            mock_limiter.window = 60
            response = await mw.dispatch(req, call_next)
        assert response.headers.get("Retry-After") == "60"

    @pytest.mark.asyncio
    async def test_429_response_has_rate_limited_body(self):
        mw = self.make_middleware()
        req = _make_request("/api/channels")
        call_next = AsyncMock()
        with patch("app.utils.rate_limiter._limiter") as mock_limiter:
            mock_limiter.is_allowed = AsyncMock(return_value=False)
            mock_limiter.max_requests = 60
            mock_limiter.window = 60
            response = await mw.dispatch(req, call_next)
        body = response.body
        assert b"RATE_LIMITED" in body
        assert b"60req" in body

    @pytest.mark.asyncio
    async def test_xff_ignored_by_default_in_dispatch(self, monkeypatch):
        """기본값은 XFF 비신뢰 — 위조 헤더로 IP당 제한을 우회할 수 없다(검수 I3)."""
        monkeypatch.delenv("RATELIMIT_TRUST_XFF", raising=False)
        mw = self.make_middleware()
        req = _make_request("/api/channels", client_host="127.0.0.1", xff="203.0.113.5, 10.0.0.1")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock, return_value=True
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_called_once_with("127.0.0.1")

    @pytest.mark.asyncio
    async def test_respects_x_forwarded_for_with_flag(self, monkeypatch):
        """신뢰 프록시 플래그 활성화 시에만 XFF 첫 값을 사용한다."""
        monkeypatch.setenv("RATELIMIT_TRUST_XFF", "true")
        mw = self.make_middleware()
        req = _make_request("/api/channels", client_host="127.0.0.1", xff="203.0.113.5, 10.0.0.1")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock, return_value=True
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_called_once_with("203.0.113.5")

    @pytest.mark.asyncio
    async def test_uses_client_host_when_no_xff(self):
        mw = self.make_middleware()
        req = _make_request("/api/channels", client_host="192.168.1.1")
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock, return_value=True
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_called_once_with("192.168.1.1")

    @pytest.mark.asyncio
    async def test_uses_unknown_when_no_client(self):
        mw = self.make_middleware()
        req = MagicMock()
        req.url.path = "/api/channels"
        req.client = None
        req.headers.get.return_value = None
        call_next = AsyncMock(return_value="ok")
        with patch(
            "app.utils.rate_limiter._limiter.is_allowed", new_callable=AsyncMock, return_value=True
        ) as mock_allowed:
            await mw.dispatch(req, call_next)
        mock_allowed.assert_called_once_with("unknown")


# ═══════════════════════════════════════════════════════════════════════════
# XFF 신뢰 플래그 + 버킷 정리 (검수 I3)
# ═══════════════════════════════════════════════════════════════════════════


class TestXffTrust:
    """X-Forwarded-For는 기본 비신뢰 — 위조로 IP당 제한을 우회할 수 없다."""

    def _mw(self):
        return RateLimitMiddleware(app=MagicMock())

    def _request(self, host="10.1.1.1", xff=None):
        req = MagicMock()
        req.url.path = "/api/channels"
        req.client.host = host
        req.headers = {"x-forwarded-for": xff} if xff else {}
        return req

    @pytest.mark.asyncio
    async def test_xff_ignored_by_default(self, monkeypatch):
        monkeypatch.delenv("RATELIMIT_TRUST_XFF", raising=False)
        mw = self._mw()
        ip = mw._resolve_client_ip(self._request(host="10.1.1.1", xff="9.9.9.9"))
        assert ip == "10.1.1.1", "기본값에서 XFF 헤더를 신뢰해선 안 된다"

    @pytest.mark.asyncio
    async def test_xff_trusted_with_flag(self, monkeypatch):
        monkeypatch.setenv("RATELIMIT_TRUST_XFF", "true")
        mw = self._mw()
        ip = mw._resolve_client_ip(self._request(host="10.1.1.1", xff="9.9.9.9, 10.0.0.1"))
        assert ip == "9.9.9.9"


class TestBucketPrune:
    """버킷 무한 성장 방지 — 상한 초과 시 만료 버킷을 정리한다."""

    @pytest.mark.asyncio
    async def test_expired_buckets_pruned_when_over_cap(self, monkeypatch):
        limiter = InMemoryRateLimiter(max_requests=100, window_seconds=1)
        monkeypatch.setattr(limiter, "MAX_BUCKETS", 5)

        clock = {"t": 1000.0}
        monkeypatch.setattr("app.utils.rate_limiter.time.time", lambda: clock["t"])

        for i in range(10):
            await limiter.is_allowed(f"10.0.0.{i}")
        assert len(limiter._buckets) > 5  # 아직 만료 전 — 유지

        clock["t"] = 1002.0  # 윈도우(1초) 경과
        await limiter.is_allowed("10.0.0.99")

        assert len(limiter._buckets) <= 6, "만료 버킷이 정리되지 않았다"
