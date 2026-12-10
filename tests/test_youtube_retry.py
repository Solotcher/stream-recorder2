"""YouTube multi-attempt 폴백 + 403 회복 검증."""

import pytest

from app.utils.youtube_retry import should_retry_yt_dlp_failure


@pytest.mark.parametrize(
    "phrase",
    [
        "403 Forbidden",
        "HTTP Error 403",
        "no video formats",
        "Requested format is not available",
        "Failed to open segment",
        "Error when loading first segment",
    ],
)
def test_retryable_failures(phrase):
    assert should_retry_yt_dlp_failure(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "Download completed",
        "ERROR: Unable to download webpage",
        "_SIGTERM received",
        "",
    ],
)
def test_non_retryable(phrase):
    assert should_retry_yt_dlp_failure(phrase) is False


def test_max_attempts_capped():
    """multi-attempt는 최대 3회까지만 시도한다."""
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    builder = YtdlpCommandBuilder("youtube", "test_ch")
    attempts = builder.build_command_attempts("https://youtube.com/watch?v=x", "/tmp/out.mp4")
    assert len(attempts) <= 3


def test_retryable_matching_is_case_insensitive():
    """대소문자 무시 매칭 — yt-dlp stderr는 예외/본문에 따라 대소문자가 다르다."""
    assert should_retry_yt_dlp_failure("HTTP ERROR 403: FORBIDDEN") is True
    assert should_retry_yt_dlp_failure("NO VIDEO FORMATS") is True


def test_sigterm_marker_takes_precedence_over_retryable_error():
    """정지 마커가 403 로그와 섞여 있으면 재시도하지 않는다 (Ruling 2).

    _duration_watchdog의 kill로 시도가 중단되면 사용자가 의도한 종료이므로,
    stderr 앞쪽에 403 로그가 남아 있더라도 자동 재시작되어선 안 된다.
    """
    stderr = "ERROR: [youtube] HTTP Error 403: Forbidden\n_SIGTERM received"
    assert should_retry_yt_dlp_failure(stderr) is False


# ─── 어템프트 조립 (Ruling 4/7) ────────────────────────────────────────────────

_STREAM_URL = "https://youtube.com/watch?v=x"
_OUTPUT_PATH = "/tmp/out.mp4"


def _youtube_extra_args() -> list[str]:
    """YouTubeExtractor.get_streamlink_args와 동일 구조의 대표 extra_args.

    Task 2 결과(get_pot_args)는 youtubepot-bgutilhttp: 별개 키로 유입되며,
    수동 토큰 경로는 youtube: 키로 유입된다(두 키 공존 형태).
    """
    return [
        "--no-part",
        "--no-playlist",
        "--socket-timeout",
        "15",
        "-f",
        "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]",
        "--merge-output-format",
        "mp4",
        "--extractor-args",
        "youtube:po_token=PO",
        "--extractor-args",
        "youtubepot-bgutilhttp:base_url=http://bgutil-pot:4416",
    ]


def _build_attempts(extra_args: list[str] | None = None) -> list[dict]:
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    builder = YtdlpCommandBuilder("youtube", "test_ch")
    return builder.build_command_attempts(_STREAM_URL, _OUTPUT_PATH, "best", extra_args)


def test_attempt1_equals_build_command():
    """시도 1은 기존 build_command 결과와 동일하다 (kill-safe muxed-first 정책 보존)."""
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    extra = _youtube_extra_args()
    builder = YtdlpCommandBuilder("youtube", "test_ch")
    attempts = builder.build_command_attempts(_STREAM_URL, _OUTPUT_PATH, "best", extra)
    assert attempts[0]["cmd"] == builder.build_command(_STREAM_URL, _OUTPUT_PATH, "best", extra)


def test_attempt1_is_default_when_no_extra_args():
    """extra_args 없이 호출해도(계획 테스트의 2인자 호출) 최대 3회 구조를 유지한다."""
    attempts = _build_attempts(None)
    assert len(attempts) == 3
    assert attempts[0]["cmd"][-3:] == ["-o", _OUTPUT_PATH, _STREAM_URL]


