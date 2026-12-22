import asyncio
from pathlib import Path

import pytest

from app.utils import hls_gap as gap

URL = "https://cdn.example/live/stream.m3u8"


@pytest.mark.asyncio
async def test_abandoned_candidate_is_protected(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    piece = tmp_path / "kept.piece"
    piece.write_bytes(b"saved")
    assert gap.integrity.protect(tmp_path, piece, "pending")
    monkeypatch.setattr(
        gap,
        "recover_gap",
        AsyncMock(
            return_value={"reason": "candidate", "saved": [str(piece)], "parts": [str(piece)]}
        ),
    )
    reports = []
    with pytest.raises(RuntimeError, match="capture"):
        async with gap.alongside(tmp_path, ["first.ts"], "next.ts", URL, reports):
            await asyncio.sleep(0)
            raise RuntimeError("capture")
    assert piece.read_bytes() == b"saved"
    assert gap.integrity._read(tmp_path, piece)["phase"] == "partial"
    assert reports[0]["reason"] == "aborted"


def playlist(count=5):
    return "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:100\n" + "".join(
        f"#EXTINF:1.92,\ns{i}.ts\n" for i in range(count)
    )


def test_select_exact_gap():
    segments = gap.parse_media(playlist(), URL)
    assert [s.sequence for s in gap.select_gap(segments, 10, 11.92, 17.68)] == [101, 102, 103]
    assert not gap.select_gap(segments, 10, 9, 17.68)
    assert not gap.select_gap(segments, 10, 11.92, 17.11)
    assert not gap.select_gap(segments, 10, 17.68, 11.92)
    assert not gap.select_gap(gap.parse_media(playlist(9), URL), 10, 10, 23.44)


@pytest.mark.parametrize(
    "bad",
    [
        "#EXT-X-KEY:METHOD=AES-128",
        "#EXT-X-MAP:URI=a",
        "#EXT-X-MEDIA:TYPE=AUDIO",
        "#EXT-X-DISCONTINUITY",
        "#EXT-X-BYTERANGE:20",
        "#EXT-X-ENDLIST",
    ],
)
def test_reject_unsupported_playlist(bad):
    assert not gap.parse_media(playlist() + bad + "\n", URL)


@pytest.mark.parametrize(
    "uri",
    [
        "//elsewhere.example/a.ts",
        "https://cdn.example:8443/x.ts",
        "file:///tmp/a.ts",
        "s1.ts",
        "https://user@cdn.example/a.ts",
    ],
)
def test_untrusted_or_duplicate_segment(uri):
    assert not gap.parse_media(playlist().replace("s0.ts", uri), URL)


def tracks(t):
    return {k: ((k,), t, t + 1.92, 0.02) for k in ("video", "audio")}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["ok", "expired", "cancel", "oversize", "busy", "audio", "overlap"]
)
async def test_bounded_fetch(tmp_path, monkeypatch, case):
    left, right = tmp_path / "left.ts", tmp_path / "right.ts"
    left.write_bytes(b"0")
    right.write_bytes(b"4")
    seen = []
    stop = asyncio.Event()

    async def get(session, url, budget):
        seen.append(url)
        if url == URL:
            return playlist().encode()
        if case == "cancel":
            stop.set()
        if case == "oversize":
            raise ValueError("limit")
        return Path(url).stem[1:].encode()

    def inspect(p):
        i = int(Path(p).read_bytes())
        out = tracks(10 + 1.92 * i)
        if case == "audio" and i == 2:
            out["audio"] = tracks(99)["audio"]
        if case == "overlap" and i == 4:
            return tracks(9)
        return out

    monkeypatch.setattr(gap, "_get", get)
    monkeypatch.setattr(gap, "_inspect", inspect)
    monkeypatch.setattr(gap, "_snapshot", lambda p, d: p)
    monkeypatch.setattr(gap, "_is_ts", lambda data: True)
    deadline = 0 if case == "expired" else None
    if case == "busy":
        with gap.slot(tmp_path) as held:
            assert held
            result = await gap.recover_gap(tmp_path, left, right, URL, stop, deadline)
    else:
        result = await gap.recover_gap(tmp_path, left, right, URL, stop, deadline)
    assert left.read_bytes() == b"0" and right.read_bytes() == b"4"
    assert len(set(seen)) == len(seen)
    if case == "ok":
        assert [Path(p).read_bytes() for p in result["parts"]] == [b"1", b"2", b"3"]
        assert result["missing_seconds"] == pytest.approx(5.76)
        assert len(seen) == 5
    else:
        assert not result["parts"]
        if case in ("expired", "busy", "overlap"):
            assert not seen
        if case == "cancel":
            assert len(seen) == 2


@pytest.mark.asyncio
async def test_streaming_limit():
    class Body:
        async def iter_chunked(self, size):
            yield b"123"
            yield b"456"

    with pytest.raises(ValueError):
        await gap._read_limited(Body(), 5)


