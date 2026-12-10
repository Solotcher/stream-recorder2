# 대시보드 리디자인 + 진행률 가시화 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** B·배차표 디자인으로 대시보드를 전면 교체하고, 녹화·VOD·변환의 진행률을 실시간 가시화하며, VOD 진행률 소멸 결함(D-1~D-3)과 Celery 경로 무기록(D-0), remuxer 블라인드(D-4)를 근본 수정한다.

**Architecture:** P1 백엔드(VOD 진행률: 정규식 완화·하트비트·Celery 통합) → P2 프론트(CSS 토큰 테마·헤더 탭·설정 모달·작업 섹션 골격) → P3(remuxer·앱 내부 변환의 Redis 상태 보고 + `/api/remux/*` + UI 실연결). 상태 보고는 `vod_progress`의 Redis 패턴을, 명령 전달은 soop 워커 P2의 Redis 큐 패턴을 재사용한다.

**Tech Stack:** Python 3.11 / FastAPI / Celery+Redis / 바닐라 ES-module JS / pytest / ruff

**Spec:** `docs/superpowers/specs/2026-11-12-dashboard-redesign-design.md` (빌더 검증 반영 §8 포함)

## Global Constraints

- 바닐라 ES-module JS 유지(프레임워크 금지). 모든 fetch는 `apiFetch` 래퍼 경유.
- 라이트 기본 테마. localStorage 키 `sr_theme`, 값 `"light"|"dark"|"system"`.
- ruff 에러 0. `python -m pytest -q` 전체 통과(현 기준 957 passed / 1 skipped 이상, 회귀 0).
- 정적자산 `Cache-Control: no-cache` 미들웨어(`app/main.py` `_static_no_cache`) 유지.
- 접근성 바닥선: skip-link·aria 속성·키보드 포커스·`prefers-reduced-motion` 유지.
- 시크릿 마스킹 정책 유지(텔레그램 토큰·챗ID·rclone_remote — `_mask_secret`).
- 배포 시 활성 녹화 0건 확인 후 `docker compose up -d --build` (단계별 배포 가능).
- Redis 키 네임스페이스: VOD `vod_dl:{md5}`(현행), 변환잡 `remux_job:{md5}`, remuxer 현재상태 `remuxer:status`, remuxer 실패 `remuxer:failures`(해시·영속), remuxer 명령 `remuxer:commands`(리스트).

## Review Focus

1. 유튜브 진행 라인 변형(`of ~ 100.00MiB` 공백 포함, `at Unknown B/s ETA Unknown`) → percent·용량은 반드시 파싱돼야 한다 — Task 1 테스트.
2. Redis 미구동(로컬 개발)에서 진행률 쓰기 실패가 다운로드 자체를 죽이면 안 된다(현행 try/except 유지) — Task 2 테스트.
3. Celery 경로와 fallback의 이중 기록·이중 알림 — Celery 태스크는 runner만 호출하고 자체 알림 문구를 유지한다 — Task 2 테스트.
4. remuxer 컨테이너 재시작 후 실패 이력 소실 → Redis 해시 영속으로 목록 생존 — Task 7 테스트.
5. localStorage 접근 예외(프라이빗 모드 등)에서 테마 초기화가 페이지를 죽이면 안 된다(try/catch 방어) — Task 3 검증.

---

### Task 1: vod_progress 정규식 완화 + merging 상태 + 하트비트

**Files:**
- Modify: `app/services/vod_progress.py` (정규식 2종, `parse_ytdlp_progress`, 신규 `touch_download_progress`)
- Test: `tests/test_vod_progress.py` (기존 파일에 추가)