def test_attempt2_replaces_format_value():
    """시도 2는 -f 값을 분리 포맷(bestvideo+bestaudio)으로 교체한다 (쌍 위치 교체)."""
    extra = _youtube_extra_args()
    attempts = _build_attempts(extra)
    cmd = attempts[1]["cmd"]
    assert cmd[cmd.index("-f") + 1] == "bestvideo[ext=mp4]+bestaudio[ext=m4a]"
    # -f 쌍은 정확히 1개만 존재 (값 교체지 추가가 아님)
    assert sum(token == "-f" for token in cmd) == 1


def test_attempt2_appends_format_pair_when_missing():
    """-f 쌍이 없으면 새 쌍을 추가해 분리 포맷 시도가 의미를 갖게 한다."""
    attempts = _build_attempts(["--no-part"])
    cmd = attempts[1]["cmd"]
    assert cmd[cmd.index("-f") + 1] == "bestvideo[ext=mp4]+bestaudio[ext=m4a]"


def test_attempt3_merges_mweb_into_existing_extractor_args():
    """시도 3은 기존 youtube: extractor-args에 세미콜론으로 player_client=mweb을 병합한다.

    yt-dlp 2026.7.4는 같은 IE 키의 --extractor-args 플래그가 마지막 것만
    적용된다(options.py _dict_from_options_callback append=False 실측). 새 플래그를
    추가하면 기존 po_token이 유실되므로 반드시 기존 키에 병합해야 한다.
    """
    attempts = _build_attempts(_youtube_extra_args())
    cmd = attempts[2]["cmd"]
    youtube_values = [
        cmd[i + 1]
        for i, token in enumerate(cmd[:-1])
        if token == "--extractor-args" and cmd[i + 1].startswith("youtube:")
    ]
    # youtube: 키는 정확히 1개 (새 플래그 추가가 아님) + 기존 토큰 보존
    assert len(youtube_values) == 1
    assert "po_token=PO" in youtube_values[0]
    assert youtube_values[0].endswith(";player_client=mweb")
    # 사이드카 키(youtubepot-bgutilhttp)는 별개 키라 그대로 공존
    assert "youtubepot-bgutilhttp:base_url=http://bgutil-pot:4416" in cmd


def test_attempt3_appends_extractor_args_when_missing():
    """기존 youtube: extractor-args가 없으면 새 쌍을 추가한다."""
    attempts = _build_attempts(["-f", "best"])
    cmd = attempts[2]["cmd"]
    assert "youtube:player_client=mweb" in cmd


def test_attempt3_keeps_muxed_best_format():
    """시도 3은 muxed-first best 포맷을 그대로 유지한다 (kill-safe — Ruling 4)."""
    attempts = _build_attempts(_youtube_extra_args())
    cmd = attempts[2]["cmd"]
    assert cmd[cmd.index("-f") + 1] == "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]"


def test_attempts_structure_notes_and_list_form():
    """전부 최대 3회, note는 비지 않은 문자열, cmd는 list-form (셸 인젝션 방지)."""
    from app.core.config import settings

    attempts = _build_attempts(_youtube_extra_args())
    assert 1 <= len(attempts) <= 3
    for attempt in attempts:
        assert isinstance(attempt["note"], str) and attempt["note"]
        cmd = attempt["cmd"]
        assert isinstance(cmd, list) and all(isinstance(token, str) for token in cmd)
        assert cmd[0] == settings.YTDLP_PATH
        assert cmd[-3:] == ["-o", _OUTPUT_PATH, _STREAM_URL]


def test_tiktok_platform_delegates_to_single_attempt():
    """tiktok 빌더에 멀티어템프트를 요청하면 단일 시도로 위임한다 (강등 경로 무손대)."""
    from app.commands.ytdlp_builder import YtdlpCommandBuilder

    extra = ["--no-part"]
    builder = YtdlpCommandBuilder("tiktok", "handle")
    attempts = builder.build_command_attempts("ignored", "/tmp/tk.mp4", "best", extra)
    assert len(attempts) == 1
    assert attempts[0]["cmd"] == builder.build_command("ignored", "/tmp/tk.mp4", "best", extra)


