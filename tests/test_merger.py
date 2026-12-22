"""
Merger tests — helper functions (resolve_ffmpeg_path, _gather_soop_parts,
_write_concat_list, _verify_output_or_revert).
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
    _gather_soop_parts,
    _notify_concat_success,
    _verify_output_or_revert,
    _write_concat_list,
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


@pytest.mark.asyncio
async def test_concat_skips_when_final_exists(tmp_path):
    """최종 파일이 이미 있으면 파트를 건드리지 않고 끝낸다."""
    from app.services import merger

    final = tmp_path / "vid.ts"
    final.write_bytes(b"f" * 2048)
    part = tmp_path / "vid_part1.ts"
    part.write_bytes(b"p" * 2048)

    with (
        patch("app.services.merger.send_telegram_message", new=AsyncMock()),
        patch("app.services.merger.spawn_background_task") as sbt,
    ):
        await merger.process_soop_concat(str(tmp_path), "vid", "채널")

    assert part.exists(), "단일 파트가 완성본 위로 리네임됐다"
    assert final.read_bytes() == b"f" * 2048, "완성본이 덮어써졌다"
    sbt.assert_not_called()


@pytest.mark.asyncio
async def test_concat_skips_when_marker_exists(tmp_path):
    """진행 중 마커(.merging)가 있으면 동시 디스패치를 무시한다."""
    from app.services import merger

    part = tmp_path / "vid_part1.ts"
    part.write_bytes(b"p" * 2048)
    marker = tmp_path / "vid.ts.merging"
    marker.write_bytes(b"")

    with (
        patch("app.services.merger.send_telegram_message", new=AsyncMock()),
        patch("app.services.merger.spawn_background_task") as sbt,
    ):
        await merger.process_soop_concat(str(tmp_path), "vid", "채널")

    assert part.exists()
    assert marker.exists(), "남의 진행 마커를 지우면 안 된다"
    sbt.assert_not_called()


@pytest.mark.asyncio
async def test_concat_removes_own_marker_on_success(tmp_path, valid_media):
    """정상 병합 후 자기 마커는 제거된다(다음 재진입 허용)."""
    from app.services import merger

    part1 = tmp_path / "vid_part1.ts"
    part1.write_bytes(b"p" * 4096)
    part2 = tmp_path / "vid_part2.ts"
    part2.write_bytes(b"q" * 4096)

    with (
        patch("app.services.merger.send_telegram_message", new=AsyncMock()),
        _mock_background_task(),
        patch.object(merger, "_run_ffmpeg_async", new=AsyncMock(return_value=(0, ""))),
        patch.object(merger, "_verify_output_or_revert", new=AsyncMock(return_value=8192)),
    ):
        await merger.process_soop_concat(str(tmp_path), "vid", "채널")

    assert not (tmp_path / "vid.ts.merging").exists()


# ── 크기 비례 타임아웃 (검수 I8 — 고정 120초로 대용량 녹화가 체계적 실패) ─────


def test_compute_remux_timeout_known_values():
    from app.utils.media_timeout import compute_remux_timeout

    gb = 1024**3
    assert compute_remux_timeout(0) == 300
    assert compute_remux_timeout(gb) == 420
    assert compute_remux_timeout(10 * gb) == 1500


@pytest.mark.asyncio
async def test_remux_ts_timeout_scales_with_size(tmp_path):
    from app.services import merger
    from app.utils.media_timeout import compute_remux_timeout

    ts = tmp_path / "v.ts"
    ts.write_bytes(b"x" * 10)
    captured = {}

    async def fake_run(cmd, timeout=None):
        captured["timeout"] = timeout
        return 0, ""

    with (
        patch.object(merger, "_run_ffmpeg_async", new=fake_run),
        patch.object(merger, "_verify_output_or_revert", new=AsyncMock(return_value=5)),
    ):
        await merger._remux_ts_to_mp4("채널", str(ts), 5)

    assert captured["timeout"] == compute_remux_timeout(10)


# ── concat 리스트 이스케이프 (검수 Minor — 채널명 ' 가 병합을 깨는 문제) ─────


def test_write_concat_list_escapes_single_quote(tmp_path):
    from app.services import merger

    p = tmp_path / "chan's vid_part1.ts"
    p.write_bytes(b"x" * 2048)
    list_txt = tmp_path / "list.txt"

    merger._write_concat_list(str(list_txt), [str(p)])

    content = list_txt.read_text(encoding="utf-8")
    assert "chan'\\''s" in content, "ffmpeg concat 문법에서 '는 '\\''로 이스케이프돼야 한다"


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


class TestWriteConcatList:
    def test_writes_format_correctly(self):
        tmpdir = tempfile.mkdtemp()
        try:
            list_txt = os.path.join(tmpdir, "concat_list.txt")
            parts = [r"C:\videos\part1.ts", r"C:\videos\part2.ts"]
            _write_concat_list(list_txt, parts)
            with open(list_txt) as f:
                content = f.read()
            assert "file 'C:/videos/part1.ts'" in content
            assert "file 'C:/videos/part2.ts'" in content
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestGatherSoopParts:
    def test_returns_empty_when_no_files(self):
        tmpdir = tempfile.mkdtemp()
        try:
            parts = _gather_soop_parts(tmpdir, "nonexistent")
            assert parts == []
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_sorts_by_part_number(self):
        tmpdir = tempfile.mkdtemp()
        try:
            for i in [3, 1, 2]:
                p = os.path.join(tmpdir, f"base_part{i}.ts")
                with open(p, "w") as f:
                    f.write("x")
            parts = _gather_soop_parts(tmpdir, "base")
            basenames = [os.path.basename(p) for p in parts]
            assert basenames == ["base_part1.ts", "base_part2.ts", "base_part3.ts"]
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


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
            "scripts.media_integrity._inspect", lambda p: {"state": "ok", "audio": True}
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
            "scripts.media_integrity._inspect", lambda p: {"state": "ok", "audio": True}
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


class TestRemuxTsToMp4:
    @pytest.mark.asyncio
    async def test_successful_remux(self):
        from app.services.merger import _remux_ts_to_mp4

        with (
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(0, b""))),
            patch(
                "app.services.merger._verify_output_or_revert",
                new=AsyncMock(return_value=2048),
            ),
        ):
            result_path, result_size = await _remux_ts_to_mp4("ch1", "/tmp/test.ts", 1000)
        assert result_path == "/tmp/test.mp4"
        assert result_size == 2048

    @pytest.mark.asyncio
    async def test_failed_remux_falls_back(self):
        from app.services.merger import _remux_ts_to_mp4

        with (
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(1, b"err"))),
        ):
            result_path, result_size = await _remux_ts_to_mp4("ch1", "/tmp/test.ts", 1000)
        assert result_path == "/tmp/test.ts"
        assert result_size == 1000

    @pytest.mark.asyncio
    async def test_verify_fails_falls_back(self):
        from app.services.merger import _remux_ts_to_mp4

        with (
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(0, b""))),
            patch(
                "app.services.merger._verify_output_or_revert",
                new=AsyncMock(return_value=-1),
            ),
        ):
            result_path, result_size = await _remux_ts_to_mp4("ch1", "/tmp/test.ts", 1000)
        assert result_path == "/tmp/test.ts"
        assert result_size == 1000


# ─────────────────────────────────────────────────────────────────────────────
# _notify_concat_success
# ─────────────────────────────────────────────────────────────────────────────


class TestNotifyConcatSuccess:
    def test_sends_telegram_message(self):

        with (
            _mock_background_task(),
            patch("app.services.merger.send_telegram_message") as mock_send,
        ):
            _notify_concat_success("ch1", 5, 10485760, "output.mp4")
        mock_send.assert_called_once()
        args = mock_send.call_args[0][0]
        assert "ch1" in args
        assert "5" in args
        assert "10.0" in args or "10" in args
        assert "MP4" in args


# ─────────────────────────────────────────────────────────────────────────────
# process_remuxing (통합 플로우)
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
# process_soop_concat & _concat_soop_parts
# ─────────────────────────────────────────────────────────────────────────────


class TestProcessSoopConcat:
    @pytest.mark.asyncio
    async def test_empty_parts_returns_early(self):
        from app.services.merger import process_soop_concat

        with patch("app.services.merger._gather_soop_parts", return_value=[]):
            await process_soop_concat("/tmp", "base", "ch1")

    @pytest.mark.asyncio
    async def test_single_part_publishes_verified_file(self, tmp_path, valid_media):
        from app.services.merger import process_soop_concat

        part = tmp_path / "base_part1.ts"
        part.write_bytes(b"source")
        with (
            patch("app.services.merger.send_telegram_message", new=AsyncMock()),
            patch("app.services.uploader.upload_file"),
            _mock_background_task(),
        ):
            assert await process_soop_concat(str(tmp_path), "base", "ch1")
        assert not part.exists() and (tmp_path / "base.ts").read_bytes() == b"source"

    @pytest.mark.asyncio
    async def test_multi_part_calls_concat(self, tmp_path, valid_media):
        from app.services.merger import process_soop_concat

        for i in (1, 2):
            (tmp_path / f"base_part{i}.ts").write_bytes(b"test")
        with (
            patch("app.services.merger._concat_soop_parts", new=AsyncMock()) as mock_concat,
        ):
            await process_soop_concat(str(tmp_path), "base", "ch1")
        mock_concat.assert_awaited_once()


class TestConcatSoopParts:
    @pytest.mark.asyncio
    async def test_success_with_ts_remux(self):
        from app.services.merger import _concat_soop_parts

        with (
            patch("app.services.merger._write_concat_list"),
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(0, b""))),
            patch(
                "app.services.merger._verify_output_or_revert",
                new=AsyncMock(return_value=2048),
            ),
            patch(
                "app.services.merger._remux_ts_to_mp4",
                new=AsyncMock(return_value=("/tmp/final.mp4", 2048)),
            ),
            patch("app.services.merger._notify_concat_success"),
            patch("app.services.uploader.upload_file"),
            _mock_background_task(),
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger.os.remove"),
        ):
            await _concat_soop_parts(
                ["/tmp/base_part1.ts", "/tmp/base_part2.ts"],
                "/tmp/base.ts",
                "ch1",
                "base",
                "/tmp",
            )

    @pytest.mark.asyncio
    async def test_success_with_mp4_no_remux(self):
        from app.services.merger import _concat_soop_parts

        with (
            patch("app.services.merger._write_concat_list"),
            patch("app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(0, b""))),
            patch(
                "app.services.merger._verify_output_or_revert",
                new=AsyncMock(return_value=3072),
            ),
            patch("app.services.merger._notify_concat_success"),
            patch("app.services.uploader.upload_file"),
            _mock_background_task(),
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger.os.remove"),
        ):
            merged = await _concat_soop_parts(
                ["/tmp/base_part1.mp4"],
                "/tmp/base.mp4",
                "ch1",
                "base",
                "/tmp",
            )
            assert merged is True

    @pytest.mark.asyncio
    async def test_ffmpeg_failure(self):
        from app.services.merger import _concat_soop_parts

        with (
            patch("app.services.merger._write_concat_list"),
            patch(
                "app.services.merger._run_ffmpeg_async", new=AsyncMock(return_value=(1, b"error"))
            ),
            patch("app.services.merger._handle_ffmpeg_error", new=AsyncMock()) as mock_err,
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger.os.remove"),
        ):
            merged = await _concat_soop_parts(["/tmp/p1.ts"], "/tmp/out.ts", "ch1", "base", "/tmp")
            assert merged is False
        mock_err.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exception_cleanup(self):
        from app.services.merger import _concat_soop_parts

        with (
            patch("app.services.merger._write_concat_list", side_effect=OSError("write fail")),
            patch("app.services.merger.send_error_alert", new=AsyncMock()),
            patch("app.services.merger.os.path.exists", return_value=True),
            patch("app.services.merger.os.remove") as mock_rm,
        ):
            await _concat_soop_parts(["/tmp/p1.ts"], "/tmp/out.ts", "ch1", "base", "/tmp")
        mock_rm.assert_called()
