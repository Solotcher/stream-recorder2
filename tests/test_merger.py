"""
Run: pytest tests/test_merger.py -v
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.merger import (
    DEFAULT_REMUX_TIMEOUT,
    MIN_VALID_SIZE_BYTES,
    _verify_output_or_revert,
    resolve_ffmpeg_path,
)


class TestConstants:
    def test_min_valid_size_defined(self):
        assert MIN_VALID_SIZE_BYTES == 1024

    def test_default_remux_timeout_defined(self):
        assert DEFAULT_REMUX_TIMEOUT == 120


# ── 병합 재진입 멱등성 (검수 I7 — 동시 디스패치/재진입이 완성본을 덮어쓰는 문제) ──


def _mock_background_task():
    """예약만 검증하는 테스트에서는 실행하지 않는 코루틴을 닫는다."""
    return patch("app.services.merger.spawn_background_task", side_effect=lambda coro: coro.close())


def test_compute_remux_timeout_known_values():
    from app.utils.media_timeout import compute_remux_timeout

    gb = 1024**3
    assert compute_remux_timeout(0) == 300
    assert compute_remux_timeout(gb) == 420
    assert compute_remux_timeout(10 * gb) == 1500


class TestResolveFfmpegPath:
    def test_uses_configured_absolute(self):
        with patch("app.services.merger.settings.FFMPEG_PATH", "/usr/local/bin/ffmpeg"):
            path = resolve_ffmpeg_path()
        assert path == "/usr/local/bin/ffmpeg"

    def test_falls_back_to_shutil_which(self):
        with (
            patch("app.services.merger.settings.FFMPEG_PATH", "ffmpeg"),
            patch("app.services.merger.shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            path = resolve_ffmpeg_path()
        assert path == "/usr/bin/ffmpeg"

    def test_returns_configured_when_not_absolute(self):
        with (
            patch("app.services.merger.settings.FFMPEG_PATH", "ffmpeg_custom"),
            patch("app.services.merger.shutil.which", return_value=None),
        ):
            path = resolve_ffmpeg_path()
        assert path == "ffmpeg_custom"


class TestVerifyOutputOrRevert:
    @pytest.mark.asyncio
    async def test_preserves_small_output(self):
        tmpdir = tempfile.mkdtemp()
        try:
            output = os.path.join(tmpdir, "out.mp4")
            source = os.path.join(tmpdir, "source.ts")
            with open(output, "w") as f:
                f.write("a" * 100)  # 100B < 1024
            with open(source, "w") as f:
                f.write("x" * 2000)
            with patch("app.services.merger.send_error_alert", new=AsyncMock()):
                result = await _verify_output_or_revert(
                    "test_ch", output, [source], "Test", "Test Fail"
                )
            assert result == -1
            assert os.path.exists(output)
            assert os.path.exists(source)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_keeps_large_output_removes_sources(self, monkeypatch):
        tmpdir = tempfile.mkdtemp()
        monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", tmpdir)
        monkeypatch.setattr(
            "scripts.media_integrity._inspect",
            lambda p, *, on_progress: {"state": "ok", "audio": True},
        )
        try:
            output = os.path.join(tmpdir, "out.mp4")
            source = os.path.join(tmpdir, "source.ts")
            with open(output, "w") as f:
                f.write("x" * 2048)  # 2KB > 1024
            with open(source, "w") as f:
                f.write("x" * 500)
            result = await _verify_output_or_revert(
                "test_ch", output, [source], "Test", "Test Success"
            )
            assert result >= 2048
            assert os.path.exists(output)
            assert not os.path.exists(source)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    @pytest.mark.asyncio
    async def test_handles_missing_output(self):
        result = await _verify_output_or_revert(
            "test_ch", "/nonexistent/output.mp4", [], "Test", "Test"
        )
        assert result == -1

    @pytest.mark.asyncio
    async def test_source_remove_failure_logged(self, monkeypatch):
        tmpdir = tempfile.mkdtemp()
        monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", tmpdir)
        monkeypatch.setattr(
            "scripts.media_integrity._inspect",
            lambda p, *, on_progress: {"state": "ok", "audio": True},
        )
        try:
            output = os.path.join(tmpdir, "out.mp4")
            source = os.path.join(tmpdir, "source.ts")
            with open(output, "w") as f:
                f.write("x" * 2048)
            with open(source, "w") as f:
                f.write("x" * 500)
            with (
                patch("app.services.merger.send_error_alert", new=AsyncMock()),
                patch("app.services.merger.os.remove", side_effect=PermissionError()),
            ):
                result = await _verify_output_or_revert("test_ch", output, [source], "Test", "Test")
            assert result >= 2048
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ─────────────────────────────────────────────────────────────────────────────
# _run_ffmpeg_async & _wait_ffmpeg_proc
# ─────────────────────────────────────────────────────────────────────────────


class TestRunFfmpegAsync:
    @pytest.mark.asyncio
    async def test_success_path(self):
        from app.services.merger import _run_ffmpeg_async

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (0, b"success")
        mock_proc.poll.return_value = 0

        async def _mock_wait(proc, timeout):
            return proc.communicate(timeout=timeout)

        with (
            patch("app.services.merger.subprocess.Popen", return_value=mock_proc),
            patch("app.services.merger._wait_ffmpeg_proc", new=AsyncMock(return_value=(0, b""))),
        ):
            rc, err = await _run_ffmpeg_async(["ffmpeg", "-i", "in.ts", "out.mp4"])
        assert rc == 0

    @pytest.mark.asyncio
    async def test_timeout_path(self):
        from app.services.merger import _run_ffmpeg_async

        with (
            patch("app.services.merger.subprocess.Popen", return_value=MagicMock()),
            patch(
                "app.services.merger._wait_ffmpeg_proc",
                new=AsyncMock(return_value=(-1, b"")),
            ),
        ):
            rc, err = await _run_ffmpeg_async(["ffmpeg", "-i", "in.ts"])
        assert rc == -1
        assert err == "Timeout"


class TestWaitFfmpegProc:
    @pytest.mark.asyncio
    async def test_normal_completion(self):
        from app.services.merger import _wait_ffmpeg_proc

        mock_proc = MagicMock()
        mock_proc.communicate.return_value = (0, b"done")
        mock_proc.returncode = 0

        rc, err = await _wait_ffmpeg_proc(mock_proc, 30)
        assert rc == 0

    @pytest.mark.asyncio
    async def test_timeout_expired_kills(self):
        import subprocess

        from app.services.merger import _wait_ffmpeg_proc

        mock_proc = MagicMock()
        mock_proc.communicate.side_effect = [
            subprocess.TimeoutExpired("cmd", 30),
            (0, b"recovered"),
        ]
        mock_proc.returncode = 0

        rc, err = await _wait_ffmpeg_proc(mock_proc, 30)
        assert rc == -1  # TimeoutExpired 핸들러가 -1 반환
        mock_proc.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_asyncio_timeout_fallback(self):
        from app.services.merger import _wait_ffmpeg_proc

        mock_proc = MagicMock()
        mock_proc.poll.return_value = None

        async def timeout_task(coro, timeout):
            coro.close()
            raise TimeoutError("Timeout!")

        with patch("app.services.merger.asyncio.wait_for", new=timeout_task):
            rc, err = await _wait_ffmpeg_proc(mock_proc, 1)
        assert rc == -1
        assert err == b""


# ─────────────────────────────────────────────────────────────────────────────
# _handle_ffmpeg_error
# ─────────────────────────────────────────────────────────────────────────────


class TestHandleFfmpegError:
    @pytest.mark.asyncio
    async def test_logs_and_alerts_with_stderr(self):
        from app.services.merger import _handle_ffmpeg_error

        with patch("app.services.merger.send_error_alert", new=AsyncMock()) as mock_alert:
            await _handle_ffmpeg_error("ch1", 1, "error msg", "Concat", "Title")
        mock_alert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_handles_empty_stderr(self):
        from app.services.merger import _handle_ffmpeg_error

        with patch("app.services.merger.send_error_alert", new=AsyncMock()) as mock_alert:
            await _handle_ffmpeg_error("ch1", -1, "", "Remux", "Title")
        mock_alert.assert_awaited_once()


# ─────────────────────────────────────────────────────────────────────────────
# _remux_ts_to_mp4
# ─────────────────────────────────────────────────────────────────────────────


class TestProcessRemuxing:
    @pytest.fixture(autouse=True)
    def verified_input(self, monkeypatch):
        monkeypatch.setattr("scripts.media_integrity.has_space", lambda *args: True)
        monkeypatch.setattr("scripts.media_integrity.verify", lambda *args: {"state": "ok"})

    @pytest.mark.asyncio
    async def test_file_not_found(self):
        from app.services.merger import process_remuxing

        with patch("app.services.merger.os.path.exists", return_value=False):
            await process_remuxing("/nonexistent.ts", "ch1")

    @pytest.mark.asyncio
    async def test_ffmpeg_error(self):
        from app.services.merger import process_remuxing

        with (
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(1, b"err"))),
            patch("app.services.merger._handle_ffmpeg_error", new=AsyncMock()) as mock_err,
        ):
            await process_remuxing("/tmp/input.ts", "ch1")
        mock_err.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_success_triggers_upload(self):
        from app.services.merger import process_remuxing

        with (
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(0, b""))),
            patch(
                "app.services.merger._verify_output_or_revert",
                new=AsyncMock(return_value=2048),
            ),
            patch("app.services.merger.send_telegram_message", new=AsyncMock()),
            patch("app.services.uploader.upload_file") as mock_upload,
            _mock_background_task(),
        ):
            await process_remuxing("/tmp/input.ts", "ch1")
        mock_upload.assert_called_once()

    @pytest.mark.asyncio
    async def test_exception_handled(self):
        from app.services.merger import process_remuxing

        with (
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger._run_ffmpeg_async", side_effect=RuntimeError("crash")),
            patch("app.services.merger.send_error_alert", new=AsyncMock()) as mock_alert,
        ):
            await process_remuxing("/tmp/input.ts", "ch1")
        mock_alert.assert_awaited_once()


# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