**Interfaces:**
- Consumes: 없음 (최초 작업)
- Produces:
  - `parse_ytdlp_progress(line: str) -> dict | None` — `of ~ 500.00MiB`(공백 허용)·`at Unknown B/s`·`ETA Unknown` 수용. speed/ETA 없는 부분 라인(`[download] 12.3% of ~ 120.50MiB`)도 수용 → `{"percent", "total_size", "speed", "eta"}` (없으면 빈 문자열).
  - `update_download_progress_sync(url, platform, title="", status="downloading", percent=0.0, speed="", eta="", total_size="")` — `status="merging"` 허용(TTL은 downloading과 동일 30초).
  - `touch_download_progress(url: str) -> bool` — 기존 키의 페이로드를 보존한 채 TTL 30초 연장. 키 없으면 False.

- [ ] **Step 1: 실패 테스트 작성** (`tests/test_vod_progress.py` 추가)

```python
def test_parse_estimated_size_unknown_speed():
    p = parse_ytdlp_progress("[download]   0.4% of ~ 500.00MiB at Unknown B/s ETA Unknown")
    assert p["percent"] == 0.4
    assert "500.00MiB" in p["total_size"]
    assert p["speed"] == "Unknown B/s"
    assert p["eta"] == "Unknown"


def test_parse_partial_line_without_speed_eta():
    p = parse_ytdlp_progress("[download]  12.3% of ~ 120.50MiB")
    assert p["percent"] == 12.3 and p["speed"] == "" and p["eta"] == ""


def test_touch_extends_ttl_and_preserves_payload(fake_redis):
    update_download_progress_sync(url="u", platform="youtube", percent=50.0)
    assert touch_download_progress("u") is True
    assert fake_redis.ttl(_make_redis_key("u")) > 0


def test_touch_missing_key_returns_false(fake_redis):
    assert touch_download_progress("nope") is False
```

- [ ] **Step 2: 테스트 실행 — 실패 확인**

Run: `python -m pytest tests/test_vod_progress.py -q`
Expected: 신규 4건 FAIL (정규식 미일치 / touch 미정의)

- [ ] **Step 3: 구현** — 정규식 2단계화: (a) 완전형 `\[download\]\s+([\d.]+)%\s+of\s+(~?\s*[\d.]+\w+)\s+at\s+(.+?)\s+ETA\s+(.+)` (b) 부분형 `\[download\]\s+([\d.]+)%\s+of\s+(~?\s*[\d.]+\w+)`. 파싱 순서: 기존 `_COMPLETION_RE` → (a) → (b). `touch_download_progress`는 GET→SET(동일 payload, ex=30), Redis 예외는 현행처럼 warning 로그 후 False.

- [ ] **Step 4: 테스트 통과 확인**

Run: `python -m pytest tests/test_vod_progress.py -q`
Expected: PASS (기존 테스트 포함 전부)

- [ ] **Step 5: 커밋**

```bash
git add app/services/vod_progress.py tests/test_vod_progress.py
git commit -m "fix(vod): relax progress regex for youtube, add merging status and heartbeat"
```

### Task 2: 스트리밍 러너 추출 + Celery 경로 통합 (D-0/D-3)

**Files:**
- Modify: `app/services/vod_downloader.py` (루프를 함수로 추출), `app/worker/tasks.py:53-79` (`download_vod_celery_task` 본문 교체)
- Test: `tests/test_vod_downloader.py` (추가)

**Interfaces:**
- Consumes: Task 1의 `parse_ytdlp_progress`·`touch_download_progress`
- Produces:
  - `run_ytdlp_with_progress(url: str, output_dir: str, platform: str) -> int` — sync. 초기 `status="downloading"` 기록 → Popen → stdout 드레인 스레드(현행 유지) → stderr 라인 루프: 제목/진행 파싱 기록, `[Merger]` 접두 라인 → `status="merging"` 기록, 15초 무기록 시 `touch_download_progress` 하트비트 → `proc.wait()` → rc 0: `status="completed", percent=100.0` / 비정상: `status="failed"`. **텔레그램 미발송**(호출자 책임). Redis 예외는 절대 전파 금지(다운로드 생존).
  - `download_vod_task`(async fallback) → 루프 삭제, `rc = await asyncio.to_thread(run_ytdlp_with_progress, url, output_dir, platform)` 후 기존 문구의 텔레그램 유지.
  - `download_vod_celery_task`(`tasks.download_vod`) → `subprocess.run` 캡처 블록 삭제, 동일 runner 호출 후 기존 알림 문구 유지.

