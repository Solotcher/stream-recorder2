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


def test_basic_history_is_not_full_approval(history, tmp_path, monkeypatch):
    path = history.output_path
    path.write_bytes(b"input")
    assert dash.integrity.protect(tmp_path, path)
    dash.remember(history, "demo")
    monkeypatch.setattr(dash.integrity, "_has_video", lambda p: True)
    target = path.with_suffix(".mp4")
    target.write_bytes(b"output")
    expected = dash.integrity.basic_source(tmp_path, path)
    assert dash.integrity.basic_generated(tmp_path, path, expected, target)
    assert dash.recent()[0]["state"] == "basic_ok"
    assert not dash.integrity.can_release(tmp_path, path)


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
