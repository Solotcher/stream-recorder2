import shutil
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import merger, post_processing, storage_manager, uploader
from scripts import media_integrity as mi


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    path = tmp_path / "stream.ts"
    path.write_bytes(b"x" * 8192)
    monkeypatch.setattr(
        mi, "_inspect", lambda path, **kwargs: {"state": "damaged", "track": "video"}
    )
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


def test_cleanup_rechecks_protection(source):
    assert mi.protect(source.parent, source, "partial")
    assert storage_manager.StorageManager._delete_candidate_files([str(source)])[0] == 0
    assert source.exists()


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


def test_low_space_defers_without_deleting(source, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1024))
    assert not mi.has_space(source.parent, [source])
    assert source.exists()


@pytest.mark.parametrize("extension", ["webm", "ts"])
def test_failed_conversion_keeps_bytes_and_frees_target(source, monkeypatch, extension):
    from types import SimpleNamespace

    from app.services import webm_converter
    from scripts import remuxer

    part = source if extension == "ts" else source.rename(source.with_suffix(".webm"))
    target = part.with_suffix(".mp4")
    monkeypatch.setattr(mi, "_inspect", lambda p, **kwargs: {"state": "ok", "audio": p == part})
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
