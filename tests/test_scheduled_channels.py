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
    row = next(c for c in listed if c["id"] == "sched_api_1")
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

    sch._last_scheduled_check.clear()
    sch._scheduled_check_state.clear()
    yield sch
    sch._last_scheduled_check.clear()
    sch._scheduled_check_state.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_soop_auto_opt_in(clean_sweep_state, monkeypatch, enabled):
    sch = clean_sweep_state
    if enabled:
        monkeypatch.setattr(sch.settings, "SOOP_AUTO_ENABLED", True, raising=False)
    channels = [
        {"id": f"{p}-{scheduled}", "platform": p, "scheduled_check": scheduled}
        for p in ("soop", "chzzk", "twitch", "youtube")
        for scheduled in (False, True)
    ]
    monkeypatch.setattr(sch, "get_all_channels", lambda: channels)
    with (
        patch.object(sch, "_check_single", new=AsyncMock()) as regular,
        patch.object(sch, "_run_scheduled_check", new=AsyncMock()) as scheduled,
    ):
        await sch.check_all_channels()
        await sch._scheduled_check_sweep()
    expected = {"chzzk", "twitch", "youtube"} | ({"soop"} if enabled else set())
    for check in (regular, scheduled):
        assert {call.args[0]["platform"] for call in check.await_args_list} == expected
    assert ("soop-True" in sch._last_scheduled_check) == enabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("soop_auto", "instagram_auto"),
    [(False, False), (False, True), (True, False), (True, True)],
)
async def test_platform_auto_opt_in_independent(
    clean_sweep_state, monkeypatch, soop_auto, instagram_auto
):
    """SOOP·Instagram 자동 허용은 각 플래그로 독립 판정 — 자동 폴러·예약 스윕 모두 필터."""
    sch = clean_sweep_state
    monkeypatch.setattr(sch.settings, "SOOP_AUTO_ENABLED", soop_auto, raising=False)
    monkeypatch.setattr(sch.settings, "INSTAGRAM_AUTO_ENABLED", instagram_auto, raising=False)
    channels = [
        {"id": f"{p}-{scheduled}", "platform": p, "scheduled_check": scheduled}
        for p in ("soop", "instagram", "chzzk")
        for scheduled in (False, True)
    ]
    monkeypatch.setattr(sch, "get_all_channels", lambda: channels)
    with (
        patch.object(sch, "_check_single", new=AsyncMock()) as regular,
        patch.object(sch, "_run_scheduled_check", new=AsyncMock()) as scheduled,
    ):
        await sch.check_all_channels()
        await sch._scheduled_check_sweep()
    expected = (
        {"chzzk"}
        | ({"soop"} if soop_auto else set())
        | ({"instagram"} if instagram_auto else set())
    )
    for check in (regular, scheduled):
        assert {call.args[0]["platform"] for call in check.await_args_list} == expected
    assert ("soop-True" in sch._last_scheduled_check) == soop_auto
    assert ("instagram-True" in sch._last_scheduled_check) == instagram_auto


def _mock_extractor_map(live: bool):
    extractor = MagicMock()
    extractor.is_live = AsyncMock(return_value=live)
    extractor.get_metadata = AsyncMock(return_value={"channel_name": "X", "title": "T"})
    extractor.get_streamlink_args.return_value = []
    return {"twitch": MagicMock(return_value=extractor)}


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
@pytest.mark.parametrize("status", ["ADULT_GATE", "ERROR"])
async def test_scheduled_soop_reports_indeterminate_detection(clean_sweep_state, status):
    from app.extractors.soop import SoopExtractor
    from app.services import scheduler as sch

    with patch.object(
        SoopExtractor, "get_metadata", new=AsyncMock(return_value={"status": status})
    ):
        await sch._run_scheduled_check({"id": "probe_bj", "platform": "soop"})

    state = sch.scheduled_check_state()["probe_bj"]
    assert state["result"] == "error"
    assert state["detail"]


@pytest.mark.asyncio
async def test_soop_access_gate_does_not_reset_failure_streak():
    from app.extractors.soop import SoopExtractor
    from app.services import scheduler as sch
    from app.utils.alert_suppressor import soop_failure_gate

    assert soop_failure_gate.should_alert("probe_bj")
    with patch.object(
        SoopExtractor, "get_metadata", new=AsyncMock(return_value={"status": "ADULT_GATE"})
    ):
        await sch._check_single({"id": "probe_bj", "platform": "soop"})

    assert not soop_failure_gate.should_alert("probe_bj")


@pytest.mark.asyncio
async def test_scheduled_instagram_login_required_reports_indeterminate_detection(
    clean_sweep_state,
):
    """미로그인 Instagram 예약 감지: 네트워크 없이 건너뛰고 오프라인이 아닌 error로 기록한다."""
    from app.extractors.instagram import InstagramExtractor

    sch = clean_sweep_state
    with (
        patch("app.utils.cookie_manager.get_platform_cookies", return_value={}),
        patch.object(
            InstagramExtractor,
            "_fetch_json",
            new=AsyncMock(side_effect=AssertionError("네트워크 호출 금지")),
        ),
    ):
        await sch._run_scheduled_check({"id": "probe_ig", "platform": "instagram", "name": "IG"})

    state = sch.scheduled_check_state()["probe_ig"]
    assert state["result"] == "error"
    assert "로그인" in state["detail"]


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