- [ ] **Step 1: 실패 테스트 작성** (`tests/test_vod_downloader.py` 추가 — fake Popen으로 synthetic stderr 주입)

```python
def test_runner_records_downloading_merging_completed(fake_progress):
    rc = run_ytdlp_with_progress(
        "u", "/tmp", "youtube"
    )  # fake proc: stderr=[진행라인, "[Merger] Merging formats into \"x.mp4\""], returncode=0
    assert rc == 0
    states = [s["status"] for s in fake_progress.writes]
    assert states == ["downloading", "downloading", "merging", "completed"]


def test_runner_survives_redis_error(fake_progress_broken):
    rc = run_ytdlp_with_progress("u", "/tmp", "youtube")
    assert rc == 0  # Redis 예외가 전파되지 않음


def test_celery_task_uses_runner_once(monkeypatch, fake_runner):
    download_vod_celery_task("u")
    assert fake_runner.calls == [("u", settings.OUTPUT_DIR, "youtube")]
```

- [ ] **Step 2: 실패 확인**

Run: `python -m pytest tests/test_vod_downloader.py -q`
Expected: 신규 3건 FAIL (runner 미정의)

- [ ] **Step 3: 구현** — vod_downloader의 기존 Popen+루프 블록을 `run_ytdlp_with_progress`로 이동(동작 보존 + merging/하트비트 추가). Celery 태스크는 `_build_vod_command` 제거(러너 내부 사용) 후 runner 호출로 교체.

- [ ] **Step 4: 통과 확인** — `python -m pytest tests/test_vod_downloader.py tests/test_vod_progress.py tests/test_worker_monitor.py -q` → PASS

- [ ] **Step 5: 커밋**

```bash
git add app/services/vod_downloader.py app/worker/tasks.py tests/test_vod_downloader.py
git commit -m "fix(vod): single streaming runner with progress for celery and fallback paths"
```

### Task 3: 테마 시스템 (B 라이트/다크)

**Files:**
- Create: `frontend/theme.js`
- Modify: `frontend/style.css` (토큰화), `frontend/index.html` (모듈 import)

**Interfaces:**
- Produces (ES exports, `script.js`/`ui.js`가 import):
  - `initTheme() -> void` — localStorage 읽어 `document.documentElement.dataset.theme` 설정. 예외 시 "light" 폴백(try/catch).
  - `setTheme(mode: "light"|"dark"|"system") -> void` — 저장 + 적용. "system"은 `matchMedia('(prefers-color-scheme: dark)')` 해석.
  - `getTheme() -> "light"|"dark"` (현재 실제 적용값)
- CSS 토큰 (배차표 팔레트): 라이트 `:root{ --bg:#f6f7f9; --panel:#ffffff; --ink:#171a20; --rule:#d8dce3; --rule-strong:#171a20; --accent:#171a20; --live:#d92d20; --ok:#12805c; --sub:#6b7280; }`, 다크 `html[data-theme="dark"]{ --bg:#15181e; --panel:#1c2028; --ink:#e6e9f0; --rule:#2c313b; --rule-strong:#e6e9f0; --accent:#e6e9f0; --live:#ff7b72; --ok:#4cc38a; --sub:#8b93a5; }`

- [ ] **Step 1: 구현** — JS 테스트 인프라 없음(확인됨: 프론트 계약 테스트는 API 통합형). 방어 코드 필수: `localStorage` 접근 전 try/catch.
- [ ] **Step 2: 검증** — `node --check frontend/theme.js` → EXIT 0. `python -m pytest -q tests/test_api_modules.py` → PASS (기존 화면 미파손).
- [ ] **Step 3: 커밋**

