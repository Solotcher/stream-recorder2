"""
In-Memory Rate Limiter (sliding window).
외부 의존성 없이 FastAPI 미들웨어 레벨에서 작동.
multi-worker 환경에서는 단일 노드 only (Redis 백엔드는 별도 구현).

Rate Limit 정책:
- 기본: 60 requests/minute per IP
- 발송 인터벌은 클라이언트 IP 기반
"""

import asyncio
import os
import time
from collections import defaultdict, deque

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.logger import logger


class InMemoryRateLimiter:
    """Sliding window 카운터 기반 in-memory rate limiter."""

    # 버킷 상한 (검수 I3) — 초과 시 만료 버킷을 정리해 메모리 무한 성장을 막는다
    MAX_BUCKETS = 5000

    def __init__(self, max_requests: int = 60, window_seconds: int = 60):
        self.max_requests = max_requests
        self.window = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def is_allowed(self, client_ip: str) -> bool:
        """현재 시각 기준으로 해당 IP가 허용되는지 검사."""
        now = time.time()
        async with self._lock:
            if len(self._buckets) > self.MAX_BUCKETS:
                self._prune(now)
            bucket = self._buckets[client_ip]
            # 윈도우 바깥의 기록 제거
            cutoff = now - self.window
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                return False
            bucket.append(now)
            return True

    def _prune(self, now: float) -> None:
        """윈도우가 모두 지난 죽은 버킷을 제거한다(상한 초과 시에만 호출)."""
        cutoff = now - self.window
        dead = [ip for ip, b in self._buckets.items() if not b or b[-1] < cutoff]
        for ip in dead:
            del self._buckets[ip]

    async def reset(self) -> None:
        """테스트 또는 관리자가 reset할 때 사용."""
        async with self._lock:
            self._buckets.clear()


# 싱글턴 (모듈 레벨)
_limiter = InMemoryRateLimiter(max_requests=60, window_seconds=60)


def get_limiter() -> InMemoryRateLimiter:
    return _limiter


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    모든 요청에 대해 IP 기반 rate limit 적용.
    /api/health, /api/metrics, /api/ws는 면제.
    """

    EXEMPT_PREFIXES = ("/api/health", "/api/metrics", "/api/ws", "/static")

    @staticmethod
    def _resolve_client_ip(request: Request) -> str:
        """클라이언트 IP 결정 — XFF는 신뢰 프록시 플래그가 있을 때만 사용한다.

        기본값은 비신뢰: 프록시 없는 배포에서 클라이언트가 XFF를 위조하면
        IP당 제한을 우회할 수 있다(검수 I3). 신뢰 프록시 환경은
        RATELIMIT_TRUST_XFF=true로 명시적으로 활성화한다.
        """
        trusted = os.getenv("RATELIMIT_TRUST_XFF", "").lower() == "true"
        if trusted:
            xff = request.headers.get("x-forwarded-for")
            if xff:
                return xff.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    async def dispatch(self, request: Request, call_next) -> JSONResponse:
        path = request.url.path

        # 면제 경로
        if any(path.startswith(p) for p in self.EXEMPT_PREFIXES):
            return await call_next(request)

        # API 외 경로 (예: /ws) 는 별도 처리
        if not path.startswith("/api"):
            return await call_next(request)

        client_ip = self._resolve_client_ip(request)

        if not await _limiter.is_allowed(client_ip):
            logger.warning(f"[RateLimit] 차단됨: {client_ip} on {path}")
            return JSONResponse(
                status_code=429,
                content={
                    "code": "RATE_LIMITED",
                    "message": f"너무 많은 요청. 최대 {_limiter.max_requests}req/{_limiter.window}sec per IP",
                    "retry_after_seconds": _limiter.window,
                },
                headers={"Retry-After": str(_limiter.window)},
            )

        return await call_next(request)
