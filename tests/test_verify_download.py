"""
바이너리 무결성 검증 모듈 테스트.

SHA256 검증, GPG 서명 검증, FFmpeg 무결성 검증을 Mock 기반으로 검증합니다.
Run: pytest tests/test_verify_download.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import MagicMock, mock_open, patch


class TestCheckGpgAvailable:
    def test_gpg_available(self):
        from app.utils.verify_download import _check_gpg_available

        with patch("app.utils.verify_download.shutil.which", return_value="/usr/bin/gpg"):
            assert _check_gpg_available() is True

    def test_gpg_not_available(self):
        from app.utils.verify_download import _check_gpg_available

        with patch("app.utils.verify_download.shutil.which", return_value=None):
            assert _check_gpg_available() is False


class TestSha256File:
    def test_computes_hash(self):
        import hashlib

        from app.utils.verify_download import _sha256_file

        fake_content = b"hello world"
        expected = hashlib.sha256(fake_content).hexdigest()

        with patch("builtins.open", mock_open(read_data=fake_content)):
            result = _sha256_file("/fake/path")
        assert result == expected

    def test_large_file_chunked_read(self):
        from app.utils.verify_download import _sha256_file

        large_content = b"x" * 70000  # > 65536 chunk size
        with patch("builtins.open", mock_open(read_data=large_content)):
            result = _sha256_file("/fake/large")
        assert isinstance(result, str)
        assert len(result) == 64  # SHA256 hex is 64 chars


class TestVerifySha256:
    def test_match_returns_true(self):
        import hashlib

        from app.utils.verify_download import verify_sha256

        content = b"test data"
        expected = hashlib.sha256(content).hexdigest()

        with (
            patch("app.utils.verify_download._sha256_file", return_value=expected),
            patch("app.utils.verify_download.logger"),
        ):
            assert verify_sha256("/fake/file", expected) is True

    def test_mismatch_returns_false(self):
        from app.utils.verify_download import verify_sha256

        with (
            patch("app.utils.verify_download._sha256_file", return_value="abc123"),
            patch("app.utils.verify_download.logger"),
        ):
            assert verify_sha256("/fake/file", "def456") is False

    def test_case_insensitive(self):
        from app.utils.verify_download import verify_sha256

        with (
            patch(
                "app.utils.verify_download._sha256_file",
                return_value="ABCDEF1234567890abcdef1234567890abcdef1234567890abcdef1234567890",
            ),
            patch("app.utils.verify_download.logger"),
        ):
            assert (
                verify_sha256(
                    "/fake/file", "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890"
                )
                is True
            )


class TestDownloadText:
    def test_success_returns_content(self):
        from app.utils.verify_download import _download_text

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"key content"
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp
        with patch(
            "app.utils.verify_download.urllib.request.urlopen",
            return_value=mock_cm,
        ):
            result = _download_text("https://example.com/key")
        assert result == "key content"

    def test_failure_returns_none(self):
        from app.utils.verify_download import _download_text

        with (
            patch(
                "app.utils.verify_download.urllib.request.urlopen",
                side_effect=Exception("Network error"),
            ),
            patch("app.utils.verify_download.logger"),
        ):
            result = _download_text("https://example.com/fail")
        assert result is None


class TestImportYtdlpKey:
    def test_success_imports_key(self):
        from app.utils.verify_download import _import_ytdlp_key

        with (
            patch(
                "app.utils.verify_download._download_text",
                return_value="-----BEGIN PGP PUBLIC KEY BLOCK-----",
            ),
            patch("app.utils.verify_download.subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            assert _import_ytdlp_key("/tmp/gpg-home") is True

    def test_fails_when_no_key_data(self):
        from app.utils.verify_download import _import_ytdlp_key

        with patch("app.utils.verify_download._download_text", return_value=None):
            assert _import_ytdlp_key("/tmp/gpg-home") is False

    def test_fails_on_gpg_error(self):
        from app.utils.verify_download import _import_ytdlp_key

        with (
            patch("app.utils.verify_download._download_text", return_value="key data"),
            patch("app.utils.verify_download.subprocess.run", return_value=MagicMock(returncode=1)),
        ):
            assert _import_ytdlp_key("/tmp/gpg-home") is False

    def test_fails_on_subprocess_exception(self):
        from app.utils.verify_download import _import_ytdlp_key

        with (
            patch("app.utils.verify_download._download_text", return_value="key data"),
            patch(
                "app.utils.verify_download.subprocess.run",
                side_effect=Exception("gpg error"),
            ),
        ):
            assert _import_ytdlp_key("/tmp/gpg-home") is False


class TestResolveSigUrl:
    def test_exe_binary(self):
        from app.utils.verify_download import _resolve_sig_url

        url = _resolve_sig_url("C:/bin/yt-dlp.exe")
        assert url is not None
        assert url.endswith("yt-dlp.exe.sig")

    def test_linux_binary(self):
        from app.utils.verify_download import _resolve_sig_url

        url = _resolve_sig_url("/usr/local/bin/yt-dlp")
        assert url is not None
        assert url.endswith("yt-dlp_linux.sig")

    def test_unknown_binary_returns_none(self):
        from app.utils.verify_download import _resolve_sig_url

        with patch("app.utils.verify_download.logger"):
            url = _resolve_sig_url("/usr/local/bin/ffmpeg")
        assert url is None


class TestDownloadSigFile:
    def test_success_returns_bytes(self):
        from app.utils.verify_download import _download_sig_file

        mock_resp = MagicMock()
        mock_resp.read.return_value = b"sig data"
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp
        with patch(
            "app.utils.verify_download.urllib.request.urlopen",
            return_value=mock_cm,
        ):
            result = _download_sig_file("https://example.com/file.sig")
        assert result == b"sig data"

    def test_failure_returns_none(self):
        from app.utils.verify_download import _download_sig_file

        with (
            patch(
                "app.utils.verify_download.urllib.request.urlopen",
                side_effect=Exception("Error"),
            ),
            patch("app.utils.verify_download.logger"),
        ):
            result = _download_sig_file("https://example.com/fail.sig")
        assert result is None


class TestVerifyWithGpg:
    def test_verify_success(self):
        from app.utils.verify_download import _verify_with_gpg

        with (
            patch("app.utils.verify_download.tempfile.TemporaryDirectory") as mock_tmp,
            patch("app.utils.verify_download._import_ytdlp_key", return_value=True),
            patch("app.utils.verify_download.subprocess.run", return_value=MagicMock(returncode=0)),
            patch("builtins.open", mock_open()),
        ):
            mock_tmp.return_value.__enter__.return_value = "/tmp/gpg-xxx"
            assert _verify_with_gpg(b"sig data", "/path/binary") is True

    def test_verify_failure(self):
        from app.utils.verify_download import _verify_with_gpg

        with (
            patch("app.utils.verify_download.tempfile.TemporaryDirectory"),
            patch("app.utils.verify_download._import_ytdlp_key", return_value=True),
            patch("app.utils.verify_download.subprocess.run", return_value=MagicMock(returncode=1)),
            patch("builtins.open", mock_open()),
        ):
            assert _verify_with_gpg(b"sig data", "/path/binary") is False

    def test_import_key_fails_fallback_depends_on_verify_strict(self):
        from app.utils.verify_download import _verify_with_gpg

        with (
            patch("app.utils.verify_download.tempfile.TemporaryDirectory"),
            patch("app.utils.verify_download._import_ytdlp_key", return_value=False),
            patch("app.utils.verify_download._VERIFY_STRICT", False),
        ):
            assert _verify_with_gpg(b"sig data", "/path/binary") is True

    def test_import_key_fails_strict_mode(self):
        from app.utils.verify_download import _verify_with_gpg

        with (
            patch("app.utils.verify_download.tempfile.TemporaryDirectory"),
            patch("app.utils.verify_download._import_ytdlp_key", return_value=False),
            patch("app.utils.verify_download._VERIFY_STRICT", True),
        ):
            assert _verify_with_gpg(b"sig data", "/path/binary") is False

    def test_subprocess_exception(self):
        from app.utils.verify_download import _verify_with_gpg

        with (
            patch("app.utils.verify_download.tempfile.TemporaryDirectory"),
            patch("app.utils.verify_download._import_ytdlp_key", return_value=True),
            patch(
                "app.utils.verify_download.subprocess.run",
                side_effect=Exception("gpg error"),
            ),
            patch("builtins.open", mock_open()),
        ):
            assert _verify_with_gpg(b"sig data", "/path/binary") is False


class TestVerifyYtdlpGpg:
    def test_no_gpg_not_strict_returns_true(self):
        from app.utils.verify_download import verify_ytdlp_gpg

        with (
            patch("app.utils.verify_download._check_gpg_available", return_value=False),
            patch("app.utils.verify_download._VERIFY_STRICT", False),
        ):
            assert verify_ytdlp_gpg("/path/yt-dlp") is True

    def test_no_gpg_strict_returns_false(self):
        from app.utils.verify_download import verify_ytdlp_gpg

        with (
            patch("app.utils.verify_download._check_gpg_available", return_value=False),
            patch("app.utils.verify_download._VERIFY_STRICT", True),
        ):
            assert verify_ytdlp_gpg("/path/yt-dlp") is False

    def test_no_sig_url_not_strict(self):
        from app.utils.verify_download import verify_ytdlp_gpg

        with (
            patch("app.utils.verify_download._check_gpg_available", return_value=True),
            patch("app.utils.verify_download._resolve_sig_url", return_value=None),
            patch("app.utils.verify_download._VERIFY_STRICT", False),
        ):
            assert verify_ytdlp_gpg("/path/unknown") is True

    def test_no_sig_data_not_strict(self):
        from app.utils.verify_download import verify_ytdlp_gpg

        with (
            patch("app.utils.verify_download._check_gpg_available", return_value=True),
            patch("app.utils.verify_download._resolve_sig_url", return_value="https://sig.url"),
            patch("app.utils.verify_download._download_sig_file", return_value=None),
            patch("app.utils.verify_download._VERIFY_STRICT", False),
        ):
            assert verify_ytdlp_gpg("/path/yt-dlp") is True

    def test_full_verify_path(self):
        from app.utils.verify_download import verify_ytdlp_gpg

        with (
            patch("app.utils.verify_download._check_gpg_available", return_value=True),
            patch("app.utils.verify_download._resolve_sig_url", return_value="https://sig.url"),
            patch("app.utils.verify_download._download_sig_file", return_value=b"sig"),
            patch("app.utils.verify_download._verify_with_gpg", return_value=True),
        ):
            assert verify_ytdlp_gpg("/path/yt-dlp.exe") is True


class TestVerifyFfmpegIntegrity:
    def test_missing_file_returns_false(self):
        from app.utils.verify_download import verify_ffmpeg_integrity

        with (
            patch("app.utils.verify_download.os.path.isfile", return_value=False),
            patch("app.utils.verify_download.logger"),
        ):
            assert verify_ffmpeg_integrity("/nonexistent.zip") is False

    def test_small_file_returns_false(self):
        from app.utils.verify_download import verify_ffmpeg_integrity

        with (
            patch("app.utils.verify_download.os.path.isfile", return_value=True),
            patch(
                "app.utils.verify_download.os.path.getsize", return_value=5 * 1024 * 1024
            ),  # 5MB < 10MB
            patch("app.utils.verify_download.logger"),
        ):
            assert verify_ffmpeg_integrity("/fake/small.zip") is False

    def test_large_file_returns_true(self):
        from app.utils.verify_download import verify_ffmpeg_integrity

        with (
            patch("app.utils.verify_download.os.path.isfile", return_value=True),
            patch(
                "app.utils.verify_download.os.path.getsize", return_value=50 * 1024 * 1024
            ),  # 50MB > 10MB
            patch("app.utils.verify_download.logger"),
        ):
            assert verify_ffmpeg_integrity("/fake/large.zip") is True
