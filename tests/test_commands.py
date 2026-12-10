"""
Command 빌더 모듈 테스트 — StreamlinkCommandBuilder, YtdlpCommandBuilder,
filename_generator(safe_text, resolve_display_quality, generate_filename, build_output_path).

Run: pytest tests/test_commands.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

# ═══════════════════════════════════════════════════════════════════════════════
# StreamlinkCommandBuilder
# ═══════════════════════════════════════════════════════════════════════════════


class TestStreamlinkCommandBuilder:
    def test_build_command_basic(self):
        """extra_args 없이 기본 streamlink 커맨드를 조립한다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        with patch("app.commands.streamlink_builder.settings.STREAMLINK_PATH", "streamlink"):
            cmd = builder.build_command("https://twitch.tv/test", "/output/test.ts")
        assert cmd[0] == "streamlink"
        assert "https://twitch.tv/test" in cmd
        assert "-o" in cmd
        assert "/output/test.ts" in cmd

    def test_build_command_with_extra_args(self):
        """extra_args가 커맨드에 포함된다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        extra = ["--http-header", "X-Auth=token"]
        with patch("app.commands.streamlink_builder.settings.STREAMLINK_PATH", "streamlink"):
            cmd = builder.build_command(
                "https://chzzk.naver.com/live/123",
                "/output/test.ts",
                extra_args=extra,
            )
        assert "--http-header" in cmd
        assert "X-Auth=token" in cmd

    def test_build_command_with_resolution(self):
        """resolution 파라미터가 커맨드에 포함된다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        with patch("app.commands.streamlink_builder.settings.STREAMLINK_PATH", "streamlink"):
            cmd = builder.build_command(
                "https://twitch.tv/test", "/output/test.ts", resolution="1080p60"
            )
        assert "1080p60" in cmd

    def test_build_command_default_resolution(self):
        """resolution 기본값은 'best'이다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        with patch("app.commands.streamlink_builder.settings.STREAMLINK_PATH", "streamlink"):
            cmd = builder.build_command("https://twitch.tv/test", "/output/test.ts")
        assert "best" in cmd

    def test_get_output_extension(self):
        """Streamlink 출력 확장자는 .ts이다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        assert builder.get_output_extension() == ".ts"

    def test_needs_remuxing(self):
        """Streamlink 출력은 리먹싱이 필요하다."""
        from app.commands.streamlink_builder import StreamlinkCommandBuilder

        builder = StreamlinkCommandBuilder()
        assert builder.needs_remuxing() is True


# ═══════════════════════════════════════════════════════════════════════════════
# YtdlpCommandBuilder
# ═══════════════════════════════════════════════════════════════════════════════


