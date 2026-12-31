import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from scripts import media_integrity as mi


@pytest.mark.parametrize(
    "boxes,size,expected",
    [
        (b"\0\0\0\x0cmdatdata", 12, "fits"),
        (b"\0\0\0\x0dmdatdata", 12, "truncated"),
        (b"\0\0\0\x01mdat" + (2**33).to_bytes(8, "big"), 2**33, "fits"),
        (b"\0\0\0\x01mdat" + (2**33).to_bytes(8, "big"), 2**33 - 1, "truncated"),
        (b"\0\0\0\x01mdat", 8, "unknown"),
        (b"\0\0\0\x07mdat", 8, "unknown"),
        (b"\0\0\0\0mdatdata", 12, "unknown"),
        (b"\0\0\0\x08moof\0\0\0\x0cmdatdata", 20, "unknown"),
        (b"\0\0\0\x08free" * 32 + b"\0\0\0\x0cmdatdata", 268, "unknown"),
    ],
    ids=[
        "fits",
        "cut",
        "large",
        "large-cut",
        "short-header",
        "bad-length",
        "zero",
        "fragment",
        "limit",
    ],
)
def test_generated_mp4_extent(tmp_path, boxes, size, expected):
    prefix = b"\0\0\0\x0cftypisom\0\0\0\x08moov"
    target = tmp_path / "copy.mp4"
    target.write_bytes(prefix + boxes)
    assert mi._mp4_extent(target, len(prefix) + size) == expected


@pytest.mark.parametrize(
    "packets,valid",
    [
        ([{"size": "12", "flags": "K_"}], True),
        ([{"size": "12", "flags": "_C"}, {"size": "1", "flags": "__"}], True),
        ([{"size": "0"}, {"size": "12", "flags": "_C"}], False),
        ([], False),
        ([{"size": "?"}], False),
    ],
)
def test_short_video_packet_sample(monkeypatch, packets, valid):
    def probe(cmd, **kwargs):
        assert cmd[0] == "ffprobe"
        assert cmd[cmd.index("-read_intervals") + 1] == "%+#32"
        assert cmd[cmd.index("-select_streams") + 1] == "V:0"
        body = {"streams": [{"codec_type": "video"}], "packets": packets}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(body).encode())

    monkeypatch.setattr(subprocess, "run", probe)
    assert mi._has_video_packet("video.mp4") is valid


@pytest.mark.parametrize(
    "response", [None, b"{", b"[]", b'{"streams": [], "packets": [{"size":"2","flags":"__"}]}']
)
def test_invalid_packet_probe_is_held(monkeypatch, response):
    def probe(cmd, **kwargs):
        if response is None:
            raise subprocess.TimeoutExpired(cmd, 30)
        return subprocess.CompletedProcess(cmd, 0, response)

    monkeypatch.setattr(subprocess, "run", probe)
    assert not mi._has_video_packet("video.mp4")


def test_track_percent():
    assert mi._track_percent(38500000, 100000000) == 38.5
    assert mi._track_percent(100, 100) == 99.0
    for value, duration in [(0, None), (-1, 5), (10, 0), (1, 100000), (12, 10)]:
        assert mi._track_percent(value, duration) is None
    for duration in ["N/A", "nan", "inf", "-1", None, "0"]:
        assert mi._duration_us([{"duration": duration}]) is None
    assert mi._duration_us([{"duration": "1.5"}]) == 1500000
    assert mi._duration_us([{"duration": "1"}, {"duration": "1"}]) is None


def test_progress_publisher_limits_writes_and_resets_on_track_change():
    received, first, audio = [], Event(), Event()

    def publish(sample):
        received.append(sample)
        (first if sample["track"] == "video" else audio).set()

    with mi._sample_publisher(publish) as push:
        push({"track": "video", "percent": 1})
        assert first.wait(2)
        for n in range(2, 100):
            push({"track": "video", "percent": n})
        push({"track": "audio", "percent": 0})
        assert audio.wait(2)
    assert [s["percent"] for s in received] == [1, 0]


def test_progress_before_exit(tmp_path):
    marker = tmp_path / "received"
    samples = []

    def receive(sample):
        samples.append(sample)
        if sample.get("percent") == 38.5:
            marker.touch()

    code = """
import sys, time, pathlib
print('out_time_us=38500000', flush=True)
for _ in range(100):
    if pathlib.Path(sys.argv[1]).exists():
        break
    time.sleep(.01)
else:
    sys.exit(2)
print('out_time_us=100')
print('out_time_us=40000000')
"""
    cmd = [sys.executable, "-c", code, str(marker)]
    assert mi._decode_track(cmd, 5, "video", 2, 100000000, receive) is None
    assert samples[0]["progress_known"] is False
    assert not samples[-1]["progress_known"]
    assert samples[-1]["track_index"] == 1


def test_progress_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        mi._decode_track(
            [sys.executable, "-c", "import time;time.sleep(10)"], 0.2, "video", 1, None, None
        )


def test_progress_diagnostic_and_callback_failure():
    def broken(sample):
        raise ValueError("display")

    cmd = [sys.executable, "-c", "print('out_time_us=123456')"]
    assert mi._decode_track(cmd, 5, "video", 1, None, broken) is None
    cmd[-1] = "print('progress=end')"
    assert mi._decode_track(cmd, 5, "video", 1, None, None)["state"] == "damaged"
    cmd[-1] = "import sys;sys.stderr.write('x'*200000+'corrupt');print('out_time=00:01:23.42')"
    assert mi._decode_track(cmd, 5, "audio", 2, None, None) == {
        "state": "damaged",
        "track": "audio",
        "position": "00:01:23",
    }


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "clip.ts"
    path.write_bytes(b"video")
    return path


