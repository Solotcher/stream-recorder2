import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services import direct_recovery as dr
from app.services.recorder import RecorderManager
from scripts import media_integrity as mi
from scripts import preserved as jobs


@pytest.mark.asyncio
async def test_short_normal_no_copy_proof(tmp_path, clip, monkeypatch):
    from app.services import recorder

    monkeypatch.setattr(recorder, "register_process", lambda *_: None)
    monkeypatch.setattr(recorder, "_observe_writer", AsyncMock(return_value=None))
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    manager = RecorderManager("short")
    manager.try_mark_recording()
    output = tmp_path / "short.ts"
    manager.output_path = str(output)
    manager._handle_completion = AsyncMock()
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(clip),
        "-map",
        "0",
        "-c",
        "copy",
        "-n",
        str(output),
    ]
    await manager._record_until_valid([cmd], str(output), "short")
    manager._handle_completion.assert_awaited_once()
    assert not jobs.closed(tmp_path, manager.recording_id, output, mi._identity(output))


def test_no_proof_for_read_handle(clip):
    import psutil

    from app.services.recorder import _writer_identity

    with clip.open("rb"):
        assert _writer_identity(os.getpid(), psutil.Process().create_time(), str(clip)) is None


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="쓰기 핸들 양성 검증은 격리 Linux에서 실행"
)
@pytest.mark.asyncio
async def test_stop_failed_then_child_exits(tmp_path, clip, monkeypatch):
    import sys

    from app.services import recorder

    monkeypatch.setattr(recorder, "register_process", lambda *_: None)
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(dr.settings, "REMUXER_ENABLED", True)
    manager = RecorderManager("owned")
    manager.try_mark_recording()
    manager.session_platform = "chzzk"
    manager.output_path = str(tmp_path / "forced.ts")
    rec = manager.recovery = dr.DirectRecovery("key", None, None)
    rec._check = AsyncMock()
    cmd = [
        sys._base_executable,  # Windows venv 실행기는 실제 작성자의 부모 PID다.
        "-I",
        "-c",
        "import sys,time,pathlib;f=open(sys.argv[2],'wb');f.write(pathlib.Path(sys.argv[1]).read_bytes());f.flush();time.sleep(15)",
        str(clip),
        manager.output_path,
    ]
    task = asyncio.create_task(manager._execute_subprocess(cmd, "owned"))
    try:
        for _ in range(100):
            if (
                Path(manager.output_path).exists()
                and Path(manager.output_path).stat().st_size == clip.stat().st_size
            ):
                break
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.25)
        monkeypatch.setattr(manager, "_kill_process_tree", AsyncMock(return_value=False))
        await manager.stop_record("owned")
        assert manager.stop_failed and manager.process.returncode is None
        assert not list(jobs.pending(tmp_path))
    finally:
        if manager.process and manager.process.returncode is None:
            manager.process.kill()
        code, err = await asyncio.wait_for(task, 5)
    assert code != 0
    manager._handle_completion = AsyncMock()
    await rec.finish(manager, cmd, "owned", code, err)
    rec._check.assert_not_awaited()
    assert rec.end_reason == "user_stop"
    assert jobs.run(tmp_path, manager.recording_id)["completed"] == 1


@pytest.mark.asyncio
async def test_retry_rejects_paths(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.api.remux import retry_preserved

    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    with pytest.raises(HTTPException) as exc:
        await retry_preserved("../bad")
    assert exc.value.status_code == 409


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="쓰기 핸들 양성 검증은 격리 Linux에서 실행"
)
@pytest.mark.asyncio
async def test_real_child_closed_before_dispatch(tmp_path, clip, monkeypatch):
    from app.services import recorder

    monkeypatch.setattr(recorder, "register_process", lambda *_: None)
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(dr.settings, "REMUXER_ENABLED", True)
    manager = RecorderManager("synthetic")
    manager.try_mark_recording()
    manager.session_platform = "chzzk"
    manager.output_path = str(tmp_path / "actual.ts")
    rec = manager.recovery = dr.DirectRecovery("key", None, None)
    rec._check = AsyncMock(return_value={})
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-re",
        "-i",
        str(clip),
        "-map",
        "0",
        "-c",
        "copy",
        "-n",
        manager.output_path,
    ]
    task = asyncio.create_task(manager._execute_subprocess(cmd, "synthetic"))
    await asyncio.sleep(0.3)
    assert not list(jobs.pending(tmp_path))
    code, err = await asyncio.wait_for(task, 10)
    assert code == 0
    await rec.finish(manager, cmd, "synthetic", code, err)
    assert rec.end_reason == "end_unknown" and rec.status == "partial"
    assert jobs.run(tmp_path, manager.recording_id)["completed"] == 1


