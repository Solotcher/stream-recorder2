"""Post-processing dispatch and handler tests."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.post_processing import (
    DirectMp4Handler,
    RemuxingHandler,
    dispatch_post_processing,
)


@pytest.fixture
def valid_direct(monkeypatch):
    monkeypatch.setattr("scripts.media_integrity.finish", lambda *args, **kwargs: True)


@pytest.mark.asyncio
async def test_direct_inspection_progress_stops_before_failure(monkeypatch):
    sample = {"track": "video", "percent": 42.0, "progress_known": True}

    def finish(*args, on_phase, on_progress):
        on_phase("waiting_check")
        on_phase("checking_output")
        on_progress(sample)
        return False

    monkeypatch.setattr("scripts.media_integrity.finish", finish)
    monkeypatch.setattr("scripts.media_integrity.describe", lambda *args: "test")
    with (
        patch("app.services.post_processing.report_job") as report,
        patch("app.services.post_processing.send_error_alert", new=AsyncMock()),
    ):
        assert not await DirectMp4Handler().handle("sample.mp4", "demo", "youtube")
    assert report.call_args_list[-2].kwargs == {"phase": "checking_output", "sample": sample}
    assert report.call_args.args[-1] == "failed"


# ─── dispatch_post_processing ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_youtube(valid_direct):
    """dispatch uses DirectMp4Handler for youtube."""
    with patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg:
        await dispatch_post_processing("/out/yt.ts", "ych", "youtube")
    mock_tg.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_tiktok(valid_direct):
    """dispatch uses DirectMp4Handler for tiktok."""
    with patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg:
        await dispatch_post_processing("/out/tt.ts", "tch", "tiktok")
    mock_tg.assert_awaited_once()


@pytest.mark.asyncio
async def test_dispatch_default_chzzk():
    """dispatch uses RemuxingHandler (default) for chzzk."""
    with (
        patch("app.core.config.settings.REMUXER_ENABLED", False),
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()),
        patch("app.worker.tasks.process_remuxing_celery_task") as mock_task,
    ):
        mock_task.apply_async = MagicMock()
        await dispatch_post_processing("/out/cz.ts", "cch", "chzzk")
    mock_task.apply_async.assert_called_once()


@pytest.mark.asyncio
async def test_dispatch_default_twitch():
    """dispatch uses RemuxingHandler (default) for twitch."""
    with (
        patch("app.core.config.settings.REMUXER_ENABLED", False),
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()),
        patch("app.worker.tasks.process_remuxing_celery_task") as mock_task,
    ):
        mock_task.apply_async = MagicMock()
        await dispatch_post_processing("/out/tw.ts", "tch", "twitch")
    mock_task.apply_async.assert_called_once()


# ─── DirectMp4Handler ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_direct_mp4_youtube(valid_direct):
    """DirectMp4Handler sends telegram and triggers upload for youtube."""
    with (
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg,
        patch("app.services.uploader.upload_file", new=AsyncMock()) as mock_up,
    ):
        handler = DirectMp4Handler()
        await handler.handle("/out/video.mp4", "ych", "youtube")
    mock_tg.assert_awaited_once()
    assert "ych" in mock_tg.call_args[0][0]
    mock_up.assert_called_once_with("/out/video.mp4", "ych")


@pytest.mark.asyncio
async def test_direct_mp4_tiktok(valid_direct):
    """DirectMp4Handler sends telegram and triggers upload for tiktok."""
    with (
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg,
        patch("app.services.uploader.upload_file", new=AsyncMock()),
    ):
        handler = DirectMp4Handler()
        await handler.handle("/out/video.mp4", "tch", "tiktok")
    mock_tg.assert_awaited_once()
    assert "틱톡" in mock_tg.call_args[0][0]


# ─── RemuxingHandler ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remux_remuxer_enabled():
    """RemuxingHandler early-returns when REMUXER_ENABLED."""
    with (
        patch("app.core.config.settings.REMUXER_ENABLED", True),
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg,
    ):
        handler = RemuxingHandler()
        await handler.handle("/out/rec.ts", "cch", "chzzk")
    mock_tg.assert_awaited_once()


@pytest.mark.asyncio
async def test_remux_celery_success():
    """RemuxingHandler dispatches to Celery when REMUXER_ENABLED=False."""
    with (
        patch("app.core.config.settings.REMUXER_ENABLED", False),
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()),
        patch("app.worker.tasks.process_remuxing_celery_task") as mock_task,
    ):
        mock_task.apply_async = MagicMock()
        handler = RemuxingHandler()
        await handler.handle("/out/rec.ts", "cch", "chzzk")
    mock_task.apply_async.assert_called_once()


@pytest.mark.asyncio
async def test_remux_celery_failure_local_fallback():
    """RemuxingHandler falls back to local remux when Celery fails."""
    with (
        patch("app.core.config.settings.REMUXER_ENABLED", False),
        patch("app.services.post_processing.send_telegram_message", new=AsyncMock()),
        patch("app.worker.tasks.process_remuxing_celery_task") as mock_task,
        patch("app.services.merger.process_remuxing", new=AsyncMock()) as mock_local,
    ):
        mock_task.apply_async = MagicMock(side_effect=Exception("Celery down"))
        handler = RemuxingHandler()
        await handler.handle("/out/rec.ts", "cch", "chzzk")
    mock_local.assert_called_once_with("/out/rec.ts", "cch")
