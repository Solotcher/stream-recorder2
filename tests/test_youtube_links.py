from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.api import channels, recordings, vod
from app.api.schemas import ChannelCreateRequest, ManualRecordRequest
from app.extractors.youtube import YouTubeExtractor

VIDEO = "abcdefghI_k"
URL = f"https://www.youtube.com/watch?v={VIDEO}"
CHANNEL = "UC" + "a" * 22


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setattr("app.utils.channel_db.get_channel", lambda _: None)
    data = dict(
        id=VIDEO,
        channel_id=CHANNEL,
        channel="Example",
        live_status="is_live",
        is_live=True,
        webpage_url="https://invalid.example/",
        formats=[{"vcodec": "avc1", "url": "https://example.invalid"}],
    )
    lookup = AsyncMock(return_value=data)
    monkeypatch.setattr(YouTubeExtractor, "_run_ytdlp_json", lookup)
    monkeypatch.setattr(recordings, "get_platform_cookies", lambda _: {})
    monkeypatch.setattr(
        recordings.RecorderManager, "get_instance", lambda _: Mock(is_recording=False)
    )
    monkeypatch.setattr(recordings, "broadcast_event", AsyncMock())
    monkeypatch.setattr(channels, "broadcast_event", AsyncMock())
    monkeypatch.setattr("app.services.scheduler.trigger_recording", AsyncMock(return_value=True))
    monkeypatch.setattr(vod, "trigger_vod_download", AsyncMock(return_value={"status": "success"}))
    return lookup


async def manual(url):
    req = ManualRecordRequest(platform="youtube", id=url, name=url)
    return await recordings.start_manual_record(req, BackgroundTasks())


@pytest.mark.parametrize(
    "url",
    [
        URL + "&list=ignore",
        f"youtu.be/{VIDEO}?si=test",
        f"https://m.youtube.com/live/{VIDEO}",
        f"https://youtube.com/shorts/{VIDEO}",
        f"https://youtube.com/embed/{VIDEO}",
    ],
)
async def test_live_and_refresh_stay_on_requested_video(probe, url):
    from app.services.scheduler import trigger_recording

    assert (await manual(url))["code"] == "started"
    probe.assert_awaited_once_with(URL)
    args = trigger_recording.await_args.args
    assert args[0] == "youtube:" + CHANNEL and args[5]["stream_url"] == URL
    assert (await args[3].get_metadata())["broadcast_id"] == VIDEO
    assert probe.await_args.args == (URL,)
    vod.trigger_vod_download.assert_not_awaited()


@pytest.mark.parametrize("status", ["not_live", "was_live"])
async def test_only_confirmed_vod_queued(probe, status):
    probe.return_value.update(live_status=status, is_live=False)
    assert (await manual(URL))["code"] == "vod_queued"
    assert vod.trigger_vod_download.await_args.args[0].url == URL


@pytest.mark.parametrize(
    "change",
    [
        {"live_status": "is_upcoming"},
        {"live_status": "post_live"},
        {"live_status": None},
        {"id": "xxxxxxxxxxx"},
        {"formats": []},
        {"formats": [{"vcodec": "none", "acodec": "none"}]},
        {"availability": "private"},
    ],
)
async def test_unready_or_unverified_never_dispatched(probe, change):
    from app.services.scheduler import trigger_recording

    probe.return_value.update(change)
    with pytest.raises(HTTPException):
        await manual(URL)
    trigger_recording.assert_not_awaited()
    vod.trigger_vod_download.assert_not_awaited()


@pytest.mark.parametrize(
    "url",
    [
        URL.replace(".com", ".com.evil"),
        URL + "&v=xxxxxxxxxxx",
        "https://youtu.be/invalid",
        "https://user@youtube.com/live/" + VIDEO,
    ],
)
async def test_invalid_url_rejected_before_lookup(probe, url):
    with pytest.raises(HTTPException) as error:
        await manual(url)
    assert error.value.status_code == 400
    probe.assert_not_awaited()


async def test_unavailable_quality_does_not_claim_recording(probe):
    from app.services.scheduler import trigger_recording

    probe.return_value["formats"][0].update(height=720, fps=30, ext="mp4")
    request = ManualRecordRequest(platform="youtube", id=URL, name="demo", resolution="720p60")
    with pytest.raises(HTTPException) as error:
        await recordings.start_manual_record(request, BackgroundTasks())
    assert error.value.status_code == 400
    assert "720p" in error.value.detail and "자동" in error.value.detail
    trigger_recording.assert_not_awaited()


async def test_register_video_saves_channel_only(probe, monkeypatch):
    save = Mock(return_value=True)
    monkeypatch.setattr(channels, "add_channel", save)
    await channels.register_channel(ChannelCreateRequest(platform="youtube", id=URL, name=URL))
    saved = save.call_args.args[0]
    assert (saved["id"], saved["name"]) == ("youtube:" + CHANNEL, "Example")


@pytest.mark.parametrize("first", ["handle", CHANNEL])
async def test_youtube_claim_before_quality_lookup(monkeypatch, first):
    from app.services import scheduler

    managers = recordings.RecorderManager
    monkeypatch.setattr(managers, "_instances", {})
    monkeypatch.setattr(scheduler.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(
        scheduler.SessionManager, "start_session", Mock(return_value=Mock(platform="youtube"))
    )
    monkeypatch.setattr(scheduler.SessionManager, "end_session", Mock())
    calls = []
    second = CHANNEL if first == "handle" else "handle"

    async def trigger(name):
        return await scheduler.trigger_recording(
            name,
            "youtube",
            "test",
            Mock(),
            managers.get_instance(name),
            {"broadcast_id": VIDEO},
            user_requested=name == CHANNEL,
        )

    async def build(platform, name, *args, **kwargs):
        calls.append(name)
        if name == first:
            await trigger(second)
        return None

    monkeypatch.setattr(scheduler, "_build_recording_cmd", build)
    await trigger(first)
    assert calls == [first]
    await trigger(second)
    assert calls == [first, second]


async def test_manual_link_reports_active_handle(probe, monkeypatch):
    from app.services.scheduler import trigger_recording

    active = Mock(is_recording=True, session_platform="youtube", session_broadcast_id=VIDEO)
    monkeypatch.setattr(recordings.RecorderManager, "_instances", {"handle": active})
    assert (await manual(URL))["code"] == "already_recording"
    trigger_recording.assert_not_awaited()


async def test_different_video_on_busy_channel_does_not_claim_success(probe, monkeypatch):
    active = Mock(is_recording=True, session_platform="youtube", session_broadcast_id="xxxxxxxxxxx")
    monkeypatch.setattr(recordings.RecorderManager, "get_instance", lambda _: active)
    with pytest.raises(HTTPException) as error:
        await manual(URL)
    assert error.value.status_code == 409
