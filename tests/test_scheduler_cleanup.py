"""스케줄러 디스크 정리 잡 검증 (검수 I4 — 동기 os.walk가 이벤트 루프를 봉쇄)."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.asyncio
async def test_disk_cleanup_runs_in_thread(monkeypatch):
    """정리 작업(os.walk+삭제)은 to_thread로 실행돼 루프를 봉쇄하지 않는다."""
    from app.services import scheduler

    calls = {}
    real_to_thread = asyncio.to_thread

    def spy(fn, *args, **kwargs):
        calls["fn"] = fn
        return real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)

    with patch(
        "app.services.storage_manager.StorageManager.auto_cleanup_if_needed",
        return_value={"triggered": False},
    ):
        await scheduler._scheduled_disk_cleanup()

    assert calls.get("fn") is not None, "정리 작업이 to_thread 없이 루프 위에서 직접 실행됐다"


@pytest.mark.asyncio
async def test_disk_cleanup_passes_settings(monkeypatch):
    from app.services import scheduler

    captured = {}
    real_to_thread = asyncio.to_thread

    def spy(fn, *args, **kwargs):
        captured.update(kwargs)
        return real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)

    with patch(
        "app.services.storage_manager.StorageManager.auto_cleanup_if_needed",
        return_value={"triggered": False},
    ) as mock_cleanup:
        await scheduler._scheduled_disk_cleanup()

    assert mock_cleanup.call_args.kwargs.get("threshold") is not None
