"""후보 폴백 녹화: 첫 CDN이 죽거나 4KB 미만이면 다음 후보로 재시도한다."""

from unittest.mock import AsyncMock, patch

import pytest

from app.services.recorder import FLV_MIN_VALID_BYTES, RecorderManager


def test_min_bytes_constant():
    assert FLV_MIN_VALID_BYTES == 4096


def test_is_valid_recording_requires_min_bytes(tmp_path):
    from app.services.recorder import _is_valid_recording

    small = tmp_path / "small.mp4"
    small.write_bytes(b"x" * 100)
    ok = tmp_path / "ok.mp4"
    ok.write_bytes(b"x" * (FLV_MIN_VALID_BYTES + 1))

    assert _is_valid_recording(str(small)) is False
    assert _is_valid_recording(str(ok)) is True
    assert _is_valid_recording(str(tmp_path / "nonexistent.mp4")) is False


@pytest.mark.asyncio
async def test_first_candidate_dead_file_retries_second():
    """1번 후보 무효(rc!=0) → 찌꺼기 폐기 후 2번 후보로 재시도, 성공 시 후처리 1회."""
    rec = RecorderManager("ch_fb")
    rec.session_platform = "twitch"
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(
            RecorderManager,
            "_execute_subprocess",
            new=AsyncMock(
                side_effect=[
                    (1, b"err"),
                    (0, b""),
                ]
            ),
        ) as mock_exec,
        patch.object(RecorderManager, "_handle_completion", new=AsyncMock()) as mock_done,
        patch("app.services.recorder._is_valid_recording", side_effect=[False, True]),
    ):
        await rec.start_record_with_fallback(
            [["ffmpeg", "-i", "u1"], ["ffmpeg", "-i", "u2"]], "/tmp/out.mp4", "ch_fb"
        )
    assert mock_exec.await_count == 2
    mock_done.assert_awaited_once()
    assert rec.is_recording is False


@pytest.mark.asyncio
async def test_all_candidates_exhausted_finalizes_cleanly():
    """3후보 모두 무효 → 예외 없이 종료, 후처리 미호출, 플래그 정리."""
    rec = RecorderManager("ch_fb2")
    rec.session_platform = "twitch"
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(
            RecorderManager,
            "_execute_subprocess",
            new=AsyncMock(side_effect=[(1, b"e"), (1, b"e"), (1, b"e")]),
        ),
        patch.object(RecorderManager, "_handle_completion", new=AsyncMock()) as mock_done,
        patch("app.services.recorder._is_valid_recording", return_value=False),
    ):
        await rec.start_record_with_fallback(
            [["ffmpeg", "-i", "u1"], ["ffmpeg", "-i", "u2"], ["ffmpeg", "-i", "u3"]],
            "/tmp/out.mp4",
            "ch_fb2",
        )
    assert rec.is_recording is False
    mock_done.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_recording_early_return_preserves_flag():
    """플래그 선점 실패 시 타 태스크 상태를 침범하지 않는다(owns 패턴)."""
    rec = RecorderManager("ch_fb3")
    rec.session_platform = "twitch"
    rec.is_recording = True
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_tg,
        patch.object(RecorderManager, "_execute_subprocess", new=AsyncMock()) as mock_exec,
    ):
        await rec.start_record_with_fallback([["ffmpeg", "-i", "u"]], "/tmp/o.mp4", "ch_fb3")
    mock_tg.assert_not_awaited()
    mock_exec.assert_not_awaited()
    assert rec.is_recording is True


# ─── 재시도 게이트 (should_continue — Ruling 1/2) ──────────────────────────────