@pytest.mark.asyncio
async def test_shared_download_budget():
    class Body:
        async def iter_chunked(self, size):
            yield b"123"

    budget = gap.Budget(5)
    assert await gap._read_limited(Body(), budget) == b"123"
    with pytest.raises(ValueError):
        await gap._read_limited(Body(), budget)


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_independent_recovery_overlaps_live_capture(tmp_path, monkeypatch, supported):
    from unittest.mock import AsyncMock

    from app.utils import recovery_parts
    from scripts import soop_hls_recorder as h

    first = tmp_path / "test.ts"
    piece = tmp_path / "gap.piece"
    piece.write_bytes(b"gap")
    active = asyncio.Event()
    meta = {"url": URL, "bno": "abc", "width": 1280, "height": 720, "name": "hd"}
    monkeypatch.setattr(
        h,
        "resolve_recording_stream",
        AsyncMock(side_effect=[meta, dict(meta, height=720 if supported else 360)]),
    )

    async def recover(root, previous, current, *args, **kwargs):
        assert previous == str(first) and Path(current).exists()
        active.set()
        return dict(
            parts=[str(piece)],
            saved=[str(piece)],
            missing_seconds=5.76,
            remaining_seconds=5.76,
            recovered_seconds=0,
            duplicates=0,
            reason="candidate",
        )

    async def capture(info, path, remaining):
        Path(path).write_bytes(b"live")
        if path != str(first) and supported:
            await asyncio.wait_for(active.wait(), 0.5)
        return 0, b""

    def merge(parts, target):
        assert (str(piece) in parts) == supported
        Path(target).write_bytes(b"merged")
        return supported

    monkeypatch.setattr(gap, "recover_gap", recover)
    monkeypatch.setattr(h, "_capture", capture)
    monkeypatch.setattr(h, "_duration", lambda p: 12)
    monkeypatch.setattr(h, "_ended", AsyncMock(return_value=False))
    monkeypatch.setattr(recovery_parts, "merge_recovery_parts", merge)
    monkeypatch.setattr(h.integrity, "_inspect", lambda p: {"state": "ok", "audio": True})
    result = await h.record_hls("test", str(first), 24)
    assert active.is_set() == supported
    if supported:
        assert result["status"] == "completed" and result["gaps"][0]["recovered_seconds"] == 5.76
    else:
        assert result["status"] == "partial"


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (["streamlink", URL, "best", "-o", "live.ts"], URL),
        (["streamlink", "https://cdn.example/page", "best", "-o", "live.ts"], None),
        (["ffmpeg", "-i", URL, "live.ts"], None),
        (["ffmpeg", "-copyts", "-i", URL, "-mpegts_copyts", "1", "live.ts"], URL),
        (["ffmpeg", "-i", URL, "live.mp4"], None),
    ],
)
def test_direct_requires_ts_and_explicit_source(cmd, expected):
    from app.services.direct_recovery import direct_playlist

    assert direct_playlist(cmd) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failed", "cancelled"])
async def test_dashboard_gap_requires_verified_merge(tmp_path, monkeypatch, valid_media, outcome):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services import direct_recovery as dr

    first = tmp_path / "a.ts"
    first.write_bytes(b"first")
    piece = tmp_path / "gap.piece"
    piece.write_bytes(b"gap")

    async def execute(cmd, name):
        Path(cmd[-1]).write_bytes(b"retry")
        await asyncio.sleep(0)
        return 0, b""

    async def recover(*args):
        return dict(
            parts=[str(piece)],
            saved=[str(piece)],
            missing_seconds=1.92,
            remaining_seconds=1.92,
            recovered_seconds=0,
            duplicates=0,
            reason="candidate",
        )

    def merge(parts, target):
        assert parts[1] == str(piece)
        if outcome == "cancelled":
            raise asyncio.CancelledError
        Path(target).write_bytes(b"merged")
        return outcome == "success"

    alert = AsyncMock()
    monkeypatch.setattr(dr, "send_error_alert", alert)
    monkeypatch.setattr(dr, "DELAYS", (0, 0))
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kwargs: True)
    monkeypatch.setattr(dr, "merge_recovery_parts", merge)
    monkeypatch.setattr(gap, "recover_gap", recover)
    manager = SimpleNamespace(
        output_path=str(first),
        is_recording=True,
        _execute_subprocess=execute,
        _handle_completion=AsyncMock(),
    )
    refresh = AsyncMock(
        side_effect=[
            {"status": "OPEN", "broadcast_id": "1", "stream_url": URL},
            {"confirmed_end": True},
        ]
    )
    recovery = dr.DirectRecovery("1", refresh, 30)
    run = recovery.finish(manager, ["streamlink", URL, "best", "-o", str(first)], "ch", 0, b"")
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        await run
    assert recovery.gaps[0]["recovered_seconds"] == (1.92 if outcome == "success" else 0)
    assert manager._handle_completion.await_count == int(outcome == "success")
    assert alert.await_count == int(outcome == "failed")
    assert first.read_bytes() == b"first" and piece.read_bytes() == b"gap"