```bash
git add frontend/theme.js frontend/style.css frontend/index.html
git commit -m "feat(ui): print theme token system with light default and dark variant"
```

### Task 4: 레이아웃 재구성 (헤더 탭 + 진행 우선 + 원클릭)

**Files:**
- Modify: `frontend/index.html`, `frontend/script.js`, `frontend/style.css`

**Interfaces:**
- Consumes: Task 3 `initTheme/setTheme`
- 보존 필수 id (`api.js`·테스트 결합): `vod-downloads-section`, `vod-downloads-list`, `stat-recording-value`, `stat-recording-dot`, `stat-recording-sub`, `btn_open_config`(헤더 ⚙로 이동, id 유지), `view-dashboard`, `view-scheduled`, `main-content`
- 구조: 사이드바 제거 → `<header>`: 좌측 로고+탭 2개(`data-view="dashboard"|"scheduled"`, 기존 `.nav-item` 클래스 재사용 가능) / 우측 ☀🌙 토글 + ⚙. 본문 순서: URL 원클릭 바(input+녹화 시작, 기존 핸들러 재사용) → 진행 중(요약 카드+활성 녹화 표) → 채널 목록 → 예약 뷰(현행).

- [ ] **Step 1: 마크업+CSS 재구성** (data-view 디스패치와 기존 id 전부 보존)
- [ ] **Step 2: 검증** — `node --check frontend/script.js` EXIT 0 + `python -m pytest -q` 전체 PASS + 수동 스모크(탭 전환·테마 토글·채널 토글·⏱ 모달)
- [ ] **Step 3: 커밋**

```bash
git add frontend/index.html frontend/script.js frontend/style.css
git commit -m "feat(ui): header-tab layout, progress-first ordering, one-line record bar"
```

### Task 5: 설정 모달 5탭 (백엔드 무변경)

**Files:**
- Modify: `frontend/index.html` (모달 마크업), `frontend/api.js` (로드/저장), `frontend/script.js` (이벤트), `frontend/style.css`

**Interfaces (기존 API 그대로 — 경로 확정 완료):**
- `GET /api/config` · `POST /api/config` (TELEGRAM_BOT_TOKEN/CHAT_ID, OUTPUT_DIR, RCLONE_PATH/REMOTE, FILENAME_PATTERN)
- `GET /api/cookies/status` · `POST /api/cookies/{platform}` (kick은 Task 8에서 status에 추가되면 자동 노출 — UI는 status 응답 기준 동적 렌더)
- `GET /api/log-level` · `POST /api/log-level` (DEBUG/INFO/WARNING/ERROR)
- 탭: 녹화(출력 폴더·파일명 패턴) / 알림(토큰·챗ID) / 업로드(rclone 2종) / 보안(쿠키 상태·등록, API 키 표시 전용 안내) / 시스템(테마 기본값 `setTheme`, 로그 레벨)
- 기본 화질·분할·병합 항목 없음(사용자 결정). 쿠키 "삭제" 없음(등록/갱신만).

- [ ] **Step 1: 구현** (마스킹 왕복 가드: 서버가 마스킹값을 에코하면 원본 보존 — 현행 POST 가드가 처리, UI는 값 그대로 전송)
- [ ] **Step 2: 검증** — `node --check frontend/api.js` EXIT 0 + `python -m pytest -q tests/test_api_modules.py tests/test_config_masking.py` PASS + 수동 E2E(저장→재오픈→마스킹값 표시)
- [ ] **Step 3: 커밋**

```bash
git add frontend/index.html frontend/api.js frontend/script.js frontend/style.css
git commit -m "feat(ui): settings modal with five tabs wired to existing config endpoints"
```

### Task 6: VOD 카드 개선 + 작업 섹션 골격

**Files:**
- Modify: `frontend/api.js` (`_renderVodCard`), `frontend/index.html` (작업 섹션 컨테이너), `frontend/style.css`

