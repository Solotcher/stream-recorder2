"""
YouTubeExtractor tests — is_live, get_metadata, get_channel_info, get_streamlink_args, helpers.
Uses mock to avoid real HTTP calls and yt-dlp subprocess.
Run: pytest tests/test_extractor_youtube.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.extractors.youtube import (
    YouTubeExtractor,
    _append_ytdlp_cookie_arg,
    _build_ytdlp_cmd,
    _check_youtube_live_html,
)

# ─── Module-level helpers ────────────────────────────────────────────────────


def test_check_youtube_live_html_true():
    """_check_youtube_live_html detects live via isLive flag."""
    assert _check_youtube_live_html('"isLive":true', "test") is True
    assert _check_youtube_live_html('"isLiveLiveStream":true', "test") is True


def test_check_youtube_live_html_false():
    """_check_youtube_live_html returns False when offline."""
    assert _check_youtube_live_html("<html>offline</html>", "test") is False


def test_build_ytdlp_cmd_basic():
    """_build_ytdlp_cmd produces correct command."""
    cmd = _build_ytdlp_cmd("https://youtube.com/channel/UC123/live", None)
    assert "--dump-json" in cmd
    assert "--no-download" in cmd
    assert "UC123" in " ".join(cmd)


# ─── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def channel_extractor():
    """YouTubeExtractor with channel ID (UC...)."""
    return YouTubeExtractor("UC12345")


@pytest.fixture
def handle_extractor():
    """YouTubeExtractor with @handle."""
    return YouTubeExtractor("@test_handle")


# ─── _get_live_url ───────────────────────────────────────────────────────────


def test_get_live_url_channel(channel_extractor):
    """_get_live_url returns channel URL for UC-prefixed IDs."""
    url = channel_extractor._get_live_url()
    assert "/channel/UC12345/live" in url


def test_get_live_url_handle(handle_extractor):
    """_get_live_url returns handle URL for @handle IDs."""
    url = handle_extractor._get_live_url()
    assert "/@test_handle/live" in url


# ─── is_live (HTML path) ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_html_true(channel_extractor):
    """is_live returns True when HTML contains isLive flag."""
    with patch.object(
        channel_extractor, "_fetch_text", new=AsyncMock(return_value='"isLive":true')
    ):
        result = await channel_extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_html_false_fallback_ytdlp_live(channel_extractor):
    """is_live falls back to yt-dlp when _fetch_text returns empty, and yt-dlp says live."""
    with (
        patch.object(channel_extractor, "_fetch_text", new=AsyncMock(return_value="")),
        patch.object(
            channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={"is_live": True})
        ),
    ):
        result = await channel_extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_html_false_fallback_ytdlp_offline(channel_extractor):
    """is_live returns False when both HTML and yt-dlp say offline."""
    with (
        patch.object(
            channel_extractor, "_fetch_text", new=AsyncMock(return_value="<html>offline</html>")
        ),
        patch.object(
            channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={"is_live": False})
        ),
    ):
        result = await channel_extractor.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_html_exception_fallback_ytdlp_live(channel_extractor):
    """is_live falls back to yt-dlp when _fetch_text raises."""
    with (
        patch.object(
            channel_extractor, "_fetch_text", new=AsyncMock(side_effect=Exception("timeout"))
        ),
        patch.object(
            channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={"is_live": True})
        ),
    ):
        result = await channel_extractor.is_live()
    assert result is True


# ─── get_metadata ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_metadata_live(channel_extractor):
    """get_metadata returns OPEN for live stream."""
    ytdlp_output = {
        "is_live": True,
        "title": "Live Now!",
        "channel": "ChannelName",
        "uploader": "ChannelName",
        "categories": ["Gaming"],
        "thumbnail": "https://img.youtube.com/vi/abc/maxresdefault.jpg",
        "webpage_url": "https://youtube.com/watch?v=abc",
    }
    with patch.object(
        channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value=ytdlp_output)
    ):
        meta = await channel_extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["title"] == "Live Now!"
    assert meta["channel_name"] == "ChannelName"
    assert meta["category"] == "Gaming"


@pytest.mark.asyncio
async def test_get_metadata_offline(channel_extractor):
    """get_metadata returns CLOSE for offline stream."""
    ytdlp_output = {"is_live": False, "title": "Past Video", "channel": "ChannelName"}
    with patch.object(
        channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value=ytdlp_output)
    ):
        meta = await channel_extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["title"] == "Past Video"


@pytest.mark.asyncio
async def test_get_metadata_empty(channel_extractor):
    """get_metadata returns CLOSE when yt-dlp returns empty."""
    with patch.object(channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={})):
        meta = await channel_extractor.get_metadata()
    assert meta["status"] == "CLOSE"
    assert meta["channel_name"] == "UC12345"


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_with_uploader(channel_extractor):
    """get_channel_info returns channel_name from yt-dlp meta."""
    with patch.object(
        channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={"channel": "MyChannel"})
    ):
        info = await channel_extractor.get_channel_info()
    assert info["channel_name"] == "MyChannel"


@pytest.mark.asyncio
async def test_get_channel_info_fallback(channel_extractor):
    """get_channel_info falls back to channel_id on empty meta."""
    with patch.object(channel_extractor, "_run_ytdlp_json", new=AsyncMock(return_value={})):
        info = await channel_extractor.get_channel_info()
    assert info["channel_name"] == "UC12345"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_contains_youtube_flags(channel_extractor):
    """get_streamlink_args includes YouTube-specific flags."""
    args = channel_extractor.get_streamlink_args()
    assert "--merge-output-format" in args
    assert "bestvideo[ext=mp4]" in " ".join(args)
    assert isinstance(args, list)
    assert len(args) > 0


def test_start_budget_allows_one_full_wait(channel_extractor):
    from app.services.recorder import YOUTUBE_START_SECONDS

    args = channel_extractor.get_streamlink_args()
    longest = int(args[args.index("--wait-for-video") + 1].split("-")[-1])
    assert longest + 30 <= YOUTUBE_START_SECONDS


def test_get_streamlink_args_prefers_muxed_format(channel_extractor):
    """duration 종료 시 kill 대비: 단일 멀싱 포맷(best)이 분할 병합보다 우선해야 한다.

    bestvideo+bestaudio 분할 다운로드는 종료 시점에 kill되면 최종 병합이
    실행되지 않아 무음 비디오 파트만 남는다(2026-09-24 E2E 실측).
    """
    args = channel_extractor.get_streamlink_args()
    fmt = args[args.index("-f") + 1]
    assert fmt == "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio[ext=mp4]"
    assert "--no-hls-use-mpegts" in args
    output = args[args.index("--downloader-args") + 1]
    assert (
        output.startswith("ffmpeg_o:") and "frag_keyframe" in output and "aac_adtstoasc" in output
    )


def test_separate_audio_preserves_relative_clock_on_all_attempts(channel_extractor):
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    attempts = YtdlpCommandBuilder("youtube").build_command_attempts(
        "https://www.youtube.com/watch?v=abcdefghijk",
        "out.mp4",
        extra_args=channel_extractor.get_streamlink_args(),
    )
    for attempt in attempts:
        cmd = attempt["cmd"]
        assert "ffmpeg_i2:-isync 0" in cmd
        assert any("-avoid_negative_ts make_non_negative" in arg for arg in cmd)
        assert cmd[cmd.index("ffmpeg_i2:-isync 0") - 1] == "--downloader-args"


@pytest.mark.parametrize(
    "quality,expected",
    [
        ("480p", "[height=480]"),
        ("1080p60", "[height=1080][fps>=59]"),
        ("worst", "worstvideo"),
    ],
)
def test_youtube_quality_survives_retries(channel_extractor, quality, expected):
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    attempts = YtdlpCommandBuilder("youtube").build_command_attempts(
        "https://www.youtube.com/watch?v=abcdefghijk",
        "out.mp4",
        quality,
        channel_extractor.get_streamlink_args(),
    )
    for attempt in attempts:
        cmd = attempt["cmd"]
        fmt = cmd[cmd.index("-f") + 1]
        assert expected in fmt
        assert "bestaudio" in fmt


def test_get_streamlink_args_no_live_from_start(channel_extractor):
    """--live-from-start 금지: DASH 강제로 멀싱을 우회하고 과거 백로그를 몰아와
    duration 종료(kill) 시 병합 미실행 무음 파일을 남긴다(2026-09-24 E2E 실측).
    예약 녹화는 체크 시점의 live-edge를 캡처한다."""
    args = channel_extractor.get_streamlink_args()
    assert "--live-from-start" not in args


# ─── build_ytdlp_extra_args ───────────────────────────────────────────────────


def test_build_ytdlp_extra_args_with_proxy():
    from app.extractors.youtube import _build_ytdlp_extra_args

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", "http://proxy:8080"),
        patch("app.extractors.youtube.settings.GLOBAL_PROXY", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", ""),
    ):
        args = _build_ytdlp_extra_args()
    assert "--proxy" in args


def test_build_ytdlp_extra_args_with_potoken():
    from app.extractors.youtube import _build_ytdlp_extra_args

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", ""),
        patch("app.extractors.youtube.settings.GLOBAL_PROXY", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", "PO_TOKEN_123"),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", ""),
        # 자동 POT을 비활성 고정 — 플러그인이 설치된 표준 환경(full 설치, 리눅스/CI)에서도
        # get_pot_args()가 비EMPTY면 조기 return으로 수동 토큰이 스킵되므로 seam을 고정한다.
        patch("app.extractors.youtube.get_pot_args", return_value=[]),
    ):
        args = _build_ytdlp_extra_args()
    assert "po_token=PO_TOKEN_123" in " ".join(args)


def test_build_ytdlp_extra_args_skips_manual_token_when_pot_active():
    """자동 PO 토큰 활성(비빈 리스트) 시 수동 po_token/visitor_data 주입 스킵.

    두 토큰 소스 혼합은 미정의 동작이므로 게이트가 수동 주입을 막아야 한다 (Ruling 6).
    """
    from app.extractors.youtube import _build_ytdlp_extra_args

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", ""),
        patch("app.extractors.youtube.settings.GLOBAL_PROXY", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", "MANUAL_POT"),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", "MANUAL_VD"),
        patch(
            "app.extractors.youtube.get_pot_args",
            return_value=[
                "--extractor-args",
                "youtubepot-bgutilhttp:base_url=http://bgutil-pot:4416",
            ],
        ),
    ):
        args = _build_ytdlp_extra_args()
    joined = " ".join(args)
    assert "youtubepot-bgutilhttp:base_url=" in joined
    assert "po_token=MANUAL_POT" not in joined
    assert "visitor_data=MANUAL_VD" not in joined


def test_build_ytdlp_extra_args_keeps_manual_token_when_pot_inactive():
    """자동 PO 토큰 비활성(빈 리스트) 시 기존 수동 토큰 주입 보존 — 롤백 계약.

    YOUTUBE_AUTO_POT=false → 수동 토큰 기존 방식이라는 롤백 경로 보존 (Ruling 6).
    """
    from app.extractors.youtube import _build_ytdlp_extra_args

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", ""),
        patch("app.extractors.youtube.settings.GLOBAL_PROXY", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", "MANUAL_POT"),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", "MANUAL_VD"),
        patch("app.extractors.youtube.get_pot_args", return_value=[]),
    ):
        args = _build_ytdlp_extra_args()
    joined = " ".join(args)
    assert "po_token=MANUAL_POT" in joined
    assert "visitor_data=MANUAL_VD" in joined
    assert "youtubepot-bgutilhttp" not in joined


# ─── append_ytdlp_cookie_arg ───────────────────────────────────────────────


def test_append_ytdlp_cookie_arg_writes_file():
    with (
        patch("app.extractors.youtube.os.makedirs"),
        patch("app.extractors.youtube.open", create=True) as mock_open_file,
    ):
        _append_ytdlp_cookie_arg([], {"sessionid": "abc123"})
    mock_open_file.assert_called_once()


def test_append_ytdlp_cookie_arg_exception():
    with (
        patch("app.extractors.youtube.os.makedirs"),
        patch("app.extractors.youtube.open", side_effect=PermissionError("denied")),
    ):
        _append_ytdlp_cookie_arg([], {"sessionid": "abc123"})  # should not raise


# ─── _exec_ytdlp ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_exec_ytdlp_success():
    from app.extractors.youtube import _exec_ytdlp

    mock_proc = MagicMock()
    mock_proc.communicate.return_value = (b'{"key": "value"}', b"")
    mock_proc.returncode = 0
    with patch("subprocess.Popen", return_value=mock_proc):
        rc, out, err = await _exec_ytdlp(["yt-dlp", "--help"])
    assert rc == 0


# ─── _cookie_file_context ─────────────────────────────────────────────────────


def test_cookie_file_context_with_cookies(channel_extractor):
    channel_extractor.cookies = {"SESSION": "test123"}
    with (
        patch("os.makedirs"),
        patch("builtins.open", new_callable=MagicMock()),
        patch("os.path.exists", return_value=False),  # prevent cleanup
        channel_extractor._cookie_file_context() as result,
    ):
        assert result is not None
        assert result.endswith("youtube_cookies.txt")


@pytest.mark.asyncio
async def test_cookie_file_context_no_cookies(channel_extractor):
    channel_extractor.cookies = None
    with channel_extractor._cookie_file_context() as result:
        assert result is None


# ─── _build_live_check_headers ────────────────────────────────────────────────


def test_build_live_check_headers(channel_extractor):
    headers = channel_extractor._build_live_check_headers()
    assert isinstance(headers, dict)
    assert "User-Agent" in headers
    assert "text/html" in headers.get("Accept", "")


# ─── build_ytdlp_cmd with cookie_file ─────────────────────────────────────────


def test_build_ytdlp_cmd_with_cookie():
    from app.extractors.youtube import _build_ytdlp_cmd

    cmd = _build_ytdlp_cmd("https://youtube.com/channel/UC123/live", "/tmp/cookies.txt")
    assert "--cookies" in cmd
    assert "/tmp/cookies.txt" in cmd


def test_build_ytdlp_cmd_with_proxy_and_ext_args():
    from app.extractors.youtube import _build_ytdlp_cmd

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", "http://proxy:8080"),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", "token123"),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", "vd123"),
    ):
        cmd = _build_ytdlp_cmd("https://youtube.com/channel/UC123/live", None)
    assert "--proxy" in cmd
    assert "po_token=token123" in " ".join(cmd) or "visitor_data=vd123" in " ".join(cmd)


# ─── Task 3 소비 계약: get_streamlink_args → build_command_attempts ───────────


def test_attempts_built_from_streamlink_args_keep_muxed_first(channel_extractor):
    """get_streamlink_args 결과로 조립한 시도 1은 muxed-first best 포맷을 그대로 유지한다.

    duration 종료(kill) 시 오디오 보존 정책(kill-safe)이 멀티어템프트에서도
    시도 1에 그대로 적용되어야 한다 (Task 3 브리프 Ruling 4 — 소비 계약).
    """
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    extra_args = channel_extractor.get_streamlink_args()
    builder = YtdlpCommandBuilder("youtube", "UC12345")
    attempts = builder.build_command_attempts(
        "https://youtube.com/watch?v=x", "/tmp/out.mp4", "best", extra_args
    )
    first = attempts[0]["cmd"]
    assert first[first.index("-f") + 1].endswith("/bestvideo[ext=mp4]+bestaudio[ext=mp4]")
    # 시도 1은 extractor가 준 인자를 그대로 사용 (build_command 결과와 동일)
    assert attempts[0]["cmd"] == builder.build_command(
        "https://youtube.com/watch?v=x", "/tmp/out.mp4", "best", extra_args
    )


def test_attempts_merge_mweb_into_manual_po_token_args(channel_extractor):
    """수동 po_token extractor-args가 있으면 시도 3은 세미콜론으로 mweb을 병합한다.

    yt-dlp 2026.7.4는 같은 IE 키의 --extractor-args 플래그가 마지막 것만 적용하므로
    새 플래그 추가 방식은 기존 토큰을 유실시킨다 (options.py append=False 실측).
    """
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    with (
        patch("app.extractors.youtube.settings.YOUTUBE_PROXY", ""),
        patch("app.extractors.youtube.settings.GLOBAL_PROXY", ""),
        patch("app.extractors.youtube.settings.YOUTUBE_PO_TOKEN", "MANUAL_POT"),
        patch("app.extractors.youtube.settings.YOUTUBE_VISITOR_DATA", ""),
        patch("app.extractors.youtube.get_pot_args", return_value=[]),
    ):
        extra_args = channel_extractor.get_streamlink_args()
        builder = YtdlpCommandBuilder("youtube", "UC12345")
        attempts = builder.build_command_attempts(
            "https://youtube.com/watch?v=x", "/tmp/out.mp4", "best", extra_args
        )
    third = attempts[2]["cmd"]
    youtube_values = [
        third[i + 1]
        for i, token in enumerate(third[:-1])
        if token == "--extractor-args" and third[i + 1].startswith("youtube:")
    ]
    assert len(youtube_values) == 1
    assert "po_token=MANUAL_POT" in youtube_values[0]
    assert "player_client=mweb" in youtube_values[0]
