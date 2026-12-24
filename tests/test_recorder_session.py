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
        assert args[2]["recording_id"] == r.recording_id
        assert args[2]["broadcast_id"] == r.session_broadcast_id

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
        mock_parent.create_time.return_value = 10
        mock_parent.cmdline.return_value = ["ffmpeg", "test.ts"]
        r.output_path = "test.ts"
        r.process_created = 10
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
    @pytest.mark.parametrize("created,output", [(20, "test.ts"), (10, "wrong.ts")])
    async def test_reused_pid_never_signalled(self, created, output):
        r = RecorderManager("reuse")
        r.try_mark_recording()
        r.output_path = "test.ts"
        r.process_created = 10
        r.process = MagicMock(pid=111)
        other = MagicMock()
        other.create_time.return_value = created
        other.cmdline.return_value = ["ffmpeg", output]
        with (
            patch("app.services.recorder.psutil.Process", return_value=other),
            patch("app.services.recorder.psutil.wait_procs", return_value=([], [])),
        ):
            await r.stop_record("reuse")
        other.send_signal.assert_not_called()
        r.process.kill.assert_not_called()
        assert r.capture_state != "stopping"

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
        mock_proc.kill.assert_not_called()
        mock_proc.wait.assert_called_once()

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


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [b"", b"HTTP 403"])
async def test_unconfirmed_end_is_not_corruption(tmp_path, monkeypatch, error):
    from app.services import direct_recovery as dr
    from app.services import recording_dashboard as dash
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(dr, "DELAYS", (0, 0, 0))
    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    path = tmp_path / "sample.mp4"
    path.write_bytes(b"recorded")
    manager = RecorderManager("demo")
    manager.try_mark_recording()
    manager.session_platform = "tiktok"
    manager.output_path = str(path)
    refresh = AsyncMock(side_effect=[{}, TimeoutError(), {}])
    recovery = manager.recovery = dr.DirectRecovery("same", refresh, None)
    await recovery.finish(manager, [str(path)], "demo", 0, error)
    assert refresh.await_count == 3
    assert recovery.status == "partial"
    assert recovery.end_reason == "end_unknown"
    assert dash.metrics(recovery)["remaining_seconds"] is None
    assert path.read_bytes() == b"recorded"


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnects,replace", [(1, False), (2, False), (1, True)])
async def test_slow_merge_does_not_hold_capture(tmp_path, monkeypatch, reconnects, replace):
    import asyncio
    import threading

    from app.services import direct_recovery as dr
    from app.services import recording_dashboard as dash
    from app.services.recorder import RecorderManager
    from scripts import media_integrity as mi

    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("app.services.recorder.unregister_process", lambda *_: None)
    monkeypatch.setattr("app.services.recorder.broadcast_event", AsyncMock())
    manager = RecorderManager("slow")
    monkeypatch.setattr(dr.settings, "REMUXER_ENABLED", True)
    assert manager.try_mark_recording()
    old = manager.recording_id
    manager.session_platform = "chzzk"
    rec = manager.recovery = dr.DirectRecovery("live", None, None)
    paths = [tmp_path / n for n in ("one.ts", "two.ts")]
    for p in paths:
        assert mi.protect(tmp_path, p, "recording")
        p.write_bytes(b"part")
    manager.output_path = str(paths[0])
    seen, resume = threading.Event(), threading.Event()

    async def attempts(owner, cmd, name, parts, error):
        rec.reconnects = reconnects
        parts.append(str(paths[1]))
        return "stopped"

    def merge(*args):
        seen.set()
        resume.wait(3)
        return False

    monkeypatch.setattr(rec, "_attempts", attempts)
    monkeypatch.setattr(dr, "merge_recovery_parts", merge)
    task = asyncio.create_task(rec.finish(manager, [], "demo", 0, b""))
    try:
        assert await asyncio.to_thread(seen.wait, 2)
        assert (tmp_path / ".integrity" / f"{old}.handoff").is_file()
        assert not manager.is_recording
        assert any(j["recording_id"] == old for j in dash.processing_jobs())
        if replace:
            paths[0].write_bytes(b"replacement")
        assert manager.try_mark_recording()
        manager.output_path = "new"
    finally:
        resume.set()
        await task
    assert manager.is_recording and manager.output_path == "new"
    assert not dash.processing_jobs()
    ticket = tmp_path / ".integrity" / f"{old}.recover"
    assert ticket.exists() == (reconnects == 1 and not replace)
    if reconnects == 1 and not replace:
        assert rec.ticket == ticket
    assert all(mi._read(tmp_path, p)["phase"] == "partial" for p in paths)


@pytest.mark.asyncio
async def test_empty_retry_before_confirmed_end(tmp_path, monkeypatch):
    from app.services import direct_recovery as dr
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(dr, "send_error_alert", AsyncMock())
    manager = RecorderManager("empty")
    manager.try_mark_recording()
    src = tmp_path / "one.ts"
    src.write_bytes(b"first")
    manager.output_path = str(src)
    manager._execute_subprocess = AsyncMock(return_value=(1, b""))
    manager._handle_completion = AsyncMock()
    rec = manager.recovery = dr.DirectRecovery("one", None, None)
    rec._check = AsyncMock(
        side_effect=[{"status": "OPEN", "broadcast_id": "one"}, {"confirmed_end": True}]
    )
    await rec.finish(manager, [str(src)], "demo", 0, b"")
    assert rec.status == "partial"
    assert rec.end_reason == "confirmed_end"
    manager._handle_completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_tiktok_last_retry_queries_end_even_after_403(tmp_path, monkeypatch):
    from app.services import direct_recovery as dr
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(dr.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(dr, "DELAYS", (0,))
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kw: True)
    manager = RecorderManager("test")
    manager.try_mark_recording()
    manager.session_platform = "tiktok"
    rec = dr.DirectRecovery("one", None, None)
    rec._check = AsyncMock(side_effect=[{"status": "OPEN", "broadcast_id": "one"}, {}])
    manager._execute_subprocess = AsyncMock(return_value=(1, b"HTTP 403"))
    first = str(tmp_path / "first.mp4")
    assert await rec._attempts(manager, [first], "test", [first], b"") == "partial"
    assert rec._check.await_count == 2
    assert rec.end_reason == "end_unknown"
