# Stream Recorder2 — 작업 인수인계서 (Handoff Document)

## 📋 프로젝트 개요
- **프로젝트**: Stream Recorder2 — 7개 플랫폼(치지직, SOOP, 트위치, 유튜브, 틱톡, 킥, 인스타그램) 라이브 방송 자동 녹화 시스템
- **기술 스택**: Python 3.11+ / FastAPI / APScheduler / Celery+Redis / SQLite / Docker Compose
- **현재 상태**: Phase 1~4 전부 완료 — 검수 차단 이슈 18건 전량 해소
- **테스트 현황**: 733 passed / 1 skipped / 0 failed

---

## 🏁 완료된 작업 요약

### Phase 1 — 배포 차단 해소 (PR #1~2)
| 커밋 | 내용 |
|------|------|
| `252fcef` | `cryptography`/`httpx` 의존성 추가, `redis==6.4.0` 핀 충돌 해결 |
| `77e4f47` | `.gitignore` 수정: `tests/` `docs/` `work_log.md` 추적 복구, ruff 자동수정(208건) + 수동 12건 |

### Phase 2 — 보안 강화 (PR #3~7)
| 커밋 | Task | 핵심 변경 |
|------|------|-----------|
| `53338d0` | T3 | `safe_stream_args.py`: resolution/stream_url 화이트리스트 → argv 옵션주입(RCE) 차단 |
| `b3c328e` | T4 | 인증 전면화(모든 `/api*`, `/metrics`, `/ws`), 미들웨어 순서 수정(trace→ratelimit→auth), ADR-006 |
| `a57e3b0` | T5 | CORS 기본값 `*`→`""`(동일출처), Redis 포트 호스트 게시 제거 |
| `8615ca1` | T6 | `ConfigRequest` field_validator 3종(RCLONE_PATH/FILENAME_PATTERN/OUTPUT_DIR) |
| (최신) | T7 | 프론트엔드 `apiFetch` 래퍼(X-API-Key 자동부착+401 재시도) + WS 토큰 |

### Phase 3 — 정합성 버그 (PR #8~14)
| 커밋 | Task | 핵심 변경 |
|------|------|-----------|
| `f9136ed` | T8 | 녹화 플래그 동기 선점(`try_mark_recording`) — 이중 기동 레이스 제거 |
| `e36efb0` | T9 | `spawn_background_task` 중앙 유틸 + 11곳 치환 + 종료 시 drain |
| `73ad808` | T10 | `/api/api/*` 이중 prefix 해소, 통합 헬스 `/api/health` 승계 |
| `d54e8e0` | T11 | `config.py` `os.getenv` 이중 메커니즘 제거, `pydantic-settings` 단일화 |
| `3955c4a` | T12 | `PID_FILE` 함수화 — 테스트 격리 결함 근본 수정 |

---

## 📊 현재 품질 지표
| 지표 | 값 |
|------|-----|
| 테스트 통과 | 733 passed / 1 skipped / 0 failed |
| Lint 에러 | 0 |
| 보안 게이트 | 클린 설치 + Fernet 라운드트립 통과, 의존성 충돌 해결 |
| 커밋 | 총 24건 (Phase 1~4 누적) |

---

## ✅ Phase 4 완료 내역 (마무리)

| Task | 커밋 | 결과 |
|------|------|------|
| T13 RuntimeGuard 실기동 연결 | `06cdb4c` | app/worker/remuxer 3진입점 연결 + **이중기동 실측**(2번째 인스턴스 exit 3, 차단 로그 확인). celery는 `worker_ready` 시그널 연결(모듈레벨 선점 시 uvicorn이 worker 잠금 흡수하는 문제 회피) |
| T14 config_validator 기동 검증 | `ab2d141` | `validate_runtime_environment`을 to_thread로 lifespan 연결(asyncio.run 충돌 회피), ok=False 시 SystemExit |
| T15 backoff FSM 폐기 | `cd427db` | 데드코드 4메서드+2속성+테스트 8건 제거 |
| T16 Docker 헬스체크 분리 | `6ddcf13` | celery/remuxer `disable: true`, obsolete `version:` 제거 |
| T17 README 정합화 | `444a657` | Turnstile/aria2c/DASH/crop/컨테이너 수/테스트 수 정정, 체크리스트 3항 추가 |
| T18 무단언 테스트 보강 | `af82c09` | 8건 관측 가능 단언으로 재작성 → **숨어있던 실버그 발견·수정**(`3fe3490`: 조기 반환 경로가 타 태스크 녹화 상태를 붕괴하던 finally 무조건 정리 결함) |

---

## 💻 다른 환경에서 이어서 작업하기

