import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from app.services import recorder
from app.services.direct_recovery import DirectRecovery


@pytest.mark.parametrize("delta,accepted", [(-1.0, True), (1.97, True), (5, False)])
def test_signed_clock_requires_matching_file(monkeypatch, delta, accepted):
    from app.utils import recovery_parts

    streams = [
        dict(codec_type=kind, start_time=start, duration=12 - start)
        for kind, start in (("audio", max(0, delta)), ("video", max(0, -delta)))
    ]
    monkeypatch.setattr(recovery_parts, "_probe", lambda *_: dict(streams=streams))
    proof = (
        f"Adjusted ts offset for Input #1 by {int(delta * 1e6)} us to sync with Input #0.".encode()
    )
    assert recovery_parts.youtube_tracks_aligned("video", proof) is accepted
    assert not recovery_parts.youtube_tracks_aligned("video", proof + proof)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "offset,duration,accepted",
    [
        (993189, "11.029478", True),
        (0, "11.029478", False),
        (-993189, "11.029478", False),
        (993189, "10", False),
    ],
)
async def test_stop_matches_recorded_input_clock(
    tmp_path, valid_media, monkeypatch, offset, duration, accepted
):
    from app.utils import recovery_parts

    path = tmp_path / "clock.mp4"
    path.write_bytes(b"video")
    streams = [
        dict(codec_type="video", start_time="0", duration="12"),
        dict(codec_type="audio", start_time="0.992993", duration=duration),
    ]
    monkeypatch.setattr(recovery_parts, "_probe", lambda *_: dict(streams=streams))
    manager = recorder.RecorderManager("clock")
    manager.session_platform = "youtube"
    manager.output_path = str(path)
    manager._restored = True
    manager.recovery = DirectRecovery("one", AsyncMock(), None)
    manager.recovery.stop.set()
    notify = AsyncMock()
    monkeypatch.setattr("app.services.post_processing.dispatch_post_processing", notify)
    error = f"Adjusted ts offset for Input #1 by {offset} us to sync with Input #0.\n".encode()
    await manager.recovery.finish(manager, [], "clock", 0, error)
    assert notify.await_count == int(accepted)
    assert manager.recovery.status == ("stopped" if accepted else "partial")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start,duration,accepted",
    [
        ("0", "954.990295", False),
        ("0", "959.98", True),
        ("5", "955", False),
        ("0", "nan", False),
        ("0", None, False),
    ],
)
async def test_youtube_track_boundaries_before_dispatch(
    tmp_path, valid_media, monkeypatch, start, duration, accepted
):
    from app.utils import recovery_parts

    path = tmp_path / "live.mp4"
    path.write_bytes(b"video")
    streams = [dict(codec_type="video", start_time="0", duration="960")]
    if duration is not None:
        streams.append(dict(codec_type="audio", start_time=start, duration=duration))
    monkeypatch.setattr(recovery_parts, "_probe", lambda *_: dict(streams=streams))
    manager = recorder.RecorderManager("test")
    manager.session_platform = "youtube"
    manager.output_path = str(path)
    manager._restored = True
    manager.recovery = DirectRecovery("one", AsyncMock(), None)
    notify = AsyncMock()
    monkeypatch.setattr("app.services.post_processing.dispatch_post_processing", notify)
    await manager._handle_completion(0, b"", "test")
    assert notify.await_count == int(accepted)
    if not accepted:
        assert manager.recovery.status == "partial"
        assert recorder.integrity._read(tmp_path, path)["phase"] == "partial"
        assert path.read_bytes() == b"video"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 128, 8192])