# ─── 스케줄러 재시도 게이트 래퍼 (Ruling 1/2) ──────────────────────────────────


def test_youtube_retry_gate_decodes_stderr_bytes():
    """게이트 래퍼는 stderr bytes를 디코드해 판정한다 (대소문자 무시 + 부분문자열)."""
    from app.services.scheduler import _youtube_retry_gate

    assert _youtube_retry_gate(1, b"ERROR: HTTP ERROR 403: Forbidden") is True
    assert _youtube_retry_gate(1, b"Download completed") is False
    # 깨진 UTF-8 조각이 섞여도 errors=replace로 크래시 없이 판정
    assert _youtube_retry_gate(1, b"\xff\xfe ERROR: Requested format is not available") is True


def test_youtube_retry_gate_respects_sigterm():
    """게이트 래퍼도 _SIGTERM received를 재시도로 판정하지 않는다 (Ruling 2)."""
    from app.services.scheduler import _youtube_retry_gate

    assert _youtube_retry_gate(1, b"... _SIGTERM received") is False


# ─── T3 게이트 보강: 정지 플래그 클로저 (Fix Round 1 — 축적 의무 #1) ──────────
# Task 8 실측 확정: duration watchdog의 psutil kill은 SIGKILL(rc=-9)이라
# '_SIGTERM received' 마커가 stderr에 남지 않는다. 마커 없는 kill에서 stderr
# 꼬리에 우연히 재시도 가능 문구가 남은 경우의 자동 재시작을 정지 플래그로 차단.


def test_retry_gate_stop_flag_blocks_retry():
    """정지 요청 플래그가 있으면 재시도 가능 stderr여도 재시도하지 않는다."""
    from app.services.recorder import RecorderManager
    from app.services.scheduler import _make_youtube_retry_gate

    recorder = RecorderManager.get_instance("yt_stop_flag_on")
    recorder._stop_requested = True
    gate = _make_youtube_retry_gate(recorder)
    # SIGKILL(rc=-9) + 403 문구 조합 — 플래그가 재시도를 선점한다
    assert gate(-9, b"ERROR: HTTP ERROR 403: Forbidden") is False


def test_retry_gate_without_stop_flag_delegates_to_stderr_judgment():
    """플래그가 없으면 기존 stderr 판정을 그대로 따른다 (위임 보존)."""
    from app.services.recorder import RecorderManager
    from app.services.scheduler import _make_youtube_retry_gate

    recorder = RecorderManager.get_instance("yt_stop_flag_off")
    recorder._stop_requested = False
    gate = _make_youtube_retry_gate(recorder)
    assert gate(1, b"ERROR: HTTP ERROR 403: Forbidden") is True  # 위임: 재시도
    assert gate(1, b"Download completed") is False  # 위임: 중단
    assert gate(1, b"... _SIGTERM received") is False  # SIGTERM 계약 보존


def test_stop_record_sets_flag_and_new_session_clears_it():
    """stop_record가 플래그를 세팅하고 새 세션 선점(try_mark_recording)이 해제한다."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.services.recorder import RecorderManager

    recorder = RecorderManager.get_instance("yt_stop_flag_lifecycle")
    assert recorder._stop_requested is False
    recorder.is_recording = True
    recorder.process = MagicMock()
    with (
        patch.object(RecorderManager, "_kill_process_tree", new=AsyncMock()),
        patch.object(RecorderManager, "_async_safe_kill", new=AsyncMock()),
    ):
        asyncio.run(recorder.stop_record("ch"))
    assert recorder._stop_requested is True
    # 다음 세션 선점 시 정지 의도는 소멸한다 — 잔여 플래그가 이후 녹화 재시도를
    # 영구히 막는 회귀 방지
    recorder.is_recording = False
    assert recorder.try_mark_recording() is True
    assert recorder._stop_requested is False
