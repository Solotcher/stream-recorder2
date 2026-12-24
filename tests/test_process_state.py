"""
Process state persistence (PID file) tests.
"""

import os
import sys
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(autouse=True)
def _isolate_pid_file(monkeypatch, tmp_path):
    """Override DATA_DIR so PID_FILE writes to a temp location."""
    from app.core.config import settings

    old = settings.DATA_DIR
    settings.DATA_DIR = str(tmp_path)
    yield
    settings.DATA_DIR = old


def test_reattach_isolates_denied_and_rejects_reused_pid(monkeypatch):
    import psutil

    from app.services.recorder import RecorderManager
    from app.utils import process_state as state

    monkeypatch.setattr(RecorderManager, "_instances", {})
    procs = {pid: Mock(pid=pid) for pid in range(1, 7)}
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: True)
    monkeypatch.setattr(psutil, "Process", procs.__getitem__)
    for pid, proc in procs.items():
        proc.create_time.return_value = 10.0
        proc.cmdline.return_value = ["yt-dlp", "-o", "demo.mp4", "test"]
        state.register_process(
            str(pid),
            pid,
            {"output_path": "demo.mp4", "recording_id": "run", "broadcast_id": "live"},
        )
    procs[1].cmdline.side_effect = psutil.AccessDenied(1)
    procs[3].create_time.return_value = 11.0
    procs[4].cmdline.return_value = ["ffmpeg", "-i", "x", "other.mp4"]
    procs[5].cmdline.return_value = ["other", "ffmpeg", "demo.mp4"]
    procs[6].cmdline.return_value = ["python3", "/usr/bin/streamlink", "-o", "demo.mp4"]
    RecorderManager.restore_active_processes()
    assert set(state._load_pids()) == {"1", "2", "6"}
    held = RecorderManager.get_instance("1")
    assert held.process is None and held.is_recording and held.restore_pending
    assert not held.try_mark_recording()
    assert RecorderManager.get_instance("2").process is procs[2]
    assert RecorderManager.get_instance("6").process is procs[6]
    restored = RecorderManager.get_instance("2")
    assert restored.recording_id == "run" and restored.session_broadcast_id == "live"


async def test_retry_reattach_never_releases_last_part(tmp_path, monkeypatch, valid_media):
    from app.services.recorder import RecorderManager
    from scripts import media_integrity as mi

    path = tmp_path / "retry.ts"
    assert mi.protect(tmp_path, path, "recording")
    path.write_bytes(b"x" * 8192)
    rec = RecorderManager("restored")
    rec.process = Mock()
    rec.output_path = str(path)
    rec.restored_retry = True
    rec._handle_completion = AsyncMock()
    monkeypatch.setattr(rec, "_finalize_recording", AsyncMock())
    await rec._finish_restored()
    rec._handle_completion.assert_not_awaited()
    assert mi._read(tmp_path, path)["phase"] == "partial"


async def test_pending_stop_waits_for_permission(monkeypatch):
    from app.api import recordings
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(RecorderManager, "_instances", {})
    recorder = RecorderManager.get_instance("test")
    recorder.restore_pending = recorder.is_recording = True
    result = await recordings.stop_recording_manual("test", recorder.recording_id)
    assert result["status"] == "unsupported"
    assert recorder.is_recording


async def test_pending_rechecks_then_releases_ended_session(monkeypatch):
    import psutil

    from app.services.recorder import RecorderManager
    from app.utils import process_state as state

    manager = RecorderManager("pending")
    manager.is_recording = manager._restored = manager.restore_pending = True
    proc = Mock()
    proc.is_running.side_effect = [True, False]
    probe = Mock(side_effect=[psutil.AccessDenied(1), proc])
    monkeypatch.setattr(state, "verified_process", probe)
    monkeypatch.setattr("app.services.recorder.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.services.recorder.broadcast_event", AsyncMock())
    monkeypatch.setattr(manager, "_reset_session_state", Mock())
    await manager._watch_restored({"pid": 1})
    assert probe.call_count == 2 and proc.is_running.call_count == 2
    assert not manager.restore_pending and manager.process is None
    assert manager.try_mark_recording()


