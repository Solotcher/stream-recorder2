"""앱 내 예약녹화(채널 단위 예약 체크) 기능 테스트: 데이터·API·스윕잡·폴러분리."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def disable_api_key():
    with patch("app.core.config.settings.API_KEY", ""):
        yield


def _clean_channels():
    from app.db.models import Channel
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.query(Channel).delete()
        db.commit()
    finally:
        db.close()


def setup_module():
    from app.db.session import init_db

    init_db()
    _clean_channels()


def teardown_module():
    _clean_channels()


def _add_channel(ch_id: str, **extra) -> bool:
    from app.utils.channel_db import add_channel

    data = {"id": ch_id, "platform": "twitch", "name": f"n_{ch_id}", **extra}
    return add_channel(data)


# ── 데이터 계층: 신규 컬럼 저장/조회 ──────────────────────────────────────────


def test_add_channel_persists_schedule_fields():
    ok = _add_channel(
        "sched_t1",
        scheduled_check=True,
        check_interval_minutes=5,
        duration_seconds=1800,
    )
    assert ok is True
    from app.utils.channel_db import get_all_channels

    row = next(c for c in get_all_channels() if c["id"] == "sched_t1")
    assert row["scheduled_check"] is True
    assert row["check_interval_minutes"] == 5
    assert row["duration_seconds"] == 1800


def test_schedule_fields_default_off():
    _add_channel("plain_ch")
    from app.utils.channel_db import get_all_channels

    row = next(c for c in get_all_channels() if c["id"] == "plain_ch")
    assert row["scheduled_check"] is False
    assert row["check_interval_minutes"] == 10
    assert row["duration_seconds"] is None


def test_update_channel_toggles_schedule():
    from app.utils.channel_db import get_all_channels, update_channel

    _add_channel("toggle_ch")
    assert update_channel("toggle_ch", {"scheduled_check": True, "duration_seconds": 7200})
    row = next(c for c in get_all_channels() if c["id"] == "toggle_ch")
    assert row["scheduled_check"] is True
    assert row["duration_seconds"] == 7200


# ── API: 생성/PATCH/검증 ──────────────────────────────────────────────────────


def test_same_id_other_platform_keeps_legacy_row(monkeypatch):
    from app.services.recorder import RecorderManager
    from app.utils.channel_db import get_channel

    monkeypatch.setattr(RecorderManager, "_instances", {})
    assert _add_channel("same_user")
    with patch("app.services.scheduler.EXTRACTOR_MAP", {}):
        for platform, status in [("kick", 200), ("twitch", 400), ("kick", 400)]:
            data = {"platform": platform, "id": "same_user", "name": "same"}
            assert client.post("/api/channels", json=data).status_code == status
    key = "kick:same_user"
    assert get_channel(key)["platform"] == "kick"
    first = RecorderManager.get_instance("same_user")
    second = RecorderManager.get_instance(key)
    for manager, platform in [(first, "twitch"), (second, "kick")]:
        manager.is_recording = True
        manager.session_platform = platform
    with patch("app.api.recordings.get_platform_cookies", return_value={}):
        for platform in ("twitch", "kick"):
            data = {"platform": platform, "id": "same_user", "name": "same"}
            assert (
                client.post("/api/records/manual/start", json=data).json()["code"]
                == "already_recording"
            )
        assert client.post(f"/api/channel/{key}/start").json()["code"] == "already_recording"
    assert (
        client.post(f"/api/channel/{key}/stop?recording_id={second.recording_id}").status_code
        == 200
    )
    assert second._stop_requested and not first._stop_requested
    assert client.delete(f"/api/channels/{key}").status_code == 200
    assert get_channel("same_user")["platform"] == "twitch"


def test_restore_same_external_id_keeps_separate_sessions(monkeypatch):
    from app.services.recorder import RecorderManager
    from app.services.session_manager import SessionManager

    monkeypatch.setattr(RecorderManager, "_instances", {})
    monkeypatch.setattr(SessionManager, "_sessions", {})
    keys = {"restored_user": "twitch", "kick:restored_user": "kick"}
    processes = {}
    for key, platform in keys.items():
        SessionManager.start_session(key, platform, "same", {})
        processes[key] = {"metadata": {"platform": platform}, "process": None}
    SessionManager._sessions.clear()
    try:
        SessionManager.restore_all_sessions()
        with patch(
            "app.utils.process_state.cleanup_and_get_active_processes", return_value=processes
        ):
            RecorderManager.restore_active_processes()
        for key, platform in keys.items():
            assert SessionManager.get_session(key).platform == platform
            assert RecorderManager.get_instance(key).session_platform == platform
        SessionManager.end_session("kick:restored_user")
        assert SessionManager.get_session("restored_user").platform == "twitch"
    finally:
        for key in keys:
            SessionManager.end_session(key)


def test_api_create_channel_with_schedule():
    with patch("app.services.scheduler.EXTRACTOR_MAP", {}):
        resp = client.post(
            "/api/channels",
            json={
                "platform": "twitch",
                "id": "sched_api_1",
                "name": "S1",
                "scheduled_check": True,
                "check_interval_minutes": 15,
                "duration_seconds": 3600,
            },
        )
    assert resp.status_code == 200
    listed = client.get("/api/channels").json()["data"]
    row = next(c for c in listed if c["id"] == "twitch:sched_api_1")
    assert row["external_id"] == "sched_api_1"
    assert row["scheduled_check"] is True
    assert row["check_interval_minutes"] == 15
    assert row["duration_seconds"] == 3600


def test_api_patch_toggles_schedule():
    _add_channel("patch_ch")
    resp = client.patch("/api/channels/patch_ch", json={"scheduled_check": True})
    assert resp.status_code == 200
    from app.utils.channel_db import get_all_channels

    row = next(c for c in get_all_channels() if c["id"] == "patch_ch")
    assert row["scheduled_check"] is True


def test_api_patch_unknown_channel_404():
    resp = client.patch("/api/channels/does_not_exist_xx", json={"scheduled_check": True})
    assert resp.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"check_interval_minutes": 0},
        {"check_interval_minutes": 2000},
        {"duration_seconds": 0},
        {"duration_seconds": 90000},
    ],
)
def test_api_rejects_invalid_schedule_values(payload):
    resp = client.post(
        "/api/channels", json={"platform": "twitch", "id": "bad_sched", "name": "B", **payload}
    )
    assert resp.status_code == 422
    resp2 = client.patch("/api/channels/patch_ch", json=payload)
    assert resp2.status_code == 422


# ── 스케줄러: 60초 스윕 잡 ────────────────────────────────────────────────────


@pytest.fixture
def clean_sweep_state():
    from app.services import scheduler as sch

    sch._next_scheduled_check.clear()
    sch._scheduled_check_state.clear()
    yield sch
    sch._next_scheduled_check.clear()
    sch._scheduled_check_state.clear()


def _mock_extractor_map(live: bool):
    extractor = MagicMock()
    extractor.is_live = AsyncMock(return_value=live)
    extractor.get_metadata = AsyncMock(return_value={"channel_name": "X", "title": "T"})
    extractor.get_streamlink_args.return_value = []
    return {"twitch": MagicMock(return_value=extractor)}


@pytest.fixture
def sweep_clock(clean_sweep_state, monkeypatch):
    sch = clean_sweep_state
    clock, checks = MagicMock(), AsyncMock()
    channel = {"id": "demo", "scheduled_check": True, "check_interval_minutes": 1}
    monkeypatch.setattr(sch, "time", clock)
    monkeypatch.setattr(sch, "_monitor_channels", lambda: [channel])
    monkeypatch.setattr(sch, "_run_scheduled_check", checks)

    async def sweep(*times):
        for now in times:
            clock.monotonic.return_value = now
            await sch._scheduled_check_sweep()

    return channel, sweep, checks


@pytest.mark.parametrize("minutes", [1, 5, 1440])
async def test_sweep_jitter_keeps_slots(sweep_clock, minutes):
    channel, sweep, checks = sweep_clock
    channel["check_interval_minutes"] = minutes
    interval = minutes * 60
    await sweep(1000.01, 1000 + interval, 1000 + 2 * interval)
    assert checks.await_count == 3


async def test_sweep_coalesces_after_pause(sweep_clock):
    channel, sweep, checks = sweep_clock
    channel["check_interval_minutes"] = 5
    await sweep(1, 61, 241, 1021, 1021.01)
    assert checks.await_count == 2
    await sweep(1201)
    assert checks.await_count == 3


async def test_sweep_restarts_on_change_and_reactivation(sweep_clock, clean_sweep_state):
    channel, sweep, checks = sweep_clock
    await sweep(1)
    channel["check_interval_minutes"] = 10
    await sweep(61)
    assert checks.await_count == 2
    channel["scheduled_check"] = False
    await sweep(121)
    channel["scheduled_check"] = True
    await sweep(181)
    assert checks.await_count == 3
    with patch.object(clean_sweep_state, "_shutdown_event") as stopping:
        stopping.is_set.return_value = True
        await sweep(781)
    assert checks.await_count == 3


@pytest.mark.asyncio
async def test_sweep_triggers_due_live_channel(clean_sweep_state):
    from app.services import scheduler as sch

    _add_channel("swp1", scheduled_check=True, check_interval_minutes=5, duration_seconds=1800)
    with (
        patch.object(
            sch,
            "get_all_channels",
            return_value=[
                {
                    "id": "swp1",
                    "platform": "twitch",
                    "name": "S",
                    "resolution": "best",
                    "is_active": True,
                    "scheduled_check": True,
                    "check_interval_minutes": 5,
                    "duration_seconds": 1800,
                }
            ],
        ),
        patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(True)),
        patch.object(sch, "trigger_recording", new=AsyncMock(return_value=True)) as mock_trig,
    ):
        await sch._scheduled_check_sweep()

    assert mock_trig.await_count == 1
    assert mock_trig.call_args.kwargs.get("duration_seconds") == 1800


@pytest.mark.asyncio
async def test_sweep_respects_interval(clean_sweep_state):
    """주기 내 재실행은 트리거하지 않는다 (직후 2회 스윕 → 1회만 트리거)."""
    from app.services import scheduler as sch

    ch = {
        "id": "swp2",
        "platform": "twitch",
        "name": "S",
        "resolution": "best",
        "is_active": True,
        "scheduled_check": True,
        "check_interval_minutes": 30,
        "duration_seconds": None,
    }
    with (
        patch.object(sch, "get_all_channels", return_value=[ch]),
        patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(True)),
        patch.object(sch, "trigger_recording", new=AsyncMock(return_value=True)) as mock_trig,
    ):
        await sch._scheduled_check_sweep()
        await sch._scheduled_check_sweep()

    assert mock_trig.await_count == 1


@pytest.mark.asyncio
async def test_sweep_skips_offline_channel(clean_sweep_state):
    from app.services import scheduler as sch

    ch = {
        "id": "swp3",
        "platform": "twitch",
        "name": "S",
        "resolution": "best",
        "is_active": True,
        "scheduled_check": True,
        "check_interval_minutes": 1,
        "duration_seconds": None,
    }
    with (
        patch.object(sch, "get_all_channels", return_value=[ch]),
        patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(False)),
        patch.object(sch, "trigger_recording", new=AsyncMock()) as mock_trig,
    ):
        await sch._scheduled_check_sweep()

    mock_trig.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_skips_recording_channel(clean_sweep_state):
    """이미 녹화 중이면 세션은 유지하고 재트리거하지 않는다."""
    from app.services import scheduler as sch
    from app.services.recorder import RecorderManager

    rec = RecorderManager.get_instance("swp4")
    rec.is_recording = True
    ch = {
        "id": "swp4",
        "platform": "twitch",
        "name": "S",
        "resolution": "best",
        "is_active": True,
        "scheduled_check": True,
        "check_interval_minutes": 1,
        "duration_seconds": None,
    }
    try:
        with (
            patch.object(sch, "get_all_channels", return_value=[ch]),
            patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(True)),
            patch.object(sch, "trigger_recording", new=AsyncMock()) as mock_trig,
        ):
            await sch._scheduled_check_sweep()
        mock_trig.assert_not_awaited()
    finally:
        rec.is_recording = False
        RecorderManager._instances.pop("swp4", None)


# ── 폴러 분리: 예약 채널은 30초 자동 폴러에서 제외 ───────────────────────────


@pytest.mark.asyncio
async def test_poller_excludes_scheduled_channels():
    from app.services import scheduler as sch

    channels = [
        {"id": "normal_ch", "platform": "twitch", "is_active": True},
        {"id": "sched_ch", "platform": "twitch", "is_active": True, "scheduled_check": True},
    ]
    with (
        patch.object(sch, "get_all_channels", return_value=channels),
        patch.object(sch, "_check_single", new=AsyncMock()) as mock_check,
    ):
        await sch.check_all_channels()

    checked_ids = [c.args[0]["id"] for c in mock_check.call_args_list]
    assert checked_ids == ["normal_ch"]


# ── C-7: 예약 체크 상태 기록 (스윕이 언제 무엇을 확인했는지 노출) ──────────────


@pytest.mark.asyncio
async def test_scheduled_check_records_offline(clean_sweep_state):
    """오프라인 판정 시 결과와 시각이 상태에 기록된다."""
    from app.services import scheduler as sch

    ch = {"id": "st_off", "platform": "twitch", "name": "S", "resolution": "best"}
    with patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(False)):
        await sch._run_scheduled_check(ch)

    state = sch.scheduled_check_state()["st_off"]
    assert state["result"] == "offline"
    assert state["checked_at"]  # ISO 시각 문자열


@pytest.mark.asyncio
async def test_scheduled_check_records_live(clean_sweep_state):
    """라이브 트리거 성공 시 'live'로 기록된다."""
    from app.services import scheduler as sch

    ch = {"id": "st_live", "platform": "twitch", "name": "S", "resolution": "best"}
    with (
        patch.object(sch, "EXTRACTOR_MAP", _mock_extractor_map(True)),
        patch.object(sch, "trigger_recording", new=AsyncMock(return_value=True)),
    ):
        await sch._run_scheduled_check(ch)

    assert sch.scheduled_check_state()["st_live"]["result"] == "live"


@pytest.mark.asyncio
async def test_scheduled_check_records_error(clean_sweep_state):
    """예외 발생 시 'error'와 요약이 기록된다."""
    from app.services import scheduler as sch

    ch = {"id": "st_err", "platform": "nosuch", "name": "S", "resolution": "best"}
    await sch._run_scheduled_check(ch)

    state = sch.scheduled_check_state()["st_err"]
    assert state["result"] == "error"
    assert state["detail"]


@pytest.fixture
def live_http(clean_sweep_state, monkeypatch):
    sch = clean_sweep_state
    session = MagicMock()
    monkeypatch.setattr(
        "app.extractors.base_extractor.get_shared_session", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(sch.RecorderManager, "_instances", {})
    monkeypatch.setattr(sch, "_probe_after", {}, raising=False)
    monkeypatch.setattr(sch, "trigger_recording", AsyncMock(return_value=True))
    monkeypatch.setattr("app.utils.channel_db.update_channel", MagicMock())

    def respond(code, data=None, retry=None):
        response = MagicMock(status=code, headers={"Retry-After": retry})
        response.json = AsyncMock(return_value=data)
        cm = session.request.return_value
        cm.__aenter__.side_effect = TimeoutError("private-address") if code == 0 else None
        cm.__aenter__.return_value = response

    return session.request, respond


@pytest.mark.parametrize(
    "code,data,expected",
    [
        (200, {"content": {"status": "CLOSE"}}, "offline"),
        (429, None, "요청 제한"),
        (0, None, "응답 시간 초과"),
        (503, None, "방송 정보 확인 실패"),
        (200, {}, "방송 정보 확인 실패"),
        (200, {"content": {"status": "UNKNOWN"}}, "방송 정보 확인 실패"),
        (200, {"content": []}, "방송 정보 확인 실패"),
    ],
)
async def test_chzzk_check_distinguishes_errors(clean_sweep_state, live_http, code, data, expected):
    sch = clean_sweep_state
    _, respond = live_http
    respond(code, data)
    ch = {"id": "abc123", "platform": "chzzk"}
    await sch._run_scheduled_check(ch)
    state = sch.scheduled_check_state()[ch["id"]]
    assert state["result"] == ("offline" if expected == "offline" else "error")
    if expected != "offline":
        assert state["detail"] == expected
        with patch.object(sch, "_handle_offline_channel", AsyncMock()) as offline:
            await sch._check_single(ch)
        offline.assert_not_awaited()
    sch.trigger_recording.assert_not_awaited()


@pytest.mark.parametrize("scheduled", [True, False])
async def test_chzzk_open_reuses_probe(clean_sweep_state, live_http, scheduled):
    sch = clean_sweep_state
    request, respond = live_http
    respond(200, {"content": {"status": "OPEN", "liveId": "one", "channelName": "demo"}})
    check = sch._run_scheduled_check if scheduled else sch._check_single
    await check({"id": "abc123", "platform": "chzzk"})
    urls = [c.args[1] for c in request.call_args_list]
    assert sum(u.endswith("/live-status") for u in urls) == 1
    assert sum(u.endswith("/abc123") for u in urls) == 1
    sch.trigger_recording.assert_awaited_once()
    assert sch.trigger_recording.await_args.args[5]["broadcast_id"] == "one"


async def test_throttle_does_not_block_other_channels(clean_sweep_state, live_http, monkeypatch):
    sch = clean_sweep_state
    request, respond = live_http
    clock = MagicMock()
    monkeypatch.setattr(sch, "time", clock)
    clock.monotonic.return_value = 10
    ch = {"id": "limited", "platform": "chzzk"}
    respond(429, retry="90")
    await sch._run_scheduled_check(ch)
    respond(200, {"content": {"status": "CLOSE"}})
    clock.monotonic.return_value = 70
    await sch._run_scheduled_check(ch)
    assert request.call_count == 1
    await sch._run_scheduled_check({**ch, "id": "other"})
    assert sch.scheduled_check_state()["other"]["result"] == "offline"
    clock.monotonic.return_value = 100
    await sch._run_scheduled_check(ch)
    assert sch.scheduled_check_state()["limited"]["result"] == "offline"


def test_api_channels_include_last_check():
    """GET /api/channels 응답에 마지막 체크 상태가 병합된다."""
    from app.services import scheduler as sch

    _add_channel("state_api_ch")
    sch._scheduled_check_state["state_api_ch"] = {
        "checked_at": "2026-09-26T20:00:00",
        "result": "offline",
        "detail": "",
    }
    try:
        rows = client.get("/api/channels").json()["data"]
        row = next(c for c in rows if c["id"] == "state_api_ch")
        assert row["last_check"]["result"] == "offline"
        assert row["last_check"]["checked_at"] == "2026-09-26T20:00:00"
    finally:
        sch._scheduled_check_state.clear()
        from app.utils.channel_db import delete_channel

        delete_channel("state_api_ch")
