# Quick-Wins 배치 구현 계획 v2 (팀 병렬 실행판)

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** 3팀 탐색(2026-11-25, logs/work.log)의 소공수·고가치 8건을 구현한다 — 디스크 알림, 주간 백업, 쿠키 만료 점검, Discord 발송, 녹화 메트릭, 화질 UI, 로그 로테이션, CI 게이트.

**Architecture:** 신규 구조 없이 기존 체계에 연결만 한다 — APScheduler 잡 3개 추가, prom_exporter 카운터를 후처리 디스패치에 inc, 텔레그램 발송 choke point에 Discord 동시 발송, 프론트는 이미 존재하는 백엔드 파라미터를 전송.

**Tech Stack:** Python 3.12+ / FastAPI / APScheduler / pytest(+pytest-asyncio) / aiohttp / 바닐라 JS(`node --check`) / GitHub Actions

**Spec:** logs/work.log 2026-11-25 08:15 항목(3팀 보고) · 기존 결함 대장은 재지적 금지

**범위 밖(사용자 결정 대기):** F4 remuxer 경로 업로드(의도 확인), 자막 자동 연계(별도 프로젝트 방향), 중형 6건(아카이브 브라우저 등), VOD 다운로드 메트릭(카운터 의미 혼합 방지 — 다음 배치).

## v2에서 고친 v1 오류 (실측 근거)

| v1 | 실측 | v2 |
|---|---|---|
| `monkeypatch.setattr(sched, "_backup_paths", ("/app/data", ...))` | 함수 호출부에서 tuple 호출 → TypeError | `_backup_paths()` 함수 + 테스트는 `lambda: (...)` 패치 |
| `Path(__file__).parents[1]` = `/app/app` | 파일은 `/app/app/services/scheduler.py` | `settings.DATA_DIR` 사용, backups는 그 형제 디렉토리 |
| `app.services.uploader.spawn_background_task` 패치 | uploader에 그 심볼 없음. scheduler가 이미 `app.utils.async_tasks.spawn_background_task` 임포트 | scheduler의 기존 임포트 재사용 |
| `await ms.validate_soop_cookie()` | `validate_soop_cookie`/`validate_chzzk_cookie`는 **동기 함수**(config_routes가 `asyncio.to_thread`로 호출) | 구현·테스트 모두 sync 검증기를 `asyncio.to_thread`로 |
| Discord 테스트가 `ClientSession.post`에 async side_effect | `async with`가 코루틴을 받아 실패 | FakeSession/FakeResponse 클래스로 `aiohttp.ClientSession` 자체를 교체 |
| README를 Task 2·3·4가 각각 수정 | 3중 충돌 | README는 오케스트레이터 Task 9 전담 |
| Task 1·3 테스트를 `test_scheduler_cleanup.py`에 추가 | 해당 파일은 디스크 정리 전용 + AsyncMock 미임포트 | 신규 `tests/test_monitor_alerts.py` |
| `FailureStreakGate`가 monitor_service에 이미 있다고 가정 | 임포트 없음(recorder/scheduler만 사용) | 명시 임포트 추가 |

## Global Constraints

- 신규 의존성 금지 — aiohttp는 telegram_bot이 이미 사용.
- `scripts/`(remuxer/recovery)는 표준 라이브러리 전용 — 이번 배치는 scripts/ 수정 없음.
- 알림 실패가 잡·파이프라인을 죽이지 않는다 — 기존 예외 흡수 패턴 유지.
- 사용자 노출 문구는 한국어. 커밋은 오케스트레이터가 팀별 1개씩.
- **팀 규칙:** 자기 소유 파일만 수정, `git commit` 금지, 자기 범위 테스트만 실행(전체 스위트는 오케스트레이터 1회).

## 팀 토폴로지 (파일 소유권 — 충돌 없음)

