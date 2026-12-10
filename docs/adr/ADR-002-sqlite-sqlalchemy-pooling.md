# ADR-002: SQLite + SQLAlchemy with StaticPool DB 설계

## 상태
적용 완료 (2026-07)

## 맥락
단일 서버 환경에서 채널 메타데이터, ActiveSession, 설정 등을 영구 저장할
DB가 필요. 다중 프로세스(Celery worker + FastAPI uvicorn)가 동시에 DB에
접근하므로 동시성 안전성이 요구됨.

## 결정
- **DB 엔진**: SQLite (별도 DB 서버 불필요, 파일 기반 백업 용이)
- **ORM**: SQLAlchemy 2.0 (선언적 매핑, type-safe 쿼리)
- **Pool class**: `StaticPool` — 단일 연결을 재사용, SQLite의
  single-writer 제약에 적합
- **WAL 모드**: `PRAGMA journal_mode=WAL` — 동시 읽기/쓰기 성능 향상
- **busy_timeout**: `PRAGMA busy_timeout=5000` — lock contention 시
  5초 대기 후 재시도
- **pool_pre_ping=True**: 연결 획득 시 ping으로 유효성 확인
- **pool_recycle=300**: 5분마다 연결 재생성 (장시간 유휴 연결 끊김 방지)

## 대안
- **PostgreSQL**: 단일 서버에 과잉, Docker 운영 부담
- **Redis**: 인메모리, 영속성 불안정, 복잡한 쿼리 불가
- **SQLite without WAL**: 동시 접근 시 `database is locked` 오류 빈발

## 결과
- FastAPI async + Celery sync 동시 접근에서 DB lock 충돌 없이 안정적 운영
- 파일 기반이라 `data/stream_record.db` 하나로 백업/복원 가능
- WAL 모드로 인해 `.db-wal`, `.db-shm` 파일이 생성됨 (`.gitignore` 필요)
