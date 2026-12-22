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
    _dispatch_soop_concat,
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
        expected = {"chzzk", "twitch", "soop", "youtube", "tiktok", "instagram", "kick"}
        assert set(EXTRACTOR_MAP.keys()) == expected

    def test_ytdlp_platforms(self):
        assert "youtube" in YTDLP_PLATFORMS
        assert "tiktok" in YTDLP_PLATFORMS
        assert "twitch" not in YTDLP_PLATFORMS

    def test_dispatch_soop_concat_no_error(self):
        mock_session = MagicMock()
        mock_session.channel_name = "test_bj"
        mock_session.started_at.__format__ = lambda _, __: "250717_1200"
        mock_session.platform = "soop"
        with (
            patch("app.worker.tasks.process_soop_concat_celery_task") as mock_task,
            patch("app.services.scheduler.settings.OUTPUT_DIR", "/tmp"),
        ):
            _dispatch_soop_concat(mock_session)
            mock_task.apply_async.assert_called_once()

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
    async def test_soop_platform_dispatches_concat(self):
        from app.services.scheduler import _handle_offline_channel

        _cleanup()
        recorder = RecorderManager.get_instance("ch_test")
        recorder.is_recording = False
        mock_session = MagicMock()
        mock_session.platform = "soop"
        mock_session.part = 2
        with (
            patch("app.services.scheduler.SessionManager.get_session", return_value=mock_session),
            patch("app.services.scheduler.SessionManager.end_session"),
            patch("app.services.scheduler._dispatch_soop_concat") as mock_concat,
        ):
            await _handle_offline_channel("ch_test", "test", recorder)
        mock_concat.assert_called_once_with(mock_session)


class TestDispatchSoopConcat:
    def test_celery_success(self):
        from app.services.scheduler import _dispatch_soop_concat

        mock_session = MagicMock()
        mock_session.channel_name = "test_bj"
        mock_session.started_at.strftime.return_value = "250717_1200"
        mock_session.platform = "soop"
        with (
            patch("app.worker.tasks.process_soop_concat_celery_task") as mock_task,
            patch("app.services.scheduler.settings.OUTPUT_DIR", "/tmp"),
        ):
            _dispatch_soop_concat(mock_session)
        mock_task.apply_async.assert_called_once()

    def test_celery_fallback_to_local(self):
        from app.services.scheduler import _dispatch_soop_concat

        mock_session = MagicMock()
        mock_session.channel_name = "test_bj"
        mock_session.started_at.strftime.return_value = "250717_1200"
        mock_session.platform = "soop"
        with (
            patch("app.worker.tasks.process_soop_concat_celery_task") as mock_task,
            patch("app.services.scheduler.settings.OUTPUT_DIR", "/tmp"),
            patch("app.services.merger.process_soop_concat", new=AsyncMock()) as mock_local,
            patch(
                "app.services.scheduler.spawn_background_task",
                side_effect=lambda coro: coro.close(),
            ),
        ):
            mock_task.apply_async.side_effect = RuntimeError("Celery down")
            _dispatch_soop_concat(mock_session)
        mock_local.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════════