### 1. 저장소 클론 & 의존성 설치
```bash
git clone <repo-url>
cd "Stream Recorder2"

# 클린 설치 검증 (Phase 1 검증대로)
python -m venv .venv
./.venv/Scripts/activate   # Windows
pip install -r requirements.txt  # cryptography/httpx/redis==6.4.0 포함

# 검증
python -c "from app.core.config import settings; from app.utils.secret_manager import encrypt_secret_value; print('IMPORT_OK')"
```

### 2. 테스트 실행
```bash
# 전체 스위트 (약 4분)
python -m pytest -q

# 특정 영역만
python -m pytest tests/test_recorder_race.py -q       # T8 레이스
python -m pytest tests/test_async_tasks.py -q         # T9 유틸
python -m pytest tests/test_health_api.py -q          # T10 헬스
python -m pytest tests/test_process_state.py -q       # T12 PID_FILE
```

### 3. Docker 실행 (선택)
```bash
docker compose up -d --build
# 헬스체크 확인: curl http://localhost:8000/api/health
```

### 4. 환경 변수 설정 (필요 시)
```bash
cp .env.example data/.env
# data/.env 편집: TELEGRAM_BOT_TOKEN, API_KEY 등 설정
```

---

## 🔑 핵심 설계 결정 (ADR)

| ADR | 내용 |
|-----|------|
| ADR-001 | Fernet 대칭 암호화로 시크릿 관리 (`data/.key` + `data/.env` 암호화) |
| ADR-002 | SQLite + SQLAlchemy + WAL 모드 |
| ADR-003 | Rate Limiter: IP당 60req/min (슬라이딩 윈도우) |
| ADR-004 | Prometheus 메트릭 `/metrics` (Prometheus 전용), `/api/health`는 시스템 상태 |
| ADR-005 | 의존성 관리: `celery[redis]==5.6.3` + `redis==6.4.0` 고정 |
| **ADR-006** | **API 인증 범위**: `/api/*`(health 제외), `/metrics`, `/ws` 보호; `/`, `/static` 공개 |

---

## ⚠️ 알려진 이슈 / 주의사항

1. **플레이키 1건**: `test_load_pids_no_file` (Task 12로 근본 해결 완료, 2연속 green으로 검증)
2. **로컬 Redis 미구동 시**: `/api/health` 응답 `status: "degraded"` 반환 — CI/CD에서는 Redis 필수
3. **Docker Compose**: Redis 포트 미게시(내부 통신만), `ALLOWED_ORIGINS` 기본값 빈 문자열(동일출처)
4. **프론트엔드 인증**: `localStorage.getItem('sr2_api_key')` 사용, 401 시 prompt 재시도

---

## 📂 주요 파일 위치 (빠른 참조)

| 영역 | 파일 |
|------|------|
| 메인 진입점 | `app/main.py` |
| 설정 | `app/core/config.py` |
| 녹화 핵심 | `app/services/recorder.py`, `app/services/scheduler.py` |
| 보안 유틸 | `app/utils/safe_stream_args.py`, `app/utils/safe_id.py`, `app/utils/secret_manager.py` |
| 비동기 태스크 | `app/utils/async_tasks.py` |
| 프로세스 상태 | `app/utils/process_state.py` |
| 라우터 | `app/api/health.py`, `app/api/log_level.py`, `app/api/config_routes.py` |
| 테스트 픽스처 패턴 | `tests/test_process_state.py::_isolate_pid_file` (monkeypatch DATA_DIR) |

---

## 📝 작업 재개 체크리스트

- [ ] `git status` → clean 확인
- [ ] `python -m pytest tests/test_recorder_race.py -q` (T8 회귀 확인)
- [ ] `python -m pytest tests/test_async_tasks.py -q` (T9 유틸)
- [ ] `python -m pytest tests/test_health_api.py -q` (T10 헬스)
- [ ] `python -m pytest tests/test_process_state.py -q` (T12 PID_FILE)
- [ ] `ruff check .` → 0 에러
- [ ] Phase 4 Task 13~18 순차 진행

---

> **작성일**: 2026-09-24 (예약녹화 기능 완료로 갱신)
> **작성자**: Sisyphus (ox-alpha)
> **최신 기능**: 예약녹화 — 외부 체크(`scripts/check_and_record.ps1|sh`) + 수동 트리거 + TikTok FLV 직접 수집(ffmpeg `-c copy`, 싱크 무드리프트) + duration 자동 종료. 사용법: README "Scheduled Recording" 섹션 / 설계: ADR-007
> **남은 검증**: 실계정 라이브 스트리머 1회 E2E (스케줄러에 스크립트 등록 후 녹화 파일·대시보드 표시·자동 정지 확인)

---

> **검수 수정(18 태스크) + 예약녹화 기능(7 태스크) 전량 완료.** 운영 중 이미지는 2026-09-24 빌드(da294cf)로 교체 완료.