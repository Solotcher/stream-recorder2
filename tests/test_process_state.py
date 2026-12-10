"""
Process state persistence (PID file) tests.
"""

import os
import sys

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

    register_process("ch1", 2001, {})

    with (
        mock.patch("psutil.pid_exists", return_value=True),
        mock.patch("psutil.Process", return_value=mock_proc),
    ):
        result = cleanup_and_get_active_processes()
    assert "ch1" in result


def test_save_pids_io_error(monkeypatch):
    """_save_pids handles write error gracefully (no crash)."""
    import unittest.mock as mock

    from app.utils.process_state import _save_pids

    with mock.patch("builtins.open", side_effect=PermissionError("denied")):
        _save_pids({"test": {"pid": 1, "metadata": {}}})
    # No crash means success