# SOOP 브라우저 워커 Redis 디스패치 라우팅 (Task 6 — Ruling T6-1/2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestSoopWorkerDispatchRouting:
    """(b) dispatch 성공 → 위임 러너 / (c) 실패 → 기존 streamlink 폴백 / (d) 비-SOOP 불변."""

    @staticmethod
    def _mock_session(platform: str = "soop"):
        mock_session = MagicMock()
        mock_session.started_at = "now"
        mock_session.part = 1
        mock_session.platform = platform
        mock_session.channel_name = "test"
        mock_session.title = "Test Live"
        mock_session.category = "Gaming"
        return mock_session

    @pytest.mark.asyncio
    async def test_soop_dispatch_success_routes_to_delegated_runner(self):
        """(b) dispatch 성공 → 위임 러너 spawn + 커맨드 조립/streamlink 미호출 (Ruling 2)."""
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_soop1")

        with (
            patch(
                "app.services.scheduler.declare_soop_request_pending",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.await_soop_acceptance",
                new=AsyncMock(return_value="accepted"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler._build_recording_cmd", new=AsyncMock()) as mock_build,
            patch("app.services.scheduler.spawn_background_task") as mock_spawn,
            # 소비부(spawn)가 목이라 코루틴이 실행되지 않음 — 호출 기록용 MagicMock
            patch.object(
                RecorderManager, "run_delegated_recording", new=MagicMock()
            ) as mock_delegated,
        ):
            mock_session_start.return_value = self._mock_session()
            result = await trigger_recording(
                "ch_soop1",
                "soop",
                "SoopCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://play.sooplive.co.kr/ch_soop1"},
                resolution="best",
                duration_seconds=1800,
            )
        assert result is True
        # 성공 시 커맨드 조립 자체가 불필요하다 (Ruling 2 — 조립 앞에서 시도)
        mock_build.assert_not_called()
        mock_delegated.assert_called_once()
        mock_spawn.assert_called_once()
        # 위임 러너 인자: bj_id, 채널명, 발행한 duration, 플래그는 선점 상태 그대로 인계
        assert mock_delegated.call_args.args[0] == "ch_soop1"
        assert mock_delegated.call_args.args[1] == "SoopCast"
        assert mock_delegated.call_args.args[2] == 1800
        assert mock_delegated.call_args.kwargs.get("flag_pre_acquired") is True

    @pytest.mark.asyncio
    async def test_soop_open_ended_dispatch_uses_default_cap(self):
        """duration 미지정(방송 종료까지) 녹화는 24시간 상한으로 발행한다.

        워커 메시지 스키마는 duration_seconds가 필수이고, 워커는 비디오 ended
        감지로 방송 종료 시 상한 전에 자동 종료된다 — 상한은 안전망이다.
        """
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_soop2")

        with (
            patch(
                "app.services.scheduler.declare_soop_request_pending",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=True),
            ) as mock_dispatch,
            patch(
                "app.services.scheduler.await_soop_acceptance",
                new=AsyncMock(return_value="accepted"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.spawn_background_task"),
            patch.object(RecorderManager, "run_delegated_recording", new=MagicMock()),
            patch("app.services.scheduler.settings.OUTPUT_DIR", "/app/output"),
        ):
            mock_session_start.return_value = self._mock_session()
            result = await trigger_recording(
                "ch_soop2",
                "soop",
                "SoopCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://play.sooplive.co.kr/ch_soop2"},
                resolution="best",
            )
        assert result is True
        # 발행 인자: 앱의 출력 경로 문자열을 그대로 (스트리머 디렉터리 — Ruling 3)
        args = mock_dispatch.call_args.args
        assert args[0] == "ch_soop2"
        assert args[1] == os.path.join("/app/output", "SoopCast")
        # duration 상한 = 24시간
        assert args[2] == 24 * 60 * 60

    @pytest.mark.asyncio
    async def test_soop_dispatch_failure_falls_back_to_streamlink(self):
        """(c) dispatch 실패 → 기존 streamlink 커맨드 경로 100% 그대로 (Ruling 1)."""
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_soop3")

        with (
            patch(
                "app.services.scheduler.declare_soop_request_pending",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.StreamlinkCommandBuilder") as mock_builder_cls,
            patch("app.services.scheduler.spawn_background_task") as mock_spawn,
            patch.object(
                RecorderManager, "run_delegated_recording", new=MagicMock()
            ) as mock_delegated,
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_builder = MagicMock()
            mock_builder.get_output_extension.return_value = ".ts"
            mock_builder.build_command.return_value = ["streamlink", "url", "-o", "/tmp/test.mp4"]
            mock_builder_cls.return_value = mock_builder

            result = await trigger_recording(
                "ch_soop3",
                "soop",
                "SoopCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://play.sooplive.co.kr/ch_soop3"},
                resolution="best",
            )
        assert result is True
        mock_delegated.assert_not_called()
        # 폴백: 기존 단일 커맨드 러너로 spawn
        mock_single.assert_called_once()
        mock_spawn.assert_called_once()

    @pytest.mark.asyncio
    async def test_non_soop_platform_skips_dispatch(self):
        """(d) 비-SOOP 플랫폼은 dispatch를 시도하지 않는다 (기존 라우팅 불변)."""
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_tw1")

        with (
            # dispatch가 성공을 반환해도 twitch는 절대 워커 경로로 가지 않는다
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=True),
            ) as mock_dispatch,
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.StreamlinkCommandBuilder") as mock_builder_cls,
            patch("app.services.scheduler.spawn_background_task"),
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session(platform="twitch")
            mock_builder = MagicMock()
            mock_builder.get_output_extension.return_value = ".ts"
            mock_builder.build_command.return_value = ["streamlink", "url", "-o", "/tmp/test.mp4"]
            mock_builder_cls.return_value = mock_builder

            result = await trigger_recording(
                "ch_tw1",
                "twitch",
                "TwitchCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://twitch.tv/ch_tw1"},
                resolution="best",
            )
        assert result is True
        mock_dispatch.assert_not_awaited()
        mock_single.assert_called_once()

    @pytest.mark.asyncio
    async def test_worker_absent_falls_back_after_verified_cancellation(self):
        """(B2) 미수락 상태로 수락 제한이 지나 취소가 확인되면 기존 녹화 경로가 정확히 1번 시작된다.

        큐 등록과 수락 확인은 성공했지만 워커가 인수하지 않아(await_soop_acceptance
        → 'cancelled' — 제한 경과 후 원자 취소 성공) 확정 취소다. 이때 위임 러너가
        아니라 기존 streamlink 경로가 한 번만 기동되어야 한다.
        """
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_soop_b2a")

        with (
            patch(
                "app.services.scheduler.declare_soop_request_pending",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.await_soop_acceptance",
                new=AsyncMock(return_value="cancelled"),
            ) as mock_acceptance,
            patch(
                "app.services.scheduler.resolve_display_quality",
                new=AsyncMock(return_value="1080p"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler.generate_filename", return_value="test.mp4"),
            patch("app.services.scheduler.build_output_path", return_value="/tmp/test.mp4"),
            patch("app.services.scheduler.StreamlinkCommandBuilder") as mock_builder_cls,
            patch("app.services.scheduler.spawn_background_task") as mock_spawn,
            patch.object(
                RecorderManager, "run_delegated_recording", new=MagicMock()
            ) as mock_delegated,
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session()
            mock_builder = MagicMock()
            mock_builder.get_output_extension.return_value = ".ts"
            mock_builder.build_command.return_value = ["streamlink", "url", "-o", "/tmp/test.mp4"]
            mock_builder_cls.return_value = mock_builder

            result = await trigger_recording(
                "ch_soop_b2a",
                "soop",
                "SoopCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://play.sooplive.co.kr/ch_soop_b2a"},
                resolution="best",
            )
        assert result is True
        # 취소는 수락 확인(제한 경과 → 원자 취소)을 거쳐 확정된다
        mock_acceptance.assert_awaited_once()
        mock_delegated.assert_not_called()
        # 기존 녹화 경로가 정확히 한 번 시작된다
        mock_single.assert_called_once()
        mock_spawn.assert_called_once()

    @pytest.mark.asyncio
    async def test_uncertain_ownership_does_not_start_second_recorder(self):
        """(B2) Redis 응답 유실로 소유권을 확정할 수 없으면 두 번째 녹화를 시작하지 않는다.

        'uncertain'은 폴백 금지 신호다 — 위임 대기를 유지해 결과 회수 기회를
        살린다. 재확인 경로(accepted → 위임, cancelled → 폴백)의 판정은
        dispatcher 단위 테스트(test_cancel_uncertainty_rechecks_state)가 고정한다.
        """
        from app.services.scheduler import trigger_recording

        _cleanup()
        mock_extractor = MagicMock()
        mock_extractor.get_streamlink_args.return_value = []
        mock_recorder = RecorderManager.get_instance("ch_soop_b2b")

        with (
            patch(
                "app.services.scheduler.declare_soop_request_pending",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.dispatch_soop_recording",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "app.services.scheduler.await_soop_acceptance",
                new=AsyncMock(return_value="uncertain"),
            ),
            patch("app.services.scheduler.SessionManager.start_session") as mock_session_start,
            patch("app.services.scheduler._build_recording_cmd", new=AsyncMock()) as mock_build,
            patch("app.services.scheduler.spawn_background_task") as mock_spawn,
            patch.object(
                RecorderManager, "run_delegated_recording", new=MagicMock()
            ) as mock_delegated,
            patch.object(RecorderManager, "start_record", new=MagicMock()) as mock_single,
        ):
            mock_session_start.return_value = self._mock_session()
            result = await trigger_recording(
                "ch_soop_b2b",
                "soop",
                "SoopCast",
                mock_extractor,
                mock_recorder,
                {"title": "Live", "stream_url": "https://play.sooplive.co.kr/ch_soop_b2b"},
                resolution="best",
            )
        assert result is True
        # 두 번째 녹화(폴백)를 시작하지 않는다 — 커맨드 조립 자체가 없다
        mock_build.assert_not_called()
        mock_single.assert_not_called()
        # 위임 대기를 유지한다
        mock_delegated.assert_called_once()
        mock_spawn.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════════
# 위임 녹화 러너 — start_record 세션 수명 미러링 (Task 6 — Ruling T6-1, 5e/f/g)
# ═══════════════════════════════════════════════════════════════════════════════


class TestDelegatedRecordingRunner:
    """(e) completed → seam + 세션 종료 / (f) error → 알림 + 종료 / (g) 타임아웃 → 알림 + 종료."""

    @staticmethod
    def _make_recorder(channel_id: str = "bj_run") -> RecorderManager:
        _cleanup()
        rec = RecorderManager.get_instance(channel_id)
        rec.session_platform = "soop"
        rec.session_channel_name = "BJ"
        return rec

    @staticmethod
    def _completed_result(bj_id: str = "bj_run") -> dict:
        return {
            "status": "completed",
            "bj_id": bj_id,
            "parts": [f"/app/output/BJ/soop_{bj_id}_20260101_000000_part1.webm"],
        }

    @pytest.mark.asyncio
    async def test_completed_calls_seam_and_ends_session(self):
        """(e) completed → _handle_soop_parts seam 호출 + 세션 종료."""
        rec = self._make_recorder()
        result = self._completed_result()

        with (
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(return_value=result),
            ),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()) as mock_seam,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_broadcast,
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 1800, flag_pre_acquired=True)

        mock_seam.assert_called_once_with("bj_run", "BJ", result["parts"], recording_id=None)
        mock_alert.assert_not_called()
        # 세션 종료: 플래그 반납 + recording_stopped 브로드캐스트
        assert rec.is_recording is False
        mock_broadcast.assert_any_await("recording_stopped", {"id": "bj_run", "name": "BJ"})

    @pytest.mark.asyncio
    async def test_error_result_sends_alert_and_ends_session(self):
        """(f) error 결과 → 에러 알림 + 세션 종료 (워커 크래시에도 앱 회복 — RF#2)."""
        rec = self._make_recorder()
        error_result = {"status": "error", "bj_id": "bj_run", "reason": "timeout"}

        with (
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(return_value=error_result),
            ),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()) as mock_seam,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_broadcast,
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 1800, flag_pre_acquired=True)

        mock_seam.assert_not_called()
        mock_alert.assert_called_once()
        # 알림 내용에 워커 reason이 실린다
        assert "timeout" in mock_alert.call_args.args[2]
        assert rec.is_recording is False
        mock_broadcast.assert_any_await("recording_stopped", {"id": "bj_run", "name": "BJ"})

    @pytest.mark.asyncio
    async def test_timeout_waits_duration_plus_buffer_then_alerts(self):
        """(g) 타임아웃(duration+300) → 에러 알림 + 세션 종료 (세션 영구 유지 금지)."""
        rec = self._make_recorder()
        awaiter = AsyncMock(return_value=None)

        with (
            patch("app.services.recorder.await_soop_completion", new=awaiter),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()) as mock_seam,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_broadcast,
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 1800, flag_pre_acquired=True)

        # 폴링 파라미터: 15초 간격, 최대 대기 = duration + 300초 버퍼 (Ruling 1)
        assert awaiter.call_args.kwargs.get("poll_seconds") == 15
        assert awaiter.call_args.kwargs.get("max_wait_seconds") == 1800 + 300
        assert awaiter.call_args.args == ("bj_run",)
        mock_seam.assert_not_called()
        mock_alert.assert_called_once()
        assert rec.is_recording is False
        mock_broadcast.assert_any_await("recording_stopped", {"id": "bj_run", "name": "BJ"})

    @pytest.mark.asyncio
    async def test_acquires_flag_when_not_pre_acquired(self):
        """플래그 미선점 시 러너가 스스로 선점한다 — 결과 대기 중 is_recording=True 관측."""
        rec = self._make_recorder()
        observed: list[bool] = []

        async def snitch_awaiter(bj_id: str, **kwargs):
            observed.append(rec.is_recording)
            return self._completed_result(bj_id)

        with (
            patch("app.services.recorder.await_soop_completion", new=snitch_awaiter),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()),
            patch("app.services.recorder.send_error_alert", new=AsyncMock()),
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        ):
            # flag_pre_acquired 기본값 False — 러너 내부에서 try_mark_recording
            await rec.run_delegated_recording("bj_run", "BJ", 1800)

        assert observed == [True]
        assert rec.is_recording is False

    @pytest.mark.asyncio
    async def test_already_recording_returns_without_touching_session(self):
        """플래그 선점 실패 시 조기 반환 — 다른 태스크 소유의 세션/플래그를 건드리지 않는다."""
        rec = self._make_recorder()
        rec.is_recording = True

        with (
            patch("app.services.recorder.await_soop_completion", new=AsyncMock()) as mock_wait,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
            patch("app.services.recorder.broadcast_event", new=AsyncMock()) as mock_broadcast,
        ):
            # flag_pre_acquired 기본값 False — 선점 시도 → 거부 → 조기 반환
            await rec.run_delegated_recording("bj_run", "BJ", 1800)

        mock_wait.assert_not_called()
        mock_msg.assert_not_called()
        mock_broadcast.assert_not_called()
        # 플래그는 다른 소유자의 것 — 유지된다
        assert rec.is_recording is True

    @pytest.mark.asyncio
    async def test_consecutive_failures_alert_once_per_streak(self):
        """P1: 같은 BJ의 연속 위임 실패 → 알림은 streak당 1회 (재시도 자체는 계속)."""
        rec = self._make_recorder()
        error_result = {"status": "error", "bj_id": "bj_run", "reason": "video_unavailable"}

        with (
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(return_value=error_result),
            ),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()),
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)

        mock_alert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_offline_transition_resets_failure_streak(self):
        """P1: 방송 종료(오프라인 전이)는 streak 초기화 — 새 방송의 첫 실패는 다시 알림."""
        from app.services.scheduler import _handle_offline_channel
        from app.utils.alert_suppressor import soop_failure_gate

        rec = self._make_recorder()
        error_result = {"status": "error", "bj_id": "bj_run", "reason": "x"}
        alerts: list[str] = []

        async def fake_alert(name, ctx, msg):
            alerts.append(name)

        with (
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(return_value=error_result),
            ),
            patch.object(RecorderManager, "_handle_soop_parts", new=AsyncMock()),
            patch("app.services.recorder.send_error_alert", new=fake_alert),
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
            patch("app.services.scheduler.SessionManager.get_session", return_value=None),
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            assert len(alerts) == 1, "첫 실패는 알림"
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            assert len(alerts) == 1, "같은 streak의 두 번째 실패는 억제"
            # 폴러가 오프라인을 감지해 호출하는 지점 — 세션 없어도 streak 초기화는 실행돼야 함
            await _handle_offline_channel("bj_run", "BJ", rec)
            assert "bj_run" not in soop_failure_gate._failing, "오프라인 전이가 streak 초기화"
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
        assert len(alerts) == 2, "새 방송(초기화 후)의 첫 실패는 다시 알림"

    @pytest.mark.asyncio
    async def test_successful_recording_resets_failure_streak(self, tmp_path, valid_media):
        """P1: 녹화 성공(변환·병합 완료)은 streak 초기화 — 다음 실패는 다시 알림."""
        from pathlib import Path

        rec = self._make_recorder()
        base = "soop_bj_run_20261016"
        part = tmp_path / f"{base}_part1.webm"
        part.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        error_result = {"status": "error", "bj_id": "bj_run", "reason": "x"}
        completed = {"status": "completed", "bj_id": "bj_run", "parts": [str(part)]}
        alerts: list[str] = []

        async def fake_alert(name, ctx, msg):
            alerts.append(name)

        async def fake_ffmpeg_ok(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"\x00" * 2048)
            return 0, b""

        with (
            patch(
                "app.services.recorder.await_soop_completion",
                new=AsyncMock(side_effect=[error_result, completed, error_result]),
            ),
            patch("app.services.webm_converter._run_ffmpeg_async", new=fake_ffmpeg_ok),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=fake_alert),
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()),
            patch("app.services.recorder.broadcast_event", new=AsyncMock()),
        ):
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            assert len(alerts) == 1, "첫 실패는 알림"
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
            mock_concat.assert_awaited_once(), "성공 leg은 변환·병합까지 완주"
            await rec.run_delegated_recording("bj_run", "BJ", 60, flag_pre_acquired=True)
        assert len(alerts) == 2, "녹화 성공 후 다음 실패는 다시 알림 (streak 초기화)"


