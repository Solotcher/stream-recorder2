from collections import deque
from types import SimpleNamespace

import pytest

from app.services import recording_dashboard as dash


def test_bursty_storage_rate(tmp_path):
    path = tmp_path / "bursty.ts"
    sampler = dash.Sampler()
    for i, size in enumerate((0, 0, 12, 12, 24, 24)):
        with path.open("wb") as f:
            f.truncate(size * 1_000_000)
        _, rate = sampler.sample(path, i * 3)
    assert rate == 1_600_000
    for now in range(18, 43, 3):
        sampler.sample(path, now)
        assert sampler.delayed == (now >= 42)
    assert sampler.sample(path, 60)[1] is None
    assert not sampler.delayed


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
    monkeypatch.setattr(dash.history, "DB_PATH", tmp_path / "dashboard.db")
    dash.history.initialize()
    monkeypatch.setattr(dash, "_history", deque(maxlen=10))
    monkeypatch.setattr(dash.settings, "OUTPUT_DIR", str(tmp_path))
    return SimpleNamespace(output_path=tmp_path / "test.ts", recovery=None)


def test_restore_interrupted_and_waiting(history, tmp_path, monkeypatch):
    import json

    from scripts import recovery_job as jobs

    store = tmp_path / ".integrity"
    store.mkdir(exist_ok=True)
    tickets = []
    for i, ext in enumerate(("handoff", "recover", "recover")):
        ticket = store / (str(i) * 32 + "." + ext)
        ticket.write_text(
            json.dumps(dict(recording_id=ticket.stem, ended_at=i + 1, parts=[{}, {}]))
        )
        tickets.append(ticket)
    tickets[-1].with_suffix(".started").touch()
    dash.restore_recovery(tmp_path)
    assert [row["recovery_result"] for row in dash.recent()] == [
        "needs_review",
        "waiting",
        "needs_review",
    ]
    runs = []
    monkeypatch.setattr(jobs, "run_recovery", lambda root, ticket: runs.append(ticket))
    jobs.resume_pending(tmp_path)
    assert runs == [tickets[1]]


def test_local_queue_prioritizes_capture_time(tmp_path, monkeypatch):
    import json

    from scripts import recovery_job as jobs

    store = tmp_path / ".integrity"
    store.mkdir()
    for i in [3, 1]:
        (store / (str(i) * 32 + ".recover")).write_text(json.dumps(dict(ended_at=i)))
    runs = []

    def run(root, p):
        runs.append(p.stem[0])
        if len(runs) == 1:
            (store / ("2" * 32 + ".recover")).write_text(json.dumps(dict(ended_at=2)))

    monkeypatch.setattr(jobs, "run_recovery", run)
    jobs.resume_pending(tmp_path)
    assert runs == ["1", "2", "3"]


def test_active_retry_not_in_history(history, tmp_path):
    import json

    from scripts import recovery_job as jobs

    store = tmp_path / ".integrity"
    store.mkdir(exist_ok=True)
    rid = "a" * 32
    ticket = store / (rid + ".retry")
    ticket.write_text(json.dumps(dict(recording_id=rid, ended_at=1)))
    dash.restore_recovery(tmp_path, {rid})
    assert not dash.recent()
    ticket.with_suffix(".started").touch()
    with jobs.mi._lock(ticket.with_suffix(".running")):
        assert jobs.result(ticket.with_suffix(".recover")) == "running"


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


def test_basic_history_is_not_full_approval(history, tmp_path, monkeypatch):
    path = history.output_path
    path.write_bytes(b"input")
    assert dash.integrity.protect(tmp_path, path)
    dash.remember(history, "demo")
    monkeypatch.setattr(dash.integrity, "_has_video_packet", lambda p: True)
    target = path.with_suffix(".mp4")
    target.write_bytes(b"\0\0\0\x0emdatoutput")
    expected = dash.integrity.basic_source(tmp_path, path)
    assert dash.integrity.basic_generated(tmp_path, path, expected, target)
    assert dash.recent()[0]["state"] == "basic_ok"
    assert not dash.integrity.can_release(tmp_path, path)


def test_no_reconnect_is_not_gap_evidence():
    result = dash.metrics(SimpleNamespace(reconnects=0, gaps=[], end_reason="confirmed_end"))
    assert result["missing_seconds"] is None and result["remaining_seconds"] is None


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
