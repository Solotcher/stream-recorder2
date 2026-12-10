# ADR-006: API 인증 범위 확대 및 미들웨어 순서 정책

날짜: 2026-08-26
상태: 채택

## 배경

2026-08-26 통합 검수(P2-T4)에서 다음 결함이 확인되었다.

1. `_api_key_auth` 미들웨어가 `request.url.path.startswith("/api")`만 검사하여
   `/metrics`(Prometheus 지표), `/ws`(녹화 이벤트 실시간 브로드캐스트)가 무인증으로 노출됨.
2. 미들웨어 등록 순서 때문에 실행 순서가 trace → **auth** → rate-limit이 되어,
   인증 실패 요청이 레이트 리밋을 우회했다(무제한 brute force 가능).
3. API 키 비교가 일반 문자열 `!=`이라 타이밍 사이드채널에 노출.

## 결정

- **보호 대상**: `/api/*`(단 `/api/health` 제외), `/metrics`, `/ws`. WebSocket은
  핸드셰이크 시 query string `?api_key=` 로 검증(close code 4401).
- **공개 유지**: `/`, `/static/*`. 브라우저 내비게이션 GET에는 커스텀 헤더를 부착할 수
  없어 정적 셸까지 막으면 대시보드 자체가 사용 불가다. 셸에는 데이터가 없으므로
  데이터 엔드포인트만 보호하는 것으로 충분하다(프론트엔드는 localStorage 기반
  X-API-Key 주입으로 대응, 프론트 작업 Task 7).
- **실행 순서**: trace-id → rate-limit → auth (등록 순서는 역순). 이제 인증 실패
  요청도 리밋 카운터에 포함되어 brute force가 제한된다.
- **비교**: `secrets.compare_digest` 상수시간 비교 사용.

## 대안

- 세션 쿠키 + 로그인 페이지: 단일 운영자 도구에는 과설계. 채택하지 않음.
- 역프록시(mTLS/Basic Auth) 앞단 구성: 배포 환경 문서(linux_deployment)의 선택지로
  남기되, 앱 자체 방어는 본 ADR로 충족.

## 결과

- Docker HEALTHCHECK(`/api/health`)는 계속 무인증 동작한다.
- `/metrics` 스크레이퍼는 `X-API-Key` 헤더 구성이 필요해진다.