# ═══════════════════════════════════════════════════════════════════════════════
# _handle_soop_parts seam 확장 — WebM→MP4 변환 + 자동 병합 연결 (Task 7 — Ruling T7-1/T7-4)
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.usefixtures("valid_media")
class TestHandleSoopParts:
    """seam 본체 직접 테스트 (T6의 seam mock을 대체 — Ruling T7-4).

    변환 성공+병합 발동 / auto_merge=false 스킵+안내 / 전멸 error_alert /
    병합 예외 error_alert / 파트 0개 error_alert.
    """

    @staticmethod
    def _make_recorder(channel_id: str = "bj_parts") -> RecorderManager:
        _cleanup()
        rec = RecorderManager.get_instance(channel_id)
        rec.session_platform = "soop"
        rec.session_channel_name = "BJ"
        return rec

    @staticmethod
    def _write_webm_part(tmp_path, base: str, number: int):
        part = tmp_path / f"{base}_part{number}.webm"
        part.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        return part

    @staticmethod
    def _fake_ffmpeg_ok():
        """성공 시 cmd의 출력 경로에 mp4를 생성하는 ffmpeg 경계 mock (Ruling T7-3)."""

        async def fake_run(cmd, **kw):
            with open(cmd[-1], "wb") as f:
                f.write(b"\x00" * 2048)
            return 0, b""

        return fake_run

    @pytest.mark.asyncio
    async def test_converts_parts_and_invokes_auto_merge(self, tmp_path):
        """변환 성공 → mp4 파트 생성 + process_soop_concat 실인자 자동 병합 (선택지 A)."""
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)
        webm2 = self._write_webm_part(tmp_path, base, 2)

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=self._fake_ffmpeg_ok()),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1), str(webm2)])

        # 변환 성공: 원본 webm 삭제 + mp4 파트 존재
        assert webm1.exists()
        assert webm2.exists()
        assert (tmp_path / f"{base}_part1.mp4").exists()
        assert (tmp_path / f"{base}_part2.mp4").exists()
        # 자동 병합: 워커 파트명에서 파생한 (output_dir, base, 채널명)으로 호출 (Ruling T7-5)
        mock_concat.assert_awaited_once_with(str(tmp_path), base, "BJ")
        # 완료 알림은 병합 파이프라인(process_soop_concat 내부)이 발송 — seam은 중복 발송 금지
        mock_msg.assert_not_called()
        mock_alert.assert_not_called()

    @pytest.mark.asyncio
    async def test_partial_conversion_failure_skips_merge_and_alerts(self, tmp_path):
        """부분 실패(3중 1 실패) → 병합 스킵 + 카운트 error_alert (Fix Round 1).

        .webm 잔존 상태의 glob 병합은 혼합 코덱 concat — 미정의 동작/데이터 손실/
        허위 완료 알림으로 이어지므로 전 파트 성공 시에만 병합한다 (Ruling T7-1 수정).
        """
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)
        webm2 = self._write_webm_part(tmp_path, base, 2)
        webm3 = self._write_webm_part(tmp_path, base, 3)

        async def fake_run(cmd, **kw):
            webm_in = cmd[cmd.index("-i") + 1]
            if webm_in == str(webm2):  # part2만 변환 실패
                return 1, b"error"
            with open(cmd[-1], "wb") as f:
                f.write(b"\x00" * 2048)
            return 0, b""

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=fake_run),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1), str(webm2), str(webm3)])

        # 병합 스킵 — 혼합(mp4+webm) glob concat 시도 자체를 하지 않는다
        mock_concat.assert_not_called()
        # 카운트 포함 error_alert 정확히 1회 + 완료/보관 알림 없음 (Review Focus #6)
        mock_alert.assert_awaited_once()
        assert "1/3" in mock_alert.call_args.args[2]
        assert "자동 병합 스킵" in mock_alert.call_args.args[2]
        mock_msg.assert_not_called()
        # 성공 mp4는 보관(다음 기회에 수동 병합 가능) + 실패 webm 원본 보존
        assert (tmp_path / f"{base}_part1.mp4").exists()
        assert (tmp_path / f"{base}_part3.mp4").exists()
        assert webm2.exists()
        assert webm1.exists()
        assert webm3.exists()

    @pytest.mark.asyncio
    async def test_changed_webm_skips_merge_and_alerts(self, tmp_path):
        """변환 직후 원본이 바뀌면 병합하지 않는다."""
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)
        webm2 = self._write_webm_part(tmp_path, base, 2)

        async def change_source(cmd, **kwargs):
            result = await self._fake_ffmpeg_ok()(cmd, **kwargs)
            if cmd[cmd.index("-i") + 1] == str(webm2):
                webm1.write_bytes(b"changed")
            return result

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=change_source),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1), str(webm2)])

        # 이중 게이트: 잔존 webm 발견 → 병합 스킵 + 카운트 error_alert
        mock_concat.assert_not_called()
        mock_alert.assert_awaited_once()
        assert "2/2" in mock_alert.call_args.args[2]
        assert "자동 병합 스킵" in mock_alert.call_args.args[2]
        mock_msg.assert_not_called()
        # 원본 webm 보존 + 성공 mp4 보관 (수동 병합 가능)
        assert webm2.exists()
        assert webm1.exists()
        assert (tmp_path / f"{base}_part1.mp4").exists()
        assert (tmp_path / f"{base}_part2.mp4").exists()

    @pytest.mark.asyncio
    async def test_auto_merge_disabled_keeps_parts_with_single_notice(self, tmp_path, monkeypatch):
        """SOOP_AUTO_MERGE=false → 병합 스킵 + 파트별 보관 안내 정확히 1회 (계획 Step 3)."""
        monkeypatch.setattr("app.core.config.settings.SOOP_AUTO_MERGE", False)
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=self._fake_ffmpeg_ok()),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1)])

        # 파트는 mp4로 보관된다 — 병합도 오도(alert)도 없이 안내 알림만 1회
        assert (tmp_path / f"{base}_part1.mp4").exists()
        mock_concat.assert_not_called()
        mock_alert.assert_not_called()
        mock_msg.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_conversions_fail_sends_error_alert(self, tmp_path):
        """변환 전멸 → error_alert + 원본 webm 보존 + 병합 미발동 (Review Focus #3)."""
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)
        webm2 = self._write_webm_part(tmp_path, base, 2)

        async def fake_ffmpeg_fail(cmd, **kw):
            return 1, b"error"

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=fake_ffmpeg_fail),
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1), str(webm2)])

        mock_alert.assert_awaited_once()
        # 파트가 존재한 전멸 — 카운트와 원본 보존 안내가 그대로 (Fix Round 3 ③ 분기)
        assert "0/2" in mock_alert.call_args.args[2]
        assert "원본 WebM 보존됨" in mock_alert.call_args.args[2]
        mock_concat.assert_not_called()
        mock_msg.assert_not_called()
        # 원본 WebM 전부 보존
        assert webm1.exists()
        assert webm2.exists()

    @pytest.mark.asyncio
    async def test_zero_parts_alert_reports_no_stream_not_fake_preservation(self):
        """파트 0개 completed → "녹화된 파트 없음" 사실 알림 (Fix Round 3 ③).

        예전 문구 "변환 성공 0/0 — 원본 WebM 보존됨"은 보존된 원본이 없어
        실사용자에게 허위 단서를 줬다. 0-파트는 스트림 미감지/조기 종료로
        분기해 안내한다.
        """
        rec = self._make_recorder()

        with (
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_zero", "BJ", [])

        mock_alert.assert_awaited_once()
        assert mock_alert.call_args.args[1] == "SOOP 브라우저 워커 녹화"
        assert "녹화된 파트 없음" in mock_alert.call_args.args[2]
        assert "원본 WebM 보존됨" not in mock_alert.call_args.args[2]
        mock_msg.assert_not_called()

    @pytest.mark.asyncio
    async def test_merge_exception_sends_error_alert(self, tmp_path):
        """병합 중 예외 → send_error_alert — 예외가 러너로 새어나가지 않는다 (Ruling T7-1)."""
        rec = self._make_recorder()
        base = "soop_bj_parts_20261015_120000"
        webm1 = self._write_webm_part(tmp_path, base, 1)

        with (
            patch("app.services.webm_converter._run_ffmpeg_async", new=self._fake_ffmpeg_ok()),
            patch(
                "app.services.recorder.process_soop_concat",
                new=AsyncMock(side_effect=RuntimeError("concat boom")),
            ) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            # 예외가 밖으로 전파되지 않고 여기까지 도달한다
            await rec._handle_soop_parts("bj_parts", "BJ", [str(webm1)])

        mock_concat.assert_awaited_once()
        mock_alert.assert_awaited_once()
        assert "concat boom" in mock_alert.call_args.args[2]
        mock_msg.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_parts_sends_error_alert(self):
        """completed 결과에 파트 0개 → error_alert (완료/오류 알림 없는 침묵 상태 방지)."""
        rec = self._make_recorder()

        with (
            patch("app.services.recorder.process_soop_concat", new=AsyncMock()) as mock_concat,
            patch("app.services.recorder.send_error_alert", new=AsyncMock()) as mock_alert,
            patch("app.services.recorder.send_telegram_message", new=AsyncMock()) as mock_msg,
        ):
            await rec._handle_soop_parts("bj_parts", "BJ", [])

        mock_alert.assert_awaited_once()
        mock_concat.assert_not_called()
        mock_msg.assert_not_called()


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
    with patch("app.api.recordings.dispatch_soop_stop", new=AsyncMock()) as delegated:
        assert await scheduler.trigger_recording(
            "retryprobe", "twitch", "test", extractor, manager, meta
        )
        await asyncio.wait_for(waiting.wait(), 2)
        assert not manager.try_mark_recording()
        assert (await stop_recording_manual("retryprobe"))["status"] == "stop_requested"
        await asyncio.wait_for(tasks[0], 3)
        delegated.assert_not_awaited()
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
@pytest.mark.parametrize("platform", ["kick", "instagram", "tiktok", "soop"])
async def test_confirmed_offline_not_lookup_failure(platform, monkeypatch):
    from app.services.scheduler import EXTRACTOR_MAP

    # Instagram recovery는 유효 sessionid가 있어야 응답을 판정한다(미로그인 종료 오판 방지).
    kwargs = {"cookies": {"sessionid": "test123"}} if platform == "instagram" else {}
    extractor = EXTRACTOR_MAP[platform]("testuser", **kwargs)
    method, ended, unknown = {
        "kick": ("_fetch_via_curl_cffi", {"livestream": None}, None),
        "instagram": ("_get_broadcast_info", {"broadcast_status": "ended"}, {}),
        "tiktok": ("_api_live_user_room", False, None),
        "soop": ("_fetch_api_metadata", {"status": "CLOSE"}, None),
    }[platform]
    monkeypatch.setattr(extractor, method, AsyncMock(side_effect=[ended, unknown]))
    assert (await extractor.recovery_metadata())["confirmed_end"]
    assert not (await extractor.recovery_metadata()).get("confirmed_end")


@pytest.mark.asyncio
async def test_instagram_login_required_auto_detection_skipped_not_offline(monkeypatch):
    """미로그인 Instagram 자동 감지: 네트워크 없이 건너뛰고 방종(오프라인) 처리하지 않는다."""
    from app.extractors.instagram import InstagramExtractor
    from app.services import scheduler as sch

    monkeypatch.setattr("app.services.scheduler.get_platform_cookies", lambda platform: {})
    with (
        patch.object(sch, "_handle_offline_channel", new=AsyncMock()) as offline,
        patch.object(sch, "_handle_live_channel", new=AsyncMock()) as live,
        patch.object(
            InstagramExtractor,
            "_fetch_json",
            new=AsyncMock(side_effect=AssertionError("네트워크 호출 금지")),
        ),
    ):
        await sch._check_single({"id": "probe_ig", "platform": "instagram", "name": "IG"})

    offline.assert_not_awaited()
    live.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_instagram_without_valid_sessionid_returns_login_required_400():
    """수동 시작: 미로그인 Instagram은 방송 오프라인이 아닌 로그인 필요 400으로 안내한다."""
    from fastapi import HTTPException

    from app.api.recordings import _execute_recording
    from app.extractors.instagram import InstagramExtractor

    _cleanup()
    extractor = InstagramExtractor("probe_ig", cookies={"sessionid": "  "})
    recorder = RecorderManager.get_instance("probe_ig")
    with pytest.raises(HTTPException) as exc_info:
        await _execute_recording(
            "probe_ig", "instagram", "probe_ig", "best", "manual", extractor, recorder
        )
    assert exc_info.value.status_code == 400
    assert "로그인" in exc_info.value.detail