| 팀 | Task | 소유 파일 | 검증 |
|---|---|---|---|
| A 모니터 | 1+3 | `app/services/monitor_service.py`, `tests/test_monitor_alerts.py`(신규) | `pytest tests/test_monitor_alerts.py` |
| B 백업·로그 | 2+7 | `app/services/scheduler.py`, `tests/test_backup_job.py`(신규), `docker-compose.yml` | `pytest tests/test_backup_job.py` + `docker compose config --quiet` |
| C 알림·메트릭 | 4+5 | `app/utils/telegram_bot.py`, `app/services/post_processing.py`, `app/services/prom_exporter.py`, `tests/test_notify_channels.py`(신규), `tests/test_prom_exporter.py` | `pytest tests/test_notify_channels.py tests/test_prom_exporter.py` |
| D 프론트·CI | 6+8 | `frontend/index.html`, `frontend/api.js`, `frontend/script.js`, `.github/workflows/ci.yml`, `.github/dependabot.yml`(신규) | `node --check` + YAML 파싱 |
| O 오케스트레이터 | 9 | `README.md`, `logs/work.log`, 대장 | 전체 pytest + 빌드/배포 실측 |

---

### Task 1: 디스크 사용률 임계치 텔레그램 알림 (A)

**Files:** Modify `app/services/monitor_service.py`; Test `tests/test_monitor_alerts.py`(신규)

**Interfaces:** Consumes `check_disk_health()`(인자 없음, dict) · `send_error_alert`(모듈 임포트됨) · `FailureStreakGate`(`app/utils/alert_suppressor.py` — 신규 임포트). Produces `check_disk_usage_and_alert()` + `_disk_alert_gate`.

- [ ] **Step 1: 실패 테스트** — `tests/test_monitor_alerts.py`:
```python
"""디스크·쿠키 모니터 알림 계약 (quick-wins #2/#5)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.asyncio
async def test_disk_critical_alerts_once(monkeypatch):
    from app.services import monitor_service as ms

    async def fake_health():
        return {"status": "critical", "percent_used": 96.5, "free_gb": 1.0}

    monkeypatch.setattr(ms, "check_disk_health", fake_health)
    monkeypatch.setattr(ms, "_disk_alert_gate", ms.FailureStreakGate())
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_disk_usage_and_alert()
        await ms.check_disk_usage_and_alert()
    alert.assert_awaited_once()  # streak 내 1회만


@pytest.mark.asyncio
async def test_disk_warning_no_alert_and_resets_gate(monkeypatch):
    from app.services import monitor_service as ms

    async def fake_health():
        return {"status": "warning", "percent_used": 85.0, "free_gb": 20.0}

    gate = ms.FailureStreakGate()
    assert gate.should_alert("disk_critical") is True  # 이미 알림한 상태를 만들고
    monkeypatch.setattr(ms, "_disk_alert_gate", gate)
    monkeypatch.setattr(ms, "check_disk_health", fake_health)
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_disk_usage_and_alert()
    alert.assert_not_awaited()
    assert gate.should_alert("disk_critical") is True  # reset 후 다시 알림 자격
```

- [ ] **Step 2: RED** — `pytest tests/test_monitor_alerts.py -q` → `check_disk_usage_and_alert` 부재 FAIL.
- [ ] **Step 3: 구현** — monitor_service.py 상단 `from app.utils.alert_suppressor import FailureStreakGate`, `_disk_alert_gate = FailureStreakGate()`, 함수:
```python
async def check_disk_usage_and_alert() -> None:
    """디스크 critical(>95%) 진입 시 1회 알림 — warning 이하 복귀 시 gate 리셋."""
    try:
        health = await check_disk_health()
    except Exception as exc:
        logger.warning(f"[Monitor] 디스크 상태 확인 실패(무시): {exc}")
        return
    status = health.get("status")
    if status == "critical":
        if _disk_alert_gate.should_alert("disk_critical"):
            await send_error_alert(
                "System",
                "Disk Monitor",
                f"디스크 사용률 {health.get('percent_used')}% "
                f"(여유 {health.get('free_gb')}GB) — 녹화 실패 위험",
            )
            logger.warning("[Monitor] 디스크 임계치 초과 알림 발송")
    elif status in ("ok", "warning"):
        _disk_alert_gate.reset("disk_critical")
```
  `init_monitor_scheduler`의 redis 잡 아래에 `trigger="interval", minutes=30, id="disk_usage_monitor", name="Disk Usage Monitor", replace_existing=True`.
- [ ] **Step 4: GREEN** — 같은 명령 PASS.

### Task 3: 쿠키 만료 일일 점검 (A)

**Interfaces:** `get_platform_cookies(platform) -> dict` · 검증기 2종은 **동기** `-> dict`(`ok`/`status`). Produces `check_cookie_expiry()` + `_COOKIE_VALIDATORS`.

