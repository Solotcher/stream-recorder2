# ADR-003: In-Memory Sliding Window Rate Limiter

## 상태
적용 완료 (2026-07)

## 맥락
외부 API 요청(스트리머 라이브 상태 폴링) 및 Web UI 접속에 대한
rate limiting이 필요. 특히 Kick Cloudflare Turnstile 우회, Twitch GQL,
SOOP API 등은 짧은 시간에 과도한 요청 시 IP 차단/밴 위험이 있음.

## 결정
- **알고리즘**: Sliding window counter (deque 기반)
- **저장소**: In-memory (`defaultdict[str, deque[float]]`)
- **동시성**: `asyncio.Lock`으로 thread-safe
- **기본 제한**: 60 requests/minute per IP
- **면제 경로**: `/api/health`, `/api/metrics`, `/api/ws`, `/static/`, `/`
- **IP 추출**: `X-Forwarded-For` 헤더 우선, fallback `request.client.host`

FastAPI 미들웨어(`BaseHTTPMiddleware`)로 구현하여 모든 `/api/*` 요청에
자동 적용된다.

## 대안
- **Redis 백엔드**: multi-worker 환경 필요시 전환 가능하나 단일 서버에서 과잉
- **Token bucket 알고리즘**: burst 처리에 유리하나 구현 복잡도 대비 이점 불분명
- **IP 기반 없이 전체 제한**: 특정 사용자의 악성 요청에 취약

## 결과
- 단일 노드에서 효율적인 rate limit 적용
- asyncio.Lock으로 동시성 안전
- `InMemoryRateLimiter.reset()`으로 테스트/관리 수동 초기화 지원
- Redis 확장 시 `InMemoryRateLimiter` 인터페이스를 그대로 구현체만 교체 가능
