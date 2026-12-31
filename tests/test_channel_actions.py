import asyncio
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


@pytest.fixture
def starting(monkeypatch):
    rec = recordings.RecorderManager("demo")
    monkeypatch.setattr(recordings.RecorderManager, "_instances", {"demo": rec})
    monkeypatch.setattr(recordings, "broadcast_event", AsyncMock())
    monkeypatch.setattr(scheduler, "trigger_recording", AsyncMock(return_value=True))
    monkeypatch.setattr(scheduler, "spawn_background_task", Mock())

    async def start(extractor):
        return await recordings._execute_recording(
            "demo", "twitch", "demo", "best", "scheduled", extractor, rec
        )

    return start


def delayed_probe(stage="is_live"):
    entered, release = asyncio.Event(), asyncio.Event()
    extractor = Mock(is_live=AsyncMock(return_value=True), get_metadata=AsyncMock(return_value={}))

    async def wait_for_response():
        entered.set()
        await release.wait()
        return True if stage == "is_live" else {}

    getattr(extractor, stage).side_effect = wait_for_response
    return extractor, entered, release


@pytest.mark.parametrize("stage", ["is_live", "get_metadata"])
async def test_stop_during_first_probe(starting, stage):
    extractor, entered, release = delayed_probe(stage)
    request = asyncio.create_task(starting(extractor))
    await asyncio.wait_for(entered.wait(), 2)
    stop = await recordings.stop_recording_manual("demo")
    release.set()
    with pytest.raises(HTTPException) as cancelled:
        await request
    assert cancelled.value.status_code == 409
    assert stop["status"] == "stop_requested"
    if stage == "is_live":
        extractor.get_metadata.assert_not_awaited()
    scheduler.trigger_recording.assert_not_awaited()
    scheduler.spawn_background_task.assert_not_called()


async def test_old_start_cannot_clear_new_start(starting):
    one, entered, release = delayed_probe()
    two, next_entered, next_release = delayed_probe()
    first = asyncio.create_task(starting(one))
    await asyncio.wait_for(entered.wait(), 2)
    await recordings.stop_recording_manual("demo")
    second = asyncio.create_task(starting(two))
    await asyncio.wait_for(next_entered.wait(), 2)
    release.set()
    try:
        with pytest.raises(HTTPException) as cancelled:
            await first
        assert cancelled.value.status_code == 409
        with pytest.raises(HTTPException) as duplicate:
            await starting(one)
        assert duplicate.value.status_code == 409
    finally:
        next_release.set()
        result = await second
    assert result["code"] == "started"
    scheduler.trigger_recording.assert_awaited_once()
    assert scheduler.trigger_recording.await_args.args[3] is two


async def test_stale_stop_cannot_cancel_pending(starting):
    probe, entered, release = delayed_probe()
    request = asyncio.create_task(starting(probe))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        with pytest.raises(HTTPException) as stale:
            await recordings.stop_recording_manual("demo", "old-id")
        assert stale.value.status_code == 409
    finally:
        release.set()
        result = await request
    assert result["code"] == "started"


async def test_probe_failure_frees_pending(starting):
    with pytest.raises(TimeoutError):
        await starting(Mock(is_live=AsyncMock(side_effect=TimeoutError)))
    extractor = Mock(is_live=AsyncMock(return_value=True), get_metadata=AsyncMock(return_value={}))
    assert (await starting(extractor))["code"] == "started"


@pytest.mark.parametrize("scheduled", [False, True])
async def test_manual_start_invalidates_older_monitor(starting, monkeypatch, scheduled):
    old, entered, release = delayed_probe("get_metadata")
    monkeypatch.setitem(scheduler.EXTRACTOR_MAP, "twitch", lambda **kwargs: old)
    check = scheduler._run_scheduled_check if scheduled else scheduler._check_single
    ch = {"id": "demo", "platform": "twitch"}
    monitor = asyncio.create_task(check(ch))
    await asyncio.wait_for(entered.wait(), 2)
    manual, ready, finish = delayed_probe()
    request = asyncio.create_task(starting(manual))
    await asyncio.wait_for(ready.wait(), 2)
    await recordings.stop_recording_manual("demo")
    finish.set()
    release.set()
    await monitor
    with pytest.raises(HTTPException) as cancelled:
        await request
    assert cancelled.value.status_code == 409
    scheduler.trigger_recording.assert_not_awaited()
    await check(ch)
    scheduler.trigger_recording.assert_awaited_once()