async def test_unresponsive_youtube_preserves_output(tmp_path, valid_media, monkeypatch, size):
    manager = recorder.RecorderManager("test")
    manager.session_platform = "youtube"
    path = tmp_path / "live.mp4"
    manager.output_path = str(path)
    monkeypatch.setattr(recorder, "register_process", lambda *_: None)
    monkeypatch.setattr(recorder, "YOUTUBE_STALL_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(recorder, "YOUTUBE_START_SECONDS", 1, raising=False)
    monkeypatch.setattr(recorder, "YOUTUBE_POLL_SECONDS", 0.05, raising=False)
    notify = AsyncMock()
    monkeypatch.setattr("app.services.post_processing.dispatch_post_processing", notify)
    cmd = [
        sys.executable,
        "-I",
        "-c",
        "import sys,time;open(sys.argv[1],'wb').write(b'x'*int(sys.argv[2]));time.sleep(10)",
        str(path),
        str(size),
    ]
    await asyncio.wait_for(manager._record_until_valid([cmd], str(path), "test"), 4)
    assert manager.process.returncode is not None
    assert path.read_bytes() == b"x" * size
    assert recorder.integrity._read(tmp_path, path)["phase"] == "partial"
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_stall_without_new_part_never_promoted(tmp_path, valid_media, monkeypatch):
    manager = recorder.RecorderManager("test")
    manager.is_recording = True
    manager.session_platform = "youtube"
    path = tmp_path / "first.mp4"
    path.write_bytes(b"x" * 8192)
    manager.output_path = str(path)
    manager._handle_completion = AsyncMock()
    recovery = DirectRecovery("one", AsyncMock(), None)
    monkeypatch.setattr(recovery, "_check", AsyncMock(return_value={"confirmed_end": True}))
    await recovery.finish(manager, ["yt-dlp", "-o", str(path)], "test", -1, b"YOUTUBE_STALL\n")
    assert recovery.status == "partial"
    manager._handle_completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same", "changed", "forbidden", "stop"])
async def test_stalled_session_rechecks_broadcast(tmp_path, valid_media, monkeypatch, case):
    from app.services import direct_recovery as dr

    manager = recorder.RecorderManager("test")
    manager.session_platform = "youtube"
    manager.is_recording = True
    first = tmp_path / "first.mp4"
    first.write_bytes(b"original")
    manager.output_path = str(first)
    manager._handle_completion = AsyncMock()
    recovery = DirectRecovery("one", AsyncMock(), None)
    if case == "stop":
        recovery.stop.set()
    monkeypatch.setattr(
        recovery,
        "_check",
        AsyncMock(
            side_effect=[
                {"status": "OPEN", "broadcast_id": "two" if case == "changed" else "one"},
                {"confirmed_end": True},
            ]
        ),
    )
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kw: True)

    async def capture(cmd, name):
        assert cmd[-1] != str(first)
        from pathlib import Path

        Path(cmd[-1]).write_bytes(b"resumed")
        return 0, b""

    manager._execute_subprocess = AsyncMock(side_effect=capture)
    monkeypatch.setattr(dr, "merge_recovery_parts", lambda *_: False)
    error = b"YOUTUBE_STALL\n" + (b"HTTP Error 403" if case == "forbidden" else b"")
    await recovery.finish(manager, ["yt-dlp", "-o", str(first)], "test", -1, error)
    assert recovery.reconnects == int(case == "same")
    assert recovery.status == "partial" and first.read_bytes() == b"original"
    manager._handle_completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ended", "empty", "exception", "unknown"])
async def test_last_retry_outcome(tmp_path, valid_media, monkeypatch, case):
    from pathlib import Path

    from app.services import direct_recovery as dr

    first = tmp_path / "first.mp4"
    first.write_bytes(b"original")
    manager = recorder.RecorderManager("test")
    manager.is_recording = True
    manager.output_path = str(first)
    manager._handle_completion = AsyncMock()
    recovery = DirectRecovery("one", AsyncMock(), None)
    monkeypatch.setattr(dr, "DELAYS", (0,))
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kw: True)
    recovery._check = AsyncMock(
        side_effect=[
            {"status": "OPEN", "broadcast_id": "one"},
            {"confirmed_end": case == "ended", "broadcast_id": "one"},
        ]
    )

    async def capture(cmd, name):
        path = Path(cmd[-1])
        assert recorder.integrity.protect(tmp_path, path, "recording")
        path.write_bytes(b"" if case == "empty" else b"resumed")
        if case == "exception":
            raise RuntimeError("capture")
        return 0, b""

    manager._execute_subprocess = capture
    if case == "exception":
        with pytest.raises(RuntimeError, match="capture"):
            await recovery.finish(manager, ["tool", str(first)], "test", 0, b"")
    elif case == "ended":
        assert (
            await recovery._attempts(manager, ["tool", str(first)], "test", [str(first)], b"")
            == "ended"
        )
    else:
        await recovery.finish(manager, ["tool", str(first)], "test", 0, b"")
    assert recovery.reconnects == 1
    if case != "ended":
        assert recovery.status == "partial"
        for path in (first, next(tmp_path.glob("retry-*.mp4"))):
            assert recorder.integrity._read(tmp_path, path)["phase"] == "partial"
        manager._handle_completion.assert_not_awaited()
