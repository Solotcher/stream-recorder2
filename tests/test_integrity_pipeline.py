import shutil
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import merger, post_processing, storage_manager, uploader
from scripts import media_integrity as mi
from scripts import soop_hls_recorder as hls


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    path = tmp_path / "stream.ts"
    path.write_bytes(b"x" * 8192)
    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": "damaged", "track": "video"})
    return path


@pytest.mark.asyncio
async def test_bad_media_never_releases_input(source, monkeypatch):
    target = source.with_suffix(".mp4")
    target.write_bytes(source.read_bytes())
    monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
    assert (
        await merger._verify_output_or_revert("ch", str(target), [str(source)], "task", "error") < 0
    )
    assert source.exists() and not target.exists()
    assert next(source.parent.glob("*.held")).read_bytes() == source.read_bytes()


@pytest.mark.asyncio
async def test_unverified_upload_blocked(source, monkeypatch):
    monkeypatch.setattr(settings, "RCLONE_REMOTE", "dummy:")
    run = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(uploader, "_run_rclone_command", run)
    monkeypatch.setattr(uploader, "_notify_upload_success", AsyncMock())
    await uploader.upload_file(str(source), "ch")
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_bad_media_not_sent(source, monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(post_processing, "send_telegram_message", send)
    monkeypatch.setattr(uploader, "upload_file", AsyncMock())
    from unittest.mock import Mock

    failed, total = Mock(), Mock()
    monkeypatch.setattr(post_processing, "RECORDINGS_FAILED", failed)
    monkeypatch.setattr(post_processing, "RECORDINGS_TOTAL", total)
    monkeypatch.setattr(post_processing, "send_error_alert", AsyncMock())
    await post_processing.dispatch_post_processing(str(source), "ch", "youtube")
    send.assert_not_awaited()
    failed.labels.return_value.inc.assert_called_once()
    total.labels.return_value.inc.assert_not_called()


@pytest.mark.asyncio
async def test_ts_retry_after_mp4_rejected(source, monkeypatch):
    from pathlib import Path

    source.rename(source.with_name("stream_part1.ts"))
    source.with_name("stream_part2.ts").write_bytes(b"x" * 8192)

    async def generate(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"x" * 8192)
        return 0, b""

    monkeypatch.setattr(merger, "_run_ffmpeg_async", generate)
    monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": p.suffix == ".ts"})
    assert not await merger.process_soop_concat(str(source.parent), "stream", "ch")
    assert not source.exists() and not source.with_suffix(".mp4").exists()
    assert len(list(source.parent.glob("stream_part*.ts"))) == 2


@pytest.mark.asyncio
async def test_browser_close_returns_preserved_part(source, monkeypatch):
    from types import SimpleNamespace

    from scripts.soop_browser_worker import SoopBrowserWorker

    session = SimpleNamespace(
        output_dir=str(source.parent),
        current_file=None,
        current_path=str(source),
        parts=[],
        bj_id="demo",
    )
    monkeypatch.setattr(mi, "protect", lambda *args: False)
    await SoopBrowserWorker(max_tabs=1)._close_current_part(session)
    assert session.parts == [str(source)] and source.exists()


def test_partial_hls_cannot_be_remuxed(source, monkeypatch):
    assert mi.protect(source.parent, source, "partial")
    monkeypatch.setattr(
        hls.subprocess, "run", lambda *args, **kwargs: pytest.fail("conversion started")
    )
    assert hls.remux_ts_to_mp4(str(source)) is None
    assert source.exists()


def test_cleanup_rechecks_protection(source):
    assert mi.protect(source.parent, source, "partial")
    assert storage_manager.StorageManager._delete_candidate_files([str(source)])[0] == 0
    assert source.exists()


@pytest.mark.asyncio
async def test_single_part_bad_media_not_renamed(source, monkeypatch):
    part = source.rename(source.with_name("stream_part1.mp4"))
    monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
    monkeypatch.setattr(merger, "send_telegram_message", AsyncMock())
    monkeypatch.setattr(uploader, "upload_file", AsyncMock())
    assert not await merger.process_soop_concat(str(source.parent), "stream", "ch")
    assert part.exists()


def test_auto_merge_keeps_webm(source, monkeypatch):
    from app.services import webm_converter as converter

    part = source.rename(source.with_name("stream_part1.webm"))
    monkeypatch.setattr(settings, "SOOP_AUTO_MERGE", True)
    monkeypatch.setattr(mi, "_inspect", lambda path: {"state": "ok", "audio": True})

    def convert(src, dst):
        part.with_suffix(".mp4").write_bytes(b"x" * 8192)
        return 0, ""

    monkeypatch.setattr(converter, "_convert_and_publish", convert)
    assert converter.convert_webm_to_mp4(str(part))
    assert part.exists() and not mi.can_release(part.parent, part)


def test_remuxer_does_not_delete_bad_source(source, monkeypatch):
    from types import SimpleNamespace

    from scripts import remuxer

    worker = remuxer.RemuxWorker(remuxer.RemuxConfig())
    monkeypatch.setattr(worker.config, "WATCH_DIR", str(source.parent))
    monkeypatch.setattr(worker.config, "MIN_SIZE", 1)
    monkeypatch.setattr(remuxer, "send_telegram_notification", lambda *args: None)
    monkeypatch.setattr(remuxer, "send_telegram_error", lambda *args: None)

    def convert(*args, **kwargs):
        source.with_suffix(".mp4").write_bytes(b"x" * 8192)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(remuxer.subprocess, "run", convert)
    assert not worker.remux(str(source))
    assert source.exists()


def test_replaced_webm_during_conversion_is_not_removed(source, monkeypatch):
    from app.services import webm_converter as converter

    part = source.rename(source.with_suffix(".webm"))
    monkeypatch.setattr(settings, "SOOP_AUTO_MERGE", False)
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": True})

    def convert(src, dst):
        part.with_suffix(".mp4").write_bytes(b"video")
        part.write_bytes(b"new recording")
        return 0, ""

    monkeypatch.setattr(converter, "_convert_and_publish", convert)
    assert converter.convert_webm_to_mp4(str(part)) is None
    assert part.read_bytes() == b"new recording"


def test_low_space_defers_without_deleting(source, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1024))
    assert not mi.has_space(source.parent, [source])
    assert source.exists()


