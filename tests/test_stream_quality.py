"""
StreamQuality 유틸리티 테스트 — resolve_best_quality, 파싱, 포맷팅.

실제 서브프로세스 호출 없이 asyncio.create_subprocess_exec를 Mock으로 대체합니다.
Run: pytest tests/test_stream_quality.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.stream_quality import (
    _parse_streamlink_json,
    _parse_ytdlp_json,
    _select_highest_resolution,
    format_quality_display,
    resolve_best_quality,
)

# ═══════════════════════════════════════════════════════════════════════════════
# resolve_best_quality — 디스패치
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveBestQuality:
    @pytest.mark.asyncio
    async def test_youtube_dispatches_to_ytdlp(self):
        """youtube 플랫폼은 _resolve_ytdlp_quality를 호출한다."""
        with (
            patch(
                "app.utils.stream_quality._resolve_ytdlp_quality",
                new=AsyncMock(return_value="1080p60"),
            ),
            patch(
                "app.utils.stream_quality._resolve_streamlink_quality",
                new=AsyncMock(return_value="best"),
            ),
        ):
            result = await resolve_best_quality("https://youtube.com/watch?v=test", [], "youtube")
        assert result == "1080p60"

    @pytest.mark.asyncio
    async def test_chzzk_dispatches_to_streamlink(self):
        """chzzk 플랫폼은 _resolve_streamlink_quality를 호출한다."""
        with (
            patch(
                "app.utils.stream_quality._resolve_streamlink_quality",
                new=AsyncMock(return_value="1080p60"),
            ),
            patch(
                "app.utils.stream_quality._resolve_ytdlp_quality",
                new=AsyncMock(return_value="best"),
            ),
        ):
            result = await resolve_best_quality("https://chzzk.naver.com/live/123", [], "chzzk")
        assert result == "1080p60"

    @pytest.mark.asyncio
    async def test_unknown_platform_falls_to_streamlink(self):
        """알 수 없는 플랫폼은 기본적으로 streamlink 경로를 사용한다."""
        with patch(
            "app.utils.stream_quality._resolve_streamlink_quality",
            new=AsyncMock(return_value="720p"),
        ):
            result = await resolve_best_quality("https://example.com/stream", [], "unknown")
        assert result == "720p"


# ═══════════════════════════════════════════════════════════════════════════════
# _run_stream_tool — 서브프로세스 실행
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunStreamTool:
    @pytest.mark.asyncio
    async def test_success_returns_stdout(self):
        """정상 실행 시 stdout 디코딩 결과를 반환한다."""
        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(
            return_value=(b'{"streams": {"best": {"url": "..."}}}', b"")
        )
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=mock_proc)):
            from app.utils.stream_quality import _run_stream_tool

            result = await _run_stream_tool(
                ["streamlink", "url", "--json"], "Streamlink", "http://test"
            )
        assert result is not None
        assert "streams" in result

    @pytest.mark.asyncio
    async def test_timeout_returns_none(self):
        """TimeoutError 발생 시 None을 반환한다."""
        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())
        with (
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=mock_proc)),
            patch("app.utils.stream_quality.logger"),
        ):
            from app.utils.stream_quality import _run_stream_tool

            result = await _run_stream_tool(
                ["streamlink", "url", "--json"], "Streamlink", "http://test"
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_filenotfound_returns_none(self):
        """FileNotFoundError 발생 시 None을 반환한다."""
        with (
            patch(
                "asyncio.create_subprocess_exec",
                side_effect=FileNotFoundError(),
            ),
            patch("app.utils.stream_quality.logger"),
        ):
            from app.utils.stream_quality import _run_stream_tool

            result = await _run_stream_tool(["nonexistent", "url"], "Streamlink", "http://test")
        assert result is None

    @pytest.mark.asyncio
    async def test_generic_exception_returns_none(self):
        """일반 예외 발생 시 None을 반환한다."""
        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(side_effect=RuntimeError("Unexpected error"))
        with (
            patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=mock_proc)),
            patch("app.utils.stream_quality.logger"),
        ):
            from app.utils.stream_quality import _run_stream_tool

            result = await _run_stream_tool(["streamlink", "url"], "Streamlink", "http://test")
        assert result is None


# ═══════════════════════════════════════════════════════════════════════════════
# _resolve_streamlink_quality
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveStreamlinkQuality:
    @pytest.mark.asyncio
    async def test_returns_parsed_quality(self):
        """_run_stream_tool 결과를 _parse_streamlink_json으로 파싱한다."""
        with (
            patch(
                "app.utils.stream_quality._run_stream_tool",
                new=AsyncMock(
                    return_value='{"streams": {"best": {"url": "..."}, "720p": {"url": "..."}}}'
                ),
            ),
            patch("app.utils.stream_quality.settings.STREAMLINK_PATH", "streamlink"),
        ):
            from app.utils.stream_quality import _resolve_streamlink_quality

            result = await _resolve_streamlink_quality("http://test", [])
        assert result != "best"

    @pytest.mark.asyncio
    async def test_returns_best_on_none_output(self):
        """_run_stream_tool이 None을 반환하면 'best'를 반환한다."""
        with patch(
            "app.utils.stream_quality._run_stream_tool",
            new=AsyncMock(return_value=None),
        ):
            from app.utils.stream_quality import _resolve_streamlink_quality

            result = await _resolve_streamlink_quality("http://test", [])
        assert result == "best"

    @pytest.mark.asyncio
    async def test_passes_correct_cmd(self):
        """올바른 streamlink --json 커맨드를 구성한다."""
        with patch(
            "app.utils.stream_quality._run_stream_tool",
            new=AsyncMock(return_value='{"streams": {}}'),
        ) as mock_run:
            from app.utils.stream_quality import _resolve_streamlink_quality

            await _resolve_streamlink_quality("http://test", ["--flag"])
            args = mock_run.call_args[0][0]
            assert "streamlink" in args[0] or args[0].endswith("streamlink")
            assert "--json" in args


# ═══════════════════════════════════════════════════════════════════════════════
# _resolve_ytdlp_quality
# ═══════════════════════════════════════════════════════════════════════════════


class TestResolveYtdlpQuality:
    @pytest.mark.asyncio
    async def test_returns_parsed_quality(self):
        """_run_stream_tool 결과를 _parse_ytdlp_json으로 파싱한다."""
        with patch(
            "app.utils.stream_quality._run_stream_tool",
            new=AsyncMock(return_value='{"height": 1080, "fps": 60}'),
        ):
            from app.utils.stream_quality import _resolve_ytdlp_quality

            result = await _resolve_ytdlp_quality("http://test", [])
        assert result == "1080p60"

    @pytest.mark.asyncio
    async def test_returns_best_on_none_output(self):
        """_run_stream_tool이 None을 반환하면 'best'를 반환한다."""
        with patch(
            "app.utils.stream_quality._run_stream_tool",
            new=AsyncMock(return_value=None),
        ):
            from app.utils.stream_quality import _resolve_ytdlp_quality

            result = await _resolve_ytdlp_quality("http://test", [])
        assert result == "best"


# ═══════════════════════════════════════════════════════════════════════════════
# _parse_streamlink_json
# ═══════════════════════════════════════════════════════════════════════════════


class TestParseStreamlinkJson:
    def test_best_maps_to_resolution(self):
        """'best' 스트림 URL과 일치하는 해상도 이름을 반환한다."""
        output = (
            '{"streams": {'
            '"best": {"url": "https://example.com/stream1"},'
            '"720p": {"url": "https://example.com/stream1"},'
            '"480p": {"url": "https://example.com/stream2"}'
            "}}"
        )
        result = _parse_streamlink_json(output)
        assert result == "720p"

    def test_no_best_uses_highest_resolution(self):
        """'best'가 없으면 가장 높은 해상도를 선택한다."""
        output = (
            '{"streams": {"480p": {"url": "..."},"720p": {"url": "..."},"1080p": {"url": "..."}}}'
        )
        result = _parse_streamlink_json(output)
        assert result == "1080p"

    def test_best_url_maps_to_worst(self):
        """'best' URL이 'worst'와 같으면 worst가 아닌 키를 찾는다."""
        output = (
            '{"streams": {'
            '"best": {"url": "https://example.com/worst"},'
            '"worst": {"url": "https://example.com/worst"},'
            '"720p": {"url": "https://example.com/other"}'
            "}}"
        )
        result = _parse_streamlink_json(output)
        assert result == "720p"

    def test_invalid_json_returns_best(self):
        """JSON 파싱 실패 시 'best'를 반환한다."""
        with patch("app.utils.stream_quality.logger"):
            result = _parse_streamlink_json("not json")
        assert result == "best"

    def test_empty_streams_returns_best(self):
        """streams가 비어있으면 'best'를 반환한다."""
        result = _parse_streamlink_json('{"streams": {}}')
        assert result == "best"

    def test_no_streams_key_returns_best(self):
        """streams 키가 없으면 'best'를 반환한다."""
        result = _parse_streamlink_json("{}")
        assert result == "best"

    def test_only_best_and_worst_returns_best(self):
        """best/worst만 있으면 'best'를 반환한다."""
        output = '{"streams": {"best": {"url": "https://best"},"worst": {"url": "https://worst"}}}'
        result = _parse_streamlink_json(output)
        assert result == "best"


# ═══════════════════════════════════════════════════════════════════════════════
# _parse_ytdlp_json
# ═══════════════════════════════════════════════════════════════════════════════


class TestParseYtdlpJson:
    def test_with_height_and_fps(self):
        """height+fps가 있으면 '1080p60' 형식으로 반환한다."""
        result = _parse_ytdlp_json('{"height": 1080, "fps": 60}')
        assert result == "1080p60"

    def test_with_height_no_fps(self):
        """fps가 없으면 '1080p30' 형식으로 반환한다 (기본 30)."""
        result = _parse_ytdlp_json('{"height": 720}')
        assert result == "720p"

    def test_with_height_low_fps(self):
        """fps가 30 이하이면 fps 접미사를 붙이지 않는다."""
        result = _parse_ytdlp_json('{"height": 480, "fps": 30}')
        assert result == "480p"

    def test_with_height_fps_zero(self):
        """fps가 0이면 접미사를 붙이지 않는다."""
        result = _parse_ytdlp_json('{"height": 1080, "fps": 0}')
        assert result == "1080p"

    def test_no_height_returns_best(self):
        """height가 없으면 'best'를 반환한다."""
        result = _parse_ytdlp_json('{"fps": 60}')
        assert result == "best"

    def test_invalid_json_returns_best(self):
        """JSON 파싱 실패 시 'best'를 반환한다."""
        with patch("app.utils.stream_quality.logger"):
            result = _parse_ytdlp_json("not json")
        assert result == "best"

    def test_height_none_returns_best(self):
        """height가 null이면 'best'를 반환한다."""
        result = _parse_ytdlp_json('{"height": null, "fps": 60}')
        assert result == "best"


# ═══════════════════════════════════════════════════════════════════════════════
# _select_highest_resolution
# ═══════════════════════════════════════════════════════════════════════════════


class TestSelectHighestResolution:
    def test_sorts_by_height_then_fps(self):
        """해상도+프레임레이트 기준으로 내림차순 정렬한다."""
        keys = ["480p", "720p", "720p60", "1080p", "1080p60"]
        result = _select_highest_resolution(keys)
        assert result == "1080p60"

    def test_empty_list_returns_best(self):
        """빈 리스트이면 'best'를 반환한다."""
        result = _select_highest_resolution([])
        assert result == "best"

    def test_single_item(self):
        """단일 항목을 그대로 반환한다."""
        result = _select_highest_resolution(["720p"])
        assert result == "720p"

    def test_unparseable_keys_sorted_last(self):
        """파싱 불가능한 키는 (0,0)으로 처리되어 우선순위가 낮다."""
        keys = ["1080p", "invalid", "720p"]
        result = _select_highest_resolution(keys)
        assert result == "1080p"

    def test_all_unparseable_returns_first(self):
        """모든 키가 파싱 불가능하면 첫 번째를 반환한다."""
        keys = ["abc", "def"]
        result = _select_highest_resolution(keys)
        assert result == "abc"

    def test_mixed_height_with_p_suffix(self):
        """p 접미사가 있는 해상도를 정확히 파싱한다."""
        keys = ["360p", "480p", "720p", "1080p"]
        result = _select_highest_resolution(keys)
        assert result == "1080p"


# ═══════════════════════════════════════════════════════════════════════════════
# format_quality_display
# ═══════════════════════════════════════════════════════════════════════════════


class TestFormatQualityDisplay:
    def test_best_returns_korean(self):
        """'best'는 '최고 화질'로 표시한다."""
        assert format_quality_display("best") == "최고 화질"

    def test_worst_returns_korean(self):
        """'worst'는 '최저 화질'로 표시한다."""
        assert format_quality_display("worst") == "최저 화질"

    def test_resolution_uppercased(self):
        """해상도 문자열을 대문자로 변환한다."""
        assert format_quality_display("1080p60") == "1080P60"

    def test_720p_uppercased(self):
        assert format_quality_display("720p") == "720P"

    def test_480p30_uppercased(self):
        assert format_quality_display("480p30") == "480P30"
