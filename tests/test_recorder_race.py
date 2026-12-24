"""이중 기동 레이스 제거 검증(P3-T8): 녹화 플래그는 await 없이 동기 선점된다."""

from unittest.mock import AsyncMock, patch

import pytest

from app.services.recorder import RecorderManager


@pytest.mark.asyncio
async def test_stop_is_bound_to_run(monkeypatch):
    from fastapi import HTTPException

    from app.api.recordings import stop_recording_manual

    rec = RecorderManager("demo")
    monkeypatch.setattr(RecorderManager, "_instances", {"demo": rec})
    assert rec.try_mark_recording()
    old = rec.recording_id
    rec.release_recording_flag()
    assert rec.try_mark_recording()
    for stale in (old, None):
        with pytest.raises(HTTPException) as err:
            await stop_recording_manual("demo", stale)
        assert err.value.status_code == 409
    assert not rec._stop_requested
    rec.process = object()
    with (
        patch.object(rec, "_kill_process_tree", AsyncMock()) as kill,
        patch.object(rec, "_async_safe_kill", AsyncMock()),
    ):
        for _ in range(2):
            await stop_recording_manual("demo", rec.recording_id)
        assert kill.await_count == 1
        assert rec.capture_state == "stopping"


def test_try_mark_first_call_wins():
    rec = RecorderManager("ch_race")
    assert rec.try_mark_recording() is True
    assert rec.is_recording is True


def test_try_mark_second_call_blocked():
    """선점된 플래그는 두 번째 트리거에서 즉시 거부되어야 한다."""
    rec = RecorderManager("ch_race")
    assert rec.try_mark_recording() is True
    assert rec.try_mark_recording() is False
    assert rec.try_mark_recording() is False


def test_release_then_reacquire():
    rec = RecorderManager("ch_race")
    rec.try_mark_recording()
    rec.release_recording_flag()
    assert rec.try_mark_recording() is True


@patch("app.services.scheduler.SessionManager")
@pytest.mark.asyncio
async def test_duplicate_trigger_returns_false_without_session(mock_sm):
    """플래그 선점 실패 시 세션 생성 자체가 없어야 한다(누수 방지)."""
    from app.services import scheduler as sch

    rec = RecorderManager("ch_dup")
    rec.session_platform = "twitch"
    assert rec.try_mark_recording() is True

    result = await sch.trigger_recording("ch_dup", "twitch", "dup", object(), rec, {})

    assert result is False
    mock_sm.start_session.assert_not_called()


@patch("app.services.scheduler.SessionManager")
@patch("app.services.scheduler._build_recording_cmd", new=AsyncMock(return_value=None))
@pytest.mark.asyncio
async def test_build_failure_rolls_back_flag_and_session(mock_sm):
    """커맨드 조립 실패 시 플래그 반납 + 세션 종료가 반드시 일어난다."""
    from app.services import scheduler as sch

    rec = RecorderManager("ch_rb")
    rec.session_platform = "twitch"

    result = await sch.trigger_recording("ch_rb", "twitch", "rb", object(), rec, {"stream_url": ""})

    assert result is False
    assert rec.is_recording is False
    mock_sm.end_session.assert_called_once_with("ch_rb")