@pytest.mark.asyncio
async def test_retry_single_part_after_failed_check(source, monkeypatch):
    part = source.rename(source.with_name("retry_part1.mp4"))
    target = part.with_name("retry.mp4")
    monkeypatch.setattr(merger, "send_telegram_message", AsyncMock())
    monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
    monkeypatch.setattr(merger, "spawn_background_task", lambda coro: coro.close())
    monkeypatch.setattr(
        mi, "_inspect", lambda p: {"state": "failed" if p == target else "ok", "audio": True}
    )
    assert not await merger.process_soop_concat(str(part.parent), "retry", "ch")
    assert part.exists() and not target.exists()
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": True})
    assert await merger.process_soop_concat(str(part.parent), "retry", "ch")
    assert mi.can_release(part.parent, target)


@pytest.mark.parametrize("extension", ["webm", "ts"])
def test_failed_conversion_keeps_bytes_and_frees_target(source, monkeypatch, extension):
    from types import SimpleNamespace

    from app.services import webm_converter
    from scripts import remuxer

    part = source if extension == "ts" else source.rename(source.with_suffix(".webm"))
    target = part.with_suffix(".mp4")
    monkeypatch.setattr(mi, "_inspect", lambda p: {"state": "ok", "audio": p == part})
    if extension == "webm":

        def convert(src, dst):
            target.write_bytes(b"x" * 8192)
            return 0, ""

        monkeypatch.setattr(webm_converter, "_convert_and_publish", convert)
        assert not webm_converter.convert_webm_to_mp4(str(part))
    else:
        from pathlib import Path

        worker = remuxer.RemuxWorker(remuxer.RemuxConfig())
        monkeypatch.setattr(worker.config, "WATCH_DIR", str(part.parent))
        monkeypatch.setattr(worker, "_record_failure", lambda *args: None)

        def remux(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"x" * 8192)
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(remuxer.subprocess, "run", remux)
        assert not worker.remux(str(part))
    assert part.exists() and not target.exists()
    assert next(part.parent.glob("*.held")).read_bytes() == b"x" * 8192


@pytest.mark.asyncio
async def test_protection_failure_does_not_mask_capture_error(source, monkeypatch):
    path = source.with_name("other.ts")

    async def capture(*args):
        path.write_bytes(b"media")
        raise TimeoutError("capture")

    monkeypatch.setattr(hls, "_capture", capture)
    monkeypatch.setattr(mi, "protect", lambda root, p, state: state == "recording")
    with pytest.raises(TimeoutError, match="capture"):
        await hls._take({}, str(path), 30, [])