class TestYtdlpCommandBuilder:
    def test_init_with_platform(self):
        """플랫폼과 channel_id로 초기화한다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("youtube", "test_channel")
        assert builder.platform == "youtube"

    def test_init_with_empty_channel_id(self):
        """channel_id가 비어있으면 안전하게 초기화한다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("tiktok", "")
        assert builder.channel_id == ""

    def test_build_command_youtube(self):
        """youtube 플랫폼은 _build_youtube_command를 호출한다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("youtube", "")
        with patch("app.commands.ytdlp_builder.settings.YTDLP_PATH", "yt-dlp"):
            cmd = builder.build_command("https://youtube.com/watch?v=test", "/output/test.mp4")
        assert cmd[0] == "yt-dlp"
        assert "-o" in cmd
        assert "/output/test.mp4" in cmd
        assert "https://youtube.com/watch?v=test" in cmd

    def test_build_command_youtube_with_extra_args(self):
        """youtube 커맨드에 extra_args가 포함된다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("youtube", "")
        extra = ["--cookies", "/tmp/cookies.txt"]
        with patch("app.commands.ytdlp_builder.settings.YTDLP_PATH", "yt-dlp"):
            cmd = builder.build_command(
                "https://youtube.com/watch?v=test",
                "/output/test.mp4",
                extra_args=extra,
            )
        for arg in extra:
            assert arg in cmd

    def test_build_command_tiktok(self):
        """tiktok 플랫폼은 TikTok @핸들/live URL을 사용한다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("tiktok", "testuser")
        with patch("app.commands.ytdlp_builder.settings.YTDLP_PATH", "yt-dlp"):
            cmd = builder.build_command(
                "https://www.tiktok.com/@testuser/live",
                "/output/test.mp4",
            )
        assert cmd[0] == "yt-dlp"
        assert "--no-playlist" in cmd
        assert "-o" in cmd
        assert "/output/test.mp4" in cmd
        # TikTok URL should contain @handle/live
        url_found = any("@testuser/live" in arg for arg in cmd)
        assert url_found, "TikTok live URL should be in command"

    def test_build_command_tiktok_with_extra_args(self):
        """tiktok 커맨드에 extra_args가 포함된다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("tiktok", "user1")
        extra = ["--http-header", "Cookie=sessionid=abc"]
        with patch("app.commands.ytdlp_builder.settings.YTDLP_PATH", "yt-dlp"):
            cmd = builder.build_command(
                "https://www.tiktok.com/@user1/live",
                "/output/test.mp4",
                extra_args=extra,
            )
        for arg in extra:
            assert arg in cmd

    def test_get_output_extension(self):
        """yt-dlp 출력 확장자는 .mp4이다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("youtube", "")
        assert builder.get_output_extension() == ".mp4"

    def test_needs_remuxing(self):
        """yt-dlp 출력은 리먹싱이 필요없다."""
        from app.commands.ytdlp_builder import YtdlpCommandBuilder

        builder = YtdlpCommandBuilder("youtube", "")
        assert builder.needs_remuxing() is False


# ═══════════════════════════════════════════════════════════════════════════════
# safe_text
# ═══════════════════════════════════════════════════════════════════════════════


class TestSafeText:
    def test_removes_special_chars(self):
        """특수문자를 제거하고 알파벳/숫자/공백/-/_만 남긴다."""
        from app.commands.filename_generator import safe_text

        assert safe_text("hello world!@#") == "hello world"

    def test_allows_hyphen_and_underscore(self):
        """하이픈과 언더스코어는 허용된다."""
        from app.commands.filename_generator import safe_text

        assert safe_text("test-file_name") == "test-file_name"

    def test_empty_string(self):
        """빈 문자열을 안전하게 처리한다."""
        from app.commands.filename_generator import safe_text

        assert safe_text("") == ""

    def test_korean_characters(self):
        """한글은 허용된다 (alnum에 포함)."""
        from app.commands.filename_generator import safe_text

        assert "테스트" in safe_text("테스트 stream!")

    def test_strips_trailing_spaces(self):
        """후행 공백을 제거한다."""
        from app.commands.filename_generator import safe_text

        result = safe_text("test   ")
        assert result == "test"
        assert not result.endswith(" ")


# ═══════════════════════════════════════════════════════════════════════════════
# resolve_display_quality
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveDisplayQuality:
    @pytest.mark.asyncio
    async def test_best_resolves_actual(self):
        """resolution='best'일 때 실제 해상도를 조회한다."""
        with patch(
            "app.commands.filename_generator.resolve_best_quality",
            new=AsyncMock(return_value="1080p60"),
        ):
            from app.commands.filename_generator import resolve_display_quality

            result = await resolve_display_quality(
                "best", "http://test", [], "twitch", "TestStreamer"
            )
        assert result == "1080P60"

    @pytest.mark.asyncio
    async def test_specific_resolution_skips_lookup(self):
        """resolution이 구체적으로 지정되면 조회하지 않고 바로 포맷한다."""
        from app.commands.filename_generator import resolve_display_quality

        with patch(
            "app.commands.filename_generator.resolve_best_quality",
            new=AsyncMock(),
        ) as mock_resolve:
            result = await resolve_display_quality(
                "720p", "http://test", [], "twitch", "TestStreamer"
            )
        assert result == "720P"
        mock_resolve.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolve_failure_falls_back_to_best(self):
        """해상도 조회 실패 시 '최고 화질'로 폴백한다."""
        with patch(
            "app.commands.filename_generator.resolve_best_quality",
            new=AsyncMock(side_effect=Exception("Network error")),
        ):
            from app.commands.filename_generator import resolve_display_quality

            result = await resolve_display_quality(
                "best", "http://test", [], "twitch", "TestStreamer"
            )
        assert result == "최고 화질"


# ═══════════════════════════════════════════════════════════════════════════════
# generate_filename
# ═══════════════════════════════════════════════════════════════════════════════


class TestGenerateFilename:
    def test_basic_filename(self):
        """일반적인 파일명을 생성한다."""
        from app.commands.filename_generator import generate_filename

        dt = datetime(2026, 7, 17, 12, 30, 0)
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN",
            "{date}_{time}_{streamer}_{title}_{quality}_{platform}",
        ):
            name = generate_filename(dt, "TestStreamer", "Live Stream!", "1080P", "twitch", ".ts")
        assert "20260717" in name
        assert "123000" in name
        assert name.endswith(".ts")

    def test_soop_with_part(self):
        """SOOP 플랫폼에서 session_part > 0이면 _partN이 포함된다."""
        from app.commands.filename_generator import generate_filename

        dt = datetime(2026, 7, 17, 12, 0, 0)
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN", "{date}_{time}_{streamer}"
        ):
            name = generate_filename(
                dt, "BJName", "Title", "720P", "soop", ".ts", session_part=2, is_soop=True
            )
        assert "_part2" in name
        assert name.endswith(".ts")

    def test_soop_without_part(self):
        """SOOP이지만 session_part가 0이면 _partN이 포함되지 않는다."""
        from app.commands.filename_generator import generate_filename

        dt = datetime(2026, 7, 17, 12, 0, 0)
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN", "{date}_{time}_{streamer}"
        ):
            name = generate_filename(
                dt, "BJName", "Title", "720P", "soop", ".ts", session_part=0, is_soop=True
            )
        assert "_part" not in name

    def test_empty_title_uses_default(self):
        """title이 비어있으면 '제목없음'을 사용한다."""
        from app.commands.filename_generator import generate_filename

        dt = datetime(2026, 7, 17, 12, 0, 0)
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN",
            "{date}_{time}_{streamer}_{title}",
        ):
            name = generate_filename(dt, "Tester", "", "best", "twitch", ".ts")
        assert "제목없음" in name

    def test_filename_truncation(self):
        """파일명 베이스가 MAX_FILENAME_LENGTH를 초과하면 잘린다."""
        from app.commands.filename_generator import MAX_FILENAME_LENGTH, generate_filename

        dt = datetime(2026, 7, 17, 12, 0, 0)
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN",
            "{date}_{time}_{streamer}_{title}",
        ):
            name = generate_filename(dt, "A", "x" * 1000, "best", "twitch", ".ts")
        # MAX_FILENAME_LENGTH는 베이스(확장자 제외)에 적용됨
        base_without_ext = name[: -len(".ts")]
        assert len(base_without_ext) <= MAX_FILENAME_LENGTH
        assert name.endswith(".ts")

    def test_korean_filename_capped_by_bytes(self):
        """한글 제목: 문자 수가 짧아도 UTF-8 바이트가 ext4 상한을 넘으면 잘린다.

        ext4 파일명 컴포넌트 상한은 255 '바이트'다. 한글 200자는 600바이트로
        초과해 ENAMETOOLONG 녹화 실패를 일으킨다(2026-09-24 실측 440바이트 사례).
        """
        from app.commands.filename_generator import generate_filename

        dt = datetime(2026, 7, 17, 12, 0, 0)
        long_korean_title = "아시안게임 결승 경기 중계 방송입니다 " * 12
        with patch(
            "app.commands.filename_generator.settings.FILENAME_PATTERN",
            "{date}_{time}_{streamer}_{title}_{quality}",
        ):
            name = generate_filename(
                dt, "아시안게임 SBS", long_korean_title, "480P", "chzzk", ".ts"
            )
        # 계약: 확장자 포함 전체 파일명이 ext4 상한(255바이트) 이내
        assert len(name.encode("utf-8")) <= 250
        # 잘린 경계가 한글 중간 바이트에서 끊기지 않았는지(유효 UTF-8)
        name.encode("utf-8")
        assert name.endswith(".ts")


# ═══════════════════════════════════════════════════════════════════════════════
# build_output_path
# ═══════════════════════════════════════════════════════════════════════════════


class TestBuildOutputPath:
    def test_creates_dir_and_returns_path(self):
        """출력 디렉토리를 생성하고 전체 경로를 반환한다."""
        import shutil
        import tempfile

        from app.commands.filename_generator import build_output_path

        tmpdir = tempfile.mkdtemp()
        try:
            with patch("app.commands.filename_generator.settings.OUTPUT_DIR", tmpdir):
                path = build_output_path("TestStreamer", "test_20260717.ts")
            assert path.endswith("test_20260717.ts")
            assert os.path.dirname(path) == os.path.join(tmpdir, "TestStreamer")
            assert os.path.isdir(os.path.join(tmpdir, "TestStreamer"))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_safe_text_applied_to_dir(self):
        """channel_name이 safe_text로 정제되어 디렉토리명에 사용된다."""
        import shutil
        import tempfile

        from app.commands.filename_generator import build_output_path

        tmpdir = tempfile.mkdtemp()
        try:
            with patch("app.commands.filename_generator.settings.OUTPUT_DIR", tmpdir):
                path = build_output_path("Test!!Streamer!!", "file.ts")
            assert "Test!!Streamer!!" not in path
            assert "TestStreamer" in path
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
