from collections import deque
from types import SimpleNamespace

import pytest

from app.services import recording_dashboard as dash


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["startup", "overlap", "current"])
async def test_soop_dashboard_session_isolation(
    history, tmp_path, valid_media, monkeypatch, scenario
):
    from unittest.mock import AsyncMock

    from app.services import recorder

    manager = recorder.RecorderManager("test")
    manager.is_recording = scenario != "startup"
    manager.session_recording_id = "live" if manager.is_recording else None
    if scenario == "overlap":
        manager.dashboard_parts = [history.output_path]
        history.output_path.write_bytes(b"live")
        assert dash.integrity.protect(tmp_path, history.output_path)
    old = tmp_path / "previous_part1.mp4"
    old.write_bytes(b"previous")
    assert dash.integrity.finish(tmp_path, [], old)
    monkeypatch.setattr(recorder, "should_auto_merge", lambda _: False)
    monkeypatch.setattr(recorder, "send_telegram_message", AsyncMock())
    monkeypatch.setattr(recorder, "_discard_done_record", lambda *_: None)
    monkeypatch.setattr(recorder.soop_failure_gate, "reset", lambda _: None)
    await manager._handle_soop_parts(
        "test",
        "test",
        [str(old.with_suffix(".webm"))],
        recording_id="live" if scenario == "current" else "previous",
    )
    manager.session_recording_id = "live"
    dash.remember(manager, "test")
    assert (
        dash.recent()[0]["state"]
        == {"startup": "unknown", "overlap": "pending", "current": "ok"}[scenario]
    )


def test_rate_reset(tmp_path):
    path = tmp_path / "a.ts"
    path.write_bytes(b"a")
    sample = dash.Sampler()
    assert sample.sample(path, 1) == (1, None)
    path.write_bytes(b"abcde")
    assert sample.sample(path, 3) == (5, 2)
    assert sample.sample(path, 3.1) == (5, 2)
    other = path.rename(tmp_path / "b.ts")
    assert sample.sample(other, 4) == (5, None)
    assert sample.sample(other, 7) == (5, 0)
    other.unlink()
    assert sample.sample(other, 8) == (None, None)


def test_estimate():
    assert dash.estimate(6, [1024**2, 1024**2]) == 512
    assert dash.estimate(4, [10]) == 0
    for rates in ([], [1, None], [0], [1, 0]):
        assert dash.estimate(6, rates) is None


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(dash, "_history", deque(maxlen=10))
    monkeypatch.setattr(dash.settings, "OUTPUT_DIR", str(tmp_path))
    return SimpleNamespace(output_path=tmp_path / "test.ts", recovery=None)


def test_recent(history):
    for n in range(11):
        history.recovery = SimpleNamespace(status="partial", reconnects=1, gaps=[])
        dash.remember(history, str(n))
    rows = dash.recent()
    assert len(rows) == 10 and rows[0]["name"] == "10" and rows[-1]["name"] == "1"
    assert rows[0]["state"] == "partial" and rows[0]["remaining_seconds"] is None
    assert "test.ts" not in str(rows)


def test_async_result_and_reuse(history, tmp_path, valid_media):
    path = history.output_path
    path.write_bytes(b"one")
    assert dash.integrity.protect(tmp_path, path)
    dash.remember(history, "same")
    assert dash.recent()[0]["state"] == "pending"
    assert dash.integrity.finish(tmp_path, [], path)
    assert dash.recent()[0]["state"] == "ok"
    path.write_bytes(b"two-new")
    assert dash.integrity.protect(tmp_path, path)
    dash.remember(history, "same")
    assert [r["state"] for r in dash.recent()] == ["pending", "ok"]


def test_missing_gap_not_zero():
    recovery = SimpleNamespace(
        reconnects=1, gaps=[dict(missing_seconds=2, recovered_seconds=0, remaining_seconds=2)]
    )
    assert dash.metrics(recovery)["remaining_seconds"] == 2
    recovery.reconnects = 2
    assert dash.metrics(recovery)["remaining_seconds"] is None


def test_released_then_cleaned(history, tmp_path, valid_media):
    path = history.output_path
    path.write_bytes(b"original")
    dash.remember(history, "channel")
    assert dash.integrity.finish(tmp_path, [], path)
    assert dash.integrity.remove_verified(tmp_path, path)
    assert dash.recent()[0]["state"] == "ok"


@pytest.mark.asyncio
async def test_live_gap_visible_before_capture_ends(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app.utils import hls_gap

    report = dict(
        reason="candidate",
        parts=["gap"],
        saved=[],
        missing_seconds=2,
        recovered_seconds=0,
        remaining_seconds=2,
    )
    monkeypatch.setattr(hls_gap, "recover_gap", AsyncMock(return_value=report))
    recovery = SimpleNamespace(reconnects=1, gaps=[])
    parts = ["first"]
    async with hls_gap.alongside(
        tmp_path, parts, "next", "https://example.org/live.m3u8", recovery.gaps
    ):
        await asyncio.sleep(0)
        assert dash.metrics(recovery)["missing_seconds"] == 2
        parts.append("next")
    assert len(recovery.gaps) == 1 and parts == ["first", "gap", "next"]
