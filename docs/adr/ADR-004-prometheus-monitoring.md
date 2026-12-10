# ADR-004: Prometheus 메트릭 기반 모니터링

## 상태
적용 완료 (2026-07)

## 맥락
서비스 운영 상태(녹화 진행 수, 채널 수, 디스크 사용량, Redis 메모리,
Celery 큐 깊이)를 실시간으로 모니터링할 수단이 필요.
장애 감지, 용량 계획, 성능 병목 식별을 위해 메트릭 수집이 필수적.

## 결정
- **라이브러리**: `prometheus-client` 0.25.0
- **엔드포인트**: FastAPI `/metrics` (별도 포트/인증 없이 노출)
- **메트릭 종류**:
  - `streamrecorder_active_recordings` (Gauge): 현재 녹화 중인 채널 수
  - `streamrecorder_recordings_total` (Counter, platform label): 누적 녹화 완료 수
  - `streamrecorder_channel_check_seconds` (Histogram): 채널 라이브 체크 latency
  - `streamrecorder_channels_total` (Gauge, platform label): 등록 채널 수
  - `streamrecorder_disk_usage_percent` / `disk_free_gb` (Gauge): 디스크 사용률
  - `streamrecorder_redis_memory_bytes` (Gauge): Redis 메모리
  - `streamrecorder_celery_queue_depth` (Gauge): Celery 작업 큐
  - `streamrecorder_uptime_seconds` (Gauge): 서비스 가동 시간
  - `streamrecorder_active_sessions` (Gauge): 활성 녹화 세션 수
- **수집 방식**: `/metrics` 요청 시 `_collect_metrics()`에서 메모리 상태를
  읽어 게이지 갱신 후 최신 데이터 반환 (pull 모델)

## 대안
- **Push 모델 (Graphite/InfluxDB)**: 별도 수집기 필요, 설정 복잡
- **ELK 스택**: 로그 기반, 실시간 메트릭에 부적합
- **Prometheus Pushgateway**: 배치 작업에 적합하나 실시간 서비스에는 pull이 적합

## 결과
- Grafana + Prometheus 스택으로 대시보드 구성 가능
- `prometheus-client` 하나만 설치하면 추가 인프라 없이 즉시 사용 가능
- 단점: 서비스 재시작 시 Gauge 메트릭이 초기화됨 (Counter는 누적 유지)
