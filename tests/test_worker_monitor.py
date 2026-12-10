"""CeleryWorkerMonitor tests — health check, restart, watchdog."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.worker_monitor import CeleryWorkerMonitor


# Reset class state before each test
@pytest.fixture(autouse=True)
def _reset_state():
    CeleryWorkerMonitor._worker_process = None
    yield


# ─── check_worker_health ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_healthy():
    """check_worker_health returns True when Celery responds."""
    with patch("app.worker.celery_app.celery_app.control.ping", return_value=["worker1"]):
        result = await CeleryWorkerMonitor.check_worker_health()
    assert result is True


@pytest.mark.asyncio
async def test_health_unhealthy():
    """check_worker_health returns False when Celery ping is empty."""
    with patch("app.worker.celery_app.celery_app.control.ping", return_value=[]):
        result = await CeleryWorkerMonitor.check_worker_health()
    assert result is False


@pytest.mark.asyncio
async def test_health_exception():
    """check_worker_health returns False on exception."""
    with patch("app.worker.celery_app.celery_app.control.ping", side_effect=Exception("timeout")):
        result = await CeleryWorkerMonitor.check_worker_health()
    assert result is False


# ─── restart_worker ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_restart_success():
    """restart_worker returns True when _start_new_worker succeeds."""
    mock_proc = MagicMock()
    mock_proc.pid = 12345

    with (
        patch.object(CeleryWorkerMonitor, "_terminate_existing_worker", new=AsyncMock()),
        patch.object(CeleryWorkerMonitor, "_start_new_worker", return_value=mock_proc),
    ):
        result = await CeleryWorkerMonitor.restart_worker()
    assert result is True
    assert CeleryWorkerMonitor._worker_process is mock_proc


@pytest.mark.asyncio
async def test_restart_failure():
    """restart_worker returns False when _start_new_worker raises."""
    with (
        patch.object(CeleryWorkerMonitor, "_terminate_existing_worker", new=AsyncMock()),
        patch.object(
            CeleryWorkerMonitor, "_start_new_worker", side_effect=Exception("spawn failed")
        ),
    ):
        result = await CeleryWorkerMonitor.restart_worker()
    assert result is False


# ─── _terminate_existing_worker ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_terminate_none():
    """_terminate_existing_worker returns early when _worker_process is None."""
    CeleryWorkerMonitor._worker_process = None
    await CeleryWorkerMonitor._terminate_existing_worker()
    # No crash = success


# ─── watchdog_tick ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_watchdog_healthy():
    """watchdog_tick does NOT restart when healthy."""
    with (
        patch.object(CeleryWorkerMonitor, "check_worker_health", new=AsyncMock(return_value=True)),
        patch.object(CeleryWorkerMonitor, "restart_worker", new=AsyncMock()) as mock_restart,
    ):
        await CeleryWorkerMonitor.watchdog_tick()
    mock_restart.assert_not_called()


@pytest.mark.asyncio
async def test_watchdog_unhealthy():
    """watchdog_tick restarts when unhealthy."""
    with (
        patch.object(CeleryWorkerMonitor, "check_worker_health", new=AsyncMock(return_value=False)),
        patch.object(CeleryWorkerMonitor, "restart_worker", new=AsyncMock()) as mock_restart,
    ):
        await CeleryWorkerMonitor.watchdog_tick()
    mock_restart.assert_awaited_once()


# ─── start_watchdog ───────────────────────────────────────────────────────────


def test_start_watchdog_already_running():
    """start_watchdog returns early if job already exists."""
    mock_scheduler = MagicMock()
    mock_scheduler.get_job.return_value = MagicMock()
    CeleryWorkerMonitor.start_watchdog(mock_scheduler)
    mock_scheduler.add_job.assert_not_called()


def test_start_watchdog_new():
    """start_watchdog adds job when not yet registered."""
    mock_scheduler = MagicMock()
    mock_scheduler.get_job.return_value = None
    CeleryWorkerMonitor.start_watchdog(mock_scheduler)
    mock_scheduler.add_job.assert_called_once()


# ─── stop_watchdog ────────────────────────────────────────────────────────────


def test_stop_watchdog():
    """stop_watchdog removes job when it exists."""
    mock_scheduler = MagicMock()
    mock_scheduler.get_job.return_value = MagicMock()
    CeleryWorkerMonitor.stop_watchdog(mock_scheduler)
    mock_scheduler.remove_job.assert_called_once_with(CeleryWorkerMonitor._watchdog_job_id)
