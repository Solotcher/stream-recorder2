"""Post-processing dispatch and handler tests."""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.post_processing import (
    DirectMp4Handler,
    RemuxingHandler,
    SoopPartHandler,
    dispatch_post_processing,
)


@pytest.fixture
def valid_direct(monkeypatch):
    monkeypatch.setattr("scripts.media_integrity.finish", lambda *args: True)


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
async def test_dispatch_soop():
    """dispatch uses SoopPartHandler for soop."""
    with patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg:
        await dispatch_post_processing("/out/sp.ts", "sch", "soop", session_part=3)
    mock_tg.assert_awaited_once_with("<b>sch</b> 녹화 파트(3) 종료. 방종 대기 중...")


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


# ─── SoopPartHandler ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_soop_part_handler():
    """SoopPartHandler sends part-end notification."""
    with patch("app.services.post_processing.send_telegram_message", new=AsyncMock()) as mock_tg:
        handler = SoopPartHandler()
        await handler.handle("/out/sp_part1.ts", "sch", "soop", session_part=3)
    mock_tg.assert_awaited_once_with("<b>sch</b> 녹화 파트(3) 종료. 방종 대기 중...")