- [ ] **Step 1: 테스트 추가** — 같은 파일:
```python
@pytest.mark.asyncio
async def test_cookie_expired_alerts_failed_platform_only(monkeypatch):
    from app.services import monitor_service as ms

    monkeypatch.setattr(ms, "get_platform_cookies", lambda p: {"x": "y"})
    monkeypatch.setattr(
        ms,
        "_COOKIE_VALIDATORS",
        {
            "soop": lambda cookies: {"ok": True, "status": "ok"},
            "chzzk": lambda cookies: {"ok": False, "status": "expired"},
        },
    )
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_cookie_expiry()
    assert alert.await_count == 1
    assert "chzzk" in str(alert.await_args.args)


@pytest.mark.asyncio
async def test_cookie_empty_and_network_error_are_silent(monkeypatch):
    from app.services import monitor_service as ms

    monkeypatch.setattr(ms, "get_platform_cookies", lambda p: {} if p == "soop" else {"x": "y"})

    def boom(cookies):
        raise RuntimeError("net down")

    monkeypatch.setattr(ms, "_COOKIE_VALIDATORS", {"soop": lambda c: {"ok": True}, "chzzk": boom})
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_cookie_expiry()
    alert.assert_not_awaited()
```

- [ ] **Step 2: RED** → FAIL.
- [ ] **Step 3: 구현**:
```python
from app.utils.cookie_manager import (
    get_platform_cookies,
    validate_chzzk_cookie,
    validate_soop_cookie,
)

_COOKIE_VALIDATORS = {"soop": validate_soop_cookie, "chzzk": validate_chzzk_cookie}


async def check_cookie_expiry() -> None:
    """등록 쿠키를 하루 1회 검증 — 만료는 '조용한 녹화 누락'의 원인."""
    for platform, validator in _COOKIE_VALIDATORS.items():
        cookies = get_platform_cookies(platform)
        if not cookies:
            continue
        try:
            result = await asyncio.to_thread(validator, cookies)
        except Exception as exc:
            logger.warning(f"[Monitor] {platform} 쿠키 검증 실패(무시): {exc}")
            continue
        if result.get("ok") is False and result.get("status") != "unverifiable":
            await send_error_alert(
                "System",
                "Cookie Monitor",
                f"{platform} 쿠키 만료/무효({result.get('status')}) — 재등록 필요",
            )
```
  `init_monitor_scheduler`에 `trigger="interval", hours=24, id="cookie_expiry_check", name="Cookie Expiry Check"`.
- [ ] **Step 4: GREEN** — Task 1+3 테스트 전부 PASS.

### Task 2: 주간 백업 잡 + 원격 보관 (B)

**Files:** Modify `app/services/scheduler.py`; Test `tests/test_backup_job.py`(신규)
**Interfaces:** `settings.DATA_DIR` · `run_backup(data_dir, backup_dir, keep)`(`scripts.backup_data`, `scripts/__init__.py` 존재 확인됨) · `upload_file`(uploader, RCLONE 미설정 시 무음 스킵) · scheduler 기존 `spawn_background_task`.

- [ ] **Step 1: 실패 테스트**:
```python
"""주간 백업 잡 계약 (quick-wins #1)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.asyncio
async def test_backup_creates_archive_and_spawns_upload(monkeypatch):
    from app.services import scheduler as sched

    monkeypatch.setattr(sched, "_backup_paths", lambda: ("/data", "/backups"))
    spawned = []

    def fake_spawn(coro, **kwargs):
        spawned.append(kwargs)
        coro.close()  # 미대기 코루틴 경고 방지

    with (
        patch("scripts.backup_data.run_backup", return_value="/backups/data-x.zip") as bk,
        patch.object(sched, "upload_file", new=AsyncMock()) as up,
        patch.object(sched, "spawn_background_task", side_effect=fake_spawn),
    ):
        await sched.run_scheduled_backup()

    bk.assert_called_once_with("/data", "/backups", 20)
    up.assert_called_once_with("/backups/data-x.zip", "backup")
    assert spawned == [{"name": "backup-upload"}]


@pytest.mark.asyncio
async def test_backup_failure_is_swallowed(monkeypatch):
    from app.services import scheduler as sched

    monkeypatch.setattr(sched, "_backup_paths", lambda: ("/data", "/backups"))
    with patch("scripts.backup_data.run_backup", side_effect=OSError("disk full")):
        await sched.run_scheduled_backup()  # 예외가 밖으로 나오면 FAIL
```

