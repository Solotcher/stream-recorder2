"""
의존성 관리자 테스트 — 바이너리 탐색, 다운로드, 추출.

find_binary, ensure_ffmpeg/streamlink/ytdlp, 백그라운드 업데이트 등.
Run: pytest tests/test_dependency_manager.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, mock_open, patch

import pytest


class TestGetBinPath:
    def test_windows_adds_exe(self):
        from app.utils.dependency_manager import _get_bin_path

        with (
            patch("app.utils.dependency_manager.platform.system", return_value="Windows"),
            patch("app.utils.dependency_manager.BIN_DIR", "/bin"),
        ):
            path = _get_bin_path("ffmpeg")
        assert path.endswith("ffmpeg.exe")

    def test_linux_no_ext(self):
        from app.utils.dependency_manager import _get_bin_path

        with (
            patch("app.utils.dependency_manager.platform.system", return_value="Linux"),
            patch("app.utils.dependency_manager.BIN_DIR", "/bin"),
        ):
            path = _get_bin_path("ffmpeg")
        assert path.endswith("ffmpeg")
        assert not path.endswith(".exe")


class TestFindBinary:
    def test_absolute_config_path_exists(self):
        from app.utils.dependency_manager import find_binary

        with (
            patch("os.path.isabs", return_value=True),
            patch("os.path.isfile", return_value=True),
        ):
            result = find_binary("ffmpeg", "/custom/path/ffmpeg")
        assert result == "/custom/path/ffmpeg"

    def test_bin_directory_found(self):
        from app.utils.dependency_manager import find_binary

        with (
            patch("os.path.isabs", return_value=False),
            patch("os.path.isfile", side_effect=[True, False]),
            patch("app.utils.dependency_manager._get_bin_path", return_value="/bin/ffmpeg.exe"),
        ):
            result = find_binary("ffmpeg")
        assert result == "/bin/ffmpeg.exe"

    def test_system_path_found(self):
        from app.utils.dependency_manager import find_binary

        with (
            patch("os.path.isabs", return_value=False),
            patch("os.path.isfile", return_value=False),
            patch("app.utils.dependency_manager._get_bin_path", return_value="/bin/ffmpeg.exe"),
            patch("app.utils.dependency_manager.shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            result = find_binary("ffmpeg", "ffmpeg")
        assert result == "/usr/bin/ffmpeg"

    def test_not_found_returns_empty(self):
        from app.utils.dependency_manager import find_binary

        with (
            patch("os.path.isabs", return_value=False),
            patch("os.path.isfile", return_value=False),
            patch("app.utils.dependency_manager._get_bin_path", return_value="/bin/nope"),
            patch("app.utils.dependency_manager.shutil.which", return_value=None),
        ):
            result = find_binary("nonexistent")
        assert result == ""


class TestDownloadWithProgress:
    def test_downloads_file(self):
        from app.utils.dependency_manager import _download_with_progress

        chunks = [b"x" * 1024 * 256, b""]

        def mock_read(size):
            return chunks.pop(0)

        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Length": "262144"}
        mock_resp.read = mock_read
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        with (
            patch("app.utils.dependency_manager.urllib.request.urlopen", return_value=mock_cm),
            patch("builtins.open", mock_open()),
        ):
            _download_with_progress("https://example.com/file.zip", "/tmp/file.zip")

    def test_download_without_content_length(self):
        from app.utils.dependency_manager import _download_with_progress

        mock_resp = MagicMock()
        mock_resp.headers = {}
        mock_resp.read.side_effect = [b"data", b""]
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        with (
            patch("app.utils.dependency_manager.urllib.request.urlopen", return_value=mock_cm),
            patch("builtins.open", mock_open()),
        ):
            _download_with_progress("https://example.com/file.zip", "/tmp/file.zip")


class TestExtractFfmpeg:
    def test_windows_extracts_exe(self):
        from app.utils.dependency_manager import _extract_ffmpeg

        with (
            patch("app.utils.dependency_manager.platform.system", return_value="Windows"),
            patch("app.utils.dependency_manager.os.makedirs"),
            patch("app.utils.dependency_manager.zipfile.ZipFile") as mock_zip,
            patch("builtins.open", mock_open()),
        ):
            mock_zf = MagicMock()
            mock_zf.namelist.return_value = [
                "ffmpeg-master/bin/ffmpeg.exe",
                "ffmpeg-master/bin/ffprobe.exe",
                "ffmpeg-master/doc/readme.txt",
            ]
            mock_zip.return_value.__enter__.return_value = mock_zf
            _extract_ffmpeg("/tmp/ffmpeg.zip")

        mock_zf.open.assert_any_call("ffmpeg-master/bin/ffmpeg.exe")
        mock_zf.open.assert_any_call("ffmpeg-master/bin/ffprobe.exe")

    def test_linux_extracts_binary(self):
        from app.utils.dependency_manager import _extract_ffmpeg

        mock_member = MagicMock()
        mock_member.name = "ffmpeg-master/bin/ffmpeg"
        mock_member2 = MagicMock()
        mock_member2.name = "ffmpeg-master/bin/ffprobe"

        with (
            patch("app.utils.dependency_manager.platform.system", return_value="Linux"),
            patch("app.utils.dependency_manager.os.makedirs"),
            patch("app.utils.dependency_manager.os.chmod"),
            patch("app.utils.dependency_manager.tarfile.open") as mock_tar,
        ):
            mock_tf = MagicMock()
            mock_tf.getmembers.return_value = [mock_member, mock_member2]
            mock_tar.return_value.__enter__.return_value = mock_tf
            _extract_ffmpeg("/tmp/ffmpeg.tar.xz")

        assert mock_member.name == "ffmpeg"
        assert mock_member2.name == "ffprobe"


class TestSafeRemove:
    def test_removes_existing_file(self):
        from app.utils.dependency_manager import _safe_remove

        with (
            patch("os.path.exists", return_value=True),
            patch("os.remove") as mock_remove,
        ):
            _safe_remove("/tmp/test.txt")
        mock_remove.assert_called_once_with("/tmp/test.txt")

    def test_ignores_missing_file(self):
        from app.utils.dependency_manager import _safe_remove

        with (
            patch("os.path.exists", return_value=False),
            patch("os.remove") as mock_remove,
        ):
            _safe_remove("/tmp/nonexistent")
        mock_remove.assert_not_called()

    def test_ignores_oserror(self):
        from app.utils.dependency_manager import _safe_remove

        with (
            patch("os.path.exists", return_value=True),
            patch("os.remove", side_effect=OSError("Permission denied")),
        ):
            _safe_remove("/tmp/protected.txt")


class TestEnsureFfmpeg:
    def test_already_found(self):
        from app.utils.dependency_manager import ensure_ffmpeg

        with patch("app.utils.dependency_manager.find_binary", return_value="/usr/bin/ffmpeg"):
            result = ensure_ffmpeg()
        assert result == "/usr/bin/ffmpeg"

    def test_unsupported_platform(self):
        from app.utils.dependency_manager import ensure_ffmpeg

        with (
            patch("app.utils.dependency_manager.find_binary", return_value=""),
            patch("app.utils.dependency_manager.platform.system", return_value="MacOS"),
        ):
            result = ensure_ffmpeg()
        assert result == "ffmpeg"


class TestEnsureStreamlink:
    def test_already_found(self):
        from app.utils.dependency_manager import ensure_streamlink

        with patch("app.utils.dependency_manager.find_binary", return_value="/usr/bin/streamlink"):
            result = ensure_streamlink()
        assert result == "/usr/bin/streamlink"

    def test_not_found_returns_default(self):
        from app.utils.dependency_manager import ensure_streamlink

        with patch("app.utils.dependency_manager.find_binary", return_value=""):
            result = ensure_streamlink()
        assert result == "streamlink"


class TestEnsureYtdlp:
    def test_already_found(self):
        from app.utils.dependency_manager import ensure_ytdlp

        with patch("app.utils.dependency_manager.find_binary", return_value="/usr/bin/yt-dlp"):
            result = ensure_ytdlp()
        assert result == "/usr/bin/yt-dlp"

    def test_unsupported_platform(self):
        from app.utils.dependency_manager import ensure_ytdlp

        with (
            patch("app.utils.dependency_manager.find_binary", return_value=""),
            patch("app.utils.dependency_manager.platform.system", return_value="MacOS"),
        ):
            result = ensure_ytdlp()
        assert result == "yt-dlp"


class TestDownloadYtdlp:
    def test_windows_download_success(self):
        from app.utils.dependency_manager import _download_ytdlp

        with (
            patch("app.utils.dependency_manager.os.makedirs"),
            patch("app.utils.dependency_manager._download_with_progress"),
            patch("app.utils.dependency_manager.verify_ytdlp_gpg", return_value=True),
            patch("os.path.isfile", return_value=True),
        ):
            result = _download_ytdlp("Windows", "https://example.com/yt-dlp.exe")
        assert ".exe" in result

    def test_linux_download_success(self):
        from app.utils.dependency_manager import _download_ytdlp

        with (
            patch("app.utils.dependency_manager.os.makedirs"),
            patch("app.utils.dependency_manager._download_with_progress"),
            patch("app.utils.dependency_manager.verify_ytdlp_gpg", return_value=True),
            patch("os.path.isfile", return_value=True),
            patch("os.chmod"),
        ):
            result = _download_ytdlp("Linux", "https://example.com/yt-dlp_linux")
        assert "yt-dlp" in result
        assert ".exe" not in result

    def test_gpg_verify_failure_falls_back(self):
        from app.utils.dependency_manager import _download_ytdlp

        with (
            patch("app.utils.dependency_manager.os.makedirs"),
            patch("app.utils.dependency_manager._download_with_progress"),
            patch("app.utils.dependency_manager.verify_ytdlp_gpg", return_value=False),
            patch("app.utils.dependency_manager._safe_remove"),
        ):
            result = _download_ytdlp("Windows", "https://example.com/yt-dlp.exe")
        assert result == "yt-dlp"


class TestBackgroundUpdates:
    @pytest.mark.asyncio
    async def test_background_update_streamlink_success(self):
        from app.utils.dependency_manager import _background_update_streamlink_async

        mock_proc = MagicMock()
        mock_proc.wait = AsyncMock()
        with patch(
            "app.utils.dependency_manager.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=mock_proc),
        ):
            await _background_update_streamlink_async()

    @pytest.mark.asyncio
    async def test_background_update_streamlink_exception(self):
        from app.utils.dependency_manager import _background_update_streamlink_async

        with patch(
            "app.utils.dependency_manager.asyncio.create_subprocess_exec",
            side_effect=Exception("pip error"),
        ):
            await _background_update_streamlink_async()

    @pytest.mark.asyncio
    async def test_background_update_ytdlp_success(self):
        from app.utils.dependency_manager import _background_update_ytdlp_async

        mock_proc = MagicMock()
        mock_proc.wait = AsyncMock()
        with patch(
            "app.utils.dependency_manager.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=mock_proc),
        ):
            await _background_update_ytdlp_async("/usr/bin/yt-dlp")

    @pytest.mark.asyncio
    async def test_schedule_background_updates_async(self):
        from app.utils.dependency_manager import schedule_background_updates_async

        with (
            patch(
                "app.utils.dependency_manager.spawn_background_task",
                side_effect=lambda coro: coro.close(),
            ) as mock_task,
            patch("app.utils.dependency_manager.settings.YTDLP_PATH", "/usr/bin/yt-dlp"),
        ):
            await schedule_background_updates_async()
        assert mock_task.call_count >= 2

    def test_schedule_background_updates_sync(self):
        from app.utils.dependency_manager import schedule_background_updates

        with (
            patch("threading.Thread") as mock_thread,
            patch("app.utils.dependency_manager.settings.YTDLP_PATH", "/usr/bin/yt-dlp"),
        ):
            schedule_background_updates()
        assert mock_thread.call_count >= 2


class TestCheckAllDependencies:
    def test_check_all_updates_settings(self):
        from app.utils.dependency_manager import check_all_dependencies

        with (
            patch("app.utils.dependency_manager.ensure_ffmpeg", return_value="/bin/ffmpeg"),
            patch("app.utils.dependency_manager.ensure_streamlink", return_value="/bin/streamlink"),
            patch("app.utils.dependency_manager.ensure_ytdlp", return_value="/bin/yt-dlp"),
            patch("app.utils.dependency_manager.settings") as mock_settings,
        ):
            check_all_dependencies()
        assert mock_settings.FFMPEG_PATH == "/bin/ffmpeg"
        assert mock_settings.STREAMLINK_PATH == "/bin/streamlink"
        assert mock_settings.YTDLP_PATH == "/bin/yt-dlp"