@pytest.mark.parametrize(
    "verified, size, fails",
    [(True, 8192, False), (True, 8192, True), (False, 8192, False), (True, 0, False)],
)
async def test_restored_completion_only_for_verified_output(
    tmp_path, monkeypatch, verified, size, fails, valid_media
):
    from app.services.recorder import RecorderManager
    from app.utils import process_state

    path = tmp_path / "recording.ts"
    path.write_bytes(b"x" * size)
    manager = RecorderManager("restored")
    manager.is_recording = manager._restored = manager.restore_pending = True
    manager.session_channel_name = "channel"
    manager.session_platform = "twitch"
    manager.output_path = str(path)
    proc = Mock()
    proc.is_running.return_value = False
    monkeypatch.setattr(process_state, "verified_process", lambda info: proc if verified else None)
    monkeypatch.setattr("app.services.recorder.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("app.services.recorder.broadcast_event", AsyncMock())
    monkeypatch.setattr("app.services.session_manager.SessionManager.end_session", Mock())
    dispatch = AsyncMock(side_effect=RuntimeError("offline") if fails else None)
    monkeypatch.setattr("app.services.post_processing.dispatch_post_processing", dispatch)
    monkeypatch.setattr(manager, "_handle_record_error", Mock())

    await manager._watch_restored({"pid": 42})

    if verified and size:
        dispatch.assert_awaited_once_with(
            output_path=str(path), channel_name="channel", platform="twitch", session_part=0
        )
    else:
        dispatch.assert_not_awaited()
    assert not manager.is_recording and manager.process is None and not manager.output_path
    assert not manager.restore_pending and not manager._restored


def test_load_pids_no_file():
    """No PID file exists => empty dict."""
    from app.utils.process_state import _load_pids

    assert _load_pids() == {}


def test_register_and_load():
    """register_process writes entry loadable by _load_pids."""
    from app.utils.process_state import _load_pids, register_process

    register_process("ch_1", 12345, {"url": "https://twitch.tv/test"})
    data = _load_pids()
    assert "ch_1" in data
    assert data["ch_1"]["pid"] == 12345


def test_unregister_removes():
    """unregister_process removes the entry."""
    from app.utils.process_state import _load_pids, register_process, unregister_process

    register_process("ch_1", 12345, {})
    unregister_process("ch_1")
    assert "ch_1" not in _load_pids()


def test_unregister_nonexistent():
    """unregister_process on unknown channel does not crash."""
    from app.utils.process_state import unregister_process

    unregister_process("does_not_exist")


def test_save_pids_creates_dir():
    """_save_pids creates parent directories if missing."""
    from app.utils.process_state import _load_pids, _save_pids

    _save_pids({"test": {"pid": 1, "metadata": {}}})
    data = _load_pids()
    assert "test" in data


def test_cleanup_removes_dead_pids(monkeypatch):
    """Processes with non-existent PIDs get cleaned up."""
    from app.utils.process_state import (
        _load_pids,
        cleanup_and_get_active_processes,
        register_process,
    )

    register_process("dead_ch", 99999999, {"type": "test"})
    result = cleanup_and_get_active_processes()
    assert "dead_ch" not in result
    # Should also be removed from file
    data = _load_pids()
    assert "dead_ch" not in data


def test_cleanup_no_pid_file():
    """cleanup with no file returns empty without error."""
    from app.utils.process_state import cleanup_and_get_active_processes

    result = cleanup_and_get_active_processes()
    assert result == {}


def test_load_pids_corrupt_file():
    """Corrupt JSON returns empty dict."""
    from app.utils.process_state import _load_pids, _pid_file

    pid_file = _pid_file()
    os.makedirs(os.path.dirname(pid_file), exist_ok=True)
    with open(pid_file, "w", encoding="utf-8") as f:
        f.write("not json")
    assert _load_pids() == {}


# ─── _partition_processes ─────────────────────────────────────────────────────


def test_partition_active_streamlink(monkeypatch):
    """pid exists with streamlink cmdline => active."""
    import unittest.mock as mock

    from app.utils.process_state import _partition_processes

    mock_proc = mock.MagicMock()
    mock_proc.cmdline.return_value = ["streamlink", "--stdout", "https://twitch.tv/test"]

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", return_value=mock_proc),
    ):
        data = {"ch1": {"pid": 1001, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in active
    assert dead == []


def test_partition_active_ffmpeg(monkeypatch):
    """pid exists with ffmpeg in cmdline => active."""
    import unittest.mock as mock

    from app.utils.process_state import _partition_processes

    mock_proc = mock.MagicMock()
    mock_proc.cmdline.return_value = ["ffmpeg", "-i", "input.ts"]

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", return_value=mock_proc),
    ):
        data = {"ch1": {"pid": 1002, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in active
    assert dead == []


def test_partition_wrong_process(monkeypatch):
    """pid exists but cmdline has neither streamlink nor ffmpeg => dead."""
    import unittest.mock as mock

    from app.utils.process_state import _partition_processes

    mock_proc = mock.MagicMock()
    mock_proc.cmdline.return_value = ["notepad.exe", "file.txt"]

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", return_value=mock_proc),
    ):
        data = {"ch1": {"pid": 1003, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in dead
    assert active == {}


def test_partition_nosuchprocess(monkeypatch):
    """pid exists but Process raises NoSuchProcess => dead."""
    import unittest.mock as mock

    import psutil

    from app.utils.process_state import _partition_processes

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", side_effect=psutil.NoSuchProcess(9999)),
    ):
        data = {"ch1": {"pid": 9999, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in dead
    assert active == {}


def test_partition_pid_none(monkeypatch):
    """pid is None => dead."""
    import unittest.mock as mock

    from app.utils.process_state import _partition_processes

    with mock.patch("psutil.pid_exists", return_value=True) as mock_pid_exists:
        data = {"ch1": {"pid": None, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in dead
    mock_pid_exists.assert_not_called()


def test_partition_pid_zero(monkeypatch):
    """pid is 0 (falsy) => dead."""
    import unittest.mock as mock

    from app.utils.process_state import _partition_processes

    with mock.patch("psutil.pid_exists", return_value=True) as mock_pid_exists:
        data = {"ch1": {"pid": 0, "metadata": {}}}
        active, dead = _partition_processes(data)
    assert "ch1" in dead
    mock_pid_exists.assert_not_called()


def test_cleanup_all_active(monkeypatch):
    """cleanup_and_get_active_processes when no dead channels skips _cleanup_dead_channels."""
    import unittest.mock as mock

    from app.utils.process_state import (
        cleanup_and_get_active_processes,
        register_process,
    )

    mock_proc = mock.MagicMock()
    mock_proc.cmdline.return_value = ["streamlink", "--stdout", "test"]

    mock_proc.create_time.return_value = 10.0

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", return_value=mock_proc),
    ):
        register_process("ch1", 2001, {})
        result = cleanup_and_get_active_processes()
    assert "ch1" in result


def test_save_pids_io_error(monkeypatch):
    """_save_pids handles write error gracefully (no crash)."""
    import unittest.mock as mock

    from app.utils.process_state import _save_pids

    with mock.patch("builtins.open", side_effect=PermissionError("denied")):
        _save_pids({"test": {"pid": 1, "metadata": {}}})
    # No crash means success