@pytest.mark.parametrize("batch", range(3))
def test_ten_channels(clip, tmp_path, batch):
    from concurrent.futures import ThreadPoolExecutor

    source = clip.read_bytes()

    def end(i):
        rid = f"{batch * 10 + i + 1:032x}"
        path = tmp_path / f"channel{i}.ts"
        path.write_bytes(source if i < 9 else b"broken")
        return register(tmp_path, [path], rid)

    with ThreadPoolExecutor(max_workers=4) as pool:
        tickets = list(pool.map(end, range(10)))
    assert len(list(jobs.pending(tmp_path))) == 10
    results = [jobs.run(tmp_path, p.stem) for p in tickets]
    assert [r["completed"] for r in results] == [1] * 9 + [0]
    assert len(list(tmp_path.glob("*.mp4"))) == 9
    assert not list(jobs.pending(tmp_path))
    for i in range(10):
        expected = source if i < 9 else b"broken"
        assert (
            hashlib.sha256((tmp_path / f"channel{i}.ts").read_bytes()).digest()
            == hashlib.sha256(expected).digest()
        )


def test_concurrent_dispatch(tmp_path, clip, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.worker.tasks import preserved_copy

    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    path = register(tmp_path, [clip])
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(preserved_copy.run, path.stem)
        second = pool.submit(jobs.run, tmp_path, path.stem)
        first.result()
        second.result()
    assert jobs.read(path)["completed"] == 1
    assert len(list(tmp_path.glob("*.mp4"))) == 1


def test_changed_output_not_success(tmp_path, clip):
    path = register(tmp_path, [clip])
    jobs.run(tmp_path, path.stem)
    clip.with_suffix(".mp4").write_bytes(b"manual")
    assert jobs.summary(tmp_path, path.stem)["copy_state"] == "review"


@pytest.mark.asyncio
async def test_unknown_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    manager = RecorderManager("mock")
    manager.try_mark_recording()
    p = tmp_path / "one.ts"
    p.write_bytes(b"x" * 8192)
    manager.output_path = str(p)
    manager._handle_completion = AsyncMock()
    rec = manager.recovery = dr.DirectRecovery("same", None, None)
    rec._check = AsyncMock(return_value={})
    await rec.finish(manager, [str(p)], "mock", 1, b"")
    manager._handle_completion.assert_not_awaited()
    assert mi._read(tmp_path, p)["phase"] == "partial"
    data = json.loads((tmp_path / ".integrity" / (manager.recording_id + ".preserve")).read_text())
    assert data["reason"] == "end_unknown" and data["exit"] == 1
    assert data["parts"][0]["identity"] == mi._identity(p)
    assert not data.get("completed")


def test_no_secrets():
    from app.core.logger import redact

    values = [
        "https://fake:LEAK@host.invalid/live.flv?sig=LEAK",
        "--proxy",
        "socks5://fake:LEAK@host.invalid",
        "Cookie: a=LEAK; b=LEAK",
        "Authorization: Bearer LEAK",
        "api_key=LEAK",
        "ticket=LEAK",
        "token=LEAK",
        "--password=LEAK",
        "--password=abc<LEAK",
        "password=LEAK",
    ]
    assert "LEAK" not in str(RecorderManager._mask_sensitive_args(values))
    assert "LEAK" not in redact("\n".join(values))
    assert "LEAK" in values[0]


@pytest.mark.asyncio
async def test_refresh_same_room():
    rec = dr.DirectRecovery("same", None, None)
    rec.refresh_urls = AsyncMock(return_value=["https://host.invalid/live.flv?sig=new"])
    cmd = ["ffmpeg", "-i", "https://host.invalid/live.flv?sig=old", "-n", "out.mp4"]
    assert (await rec.fresh_command(cmd, "same"))[2].endswith("new")
    assert cmd[2].endswith("old")
    assert await rec.fresh_command(cmd, "other") is None
    rec.stop.set()
    assert await rec.fresh_command(cmd, "same") is None
    rec.refresh_urls.assert_awaited_once()


def test_real_progress():
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "color=s=64x64:r=25",
            "-frames:v",
            "403",
            "-f",
            "null",
            "-",
        ],
        check=True,
        capture_output=True,
    )
    assert b"403" in result.stderr
    assert not dr._PERMANENT.search(
        result.stderr + b" frame=401 segment 403 bitrate=401 https://example.invalid/403"
    )
    for error in (
        b"HTTP/1.1 401",
        b"HTTP error 403",
        b"403 Forbidden",
        b"401 Unauthorized",
        b"Error writing",
        b"Permission denied",
        b"No space left",
    ):
        assert dr._PERMANENT.search(result.stderr + error)