- [ ] **Step 2: RED** → FAIL.
- [ ] **Step 3: 구현** — scheduler.py 상단에 `from app.services.uploader import upload_file` 추가, 함수:
```python
def _backup_paths() -> tuple[str, str]:
    data_dir = os.path.normpath(settings.DATA_DIR)
    return data_dir, os.path.join(os.path.dirname(data_dir), "backups")


async def run_scheduled_backup() -> None:
    """주 1회 data/ 백업 + 원격 보관 — 실패가 스케줄러 잡을 죽이지 않는다."""
    from scripts.backup_data import run_backup

    data_dir, backup_dir = _backup_paths()
    try:
        archive = await asyncio.to_thread(run_backup, data_dir, backup_dir, 20)
    except Exception as exc:
        logger.error(f"[Scheduler] 백업 실패: {exc}")
        return
    logger.info(f"[Scheduler] 백업 완료: {archive}")
    try:
        spawn_background_task(upload_file(archive, "backup"), name="backup-upload")
    except Exception as exc:
        logger.warning(f"[Scheduler] 백업 원격 보관 실패(무시): {exc}")
```
  `init_scheduler`의 기존 add_job 블록 끝에 `IntervalTrigger(days=7), id="data_backup", name="Weekly Data Backup", replace_existing=True`.
- [ ] **Step 4: GREEN** — `pytest tests/test_backup_job.py -q`.

### Task 7: compose 로그 로테이션 + backups 볼륨 (B)

- [ ] `services:` 앞에 `x-default-logging: &default-logging`(driver json-file, max-size 10m, max-file "3") 정의.
- [ ] 8개 서비스(`stream-recorder`·`redis`·`bgutil-pot`·`celery_worker`·`remuxer`·`soop_worker`·`recovery_init`·`recovery_worker`) 각각에 `logging: *default-logging`.
- [ ] `stream-recorder.volumes`에 `- ./backups:/app/backups`(주석: 주간 백업 영속).
- [ ] 검증 `docker compose config --quiet` → 종료코드 0.

### Task 4: Discord 웹훅 동시 발송 (C)

**Files:** Modify `app/utils/telegram_bot.py`; Test `tests/test_notify_channels.py`(신규)
**Interfaces:** `settings.DISCORD_WEBHOOK_URL`(config.py:23, 현재 사용처 0). `send_telegram_message` 반환 계약 불변.

- [ ] **Step 1: 실패 테스트**:
```python
"""Discord 웹훅 동시 발송 계약 (quick-wins #6)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _FakeResponse:
    status = 204

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, **kwargs):
        _FakeSession.calls.append((url, kwargs))
        return _FakeResponse()

    calls = []


@pytest.mark.asyncio
async def test_discord_posts_plain_text_when_configured(monkeypatch):
    from app.utils import telegram_bot as tb

    _FakeSession.calls = []
    monkeypatch.setattr(tb.settings, "TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(tb.settings, "TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(tb.settings, "DISCORD_WEBHOOK_URL", "https://discord/webhook")
    monkeypatch.setattr(tb.aiohttp, "ClientSession", _FakeSession)
    # 텔레그램 HTTP도 같은 FakeSession을 타므로 성공(200)으로 맞춘다
    _FakeResponse.status = 200

    ok = await tb.send_telegram_message("<b>테스트</b> 알림")

    assert ok is True
    discord = [c for c in _FakeSession.calls if "discord/webhook" in c[0]]
    assert len(discord) == 1
    content = discord[0][1]["json"]["content"]
    assert "테스트" in content and "<b>" not in content


@pytest.mark.asyncio
async def test_discord_skipped_when_unset(monkeypatch):
    from app.utils import telegram_bot as tb

    _FakeSession.calls = []
    monkeypatch.setattr(tb.settings, "TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(tb.settings, "TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(tb.settings, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(tb.aiohttp, "ClientSession", _FakeSession)
    _FakeResponse.status = 200

    ok = await tb.send_telegram_message("본문")

    assert ok is True
    assert not [c for c in _FakeSession.calls if "discord/webhook" in c[0]]
```

