"""Uploader (rclone) tests."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture
def released(tmp_path, monkeypatch):
    from scripts import media_integrity as mi

    path = tmp_path / "file.mp4"
    path.write_bytes(b"verified")
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": True})
    assert mi.finish(tmp_path, [], path)
    return str(path)


# ─── _build_rclone_cmd ────────────────────────────────────────────────────────


def test_build_rclone_cmd():
    """_build_rclone_cmd returns correct command list."""
    from app.core.config import settings
    from app.services.uploader import _build_rclone_cmd

    cmd = _build_rclone_cmd("/path/to/file.mp4", "remote:backups/ch1")
    assert cmd[0] == settings.RCLONE_PATH
    assert cmd[1] == "copy"
    assert cmd[2] == "/path/to/file.mp4"
    assert cmd[3] == "remote:backups/ch1"
    assert "--ignore-existing" in cmd


# ─── upload_file ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", ["", "   "])
async def test_upload_remote_disabled(remote):
    """upload_file returns early when RCLONE_REMOTE is not set."""
    with (
        patch("app.services.uploader.settings.RCLONE_REMOTE", remote),
        patch("app.services.uploader.integrity.claim", side_effect=AssertionError("disabled")),
    ):
        from app.services.uploader import upload_file

        result = await upload_file("/path/file.mp4", "ch1")
    assert result is None


@pytest.mark.asyncio
async def test_upload_success(released):
    """upload_file notifies success on rc=0."""
    with (
        patch("app.services.uploader.settings.RCLONE_REMOTE", "remote:backups"),
        patch("app.services.uploader.settings.RCLONE_PATH", "/usr/bin/rclone"),
        patch("app.services.uploader.subprocess.Popen") as mock_popen,
        patch("app.utils.telegram_bot.send_telegram_message", new=AsyncMock()) as mock_tg,
    ):
        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (b"", b"")
        mock_proc.returncode = 0
        mock_popen.return_value = mock_proc

        from app.services.uploader import upload_file

        await upload_file(released, "ch1")
    mock_tg.assert_awaited_once()
    assert "ch1" in mock_tg.call_args[0][0]


@pytest.mark.asyncio
async def test_upload_failure(released):
    """upload_file notifies failure on rc != 0."""
    with (
        patch("app.services.uploader.settings.RCLONE_REMOTE", "remote:backups"),
        patch("app.services.uploader.settings.RCLONE_PATH", "/usr/bin/rclone"),
        patch("app.services.uploader.subprocess.Popen") as mock_popen,
        patch("app.utils.telegram_bot.send_error_alert", new=AsyncMock()) as mock_err,
    ):
        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (b"", b"permission denied")
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        from app.services.uploader import upload_file

        await upload_file(released, "ch1")
    mock_err.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_failure_unknown_error(released):
    """upload_file uses 'Unknown error' when stderr is empty."""
    with (
        patch("app.services.uploader.settings.RCLONE_REMOTE", "remote:backups"),
        patch("app.services.uploader.settings.RCLONE_PATH", "/usr/bin/rclone"),
        patch("app.services.uploader.subprocess.Popen") as mock_popen,
        patch("app.utils.telegram_bot.send_error_alert", new=AsyncMock()) as mock_err,
    ):
        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (b"", b"")
        mock_proc.returncode = 1
        mock_popen.return_value = mock_proc

        from app.services.uploader import upload_file

        await upload_file(released, "ch1")
    mock_err.assert_awaited_once()
    args, _ = mock_err.call_args
    assert "Unknown error" in args[2] or args[2] == "Unknown error"


# ─── _notify_upload_success ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_success():
    """_notify_upload_success sends formatted telegram message."""
    from app.services.uploader import _notify_upload_success

    with patch("app.utils.telegram_bot.send_telegram_message", new=AsyncMock()) as mock_tg:
        await _notify_upload_success("ch1", "remote:backups")
    mock_tg.assert_awaited_once_with("ch1 영상이 클라우드(remote:backups)에 백업되었습니다.")


# ─── _notify_upload_failure ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_failure():
    """_notify_upload_failure sends error alert."""
    from app.services.uploader import _notify_upload_failure

    with patch("app.utils.telegram_bot.send_error_alert", new=AsyncMock()) as mock_err:
        await _notify_upload_failure("ch1", "remote:backups", "disk full")
    mock_err.assert_awaited_once_with("ch1", "Rclone 업로드 실패 (remote:backups)", "disk full")