def test_only_verified_unchanged_file_can_be_released(tmp_path, clip, monkeypatch):
    calls = []

    def inspect(path):
        calls.append(path)
        return {"state": "ok", "audio": True}

    monkeypatch.setattr(mi, "_inspect", inspect)
    assert mi.protect(tmp_path, clip, "pending")
    assert not mi.can_release(tmp_path, clip)
    assert mi.verify(tmp_path, clip)["state"] == "ok"
    assert not mi.can_release(tmp_path, clip)
    assert mi.finish(tmp_path, [clip], clip)
    assert len(calls) == 1 and mi.can_release(tmp_path, clip)
    clip.write_bytes(b"replacement")
    assert not mi.can_release(tmp_path, clip)


def test_missing_audio_keeps_original(tmp_path, clip, monkeypatch):
    result = tmp_path / "final.mp4"
    result.write_bytes(b"silent")
    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": "ok", "audio": path == clip})
    assert not mi.finish(tmp_path, [clip], result)
    assert not mi.can_release(tmp_path, clip) and not mi.can_release(tmp_path, result)
    assert clip.exists()


@pytest.mark.parametrize("state", ["recording", "partial"])
def test_protected_never_released(tmp_path, clip, state, monkeypatch):
    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": "ok", "audio": False})
    clip.unlink()
    assert mi.protect(tmp_path, clip, state)
    clip.write_bytes(b"video")
    assert not mi.finish(tmp_path, [clip], clip)
    assert not mi.can_release(tmp_path, clip)


def test_broken_record_and_busy_lock_fail_closed(tmp_path, clip):
    assert mi.protect(tmp_path, clip, "pending")
    record = next((tmp_path / ".integrity").glob("*.json"))
    record.write_text("{")
    assert not mi.can_release(tmp_path, clip)
    assert not mi.finish(tmp_path, [clip], clip)
    with mi.claim(tmp_path, clip) as held:
        assert held
        with mi.claim(tmp_path, clip) as second:
            assert not second


@pytest.mark.parametrize("exc", [FileNotFoundError(), subprocess.TimeoutExpired("ffmpeg", 1)])
def test_check_failure_not_corruption(tmp_path, clip, exc, monkeypatch):
    def fail(path):
        raise exc

    monkeypatch.setattr(mi, "_inspect", fail)
    assert mi.verify(tmp_path, clip)["state"] == "failed"
    assert not mi.can_release(tmp_path, clip)


def test_change_while_decoding(tmp_path, clip, monkeypatch):
    def inspect(path):
        path.write_bytes(b"updated")
        return {"state": "ok", "audio": True}

    monkeypatch.setattr(mi, "_inspect", inspect)
    assert mi.verify(tmp_path, clip)["state"] == "failed"
    assert not mi.can_release(tmp_path, clip)


def test_failed_group_publish_keeps_all_files(tmp_path, clip, monkeypatch):
    target = tmp_path / "final.mp4"
    target.write_bytes(b"final")
    write = mi._write

    def fail_last(root, path, **data):
        if path == target and data["phase"] == "released":
            raise OSError("full")
        write(root, path, **data)

    monkeypatch.setattr(mi, "_write", fail_last)
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": False})
    assert not mi.finish(tmp_path, [clip], target)
    assert not mi.can_release(tmp_path, clip)


def test_timeout_record_is_retryable(tmp_path, clip, monkeypatch):
    def timeout(path):
        raise subprocess.TimeoutExpired("ffmpeg", 1)

    monkeypatch.setattr(mi, "_inspect", timeout)
    mi.verify(tmp_path, clip)
    assert mi._read(tmp_path, clip)["state"] == "failed"
    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": "ok", "audio": False})
    assert mi.finish(tmp_path, [clip], clip)


def test_check_phases_only_for_real_decode(tmp_path, monkeypatch):
    clip = tmp_path / "sample.mp4"
    clip.write_bytes(b"dummy")
    stages = []

    def inspect(path):
        stages.append("decode")
        return {"state": "ok", "audio": True}

    monkeypatch.setattr(mi, "_inspect", inspect)
    assert mi.finish(tmp_path, [], clip, on_phase=stages.append)
    assert stages == ["waiting_check", "checking_output", "decode"]
    assert mi.verify(tmp_path, clip, on_phase=stages.append)["state"] == "ok"
    assert len(stages) == 3


@pytest.mark.parametrize("state", ["ok", "failed"])
def test_phase_waits_for_decoder_process(tmp_path, clip, monkeypatch, state):
    lock = mi._record(tmp_path, clip)[0].parent / "decoder.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    child = """
import sys
from pathlib import Path
from scripts.media_integrity import _lock
with _lock(Path(sys.argv[1])):
    print("locked", flush=True)
    sys.stdin.readline()
"""
    waiting = Event()
    phases = []

    def report(phase):
        phases.append(phase)
        waiting.set()

    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": state, "audio": True})
    with (
        ThreadPoolExecutor(1) as pool,
        subprocess.Popen(
            [sys.executable, "-c", child, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as holder,
    ):
        try:
            assert holder.stdout.readline().strip() == b"locked"
            result = pool.submit(mi.finish, tmp_path, [], clip, on_phase=report)
            assert waiting.wait(5)
            assert phases == ["waiting_check"] and not result.done()
        finally:
            holder.stdin.close()
            holder.wait(timeout=5)
        assert result.result(timeout=5) is (state == "ok")
        assert phases == ["waiting_check", "checking_output"]
        assert clip.exists()