- [ ] **Step 2: RED** → FAIL.
- [ ] **Step 3: 구현** — `import re` 추가, `_post_discord(message)`:
```python
async def _post_discord(message: str) -> None:
    """Discord 웹훅 동시 발송 — 텔레그램 HTML 태그를 제거한 plain text."""
    webhook = settings.DISCORD_WEBHOOK_URL
    if not webhook:
        return
    plain = re.sub(r"<[^>]+>", "", message)[:1900]
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.post(webhook, json={"content": plain}, timeout=10) as response,
        ):
            if response.status not in (200, 204):
                logger.warning(f"Discord 발송 실패 (Status: {response.status})")
    except Exception as exc:
        logger.warning(f"Discord 발송 중 오류(무시): {exc}")
```
  `send_telegram_message` **첫 줄**에서 `await _post_discord(message)`(텔레그램 미설정이어도 Discord 단독 동작). docstring에 "설정 시 Discord에도 동시 발송" 명시.
- [ ] **Step 4: GREEN** — `pytest tests/test_notify_channels.py -q`.

### Task 5: 녹화 후처리 성공/실패 카운터 (C)

**Files:** Modify `app/services/prom_exporter.py`, `app/services/post_processing.py`; Test `tests/test_prom_exporter.py`(기존에 추가)
- [ ] **Step 1: 테스트 추가**:
```python
@pytest.mark.asyncio
async def test_dispatch_increments_recording_counters(monkeypatch):
    from app.services import post_processing as pp
    from app.services.prom_exporter import RECORDINGS_FAILED, RECORDINGS_TOTAL

    class OkHandler:
        async def handle(self, *args, **kwargs):
            return None

    class FailHandler:
        async def handle(self, *args, **kwargs):
            raise RuntimeError("boom")

    def value(counter, label):
        return counter.labels(label)._value.get()

    monkeypatch.setitem(pp._HANDLER_MAP, "unit-ok", OkHandler())
    monkeypatch.setitem(pp._HANDLER_MAP, "unit-fail", FailHandler())

    ok0 = value(RECORDINGS_TOTAL, "unit-ok")
    await pp.dispatch_post_processing("/tmp/x.ts", "ch", "unit-ok")
    assert value(RECORDINGS_TOTAL, "unit-ok") == ok0 + 1

    fail0 = value(RECORDINGS_FAILED, "unit-fail")
    with pytest.raises(RuntimeError):
        await pp.dispatch_post_processing("/tmp/x.ts", "ch", "unit-fail")
    assert value(RECORDINGS_FAILED, "unit-fail") == fail0 + 1
```
- [ ] **Step 2: RED** → FAIL.
- [ ] **Step 3: 구현** — prom_exporter에 `RECORDINGS_FAILED = Counter("streamrecorder_recordings_failed_total", "누적 녹화 후처리 실패 수", ["platform"])`. post_processing `dispatch_post_processing`에서 핸들러 호출을:
```python
try:
    await handler.handle(output_path, channel_name, platform, session_part)
except Exception:
    RECORDINGS_FAILED.labels(platform).inc()
    raise
else:
    RECORDINGS_TOTAL.labels(platform).inc()
```
  (기존 예외 전파 계약 유지. 카운터 의미: 후처리 완료/실패.)
- [ ] **Step 4: GREEN** — `pytest tests/test_prom_exporter.py -q`.

### Task 6: 수동 녹화·채널 화질 UI 연결 (D)

**Files:** `frontend/index.html`, `frontend/api.js`, `frontend/script.js`
**Interfaces:** `ManualRecordRequest.resolution`(기본 best) · `PATCH /channels/{id}` `{resolution}`.