@pytest.mark.asyncio
async def test_gate_false_stops_candidate_iteration():
    """게이트가 False면 후보 2개 중 첫 번째만 실행한다 (Ruling 1 — 세션 종료)."""
    rec = RecorderManager("ch_gate1")
    rec.session_platform = "youtube"
    mock_exec = AsyncMock(side_effect=[(1, b"ERROR: HTTP Error 403: Forbidden")])
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(RecorderManager, "_execute_subprocess", mock_exec),
        patch.object(RecorderManager, "_handle_completion", new=AsyncMock()),
        patch("app.services.recorder._is_valid_recording", return_value=False),
    ):
        # 게이트가 재시도 불가로 판정(False)하면 순회를 중단한다
        await rec.start_record_with_fallback(
            [["yt-dlp", "u1"], ["yt-dlp", "u2"]],
            "/tmp/out.mp4",
            "ch_gate1",
            should_continue=lambda rc, err: False,
        )
    assert mock_exec.await_count == 1


@pytest.mark.asyncio
async def test_gate_true_continues_to_next_candidate():
    """게이트가 True면 기존처럼 다음 후보로 진행한다 (YouTube 403 → 시도 2)."""
    from app.services.scheduler import _youtube_retry_gate

    rec = RecorderManager("ch_gate2")
    rec.session_platform = "youtube"
    mock_exec = AsyncMock(side_effect=[(1, b"ERROR: HTTP Error 403: Forbidden"), (0, b"")])
    mock_done = AsyncMock()
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(RecorderManager, "_execute_subprocess", mock_exec),
        patch.object(RecorderManager, "_handle_completion", mock_done),
        patch("app.services.recorder._is_valid_recording", side_effect=[False, True]),
    ):
        await rec.start_record_with_fallback(
            [["yt-dlp", "u1"], ["yt-dlp", "u2"]],
            "/tmp/out.mp4",
            "ch_gate2",
            should_continue=_youtube_retry_gate,
        )
    # 403 → 게이트 True → 시도 2 실행 → 유효 파일 → 후처리 1회
    assert mock_exec.await_count == 2
    mock_done.assert_awaited_once()


@pytest.mark.asyncio
async def test_sigterm_stderr_gate_does_not_retry():
    """와치독/사용자 정지의 _SIGTERM received stderr는 재시도하지 않는다 (Ruling 2).

    게이트가 이를 재시도로 판정하면 정지시킨 녹화가 자동 재시작되는 버그가 된다.
    """
    from app.services.scheduler import _youtube_retry_gate

    rec = RecorderManager("ch_gate3")
    rec.session_platform = "youtube"
    mock_exec = AsyncMock(side_effect=[(1, b"... _SIGTERM received")])
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(RecorderManager, "_execute_subprocess", mock_exec),
        patch.object(RecorderManager, "_handle_completion", new=AsyncMock()),
        patch("app.services.recorder._is_valid_recording", return_value=False),
    ):
        await rec.start_record_with_fallback(
            [["yt-dlp", "u1"], ["yt-dlp", "u2"], ["yt-dlp", "u3"]],
            "/tmp/out.mp4",
            "ch_gate3",
            should_continue=_youtube_retry_gate,
        )
    assert mock_exec.await_count == 1


@pytest.mark.asyncio
async def test_default_no_gate_preserves_flv_semantics():
    """should_continue=None(기본)이면 후보 전부 순회 — FLV 시맨틱 100% 보존."""
    rec = RecorderManager("ch_gate4")
    rec.session_platform = "twitch"
    mock_exec = AsyncMock(side_effect=[(1, b"whatever"), (1, b"whatever")])
    with (
        patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        patch("app.services.session_manager.SessionManager.end_session"),
        patch("app.services.recorder.unregister_process"),
        patch.object(RecorderManager, "_execute_subprocess", mock_exec),
        patch.object(RecorderManager, "_handle_completion", new=AsyncMock()),
        patch("app.services.recorder._is_valid_recording", return_value=False),
    ):
        await rec.start_record_with_fallback(
            [["ffmpeg", "u1"], ["ffmpeg", "u2"]], "/tmp/out.mp4", "ch_gate4"
        )
    # 게이트 없으면(기본) 무효 여부와 무관하게 항상 다음 후보
    assert mock_exec.await_count == 2
