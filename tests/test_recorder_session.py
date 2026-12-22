"""
RecorderManager 단위 테스트 (Priority B5 — 함수 분할 검증)
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import psutil
import pytest

from app.services.recorder import RecorderManager
from app.services.session_manager import RecordingSession, SessionManager


def _cleanup():
    """테스트 간 상태 초기화"""
    SessionManager._sessions.clear()
    RecorderManager._instances.clear()


def test_get_instance_creates_singleton():
    """get_instance()가 동일 channel_id에 대해 같은 인스턴스를 반환"""
    _cleanup()
    try:
        r1 = RecorderManager.get_instance("test_ch_1")
        r2 = RecorderManager.get_instance("test_ch_1")
        r3 = RecorderManager.get_instance("test_ch_2")
        assert r1 is r2
        assert r1 is not r3
    finally:
        _cleanup()


def test_recorder_initial_state():
    """RecorderManager 초기 상태 검증"""
    _cleanup()
    try:
        r = RecorderManager.get_instance("test_ch")
        assert r.is_recording is False
        assert r.process is None
        assert r.output_path == ""
        assert r.session_part == 0
    finally:
        _cleanup()


def test_record_manager_independent_state():
    """서로 다른 channel_id의 RecorderManager는 독립적 상태"""
    _cleanup()
    try:
        r1 = RecorderManager.get_instance("ch_a")
        r2 = RecorderManager.get_instance("ch_b")
        r1.is_recording = True
        r1.session_part = 3
        assert r2.is_recording is False
        assert r2.session_part == 0
    finally:
        _cleanup()


def test_session_start_end_resets_part():
    """_reset_session_state()가 세션과 part를 초기화"""
    _cleanup()
    try:
        r = RecorderManager.get_instance("test_ch")
        r.session_part = 5
        r.session_title = "Test Title"
        # SessionManager에 세션 등록
        SessionManager.start_session("test_ch", "test", "tester", {"title": "Test"})
        assert SessionManager.get_session("test_ch") is not None

        r._reset_session_state()

        assert SessionManager.get_session("test_ch") is None
        assert r.session_part == 0
        assert r.session_title == ""
        assert r.output_path == ""
    finally:
        _cleanup()


def test_session_manager_start_session():
    """SessionManager.start_session()가 RecordingSession을 생성"""
    _cleanup()
    try:
        session = SessionManager.start_session(
            "ch_id_1", "twitch", "streamer1", {"title": "My Stream", "category": "Gaming"}
        )
        assert isinstance(session, RecordingSession)
        assert session.channel_id == "ch_id_1"
        assert session.platform == "twitch"
        assert session.channel_name == "streamer1"
        assert session.title == "My Stream"
        assert session.category == "Gaming"
        assert session.part == 1
        assert session.started_at is not None
    finally:
        _cleanup()


def test_session_manager_increment_part():
    """동일 채널 재시작 시 part가 증가"""
    _cleanup()
    try:
        SessionManager.start_session("ch", "twitch", "streamer", {"title": "Part 1"})
        s1 = SessionManager.get_session("ch")
        assert s1.part == 1

        SessionManager.start_session("ch", "twitch", "streamer", {"title": "Part 2"})
        s2 = SessionManager.get_session("ch")
        assert s2.part == 2
        assert s2.title == "Part 2"
    finally:
        _cleanup()


def test_session_manager_end_session():
    """end_session()이 세션을 제거하고 세션 객체를 반환"""
    _cleanup()
    try:
        SessionManager.start_session("ch", "twitch", "streamer", {"title": "Test"})
        ended = SessionManager.end_session("ch")
        assert ended is not None
        assert ended.channel_id == "ch"
        assert SessionManager.get_session("ch") is None
    finally:
        _cleanup()


def test_session_manager_get_all():
    """get_all_active_sessions()가 복제된 dict 반환 (immutable view)"""
    _cleanup()
    try:
        SessionManager.start_session("ch1", "twitch", "s1", {})
        SessionManager.start_session("ch2", "youtube", "s2", {})
        sessions = SessionManager.get_all_active_sessions()
        assert len(sessions) == 2
        # 반환된 dict 수정이 내부에 영향 없음
        sessions.pop("ch1")  # 외부에서 pop
        assert len(SessionManager.get_all_active_sessions()) == 2
    finally:
        _cleanup()


# ═══════════════════════════════════════════════════════════════════════════════
# RecorderManager — Start/Stop recording flow
# ═══════════════════════════════════════════════════════════════════════════════


class TestRecorderStartStop:
    def setup_method(self):
        _cleanup()

    @pytest.mark.asyncio
    async def test_start_record_already_recording(self):
        r = RecorderManager.get_instance("ch_test")
        r.is_recording = True
        with (
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_tg,
            patch.object(RecorderManager, "_execute_subprocess", new=AsyncMock()) as mock_exec,
        ):
            await r.start_record(["cmd"], "/tmp/out.ts", "test_ch", "manual")
        # 조기 반환: 시작 알림도, 서브프로세스 실행도 일어나지 않는다
        mock_tg.assert_not_awaited()
        mock_exec.assert_not_awaited()
        assert r.is_recording is True

    @pytest.mark.asyncio
    async def test_start_record_normal_flow(self):
        r = RecorderManager.get_instance("ch_test")
        r.session_platform = "twitch"
        with (
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_tg,
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_evt,
            patch("app.services.session_manager.SessionManager.end_session"),
            patch("app.services.recorder.unregister_process"),
            patch.object(
                RecorderManager, "_execute_subprocess", new=AsyncMock(return_value=(0, b""))
            ) as mock_exec,
            patch.object(RecorderManager, "_handle_completion", new=AsyncMock()) as mock_done,
        ):
            await r.start_record(
                ["streamlink", "--output", "/tmp/out.ts"], "/tmp/out.ts", "test_ch"
            )
        # 실제 finalize까지 돌린다: 실행 → 완료 후처리 → 시작/종료 이벤트 → 상태 초기화
        mock_exec.assert_awaited_once()
        mock_done.assert_awaited_once()
        mock_tg.assert_awaited_once()
        assert mock_evt.await_count == 2  # recording_started + recording_stopped
        assert r.is_recording is False
        assert r.process is None

    @pytest.mark.asyncio
    async def test_start_record_cancelled_error(self):
        r = RecorderManager.get_instance("ch_test")
        r.session_platform = "twitch"
        with (
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_tg,
            patch.object(
                RecorderManager, "_execute_subprocess", side_effect=asyncio.CancelledError
            ),
            patch("app.services.session_manager.SessionManager.end_session"),
            patch("app.services.recorder.unregister_process"),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        ):
            await r.start_record(["cmd"], "/tmp/out.ts", "test_ch")
        # 취소 예외도 finalize를 거쳐 상태를 정리한다
        mock_tg.assert_awaited_once()
        assert r.is_recording is False

    @pytest.mark.asyncio
    async def test_start_record_exception_flow(self):
        r = RecorderManager.get_instance("ch_test")
        r.session_platform = "twitch"
        with (
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch.object(
                RecorderManager, "_execute_subprocess", side_effect=RuntimeError("process failed")
            ),
            patch("app.services.recorder.send_error_alert", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
            patch("app.services.session_manager.SessionManager.end_session"),
            patch("app.services.recorder.unregister_process"),
            patch(
                "app.services.recorder.spawn_background_task", side_effect=lambda coro: coro.close()
            ) as mock_spawn,
        ):
            await r.start_record(["cmd"], "/tmp/out.ts", "test_ch")
        # 실행 예외는 에러 알림 태스크로 위임되고, 종료 상태도 정리된다
        mock_spawn.assert_called_once()
        assert r.is_recording is False

    @pytest.mark.asyncio
    async def test_notify_start(self):
        r = RecorderManager.get_instance("ch_test")
        r.session_platform = "twitch"
        r.channel_id = "ch_test"
        with (
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_tg,
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_evt,
        ):
            await r._notify_start("test_ch", "scheduled")
        mock_tg.assert_awaited_once()
        mock_evt.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_execute_subprocess(self, tmp_path, valid_media):
        r = RecorderManager.get_instance("ch_test")
        r.session_platform = "twitch"
        r.session_title = "Test Live"
        r.session_record_type = "scheduled"
        r.output_path = str(tmp_path / "out.ts")
        r.session_part = 1

        mock_proc = AsyncMock()
        mock_proc.communicate.return_value = (b"", b"stderr output")
        mock_proc.returncode = 0
        mock_proc.pid = 12345

        with (
            patch(
                "app.services.recorder.asyncio.create_subprocess_exec",
                new=AsyncMock(return_value=mock_proc),
            ),
            patch("app.services.recorder.register_process") as mock_reg,
        ):
            rc, stderr = await r._execute_subprocess(
                ["streamlink", "url", "--output", "/tmp/out.ts"], "test_ch"
            )
        assert rc == 0
        mock_reg.assert_called_once()
        args = mock_reg.call_args[0]
        assert args[0] == "ch_test"
        assert args[1] == 12345

    @pytest.mark.asyncio
    async def test_handle_completion_with_stderr(self):
        r = RecorderManager.get_instance("ch_test")
        r.output_path = "/tmp/out.ts"
        r.session_platform = "twitch"
        r.session_part = 2
        with (
            patch(
                "app.services.post_processing.dispatch_post_processing", new=AsyncMock()
            ) as mock_dispatch,
        ):
            await r._handle_completion(1, b"some error output", "test_ch")
        mock_dispatch.assert_awaited_once_with(
            output_path="/tmp/out.ts",
            channel_name="test_ch",
            platform="twitch",
            session_part=2,
        )

    @pytest.mark.asyncio
    async def test_handle_completion_no_stderr(self):
        r = RecorderManager.get_instance("ch_test")
        r.output_path = "/tmp/out.ts"
        r.session_platform = "twitch"
        r.session_part = 1
        with (
            patch(
                "app.services.post_processing.dispatch_post_processing", new=AsyncMock()
            ) as mock_dispatch,
        ):
            await r._handle_completion(0, b"", "test_ch")
        # stderr가 비어도 후처리 디스패치는 항상 일어난다
        mock_dispatch.assert_awaited_once_with(
            output_path="/tmp/out.ts",
            channel_name="test_ch",
            platform="twitch",
            session_part=1,
        )

    @pytest.mark.asyncio
    async def test_finalize_recording(self):
        r = RecorderManager.get_instance("ch_test")
        r.is_recording = True
        r.process = MagicMock()
        r.channel_id = "ch_test"
        with (
            patch.object(RecorderManager, "_reset_session_state") as mock_reset,
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
            patch("app.core.logger.reset_trace_id"),
        ):
            await r._finalize_recording("test_ch", "token123")
        assert r.is_recording is False
        assert r.process is None
        mock_reset.assert_called_once()

    @pytest.mark.asyncio
    async def test_stop_record_not_recording(self):
        r = RecorderManager.get_instance("ch_test")
        r.is_recording = False
        with (
            patch.object(RecorderManager, "_kill_process_tree", new=AsyncMock()) as mock_kill,
        ):
            await r.stop_record("test_ch")
        # 녹화 중이 아니면 프로세스 종료를 시도하지 않는다
        mock_kill.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_record_normal(self):
        r = RecorderManager.get_instance("ch_test")
        r.is_recording = True
        r.process = MagicMock()
        r.session_platform = "twitch"
        with (
            patch.object(RecorderManager, "_kill_process_tree", new=AsyncMock()) as mock_tree,
            patch.object(RecorderManager, "_async_safe_kill", new=AsyncMock()) as mock_safe,
        ):
            await r.stop_record("test_ch")
        # 프로세스 트리 종료 후 잔여 프로세스 최종 정리까지 수행한다
        mock_tree.assert_awaited_once()
        mock_safe.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_kill_process_tree(self):
        """정지 계약(2026-10-20 개정): SIGTERM 우선 — grace 내 종료하면 SIGKILL 없음."""
        import signal

        r = RecorderManager.get_instance("ch_test")
        mock_parent = MagicMock()
        mock_child = MagicMock()
        mock_parent.children.return_value = [mock_child]
        mock_parent.pid = 111
        r.process = mock_parent

        with (
            patch("app.services.recorder.psutil.Process", return_value=mock_parent),
            patch(
                "app.services.recorder.psutil.wait_procs",
                return_value=([mock_parent, mock_child], []),
            ),
        ):
            await r._kill_process_tree("test_ch")
        # 1단계: 부모/자식 모두 SIGTERM — 2단계 SIGKILL은 잔존 시에만
        mock_parent.send_signal.assert_called_once_with(signal.SIGTERM)
        mock_child.send_signal.assert_called_once_with(signal.SIGTERM)
        mock_parent.kill.assert_not_called()
        mock_child.kill.assert_not_called()

    @pytest.mark.asyncio
    async def test_kill_process_tree_nosuchprocess(self):
        r = RecorderManager.get_instance("ch_test")
        r.process = MagicMock()
        r.process.pid = 999

        with patch("app.services.recorder.psutil.Process", side_effect=psutil.NoSuchProcess(999)):
            await r._kill_process_tree("test_ch")  # should not raise

    @pytest.mark.asyncio
    async def test_async_safe_kill(self):
        r = RecorderManager.get_instance("ch_test")
        mock_proc = MagicMock()
        r.process = mock_proc
        await r._async_safe_kill("test_ch")
        mock_proc.kill.assert_called_once()

    def test_handle_record_error(self):
        r = RecorderManager.get_instance("ch_test")
        with (
            patch("app.services.recorder.send_error_alert", new=AsyncMock()),
            patch(
                "app.services.recorder.spawn_background_task", side_effect=lambda coro: coro.close()
            ) as mock_spawn,
        ):
            r._handle_record_error("test_ch", ValueError("test error"))
        # 에러 알림은 백그라운드 태스크로 위임된다
        mock_spawn.assert_called_once()


# ── 티켓 C — 완료 기록 회수(타임아웃·재시작) 계약 ────────────────────────────


def _write_done_record(out_dir: str, recording_id: str, bj_id: str, parts: list[str]) -> str:
    """테스트용 완료 기록 저장 — 워커의 실제 저장 함수를 사용한다."""
    from scripts.soop_browser_worker import write_done_record

    path = write_done_record(out_dir, recording_id, bj_id, parts)
    assert path is not None
    return path


class TestDoneRecordLoader:
    def test_recovery_rejects_other_request_or_outside_output(self, tmp_path):
        """다른 녹화 ID의 기록과 출력 경계 밖 파트를 담은 기록은 회수를 거부한다."""
        from app.services.recorder import load_done_record

        out_dir = str(tmp_path)
        own_parts = [os.path.join(out_dir, "soop_bj_a_20260101_000000_part1.webm")]
        _write_done_record(out_dir, "rec-mine", "bj_a", own_parts)

        assert load_done_record(out_dir, "rec-mine") is not None
        # 다른 녹화 ID 파일은 rec-mine 조회로 회수되지 않는다(파일 경로가 ID별)
        _write_done_record(out_dir, "rec-other", "bj_a", own_parts)
        assert load_done_record(out_dir, "rec-missing") is None

        # 경계 밖 파트 — parts가 출력 디렉터리 밖을 가리키면 거부
        outside = os.path.join(os.path.dirname(out_dir), "outside.webm")
        _write_done_record(out_dir, "rec-out", "bj_a", [outside])
        assert load_done_record(out_dir, "rec-out") is None

    def test_recovery_accepts_matching_record_inside_output(self, tmp_path):
        """녹화 ID가 일치하고 parts가 출력 안이면 기록을 회수한다."""
        from app.services.recorder import load_done_record

        out_dir = str(tmp_path)
        parts = [os.path.join(out_dir, "soop_bj_a_20260101_000000_part1.webm")]
        _write_done_record(out_dir, "rec-ok", "bj_a", parts)
        record = load_done_record(out_dir, "rec-ok")
        assert record is not None
        assert record["parts"] == parts
        assert record["bj_id"] == "bj_a"


class TestRecoveryHandler:
    @staticmethod
    def _make_recorder(bj_id: str = "bj_rec") -> RecorderManager:
        _cleanup()
        rec = RecorderManager.get_instance(bj_id)
        rec.session_platform = "soop"
        rec.session_channel_name = "BJ"
        return rec

    @pytest.mark.asyncio
    async def test_recovery_keeps_source_on_conversion_failure(self, tmp_path, monkeypatch):
        """변환 실패 시 원본 파트와 완료 기록을 남긴다(재회수 근거 보존)."""
        from scripts.soop_browser_worker import build_done_record_path

        out_root = str(tmp_path)
        out_dir = os.path.join(out_root, "BJ")
        os.makedirs(out_dir, exist_ok=True)
        part = os.path.join(out_dir, "soop_bj_rec_20260101_000000_part1.webm")
        with open(part, "wb") as f:
            f.write(b"webm-bytes")
        recording_id = "rec-fail"
        _write_done_record(out_dir, recording_id, "bj_rec", [part])
        rec = self._make_recorder()
        rec.session_recording_id = recording_id

        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", out_root),
            patch("app.services.recorder.convert_webm_to_mp4", return_value=None),
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        ):
            await rec._recover_soop_parts_from_record("bj_rec", "BJ")

        # 원본과 완료 기록이 남는다
        assert os.path.exists(part), "변환 실패 시 원본을 남긴다"
        assert os.path.exists(build_done_record_path(out_dir, recording_id))
        mock_alert.assert_awaited()  # 회수했지만 후처리 실패는 기존 알림 경로를 쓴다

    @pytest.mark.asyncio
    async def test_recovery_retry_does_not_replace_existing_output(self, tmp_path, monkeypatch):
        """재회수 시 이미 끝난 파트를 재처리하거나 기존 결과물을 덮어쓰지 않는다."""
        from scripts.soop_browser_worker import build_done_record_path

        out_root = str(tmp_path)
        out_dir = os.path.join(out_root, "BJ")
        os.makedirs(out_dir, exist_ok=True)
        base = os.path.join(out_dir, "soop_bj_rec_20260101_000000")
        part1, part2 = base + "_part1.webm", base + "_part2.webm"
        mp4_1 = base + "_part1.mp4"
        with open(part2, "wb") as f:
            f.write(b"webm-2")
        with open(mp4_1, "wb") as f:
            f.write(b"already-converted")
        recording_id = "rec-retry"
        _write_done_record(out_dir, recording_id, "bj_rec", [part1, part2])
        rec = self._make_recorder()
        rec.session_recording_id = recording_id

        converted_calls: list[str] = []

        def fake_convert(src):
            # 실 convert_webm_to_mp4처럼 동기 함수여야 하고 성공 시 원본을 제거한다 —
            # to_thread로 실행되며 잔여 webm 가드와 같은 계약을 흉내 낸다
            converted_calls.append(src)
            dst = os.path.splitext(src)[0] + ".mp4"
            with open(dst, "wb") as f:
                f.write(b"converted-" + os.path.basename(src).encode())
            os.remove(src)
            return dst

        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", out_root),
            patch("app.services.recorder.convert_webm_to_mp4", new=fake_convert),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_merge,
            patch("app.services.recorder.should_auto_merge", return_value=True),
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
        ):
            await rec._recover_soop_parts_from_record("bj_rec", "BJ")

        # 이미 끝난 파트1은 재처리되지 않는다 — 기존 결과물 보존
        assert converted_calls == [part2], "변환 완료된 파트는 재처리하지 않는다"
        with open(mp4_1, "rb") as f:
            assert f.read() == b"already-converted", "기존 결과물을 덮어쓰지 않는다"
        # 전 파트가 모이면 같은 병합 경로로 마무리한다
        mock_merge.assert_awaited_once()
        # 성공 처리됐으므로 완료 기록은 정리된다
        assert not os.path.exists(build_done_record_path(out_dir, recording_id))


class TestRecoveryWiring:
    async def test_timeout_does_not_claim_another_channel(self, tmp_path):
        out = tmp_path / "BJ"
        out.mkdir()
        done = _write_done_record(str(out), "rec", "other", [str(out / "part.webm")])
        rec = RecorderManager("bj")
        rec.session_recording_id = "rec"
        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", str(tmp_path)),
            patch.object(rec, "_handle_soop_parts", AsyncMock()) as handle,
        ):
            assert not await rec._recover_soop_parts_from_record("bj", "BJ")
        handle.assert_not_awaited()
        assert os.path.exists(done)

    @pytest.mark.parametrize("success", [True, False])
    async def test_redis_completion_discards_record_only_after_merge(
        self, tmp_path, success, valid_media
    ):
        parts = [str(tmp_path / f"video_part{i}.webm") for i in (1, 2)]
        for i in (1, 2):
            (tmp_path / f"video_part{i}.mp4").write_bytes(b"converted")
        done = _write_done_record(str(tmp_path), "rec-id", "bj", parts)
        rec = RecorderManager("bj")
        result = {"status": "completed", "bj_id": "bj", "recording_id": "rec-id", "parts": parts}
        with (
            patch.object(rec, "_notify_start", AsyncMock()),
            patch.object(rec, "_reset_session_state"),
            patch("app.services.recorder.broadcast_event", AsyncMock()),
            patch("app.services.recorder.await_soop_completion", AsyncMock(return_value=result)),
            patch("app.services.recorder.should_auto_merge", return_value=True),
            patch(
                "app.services.merger._concat_soop_parts", AsyncMock(return_value=success)
            ) as merge,
        ):
            await rec.run_delegated_recording("bj", "BJ", 60, recording_id="rec-id")
        merge.assert_awaited_once()
        assert os.path.exists(done) is not success

    async def test_restart_scan_does_not_claim_live_result(self, tmp_path, monkeypatch):
        from app.services.recorder import _recover_pending_done_records

        rec = RecorderManager("bj")
        rec.is_recording = True
        rec.session_recording_id = "live"
        monkeypatch.setattr(RecorderManager, "_instances", {"bj": rec})
        for rid in ("old", "live"):
            _write_done_record(str(tmp_path), rid, "bj", [str(tmp_path / f"{rid}.webm")])
        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", str(tmp_path)),
            patch.object(rec, "_handle_soop_parts", AsyncMock()) as handle,
        ):
            await _recover_pending_done_records()
        assert rec.session_recording_id == "live"
        handle.assert_awaited_once()
        assert handle.await_args.kwargs["recording_id"] == "old"

    @pytest.mark.asyncio
    async def test_timeout_recovers_matching_done_record(self, tmp_path, monkeypatch):
        """대기 시간 초과 시 일치하는 완료 기록만 회수해 같은 후처리 경로로 넘긴다."""
        _cleanup()
        out_root = os.path.join(str(tmp_path), "output")
        channel_dir = os.path.join(out_root, "BJ")
        os.makedirs(channel_dir, exist_ok=True)
        part = os.path.join(channel_dir, "soop_bj_to_20260101_000000_part1.webm")
        recording_id = "rec-timeout"
        _write_done_record(channel_dir, recording_id, "bj_to", [part])
        rec = RecorderManager.get_instance("bj_to")
        rec.session_platform = "soop"
        rec.session_recording_id = recording_id
        rec.is_recording = True

        handled: list[tuple] = []

        async def fake_handle(bj_id, channel_name, parts, recording_id=None):
            handled.append((bj_id, parts, recording_id))

        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", out_root),
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(return_value=None),  # 결과 큐 유실 — 타임아웃
            ),
            # AsyncMock은 클래스 속성 패치 시 바인딩되지 않아 self가 섞이지 않는다
            patch.object(
                RecorderManager, "_handle_soop_parts", new=AsyncMock(side_effect=fake_handle)
            ),
            patch.object(RecorderManager, "_finalize_recording", new=AsyncMock()),
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
        ):
            await rec.run_delegated_recording("bj_to", "BJ", 60.0, flag_pre_acquired=True)

        # 기록 회수로 후처리가 진행됐고 오류 알림은 나지 않았다
        assert handled == [("bj_to", [part], recording_id)]
        mock_alert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_restore_recovers_pending_done_records(self, tmp_path, monkeypatch):
        """앱 재시작 후 미처리 완료 기록을 같은 처리기 경로로 회수한다."""
        _cleanup()
        out_root = os.path.join(str(tmp_path), "output")
        channel_dir = os.path.join(out_root, "BJ")
        os.makedirs(channel_dir, exist_ok=True)
        part = os.path.join(channel_dir, "soop_bj_rs_20260101_000000_part1.webm")
        _write_done_record(channel_dir, "rec-restart", "bj_rs", [part])

        spawned: list[object] = []
        monkeypatch.setattr(
            "app.services.recorder.spawn_background_task",
            lambda coro, **kwargs: spawned.append(coro),
        )
        with (
            patch("app.services.recorder.settings.OUTPUT_DIR", out_root),
            patch("app.utils.process_state.cleanup_and_get_active_processes", return_value={}),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()) as mock_handle,
        ):
            RecorderManager.restore_active_processes()
            assert len(spawned) == 1, "재시작 회수 태스크가 백그라운드로 기동된다"
            await spawned[0]

        mock_handle.assert_awaited_once()
        args = mock_handle.await_args
        assert args.args[0] == "bj_rs"
        assert args.args[2] == [part]
        assert args.kwargs.get("recording_id") == "rec-restart"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["changed", "stopped", "expired", "persistent", "ended"])
async def test_direct_recovery_budget_and_stop(case, tmp_path, monkeypatch, valid_media):
    import asyncio
    from pathlib import Path
    from unittest.mock import AsyncMock

    from app.services import direct_recovery as dr
    from app.services.recorder import RecorderManager

    manager = RecorderManager("probe")
    assert manager.try_mark_recording()
    first = tmp_path / "first.ts"
    first.write_bytes(b"x" * 8192)
    manager.output_path = str(first)
    calls = []

    async def execute(cmd, name):
        assert not manager.try_mark_recording()
        calls.append(cmd[-1])
        Path(cmd[-1]).write_bytes(b"y" * 8192)
        return 0, b""

    async def refresh():
        if case == "ended" and calls:
            return {"status": "CLOSE", "confirmed_end": True}
        return {"status": "OPEN", "broadcast_id": "b" if case == "changed" else "a"}

    manager._execute_subprocess = execute
    manager._handle_completion = AsyncMock()
    monkeypatch.setattr(dr, "DELAYS", (0, 0, 0) if case != "stopped" else (10,))

    def merge(parts, target):
        if case == "ended":
            Path(target).write_bytes(b"merged")
            return True
        return False

    monkeypatch.setattr(dr, "merge_recovery_parts", merge)
    recovery = dr.DirectRecovery("a", refresh, None)
    manager.recovery = recovery
    if case == "expired":
        recovery.deadline = 0
    task = asyncio.create_task(recovery.finish(manager, ["tool", str(first)], "test", 0, b""))
    if case == "stopped":
        await asyncio.sleep(0)
        await manager.stop_record("test")
    await asyncio.wait_for(task, 2)
    assert len(set(calls)) == len(calls) == {"persistent": 3, "ended": 1}.get(case, 0)
    assert first.read_bytes() == b"x" * 8192
    assert manager._handle_completion.await_count == int(case in ("stopped", "expired", "ended"))
    if case == "persistent":
        assert manager.blocked_broadcast == "a"


@pytest.mark.asyncio
async def test_direct_stop_blocks_same_broadcast_and_does_not_restart(tmp_path):
    from app.services.direct_recovery import DirectRecovery
    from app.services.recorder import RecorderManager

    manager = RecorderManager("probe")
    manager.try_mark_recording()
    manager.output_path = str(tmp_path / "part.ts")
    manager.recovery = DirectRecovery("live", None, None)
    await manager.stop_record("test")
    assert manager.blocked_broadcast == "live"
    assert manager.recovery.stop.is_set()


def test_retry_uses_remaining_deadline_not_original_duration():
    from app.services.direct_recovery import DirectRecovery

    recovery = DirectRecovery("live", None, 5)
    original = ["ffmpeg", "-i", "stream", "-t", "60", "-y", "a.mp4"]
    cmd = recovery.retry_command(original, "a.mp4", "b.mp4")
    assert 0 < float(cmd[4]) <= 5 and cmd[-2:] == ["-n", "b.mp4"]
    assert original[-3:] == ["60", "-y", "a.mp4"]
    recovery.deadline = 0
    assert recovery.retry_command(original, "a.mp4", "b.mp4") is None
