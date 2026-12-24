"""
RecorderManager (backoff, instances) + Scheduler (init, shutdown, dispatch) tests.
Run: pytest tests/test_recorder_scheduler.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.recorder import RecorderManager
from app.services.scheduler import (
    EXTRACTOR_MAP,
    YTDLP_PLATFORMS,
    _scheduled_disk_cleanup,
)
from app.services.session_manager import SessionManager


@pytest.fixture(autouse=True)
def _isolate_webm_tools(monkeypatch):
    """후처리 흐름만 검증한다. 영상 유효성 자체는 test_webm_converter에서 다룬다."""
    monkeypatch.setattr(
        "app.services.webm_converter._valid_video", lambda p: p.stat().st_size >= 1024
    )
    monkeypatch.setattr("app.services.webm_converter._probe_video_codec", lambda p: "vp9")
    monkeypatch.setattr("app.services.webm_converter.resolve_ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr("app.services.webm_converter.report_job", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.webm_converter.start_job_heartbeat", lambda *a: lambda: None)


def _cleanup():
    SessionManager._sessions.clear()
    RecorderManager._instances.clear()


# ═══════════════════════════════════════════════════════════════════════════════
# RecorderManager — Instance management
# ═══════════════════════════════════════════════════════════════════════════════


class TestRecorderInstances:
    def setup_method(self):
        _cleanup()

    def test_get_all_instances_returns_copy(self):
        RecorderManager.get_instance("ch1")
        RecorderManager.get_instance("ch2")
        instances = RecorderManager.get_all_instances()
        assert len(instances) == 2
        instances.pop("ch1")
        # Original should be unchanged
        assert len(RecorderManager.get_all_instances()) == 2

    def test_restore_active_processes_no_processes(self):
        with patch("app.utils.process_state.cleanup_and_get_active_processes", return_value={}):
            RecorderManager.restore_active_processes()
        assert len(RecorderManager.get_all_instances()) == 0

    def test_restore_active_processes_with_pid(self):
        import psutil

        current = psutil.Process()
        active = {
            "ch_test": {
                "pid": current.pid,
                "metadata": {
                    "platform": "twitch",
                    "name": "Streamer",
                    "title": "Live!",
                    "record_type": "scheduled",
                    "output_path": "/tmp/test.ts",
                    "part": 1,
                },
            }
        }
        with patch("app.utils.process_state.cleanup_and_get_active_processes", return_value=active):
            RecorderManager.restore_active_processes()
        mgr = RecorderManager.get_instance("ch_test")
        assert mgr.is_recording is True
        assert mgr.session_platform == "twitch"
        assert mgr.session_channel_name == "Streamer"
        assert mgr.session_part == 1


# ═══════════════════════════════════════════════════════════════════════════════
# Scheduler — Static data & helpers
# ═══════════════════════════════════════════════════════════════════════════════


class TestSchedulerConfig:
    def test_extractor_map_has_all_platforms(self):
        expected = {"chzzk", "twitch", "youtube", "tiktok", "kick"}
        assert set(EXTRACTOR_MAP.keys()) == expected

    def test_ytdlp_platforms(self):
        assert "youtube" in YTDLP_PLATFORMS
        assert "tiktok" in YTDLP_PLATFORMS
        assert "twitch" not in YTDLP_PLATFORMS

    @pytest.mark.asyncio
    async def test_scheduled_disk_cleanup_noop(self):
        result = {"triggered": False, "percent_used": 30.0}
        with (
            patch(
                "app.services.storage_manager.StorageManager.auto_cleanup_if_needed",
                return_value=result,
            ),
            patch("app.services.scheduler.settings") as mock_settings,
        ):
            mock_settings.STORAGE_CLEANUP_THRESHOLD = 90
            mock_settings.STORAGE_RETENTION_DAYS = 7
            await _scheduled_disk_cleanup()

    @pytest.mark.asyncio
    async def test_scheduled_disk_cleanup_triggered(self):
        result = {"triggered": True, "deleted_count": 5, "freed_mb": 1024}
        with (
            patch(
                "app.services.storage_manager.StorageManager.auto_cleanup_if_needed",
                return_value=result,
            ),
            patch("app.services.scheduler.settings") as mock_settings,
        ):
            mock_settings.STORAGE_CLEANUP_THRESHOLD = 80
            mock_settings.STORAGE_RETENTION_DAYS = 7
            await _scheduled_disk_cleanup()


class TestSchedulerLifecycle:
    def test_init_scheduler_starts_and_adds_jobs(self):
        from app.services.scheduler import init_scheduler
        from app.services.scheduler import scheduler as sched

        if sched.running:
            sched.shutdown(wait=False)
        with (
            patch.object(sched, "start") as mock_start,
            patch.object(sched, "add_job") as mock_add,
        ):
            init_scheduler()
        mock_start.assert_called_once()
        assert mock_add.call_count >= 2

    def test_shutdown_scheduler(self):
        from unittest.mock import PropertyMock

        from app.services.scheduler import _shutdown_event, shutdown_scheduler
        from app.services.scheduler import scheduler as sched

        _shutdown_event.clear()
        with (
            patch.object(type(sched), "running", new_callable=PropertyMock, return_value=True),
            patch.object(sched, "shutdown") as mock_shutdown,
        ):
            shutdown_scheduler()
        assert _shutdown_event.is_set()
        mock_shutdown.assert_called_once_with(wait=False)

    def test_shutdown_scheduler_not_running(self):
        from unittest.mock import PropertyMock

        from app.services.scheduler import _shutdown_event, shutdown_scheduler
        from app.services.scheduler import scheduler as sched

        _shutdown_event.clear()
        with patch.object(type(sched), "running", new_callable=PropertyMock, return_value=False):
            shutdown_scheduler()
        assert _shutdown_event.is_set()


class TestTriggerRecording:
    @pytest.mark.asyncio
    async def test_success_path(self):
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_test")

        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.StreamlinkCommandBuilder") as mock_builder_cls,
            patch(
                "app.services.scheduler.spawn_background_task",
                side_effect=lambda coro: coro.close(),
            ) as mock_spawn,
        ):
            mock_session = MagicMock()
            mock_session.started_at = "now"
            mock_session.part = 1
            mock_session.platform = "twitch"
            mock_session.channel_name = "test"
            mock_session.title = "Test Live"
            mock_session.category = "Gaming"
            mock_session_start.return_value = mock_session
            mock_builder = MagicMock()
            mock_builder.get_output_extension.return_value = ".ts"
            mock_builder.build_command.return_value = ["streamlink", "url", "-o", "/tmp/test.mp4"]
            mock_builder_cls.return_value = mock_builder

            result = await trigger_recording(
                "ch_test",
                "twitch",
                "TestStream",
                mock_extractor,
                mock_recorder,
                {"title": "Test", "stream_url": "https://twitch.tv/test"},
                resolution="best",
            )
        assert result is True
        mock_spawn.assert_called_once()

    @pytest.mark.asyncio
    async def test_build_cmd_returns_none(self):
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_recorder = RecorderManager.get_instance("ch_test")

        with (
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler._build_recording_cmd", new=AsyncMock(return_value=None)),
        ):
            mock_session = MagicMock()
            mock_session.started_at = "now"
            mock_session.part = 1
            mock_session_start.return_value = mock_session
            result = await trigger_recording(
                "ch_test",
                "twitch",
                "test",
                MagicMock(),
                mock_recorder,
                {"title": "Test"},
            )
        assert result is False


class TestTriggerRecordingRouting:
    """플랫폼별 녹화 러너 라우팅 (Ruling 1 — youtube만 게이트 추가, tiktok/twitch 무손대)."""

    @staticmethod
    def _mock_session():
        mock_session = MagicMock()
        mock_session.started_at = "now"
        mock_session.part = 1
        mock_session.channel_name = "test"
        mock_session.title = "Test Live"
        mock_session.category = "Gaming"
        return mock_session

    @pytest.mark.asyncio
    async def test_youtube_routes_to_fallback_runner_with_gate(self):
        """youtube는 폴백 러너 + 정지 플래그 우선 재시도 게이트로 라우팅한다 (Ruling 1 + T3 보강)."""
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = [
            "-f",
            "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]",
        ]
        mock_recorder = RecorderManager.get_instance("ch_yt")

        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.spawn_background_task"),
            # 소비부(spawn)가 목이라 코루틴이 실행되지 않음 — 호출 기록용 MagicMock
            patch.object(
                RecorderManager, "start_record_with_fallback", new=MagicMock()
            ) as mock_fallback,
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_session_start.return_value.platform = "youtube"
            result = await trigger_recording(
                "ch_yt",
                "youtube",
                "YTCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://youtube.com/watch?v=abc"},
                resolution="best",
            )
        assert result is True
        mock_fallback.assert_called_once()
        # 게이트 래퍼(정지 플래그 클로저)가 전달됐는지 동작으로 검증 (T3 보강):
        # 플래그 설정 시 403 stderr에도 False, 해제 시 기존 판정으로 True.
        gate = mock_fallback.call_args.kwargs.get("should_continue")
        assert callable(gate)
        mock_recorder._stop_requested = True
        assert gate(-9, b"ERROR: HTTP ERROR 403: Forbidden") is False
        mock_recorder._stop_requested = False
        assert gate(1, b"ERROR: HTTP ERROR 403: Forbidden") is True
        mock_single.assert_not_called()

    @pytest.mark.asyncio
    async def test_youtube_single_attempt_also_uses_fallback_runner(self):
        """youtube 단일 시도도 같은 러너 경로로 균일화한다 (Ruling 1).

        어템프트 수와 무관하게 폴백 러너가 4KB 검증·찌꺼기 정리·게이트를 담당한다.
        """
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_yt1")

        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.spawn_background_task") as mock_spawn,
            # 소비부(spawn)가 목이라 코루틴이 실행되지 않음 — 호출 기록용 MagicMock
            patch.object(
                RecorderManager, "start_record_with_fallback", new=MagicMock()
            ) as mock_fallback,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_session_start.return_value.platform = "youtube"
            result = await trigger_recording(
                "ch_yt1",
                "youtube",
                "YTCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://youtube.com/watch?v=abc"},
                resolution="best",
            )
        assert result is True
        assert mock_spawn.call_count >= 1
        mock_fallback.assert_called_once()

    @pytest.mark.asyncio
    async def test_tiktok_flv_routes_to_fallback_runner_without_gate(self):
        """tiktok FLV 후보는 게이트 없는 폴백 러너 — 현행 시맨틱 보존 (Ruling 1)."""
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_flv_stream_urls = AsyncMock(
            return_value=["https://flv.example.com/live"]
        )
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_tk1")

        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.spawn_background_task"),
            # 소비부(spawn)가 목이라 코루틴이 실행되지 않음 — 호출 기록용 MagicMock
            patch.object(
                RecorderManager, "start_record_with_fallback", new=MagicMock()
            ) as mock_fallback,
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_session_start.return_value.platform = "tiktok"
            result = await trigger_recording(
                "ch_tk1",
                "tiktok",
                "TKCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://www.tiktok.com/@ch_tk1/live"},
                resolution="best",
            )
        assert result is True
        mock_fallback.assert_called_once()
        # FLV 시맨틱: 게이트 미전달(should_continue=None 기본 동작)
        assert mock_fallback.call_args.kwargs.get("should_continue") is None
        mock_single.assert_not_called()

    @pytest.mark.asyncio
    async def test_tiktok_demotion_keeps_current_fallback_runner(self):
        """tiktok FLV 후보 없음 → yt-dlp 강등은 현행 폴백 러너 유지 (Ruling 1).

        현행 시맨틱(L162 주석): FLV 플랫폼은 후보 수와 무관하게 폴백 러너 —
        강등된 단일 yt-dlp 후보도 4KB 검증·찌꺼기 정리를 받는다.
        """
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_flv_stream_urls = AsyncMock(return_value=[])
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_tk2")

        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.spawn_background_task"),
            # 소비부(spawn)가 목이라 코루틴이 실행되지 않음 — 호출 기록용 MagicMock
            patch.object(
                RecorderManager, "start_record_with_fallback", new=MagicMock()
            ) as mock_fallback,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_session_start.return_value.platform = "tiktok"
            result = await trigger_recording(
                "ch_tk2",
                "tiktok",
                "TKCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://www.tiktok.com/@ch_tk2/live"},
                resolution="best",
            )
        assert result is True
        mock_fallback.assert_called_once()
        # 강등 경로는 단일 yt-dlp 후보 + 게이트 없음(현행 유지)
        cmds = mock_fallback.call_args.args[0]
        assert len(cmds) == 1
        assert mock_fallback.call_args.kwargs.get("should_continue") is None

    @pytest.mark.asyncio
    async def test_build_recording_cmd_youtube_returns_attempt_list(self):
        """_build_recording_cmd: youtube는 멀티어템프트(최대 3회) 목록을 반환한다 (Ruling 1)."""
        from app.services.scheduler import _build_recording_cmd

        _cleanup()
        recorder = RecorderManager.get_instance("ch_yt2")
        extractor = MagicMock()
        extractor.get_streamlink_args.return_value = [
            "-f",
            "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]",
        ]
        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.generate_filename", return_value="yt.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/yt.mp4"),
        ):
            cmds, output_path = await _build_recording_cmd(
                "youtube",
                "ch_yt2",
                "YTCast",
                {"stream_url": "https://youtube.com/watch?v=abc"},
                "best",
                extractor,
                recorder,
            )
        assert output_path == "/tmp/yt.mp4"
        # 반환 타입 불변: tuple[list[list[str]], str] — 최대 3개 어템프트
        assert isinstance(cmds, list) and len(cmds) <= 3
        assert all(isinstance(cmd, list) for cmd in cmds)
        # 시도 1은 muxed-first, 시도 3은 mweb 클라이언트
        assert "-f" in cmds[0]
        assert any("player_client=mweb" in " ".join(cmd) for cmd in cmds)

    @pytest.mark.asyncio
    async def test_build_recording_cmd_tiktok_demotion_single_cmd(self):
        """_build_recording_cmd: tiktok 강등은 단일 커맨드 그대로 (Ruling 1 — 무손대)."""
        from app.services.scheduler import _build_recording_cmd

        _cleanup()
        recorder = RecorderManager.get_instance("ch_tk3")
        extractor = MagicMock()
        extractor.get_flv_stream_urls = AsyncMock(return_value=[])
        extractor.get_streamlink_args.return_value = []
        with (
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.generate_filename", return_value="tk.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/tk.mp4"),
        ):
            cmds, output_path = await _build_recording_cmd(
                "tiktok",
                "ch_tk3",
                "TKCast",
                {"stream_url": "https://www.tiktok.com/@ch_tk3/live"},
                "best",
                extractor,
                recorder,
            )
        assert output_path == "/tmp/tk.mp4"
        # 강등 경로: 단일 yt-dlp 커맨드 — 멀티어템프트 미적용
        assert len(cmds) == 1
        assert not any("player_client=mweb" in " ".join(cmd) for cmd in cmds)


class TestCheckAllChannels:
    @pytest.mark.asyncio
    async def test_shutdown_event_skips(self):
        from app.services.scheduler import _shutdown_event, check_all_channels

        _shutdown_event.set()
        await check_all_channels()

    @pytest.mark.asyncio
    async def test_no_active_channels(self):
        from app.services.scheduler import _shutdown_event, check_all_channels

        _shutdown_event.clear()
        with patch("app.services.scheduler.get_all_channels", return_value=[]):
            await check_all_channels()


class TestHandleOfflineChannel:
    @pytest.mark.asyncio
    async def test_recording_still_active(self):
        from app.services.scheduler import _handle_offline_channel

        _cleanup()
        recorder = RecorderManager.get_instance("ch_test")
        recorder.is_recording = True
        await _handle_offline_channel("ch_test", "test", recorder)

    @pytest.mark.asyncio
    async def test_no_session_found(self):
        from app.services.scheduler import _handle_offline_channel

        _cleanup()
        recorder = RecorderManager.get_instance("ch_test")
        recorder.is_recording = False
        with patch("app.services.scheduler.SessionManager.get_session", return_value=None):
            await _handle_offline_channel("ch_test", "test", recorder)


@pytest.mark.asyncio
async def test_exhausted_broadcast_not_scheduled_again(monkeypatch):
    from app.services import scheduler

    manager = RecorderManager("gate")
    manager.blocked_broadcast = "live-1"
    monkeypatch.setattr(scheduler.StorageManager, "check_disk_before_recording", lambda **kw: True)
    assert not await scheduler.trigger_recording(
        "gate", "chzzk", "gate", None, manager, {"broadcast_id": "live-1"}
    )
    assert not manager.is_recording


@pytest.mark.asyncio
async def test_dashboard_recovery_owns_channel_until_manual_stop(tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path

    from app.api.recordings import stop_recording_manual
    from app.services import direct_recovery, scheduler

    manager = RecorderManager.get_instance("retryprobe")
    monkeypatch.setattr(direct_recovery.settings, "OUTPUT_DIR", str(tmp_path))
    tasks = []
    waiting = asyncio.Event()
    paths = []
    meta = {"broadcast_id": "live", "status": "OPEN"}
    extractor = MagicMock()
    extractor.get_metadata = AsyncMock(return_value=meta)
    first = str(tmp_path / "first.ts")

    async def execute(cmd, name):
        paths.append(cmd[-1])
        Path(cmd[-1]).write_bytes(b"x" * 8192)
        if len(paths) == 2:
            waiting.set()
        return 0, b""

    monkeypatch.setattr(manager, "_execute_subprocess", execute)
    monkeypatch.setattr(manager, "_notify_start", AsyncMock())
    monkeypatch.setattr(manager, "_handle_completion", AsyncMock())
    monkeypatch.setattr(direct_recovery, "DELAYS", (0, 20, 20))
    monkeypatch.setattr(
        scheduler, "_build_recording_cmd", AsyncMock(return_value=([["tool", first]], first))
    )
    monkeypatch.setattr(
        scheduler, "spawn_background_task", lambda coro: tasks.append(asyncio.create_task(coro))
    )
    monkeypatch.setattr(scheduler.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(
        scheduler.SessionManager,
        "start_session",
        MagicMock(return_value=MagicMock(platform="twitch")),
    )
    monkeypatch.setattr(scheduler.SessionManager, "end_session", MagicMock())
    assert await scheduler.trigger_recording(
        "retryprobe", "twitch", "test", extractor, manager, meta
    )
    await asyncio.wait_for(waiting.wait(), 2)
    assert not manager.try_mark_recording()
    assert (await stop_recording_manual("retryprobe", manager.recording_id))[
        "status"
    ] == "stop_requested"
    await asyncio.wait_for(tasks[0], 3)
    assert len(set(paths)) == 2 and all(Path(p).exists() for p in paths)
    assert not manager.is_recording and manager.recovery is None
    manager._handle_completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_user_restart_of_blocked_registered_channel(monkeypatch, tmp_path):
    from app.api.recordings import _execute_recording
    from app.services import scheduler

    manager = RecorderManager("restart")
    manager.blocked_broadcast = "current"
    extractor = MagicMock()
    extractor.is_live = AsyncMock(return_value=True)
    extractor.get_metadata = AsyncMock(return_value={"broadcast_id": "current"})
    path = str(tmp_path / "new.ts")
    monkeypatch.setattr(scheduler.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(
        scheduler.SessionManager,
        "start_session",
        MagicMock(return_value=MagicMock(platform="twitch")),
    )
    monkeypatch.setattr(
        scheduler, "_build_recording_cmd", AsyncMock(return_value=([["tool", path]], path))
    )
    monkeypatch.setattr(scheduler, "spawn_background_task", lambda coro: coro.close())
    result = await _execute_recording(
        "restart", "twitch", "channel", "best", "scheduled", extractor, manager
    )
    assert result["code"] == "started" and manager.is_recording
    assert manager.session_record_type == "scheduled"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["kick", "tiktok"])
async def test_confirmed_offline_not_lookup_failure(platform, monkeypatch):
    from app.services.scheduler import EXTRACTOR_MAP

    extractor = EXTRACTOR_MAP[platform]("testuser")
    method, ended, unknown = {
        "kick": ("_fetch_via_curl_cffi", {"livestream": None}, None),
        "tiktok": ("_api_live_user_room", False, None),
    }[platform]
    monkeypatch.setattr(extractor, method, AsyncMock(side_effect=[ended, unknown]))
    assert (await extractor.recovery_metadata())["confirmed_end"]
    assert not (await extractor.recovery_metadata()).get("confirmed_end")