**Interfaces:**
- Produces: `_renderVodCard` statusText에 `'merging': '병합 중'` 추가(barColor는 info). [취소] 버튼 없음(Q3 결정).
- 작업 섹션 컨테이너: `<section id="work-jobs-section" hidden>` + `<div id="work-jobs-list">` + `[실패 전체 재시도]` 버튼(`btn_retry_all_jobs`). Task 9 전까지 응답 없으면 `hidden` 유지.

- [ ] **Step 1: 구현** — [ ] **Step 2: 검증** — `node --check frontend/api.js` EXIT 0 + 전체 스위트 PASS — [ ] **Step 3: 커밋**

```bash
git add frontend/api.js frontend/index.html frontend/style.css
git commit -m "feat(ui): vod merging status display and work jobs section skeleton"
```

### Task 7: remuxer Redis 보고 + 명령 수신

**Files:**
- Modify: `scripts/remuxer.py`, `docker-compose.yml` (remuxer 서비스에 `REDIS_URL` 환경변수 추가)
- Create: `tests/test_remuxer.py` (fake redis)

**Interfaces:**
- Produces:
  - 현재 작업 보고: `remuxer:status` 키 = JSON 배열 `[{file, state: "remuxing"|"queued", percent}]`, TTL 60초 하트비트(ffmpeg -progress 파싱 또는 출력 크기 기반 percent — remuxer 재량, 스펙 §6).
  - 실패 기록: 해시 `remuxer:failures` field=절대경로 → JSON `{retries, last_error, last_attempt, next_retry}` **영속(TTL 없음)**, 성공 시 field 삭제. (Review Focus #4)
  - 명령 수신: 백그라운드 폴링(1초) `remuxer:commands` → `{"action":"retry","path":...}` 수신 시 retry_queue 즉시 재등록. 큐 메시지는 소비 시 삭제.
  - Redis 미구동/예외 시 조용히 스킵(녹화·변환 동작 무영향).
- Consumes: 없음 (remuxer는 stdlib + redis 패키지만 — 앱 모듈 import 금지)

- [ ] **Step 1: 실패 테스트** (`tests/test_remuxer.py` — fake redis 클라이언트 주입)

```python
def test_failure_recorded_to_hash(fake_redis):
    worker._record_failure("/app/output/a.ts", "rc=1", next_retry=123.0)  # 서명은 구현 단계 확정
    assert "/app/output/a.ts" in fake_redis.hgetall("remuxer:failures")


def test_success_clears_failure(fake_redis): ...
def test_command_enqueues_retry(fake_redis): ...
def test_redis_error_does_not_kill_loop(fake_redis_broken): ...
```

- [ ] **Step 2: 실패 확인** — `python -m pytest tests/test_remuxer.py -q` → FAIL — [ ] **Step 3: 구현** — [ ] **Step 4: 통과** — [ ] **Step 5: 커밋**

```bash
git add scripts/remuxer.py docker-compose.yml tests/test_remuxer.py
git commit -m "feat(remuxer): redis status reporting, persistent failure log, retry command listener"
```

### Task 8: 앱 내부 변환 보고 + /api/remux API + kick 쿠키

**Files:**
- Create: `app/services/job_status.py` (`report_job`), `app/api/remux.py` (라우터), `tests/test_remux_api.py`
- Modify: `app/services/webm_converter.py` (`convert_webm_to_mp4` 시작/종료 보고), `app/services/merger.py` (`process_remuxing` 시작/종료 보고), `app/worker/tasks.py` (retry 태스크), `app/api/endpoints.py` (라우터 포함 — `app.include_router(api_router, prefix="/api")` 체계), `app/api/config_routes.py:37` (`/cookies/status` 플랫폼 목록에 `kick` 추가)

**Interfaces:**
- Produces:
  - `report_job(kind: str, path: str, state: str, percent: float = 0.0, detail: str = "") -> None` — key `remux_job:{md5(path)}`, JSON `{kind, path, state: "running"|"completed"|"failed", percent, detail, updated_at}`, TTL running 60초 / completed·failed 600초. Redis 예외 무시(경로 보호).
  - `GET /api/remux/status` → `{"jobs": [app_job 스캔 결과], "remuxer_failures": [remuxer:failures 해시 역직렬화]}` (Redis 부재 시 빈 배열 — 200).
  - `POST /api/remux/retry` body `{"path": str}` → 확장자 분기: `.ts` → `remuxer:commands` LPUSH `{"action":"retry","path"}`; `.webm`/`_part.webm` → Celery `tasks.retry_conversion` 디스패치. `OUTPUT_DIR` 밖 경로는 400(경로 탈출 차단 — `test_safe_stream_args` 계약 정신 준수). 응답 `{"status": "queued"}`.
  - `tasks.retry_conversion(webm_path: str)` → `convert_webm_to_mp4(webm_path)` 재실행 → 성공 시 동일 베이스의 파트가 전부 mp4면 `merger.process_remuxing(base, channel_name)` 재호출(channel_name은 경로에서 추출).
- Consumes: Task 7의 `remuxer:commands`/`remuxer:failures` 키 규약

- [ ] **Step 1: 실패 테스트** (`tests/test_remux_api.py` — TestClient + mock, `test_api_modules.py` 스타일)

```python
def test_status_aggregates_jobs_and_failures(...): ...
def test_retry_ts_pushes_command(mock_redis): ...
def test_retry_webm_dispatches_celery(mock_celery): ...
def test_retry_path_outside_output_dir_returns_400(...): ...
def test_kick_listed_in_cookie_status(...): ...
```

- [ ] **Step 2: 실패 확인** — Run: `python -m pytest tests/test_remux_api.py -q` → FAIL — [ ] **Step 3: 구현** — [ ] **Step 4: 통과** (`tests/test_webm_converter.py tests/test_merger.py tests/test_config_masking.py` 회귀 포함) — [ ] **Step 5: 커밋**

```bash
git add app/services/job_status.py app/api/remux.py app/api/endpoints.py app/services/webm_converter.py app/services/merger.py app/worker/tasks.py app/api/config_routes.py tests/test_remux_api.py
git commit -m "feat(remux): job status reporting, remux status/retry api, kick cookie status"
```

### Task 9: 작업 섹션 실연결 + 전체 검증

**Files:**
- Modify: `frontend/api.js` (폴링·렌더·재시도), `frontend/script.js` (버튼 이벤트)

**Interfaces:**
- Consumes: Task 8 `GET /api/remux/status`·`POST /api/remux/retry`, Task 6의 `work-jobs-section`/`work-jobs-list`/`btn_retry_all_jobs`
- Produces: `fetchRemuxJobs() — 5초 간격 폴링(활성 잡 있을 때만 지속, 없으면 중지 — fetchVodDownloads 패턴)`, 행 렌더(kind: 변환/병합/remuxer 구분 배지, 실패 행에 횟수·마지막 오류·다음 자동 재시도), 개별 [재시도] → POST 후 즉시 재조회, 전체 재시도 → 실패 목록 순차 POST.

- [ ] **Step 1: 구현** — [ ] **Step 2: 검증** — `node --check frontend/api.js` EXIT 0 + `ruff check .` 에러 0 + `python -m pytest -q` 전체 PASS — [ ] **Step 3: 배포·E2E 체크리스트** (활성 녹화 0 확인 후 재빌드): 유튜브 VOD 진행률 시작→완료 섹션 생존 / SOOP 변환·병합 표시 / 실패 재시도 버튼 동작 / 라이트↔다크 전환 유지 — [ ] **Step 4: 커밋**

```bash
git add frontend/api.js frontend/script.js
git commit -m "feat(ui): work jobs live polling and retry actions"
```
