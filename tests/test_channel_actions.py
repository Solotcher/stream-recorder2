from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import channels, recordings
from app.api.schemas import ChannelPatchRequest
from app.services import scheduler


async def test_legacy_channels_preserved_but_never_monitored(monkeypatch):
    rows = [
        {"platform": "legacy", "id": "old", "scheduled_check": True},
        {"platform": "kick", "id": "off", "is_active": False, "scheduled_check": True},
        {"platform": "twitch", "id": "on"},
    ]
    monkeypatch.setattr(channels, "get_all_channels", lambda: rows)
    monkeypatch.setattr(scheduler, "get_all_channels", lambda: rows)
    assert [r["id"] for r in (await channels.get_channels_list())["data"]] == ["off", "on"]
    assert [r["id"] for r in scheduler._monitor_channels()] == ["on"]
    assert len(rows) == 3


async def test_hidden_row_cannot_be_changed(monkeypatch):
    monkeypatch.setattr(channels, "get_channel", lambda _: {"platform": "legacy"})
    monkeypatch.setattr(channels, "delete_channel", Mock())
    monkeypatch.setattr(channels, "update_channel", Mock())
    with pytest.raises(HTTPException) as error:
        await channels.remove_channel("old")
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await channels.patch_channel("old", ChannelPatchRequest(is_active=True))
    assert error.value.status_code == 404
    channels.delete_channel.assert_not_called()
    channels.update_channel.assert_not_called()


async def test_clear_duration(monkeypatch):
    row = {"id": "ch", "platform": "kick", "duration_seconds": 1800}
    monkeypatch.setattr(channels, "get_channel", lambda _: row)
    monkeypatch.setattr(channels, "update_channel", lambda _, change: not row.update(change))
    monkeypatch.setattr(channels, "broadcast_event", AsyncMock())
    await channels.patch_channel("ch", ChannelPatchRequest(scheduled_check=True))
    assert row["duration_seconds"] == 1800
    await channels.patch_channel("ch", ChannelPatchRequest(duration_seconds=None))
    assert row["duration_seconds"] is None


async def test_failed_delete_no_event(monkeypatch):
    monkeypatch.setattr(channels, "get_channel", lambda _: {"platform": "kick"})
    monkeypatch.setattr(channels, "delete_channel", lambda _: False)
    monkeypatch.setattr(channels, "broadcast_event", AsyncMock())
    with pytest.raises(HTTPException) as error:
        await channels.remove_channel("demo")
    assert error.value.status_code == 500
    channels.broadcast_event.assert_not_awaited()


async def test_stop_during_prepare(monkeypatch):
    manager = recordings.RecorderManager("demo")
    monkeypatch.setattr(recordings.RecorderManager, "_instances", {"demo": manager})
    monkeypatch.setattr(scheduler.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(
        scheduler.SessionManager, "start_session", Mock(return_value=Mock(platform="twitch"))
    )
    monkeypatch.setattr(scheduler.SessionManager, "end_session", Mock())
    monkeypatch.setattr(scheduler, "spawn_background_task", Mock())

    async def build(*args, **kwargs):
        await recordings.stop_recording_manual("demo", manager.recording_id)
        assert manager._stop_requested
        return [["dummy"]], "demo.mp4"

    monkeypatch.setattr(scheduler, "_build_recording_cmd", build)
    assert not await scheduler.trigger_recording("demo", "twitch", "demo", Mock(), manager, {})
    assert not manager.is_recording
    scheduler.spawn_background_task.assert_not_called()
