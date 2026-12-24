"""stop_record graceful 종료 검증 (2026-10-20 tiktok moov 파손 근본 대책).

배경(2026-10-20 실측): mp4는 정상 종료 시점에 trailer(moov atom)를 파일 끝에
기록한다. stop_record가 SIGKILL만 쓰면서 ffmpeg의 마감 기회를 제거했고,
재부팅/재배포/수동 정지/와치독이 전부 moov 없는 전체 파손 파일을 만들었다.
(f=output 폴더의 실패 파일 6건 전부 "moov atom not found" 실증)

계약: 정지는 1단계 SIGTERM(마감 기회) → 대기 → 2단계 SIGKILL(잔존 강제).
"""

import signal
from unittest.mock import MagicMock, patch

import pytest

from app.services.recorder import RecorderManager


def _make_recording_recorder(channel_id: str = "bj_stop") -> RecorderManager:
    rec = RecorderManager.get_instance(channel_id)
    rec.is_recording = True
    rec.process = MagicMock()
    rec.process.pid = 12345
    rec.output_path = "capture.mp4"
    rec.process_created = 10
    return rec


def _matching_parent(rec):
    parent = MagicMock(pid=rec.process.pid)
    parent.create_time.return_value = rec.process_created
    parent.cmdline.return_value = ["ffmpeg", rec.output_path]
    return parent


@pytest.mark.asyncio
async def test_stop_record_sends_sigterm_first_and_spares_kill():
    """1단계: SIGTERM 우선 — 대기 내 종료하면 SIGKILL은 발동하지 않는다."""
    rec = _make_recording_recorder()

    fake_parent = _matching_parent(rec)
    fake_parent.children.return_value = []
    fake_child = MagicMock()
    fake_parent.children.return_value = [fake_child]

    with (
        patch("psutil.Process", return_value=fake_parent),
        patch("psutil.wait_procs", return_value=([fake_parent, fake_child], [])) as mock_wait,
    ):
        await rec.stop_record("BJ")

    # SIGTERM이 부모+자식 모두에게 전달됐다
    fake_parent.send_signal.assert_called_with(signal.SIGTERM)
    fake_child.send_signal.assert_called_with(signal.SIGTERM)
    # 대기 내 종료 — SIGKILL은 없다
    fake_parent.kill.assert_not_called()
    fake_child.kill.assert_not_called()
    # wait_procs가 grace timeout으로 호출됐다
    assert mock_wait.call_args.kwargs.get("timeout") is not None


@pytest.mark.asyncio
async def test_stop_record_falls_back_to_sigkill_on_timeout():
    """2단계: SIGTERM 후에도 살아있으면 SIGKILL로 마무리 — 세션은 반드시 종료."""
    rec = _make_recording_recorder("bj_stop2")

    fake_parent = _matching_parent(rec)
    fake_child = MagicMock()
    fake_parent.children.return_value = [fake_child]

    with (
        patch("psutil.Process", return_value=fake_parent),
        patch("psutil.wait_procs", return_value=([], [fake_parent, fake_child])),
    ):
        await rec.stop_record("BJ")

    fake_parent.send_signal.assert_called_with(signal.SIGTERM)
    fake_child.send_signal.assert_called_with(signal.SIGTERM)
    # 잔존 — SIGKILL 발동
    fake_parent.kill.assert_called()
    fake_child.kill.assert_called()


@pytest.mark.parametrize("survives", [True, False])
@pytest.mark.asyncio
async def test_stop_can_retry_failed_exit(survives):
    rec = _make_recording_recorder("unconfirmed")
    parent = _matching_parent(rec)
    parent.kill.side_effect = PermissionError()
    rec.process.wait.side_effect = TimeoutError()
    with (
        patch("psutil.Process", return_value=parent),
        patch("psutil.wait_procs", return_value=([], [parent] if survives else [])),
    ):
        await rec.stop_record("test")
        assert rec.capture_state == "stop_failed"
        rec.process.wait.side_effect = None
        with patch("psutil.wait_procs", return_value=([parent], [])):
            await rec.stop_record("test")
        assert not rec.stop_failed


@pytest.mark.asyncio
async def test_stop_record_dead_process_is_noop():
    """이미 죽은 프로세스(NoSuchProcess) — 조용히 완료 (이중 종료 방지)."""
    import psutil

    rec = _make_recording_recorder("bj_stop3")

    with (
        patch("psutil.Process", side_effect=psutil.NoSuchProcess(12345)),
        patch("psutil.wait_procs", return_value=([], [])),
    ):
        await rec.stop_record("BJ")  # 예외 없이 완료