def test_writer_proof(tmp_path):
    p = tmp_path / "proof.ts"
    p.write_bytes(b"test")
    rid = "a" * 32
    ident = mi._identity(p)
    assert not jobs.closed(tmp_path, rid, p, ident)
    jobs.close_writer(tmp_path, rid, p, 111, 123.0, -9, observed=ident[:2])
    assert jobs.closed(tmp_path, rid, p, ident)
    assert not jobs.closed(tmp_path, "b" * 32, p, ident)
    p.write_bytes(b"other")
    assert not jobs.closed(tmp_path, rid, p, ident)


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "가  나.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x64:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=r=48000",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def test_basic_probe_on_faststart_and_cuts(clip):
    target = clip.with_suffix(".mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-i", clip, "-c", "copy", "-movflags", "+faststart", target],
        check=True,
        timeout=30,
    )
    size = target.stat().st_size
    assert mi._generated_issue(target, size) is None
    for percent in (90, 50):
        with target.open("r+b") as media:
            media.truncate(size * percent // 100)
        assert mi._generated_issue(target, target.stat().st_size) == "truncated"


def test_inspection_uses_four_video_threads_and_one_audio_thread(clip, monkeypatch):
    decode = mi._decode_track
    threads = []

    def observe(cmd, timeout, track, *args):
        options = cmd[: cmd.index("-i")]
        threads.append((track, options[options.index("-threads") + 1]))
        return decode(cmd, timeout, track, *args)

    monkeypatch.setattr(mi, "_decode_track", observe)
    assert mi._inspect(clip)["state"] == "ok"
    assert threads == [("video", "4"), ("audio", "1")]


def register(root, paths, rid="a" * 32):
    for p in paths:
        mi.protect(root, p, "partial")
        jobs.close_writer(root, rid, p, 111, 100.0, 1, observed=mi._identity(p)[:2])
    return jobs.record(
        root, rid, {p: mi._identity(p) for p in paths}, "end_unknown", 1, "not_joined"
    )


def test_names(clip, tmp_path):
    rid = "a" * 32
    assert Path(dr.retry_path(str(clip), 1, rid)).name == "가  나_retry01.ts"
    manual = clip.with_suffix(".mp4")
    manual.write_bytes(b"manual")
    path = register(tmp_path, [clip])
    assert jobs.run(tmp_path, path.stem)["completed"] == 1
    assert manual.read_bytes() == b"manual"
    assert len(list(tmp_path.glob("*.mp4"))) == 2


def test_preserved_observations(clip, tmp_path, monkeypatch):
    ticket = register(tmp_path, [clip])
    original = jobs.tracks
    stages = []

    def observe(path):
        stages.append(jobs.status(tmp_path, ticket.stem)["phase"])
        return original(path)

    monkeypatch.setattr(jobs, "tracks", observe)
    part = jobs.run(tmp_path, ticket.stem)["parts"][0]
    assert part["result"] == "ok"
    assert stages == ["probe", "verify"]
    assert part["timings"]["copy"] >= 0
    assert part["timings"]["video"] > 0 and part["timings"]["audio"] > 0
    assert part["quality"]["video_codec"] == "h264"
    assert part["quality"]["audio_codec"] == "aac"
    assert part["quality"]["video_packets"] == 25
    assert part["quality"]["duration_delta_ms"] >= 0
    assert jobs.status(tmp_path, ticket.stem) is None


def test_capture_header_only(clip, tmp_path):
    from app.services import recording_dashboard as dashboard

    key = (clip, *mi._identity(clip)[:2])
    assert dashboard.header_quality(tmp_path, key) == {
        "video_codec": "h264",
        "height": 64,
        "audio_codec": "aac",
    }
    assert dashboard.header_quality(tmp_path, (clip, 0, 0)) == {}
    assert dashboard.header_quality(tmp_path / "other", key) == {}


def test_previous_attempt_sample_ignored(clip, tmp_path):
    ticket = register(tmp_path, [clip])
    data = jobs.read(ticket)
    data.update(state="running", attempt=2)
    jobs.save(ticket, data)
    jobs.save(ticket.with_suffix(".progress"), dict(attempt=1, phase="copy", part_index=1))
    assert jobs.status(tmp_path, ticket.stem)["phase"] == "unconfirmed"
    jobs.save(
        ticket.with_suffix(".progress"), dict(attempt=2, phase="copy", part_index=1, updated_at=1)
    )
    status = jobs.status(tmp_path, ticket.stem)
    assert status["state"] != "queued" and status["phase"] == "unconfirmed"


def test_observation_video_only():
    quality = mi.track_quality([{"codec_type": "video", "codec_name": "h264", "duration": 2}])
    assert quality == {"video_codec": "h264", "video_seconds": 2}


def test_copy_once(clip, tmp_path):
    before = hashlib.sha256(clip.read_bytes()).digest()
    ticket = register(tmp_path, [clip])
    assert jobs.run(tmp_path, ticket.stem)["state"] == "completed"
    assert jobs.run(tmp_path, ticket.stem)["state"] == "completed"
    assert list(tmp_path.glob("*.mp4")) == [clip.with_suffix(".mp4")]
    assert hashlib.sha256(clip.read_bytes()).digest() == before
    for p in (clip, clip.with_suffix(".mp4")):
        assert mi._read(tmp_path, p)["phase"] == "partial"
        assert not mi.can_release(tmp_path, p)


def test_pending_reset_blocks_split(clip, tmp_path):
    other = tmp_path / "retry-123.ts"
    other.write_bytes(clip.read_bytes())
    ticket = register(tmp_path, [clip, other])
    ticket.with_suffix(".recover").write_bytes(ticket.read_bytes())
    assert jobs.run(tmp_path, ticket.stem)["state"] == "recovering"
    assert not list(tmp_path.glob("*.mp4"))
    ticket.with_suffix(".started").touch()
    target = jobs.recovery_job._target(tmp_path, ticket.with_suffix(".recover"), jobs.read(ticket))
    target.write_bytes(b"unknown")
    assert jobs.run(tmp_path, ticket.stem)["state"] == "recovering"
    assert not list(tmp_path.glob("*_part*.mp4"))
    target.unlink()
    assert jobs.run(tmp_path, ticket.stem)["completed"] == 2
    assert len(list(tmp_path.glob("*_part*.mp4"))) == 2


def test_mixed_parts(clip, tmp_path):
    bad, empty = tmp_path / "bad.ts", tmp_path / "empty.ts"
    bad.write_bytes(b"bad")
    empty.touch()
    ticket = register(tmp_path, [clip, bad, empty])
    data = jobs.run(tmp_path, ticket.stem)
    assert [p["result"] for p in data["parts"]] == ["ok", "probe_failed", "empty"]
    assert len(list(tmp_path.glob("*.mp4"))) == 1


def test_before_link_resume(tmp_path, clip, monkeypatch):
    path = register(tmp_path, [clip])
    with monkeypatch.context() as m:

        def crash(*args):
            raise SystemExit

        m.setattr(jobs.os, "link", crash)
        with pytest.raises(SystemExit):
            jobs.run(tmp_path, path.stem)
    with monkeypatch.context() as m:
        m.setattr(mi, "_write", lambda *args, **kwargs: crash())
        with pytest.raises(SystemExit):
            jobs.run(tmp_path, path.stem)
    assert jobs.run(tmp_path, path.stem)["completed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", [False, True])
async def test_replaced_during_write(tmp_path, clip, monkeypatch, opened):
    import sys

    from app.services import recorder

    monkeypatch.setattr(recorder, "register_process", lambda *_: None)
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    manager = RecorderManager("owned")
    manager.try_mark_recording()
    output = tmp_path / "swapped.ts"
    manager.output_path = str(output)
    cmd = [
        sys._base_executable,
        "-I",
        "-c",
        (
            "import sys,time,pathlib;f=open(sys.argv[2],'wb');f.write(pathlib.Path(sys.argv[1]).read_bytes());f.flush();time.sleep(.5);f.close();time.sleep(.7)"
            if opened
            else "import time;time.sleep(1)"
        ),
        str(clip),
        str(output),
    ]
    task = asyncio.create_task(manager._execute_subprocess(cmd, "test"))
    if not opened:
        while manager.process is None and not task.done():
            await asyncio.sleep(0.01)
        output.write_bytes(clip.read_bytes())
    for _ in range(100):
        if output.exists():
            break
        await asyncio.sleep(0.02)
    if opened:
        await asyncio.sleep(0.65)
        output.rename(tmp_path / "original.ts")
        output.write_bytes(clip.read_bytes())
    with pytest.raises(ValueError, match="writer_changed"):
        await asyncio.wait_for(task, 4)
    assert mi._read(tmp_path, output)["phase"] == "partial"
    assert not jobs.closed(tmp_path, manager.recording_id, output, mi._identity(output))


def test_space_and_crash(clip, tmp_path, monkeypatch):
    path = register(tmp_path, [clip])
    with monkeypatch.context() as m:
        m.setattr(mi, "has_space", lambda *_: False)
        data = jobs.run(tmp_path, path.stem)
        assert data["state"] == "waiting" and data["next_at"] > 0
    jobs.retry(tmp_path, path.stem)
    with mi.claim(tmp_path, clip):
        assert jobs.run(tmp_path, path.stem)["state"] == "waiting"
    jobs.retry(tmp_path, path.stem)
    with monkeypatch.context() as m:
        save = jobs.save

        def crash(p, d):
            if clip.with_suffix(".mp4").exists():
                raise SystemExit
            save(p, d)

        m.setattr(jobs, "save", crash)
        with pytest.raises(SystemExit):
            jobs.run(tmp_path, path.stem)
    assert jobs.run(tmp_path, path.stem)["completed"] == 1
    assert len(list(tmp_path.glob("*.mp4"))) == 1


def test_legacy_unproven_not_normal(tmp_path):
    from scripts.remuxer import RemuxConfig, RemuxWorker

    cfg = RemuxConfig()
    cfg.WATCH_DIR = str(tmp_path)
    worker = RemuxWorker(cfg)
    for filename in ["retry-" + "e" * 32 + ".ts", "demo_retry01.ts"]:
        src = tmp_path / filename
        src.write_bytes(b"test")
        assert not worker.is_valid_target(str(src))


def test_startup_proof_and_preview(clip, tmp_path):
    rid = "b" * 32
    mi.protect(tmp_path, clip, "partial")
    jobs.close_writer(tmp_path, rid, clip, 111, 100, -9, observed=mi._identity(clip)[:2])
    legacy = tmp_path / "retry-123.ts"
    legacy.touch()
    jobs.restore(tmp_path, {rid})
    assert not list(jobs.pending(tmp_path))
    jobs.restore(tmp_path, set())
    assert len(list(jobs.pending(tmp_path))) == 1
    assert any(row["reason"] == "unconfirmed" for row in jobs.preview(tmp_path))
    assert not list(tmp_path.glob("*.mp4"))
