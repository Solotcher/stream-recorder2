"""
모니터 서비스 테스트 — 헬스 체크, 메트릭, 알림.

check_redis_health, check_celery_health, check_disk_health,
check_system_health, get_metrics, check_redis_memory_and_alert 등.
Run: pytest tests/test_monitor_service.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestStartupAndUptime:
    def test_set_startup_time(self):
        from app.services.monitor_service import get_uptime, set_startup_time

        with patch("app.services.monitor_service.time.time", return_value=12345.0):
            set_startup_time()
            uptime = get_uptime()
        assert uptime == 0.0

    def test_get_uptime(self):
        from app.services.monitor_service import get_uptime

        with (
            patch("app.services.monitor_service._startup_time", 100.0),
            patch("app.services.monitor_service.time.time", return_value=105.0),
        ):
            uptime = get_uptime()
        assert uptime == 5.0


class TestCheckRedisHealth:
    @pytest.mark.asyncio
    async def test_healthy(self):
        from app.services.monitor_service import check_redis_health

        mock_client = MagicMock(spec=["ping", "info"])
        mock_client.ping.return_value = True
        mock_client.info.return_value = {
            "used_memory": 1048576,
            "used_memory_human": "1.00M",
            "maxmemory_human": "0",
            "used_memory_peak_human": "2.00M",
        }
        mock_chan = MagicMock()
        mock_chan.client = mock_client
        mock_conn = MagicMock()
        mock_conn.channel.return_value = mock_chan
        mock_conn.__enter__.return_value = mock_conn
        mock_celery = MagicMock()
        mock_celery.connection.return_value = mock_conn

        with patch("app.worker.celery_app.celery_app", mock_celery):
            result = await check_redis_health()

        assert result["status"] == "ok"
        assert result["used_memory_bytes"] == 1048576

    @pytest.mark.asyncio
    async def test_exception(self):
        from app.services.monitor_service import check_redis_health

        mock_conn = MagicMock()
        mock_conn.__enter__.side_effect = Exception("Connection refused")

        with patch(
            "app.worker.celery_app.celery_app",
            MagicMock(connection=MagicMock(return_value=mock_conn)),
        ):
            result = await check_redis_health()

        assert result["status"] == "error"
        assert "Connection refused" in result["error"]

    @pytest.mark.asyncio
    async def test_import_error(self):
        from app.services.monitor_service import check_redis_health

        mock_module = MagicMock()
        mock_module.celery_app = None
        with patch.dict(
            "sys.modules",
            {"app.worker.celery_app": mock_module},
        ):
            result = await check_redis_health()

        assert result["status"] == "error"


class TestCheckCeleryHealth:
    @pytest.mark.asyncio
    async def test_healthy_with_workers(self):
        from app.services.monitor_service import check_celery_health

        mock_celery = MagicMock()
        mock_celery.control.ping.return_value = [{"worker1": "pong"}, {"worker2": "pong"}]

        with patch(
            "app.worker.celery_app.celery_app",
            mock_celery,
        ):
            result = await check_celery_health()

        assert result["status"] == "ok"
        assert result["workers"] == ["worker1", "worker2"]

    @pytest.mark.asyncio
    async def test_no_workers(self):
        from app.services.monitor_service import check_celery_health

        mock_celery = MagicMock()
        mock_celery.control.ping.return_value = []

        with patch(
            "app.worker.celery_app.celery_app",
            mock_celery,
        ):
            result = await check_celery_health()

        assert result["status"] == "error"
        assert "No workers responded" in result["error"]

    @pytest.mark.asyncio
    async def test_exception(self):
        from app.services.monitor_service import check_celery_health

        mock_celery = MagicMock()
        mock_celery.control.ping.side_effect = Exception("Timeout")

        with patch(
            "app.worker.celery_app.celery_app",
            mock_celery,
        ):
            result = await check_celery_health()

        assert result["status"] == "error"
        assert "Timeout" in result["error"]


class TestCheckDiskHealth:
    @pytest.mark.asyncio
    async def test_normal_usage(self):
        from app.services.monitor_service import check_disk_health

        du = MagicMock()
        du.total = 100 * 1024**3  # 100GB
        du.used = 50 * 1024**3  # 50GB
        du.free = 50 * 1024**3

        with (
            patch("app.services.monitor_service.shutil.disk_usage", return_value=du),
            patch("app.services.monitor_service.settings.OUTPUT_DIR", "/tmp"),
        ):
            result = await check_disk_health()

        assert result["status"] == "ok"
        assert result["percent_used"] == 50.0

    @pytest.mark.asyncio
    async def test_warning_usage(self):
        from app.services.monitor_service import check_disk_health

        du = MagicMock()
        du.total = 100 * 1024**3
        du.used = 85 * 1024**3
        du.free = 15 * 1024**3

        with (
            patch("app.services.monitor_service.shutil.disk_usage", return_value=du),
            patch("app.services.monitor_service.settings.OUTPUT_DIR", "/tmp"),
        ):
            result = await check_disk_health()

        assert result["status"] == "warning"

    @pytest.mark.asyncio
    async def test_critical_usage(self):
        from app.services.monitor_service import check_disk_health

        du = MagicMock()
        du.total = 100 * 1024**3
        du.used = 97 * 1024**3
        du.free = 3 * 1024**3

        with (
            patch("app.services.monitor_service.shutil.disk_usage", return_value=du),
            patch("app.services.monitor_service.settings.OUTPUT_DIR", "/tmp"),
        ):
            result = await check_disk_health()

        assert result["status"] == "critical"

    @pytest.mark.asyncio
    async def test_exception(self):
        from app.services.monitor_service import check_disk_health

        with (
            patch("app.services.monitor_service.shutil.disk_usage", side_effect=OSError("No disk")),
            patch("app.services.monitor_service.settings.OUTPUT_DIR", "/nonexistent"),
        ):
            result = await check_disk_health()

        assert result["status"] == "error"
        assert "No disk" in result["error"]


class TestCheckSystemHealth:
    @pytest.mark.asyncio
    async def test_all_healthy(self):
        from app.services.monitor_service import check_system_health

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(return_value={"status": "ok", "error": None}),
            ),
            patch(
                "app.services.monitor_service.check_celery_health",
                AsyncMock(return_value={"status": "ok", "error": None, "workers": ["w1"]}),
            ),
            patch(
                "app.services.monitor_service.check_disk_health",
                AsyncMock(return_value={"status": "ok", "free_gb": 50}),
            ),
            patch("app.services.monitor_service.get_uptime", return_value=3600.0),
        ):
            result = await check_system_health()

        assert result["status"] == "healthy"
        assert result["components"]["redis"]["status"] == "ok"
        assert result["components"]["celery"]["status"] == "ok"
        assert result["components"]["disk"]["status"] == "ok"

    @pytest.mark.asyncio
    async def test_redis_error(self):
        from app.services.monitor_service import check_system_health

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(return_value={"status": "error", "error": "No connection"}),
            ),
            patch(
                "app.services.monitor_service.check_celery_health",
                AsyncMock(return_value={"status": "ok", "workers": ["w1"]}),
            ),
            patch(
                "app.services.monitor_service.check_disk_health",
                AsyncMock(return_value={"status": "ok"}),
            ),
            patch("app.services.monitor_service.get_uptime", return_value=100.0),
        ):
            result = await check_system_health()

        assert result["status"] == "degraded"
        assert result["components"]["redis"]["status"] == "error"

    @pytest.mark.asyncio
    async def test_critical_disk(self):
        from app.services.monitor_service import check_system_health

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(return_value={"status": "ok"}),
            ),
            patch(
                "app.services.monitor_service.check_celery_health",
                AsyncMock(return_value={"status": "ok", "workers": ["w1"]}),
            ),
            patch(
                "app.services.monitor_service.check_disk_health",
                AsyncMock(return_value={"status": "critical", "percent_used": 97}),
            ),
            patch("app.services.monitor_service.get_uptime", return_value=100.0),
        ):
            result = await check_system_health()

        assert result["status"] == "unhealthy"

    @pytest.mark.asyncio
    async def test_exception_in_component(self):
        from app.services.monitor_service import check_system_health

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                side_effect=RuntimeError("Unexpected crash"),
            ),
            patch(
                "app.services.monitor_service.check_celery_health",
                AsyncMock(return_value={"status": "ok", "workers": ["w1"]}),
            ),
            patch(
                "app.services.monitor_service.check_disk_health",
                AsyncMock(return_value={"status": "ok"}),
            ),
            patch("app.services.monitor_service.get_uptime", return_value=100.0),
        ):
            result = await check_system_health()

        assert result["status"] == "degraded"
        assert "Unexpected crash" in result["components"]["redis"]["error"]


class TestGetMetrics:
    @pytest.mark.asyncio
    async def test_returns_metrics(self):
        from app.services.monitor_service import get_metrics

        with (
            patch(
                "app.services.recorder.RecorderManager._instances",
                {
                    "id1": MagicMock(is_recording=True),
                    "id2": MagicMock(is_recording=False),
                    "id3": MagicMock(is_recording=True),
                },
            ),
            patch(
                "app.services.session_manager.SessionManager.get_all_active_sessions",
                return_value=["s1", "s2", "s3"],
            ),
            patch(
                "app.services.monitor_service.check_disk_health",
                AsyncMock(return_value={"free_gb": 45.5, "total_gb": 100.0}),
            ),
            patch("app.services.monitor_service.get_uptime", return_value=7200.0),
        ):
            result = await get_metrics()

        assert result["active_recordings"] == 2
        assert result["active_sessions"] == 3
        assert result["uptime_seconds"] == 7200.0
        assert result["disk_free_gb"] == 45.5


class TestCheckRedisMemoryAndAlert:
    @pytest.mark.asyncio
    async def test_below_threshold_no_alert(self):
        from app.services.monitor_service import check_redis_memory_and_alert

        with patch(
            "app.services.monitor_service.check_redis_health",
            AsyncMock(
                return_value={
                    "status": "ok",
                    "used_memory_bytes": 100 * 1024 * 1024,  # 100MB
                }
            ),
        ):
            await check_redis_memory_and_alert()

    @pytest.mark.asyncio
    async def test_above_threshold_sends_alert(self):
        from app.services.monitor_service import check_redis_memory_and_alert

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(
                    return_value={
                        "status": "ok",
                        "used_memory_bytes": 450 * 1024 * 1024,  # 450MB
                        "used_memory_human": "450.00M",
                        "maxmemory_human": "0",
                    }
                ),
            ),
            patch("app.services.monitor_service.send_error_alert", AsyncMock()) as mock_alert,
        ):
            await check_redis_memory_and_alert()

        mock_alert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_redis_error_skips_alert(self):
        from app.services.monitor_service import check_redis_memory_and_alert

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(return_value={"status": "error", "error": "No connection"}),
            ),
            patch("app.services.monitor_service.send_error_alert", AsyncMock()) as mock_alert,
        ):
            await check_redis_memory_and_alert()

        mock_alert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_maxmemory_set(self):
        from app.services.monitor_service import check_redis_memory_and_alert

        with (
            patch(
                "app.services.monitor_service.check_redis_health",
                AsyncMock(
                    return_value={
                        "status": "ok",
                        "used_memory_bytes": 900 * 1024 * 1024,
                        "used_memory_human": "900.00M",
                        "maxmemory_bytes": 1073741824,
                        "maxmemory_human": "1GB",
                    }
                ),
            ),
            patch("app.services.monitor_service.send_error_alert", AsyncMock()) as mock_alert,
        ):
            await check_redis_memory_and_alert()

        mock_alert.assert_awaited_once()


class TestInitMonitorScheduler:
    def test_adds_jobs(self):
        """잡 3종(redis 메모리·디스크·쿠키 만료)이 등록되어야 한다."""
        from app.services.monitor_service import init_monitor_scheduler

        mock_scheduler = MagicMock()
        init_monitor_scheduler(mock_scheduler)

        jobs = {call.kwargs["id"]: call.kwargs for call in mock_scheduler.add_job.call_args_list}
        assert set(jobs) == {
            "redis_memory_monitor",
            "disk_usage_monitor",
            "cookie_expiry_check",
        }
        assert jobs["redis_memory_monitor"]["minutes"] == 5
        assert jobs["disk_usage_monitor"]["minutes"] == 30
        assert jobs["cookie_expiry_check"]["hours"] == 24
        assert all(job["trigger"] == "interval" for job in jobs.values())
        assert all(job["replace_existing"] is True for job in jobs.values())