- [ ] **Step 1:** index.html의 `manual_platform` select 뒤에 `id="manual_resolution"` select 삽입(최고/1080p60/1080p/720p60/720p/480p/worst, aria-label "녹화 화질").
- [ ] **Step 2:** api.js `submitManualRecord`의 manual start body에 `resolution: document.getElementById('manual_resolution')?.value || 'best'` 추가(VOD 분기는 백엔드가 url만 받으므로 미변경).
- [ ] **Step 3:** api.js 채널 행의 화질 표시 `<td><span ...>${displayResolution}</span></td>`를 select로 교체:
```js
const RESOLUTIONS = ['best', '1080p60', '1080p', '720p60', '720p', '480p', 'worst'];
// ...
<td><select class="ch-resolution" data-id="${escapeHtml(ch.id)}" aria-label="녹화 화질">
    ${RESOLUTIONS.map(q => `<option value="${q}" ${rawResolution === q ? 'selected' : ''}>${
        q === 'best' ? '최고 화질' : q === 'worst' ? '최저 화질' : q.toUpperCase()
    }</option>`).join('')}
</select></td>
```
- [ ] **Step 4:** api.js에 `updateChannelResolution(channel_id, resolution)`(toggleChannelSchedule 패턴 복제, PATCH, 성공 시 fetchChannels + 토스트) 추가.
- [ ] **Step 5:** script.js import 목록에 추가하고 `bindEvents` 안에 change 위임:
```js
document.addEventListener('change', (e) => {
    const sel = e.target.closest?.('.ch-resolution');
    if (sel) return updateChannelResolution(sel.dataset.id, sel.value);
});
```
- [ ] **Step 6:** `node --check frontend/api.js`, `node --check frontend/script.js` → OK.

### Task 8: CI docker build 게이트 + dependabot (D)

- [ ] ci.yml `test` 잡 뒤 `docker-build` 잡(buildx + docker/build-push-action@v6, push false, gha cache, timeout 30분).
- [ ] 상단 `concurrency: {group: ci-${{ github.ref }}, cancel-in-progress: true}`, test 잡 `timeout-minutes: 20` + setup-python `cache: pip`.
- [ ] `.github/dependabot.yml`: pip/docker/github-actions weekly.
- [ ] YAML 검증: `python -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml', encoding='utf-8')); yaml.safe_load(open('.github/dependabot.yml', encoding='utf-8'))"` (pyyaml 없으면 node 파서 또는 육안+compose로 대체).

### Task 9: 오케스트레이터 — README·통합 검증·배포 (O)

- [ ] **README** (오케스트레이터 전담):
  - 환경 변수 표에 `DISCORD_WEBHOOK_URL` 행(설정 시 텔레그램과 동시 발송).
  - "자동 백업 (cron)" 절에 앱 내 주간 백업(7일, backups/ 20개 보존, RCLONE_REMOTE 시 원격 보관) + Docker 볼륨 `./backups`.
  - "Docker는 4개 컨테이너" → 실제 8개 서비스 설명으로 정정.
  - 보안 체크리스트에 쿠키 파일 0o777은 Windows 바인드마운트 특성상 무해(문서화).
- [ ] 전체 `python -m pytest -q` → 전건 통과(기존 1130 + 신규).
- [ ] diff 리뷰 후 팀별 커밋 4개 + 문서 커밋 1개.
- [ ] `docker compose build && docker compose up -d` → health 200, `/metrics`에 `streamrecorder_recordings_failed_total` 존재, 스케줄러 로그에 3개 잡 등록, 백업 1회 수동 실행으로 backups/ zip 생성 확인.
- [ ] `logs/work.log` 7필드 한글 기록(최신 최상단).

## Review Focus

- 텔레그램/Discord/쿠키 미설정·네트워크 실패가 잡을 죽이지 않는가 (Task 1/2/3/4 테스트).
- 백업: RCLONE 미설정이어도 로컬 zip 성공, 업로드 실패가 잡을 죽이지 않음 (Task 2).
- 화질 select 공백/미지원 값 → `'best'` 폴백 (Task 6).
- Discord 발송이 텔레그램 반환값·재시도 계약을 바꾸지 않음 (Task 4 회귀).
- 카운터 라벨 누수 방지: 테스트는 고유 라벨(`unit-ok`/`unit-fail`) 사용 (Task 5).
- compose 앵커 적용 후 `docker compose config` 유효 (Task 7).

## Self-Review

- 커버리지: 🟢 8건 전부 매핑(2→Task1, 1→Task2, 5→Task3, 6→Task4, 3→Task5, 4→Task6, 7→Task7, 8→Task8). F4/자막/중형/VOD 메트릭은 범위 밖 명시.
- 타입 일관성: `run_scheduled_backup`·`check_disk_usage_and_alert`·`check_cookie_expiry`·`_post_discord`·`updateChannelResolution` 명칭 팀 간 일치.
- 검증된 사실만 사용: 동기 쿠키 검증기, scheduler 기존 임포트, settings.DATA_DIR, compose 8서비스, api.js 구조.
