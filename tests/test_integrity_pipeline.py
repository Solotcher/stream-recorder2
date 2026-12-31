import shutil
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import merger, post_processing, storage_manager, uploader
from scripts import media_integrity as mi


@pytest.fixture
def trial(source, monkeypatch):
    monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
    monkeypatch.setattr(mi, "_inspect", lambda *a, **kw: pytest.fail("전체 검사 실행"))
    assert mi.protect(source.parent, source)
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["tiktok", "youtube"])
async def test_basic_direct_retains_without_upload(trial, monkeypatch, platform):
    from unittest.mock import Mock

    target = trial.with_suffix(".mp4")
    target.write_bytes(trial.read_bytes())
    assert mi.protect(target.parent, target)
    monkeypatch.setattr(mi, "_has_video", probe := Mock(return_value=True))
    monkeypatch.setattr(mi, "_mp4_extent", lambda *args: pytest.fail("직접 녹화 범위 검사"))
    monkeypatch.setattr(post_processing, "send_telegram_message", AsyncMock())
    monkeypatch.setattr(post_processing, "report_job", report := Mock())
    monkeypatch.setattr(uploader, "upload_file", upload := AsyncMock())
    assert await post_processing.DirectMp4Handler().handle(str(target), "demo", platform)
    probe.assert_called_once()
    assert report.call_args.kwargs["phase"] == "basic_ok"
    upload.assert_not_called()
    assert mi._read(target.parent, target)["state"] == "basic_ok"
    assert not mi.remove_verified(target.parent, target)


@pytest.mark.parametrize("cut", [10, 50])
def test_truncated_generated_mp4_never_passes_basic(trial, monkeypatch, cut):
    root = trial.parent
    target = trial.with_suffix(".mp4")
    original = trial.read_bytes()
    partial = b"\0\0\0\x0cftypisom\0\0\0\x08moov\0\0\0\x6cmdat" + b"x" * (100 - cut)
    target.write_bytes(partial)
    monkeypatch.setattr(mi, "_has_video", lambda _: True)
    monkeypatch.setattr(mi.subprocess, "run", lambda *a, **kw: pytest.fail("불필요한 검사"))
    assert not mi.basic_generated(root, trial, mi.basic_source(root, trial), target)
    assert mi._read(root, trial)["review_reason"] == "truncated"
    assert trial.read_bytes() == original and not mi.can_release(root, trial)
    assert next(root.glob("*.held")).read_bytes() == partial
    assert not list((root / ".integrity").glob("*.ready"))


@pytest.mark.asyncio
async def test_basic_local_remux_retains_source(trial, monkeypatch):
    from pathlib import Path

    async def convert(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"\0\0\x20\x08mdat" + trial.read_bytes())
        return 0, ""

    monkeypatch.setattr(merger, "_run_ffmpeg_async", convert)
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: True)
    monkeypatch.setattr(merger, "send_telegram_message", AsyncMock())
    monkeypatch.setattr(uploader, "upload_file", upload := AsyncMock())
    await merger.process_remuxing(str(trial), "demo")
    upload.assert_not_called()
    for path in (trial, trial.with_suffix(".mp4")):
        assert path.is_file() and not mi.can_release(path.parent, path)
        assert not mi.recoverable(path.parent, path)


@pytest.mark.asyncio
@pytest.mark.parametrize("before_publish", [True, False])
async def test_basic_local_remux_does_not_claim_another_output(trial, monkeypatch, before_publish):
    from pathlib import Path

    final = trial.with_suffix(".mp4")
    foreign = trial.with_suffix(".other")
    foreign.write_bytes(b"unrelated")

    async def convert(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"\0\0\0\x0cmdatdata")
        if before_publish:
            foreign.replace(final)
        return 0, ""

    def report(*args, **kwargs):
        if not before_publish and kwargs.get("phase") == "basic_check":
            foreign.replace(final)

    monkeypatch.setattr(merger, "_run_ffmpeg_async", convert)
    monkeypatch.setattr(merger, "report_job", report)
    monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
    await merger.process_remuxing(str(trial), "demo")
    assert final.exists() and final.read_bytes() == b"unrelated"
    assert not mi._read(trial.parent, final) and not list(trial.parent.glob("*.held"))
    assert trial.exists() and not mi.can_release(trial.parent, trial)


@pytest.mark.parametrize("phase", ["recording", "partial", "damaged", "failed"])
def test_basic_preserves_protection(trial, phase):
    root = trial.parent
    if phase in ("recording", "partial"):
        mi._write(root, trial, phase=phase)
    else:
        mi._write(root, trial, phase="held", state=phase, identity=mi._identity(trial))
    before = mi._read(root, trial)
    assert not mi.basic_source(root, trial)
    assert not mi.basic_finish(root, trial)
    assert mi._read(root, trial) == before


def test_basic_output_rejects_change_or_missing_video(trial, monkeypatch):
    root = trial.parent
    target = trial.with_suffix(".mp4")
    target.write_bytes(b"\0\0\0\x0cmdatdata")
    identity = mi.basic_source(root, trial)
    assert identity
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: False)
    assert not mi.basic_finish(root, target, trial, identity)
    assert mi._read(root, trial)["review_reason"] == "packet"
    target.unlink()
    assert mi.allow_basic_retry(root, trial)
    target.write_bytes(b"\0\0\0\x0cmdatdata")
    assert mi.protect(root, target)
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: True)
    trial.write_bytes(b"changed")
    assert not mi.basic_finish(root, target, trial, identity)
    assert not mi.can_release(root, target)


@pytest.mark.parametrize("swap", [True, False])
def test_basic_rejects_empty_and_changed_output(trial, monkeypatch, swap):
    target = trial.with_suffix(".mp4")
    target.touch()
    monkeypatch.setattr(mi, "_has_video", lambda p: True)
    assert not mi.basic_finish(trial.parent, target)
    target.write_bytes(b"\0\0\0\x0bmdatmp4" if swap else b"\0\0\0\x0cmdatdata")

    def replace(path):
        replacement = target.with_suffix(".new") if swap else target
        replacement.write_bytes(b"replacement")
        if swap:
            replacement.replace(target)
        return True

    monkeypatch.setattr(mi, "_has_video_packet", replace)
    assert not mi.basic_generated(trial.parent, trial, mi.basic_source(trial.parent, trial), target)
    assert target.read_bytes() == b"replacement"
    assert not list(trial.parent.glob("*.held"))
    assert not mi.can_release(trial.parent, target)


def test_basic_retry_with_fresh_output_preserves_failed_result(trial, monkeypatch):
    root = trial.parent
    output = trial.with_suffix(".mp4")
    first = b"\0\0\0\x0dmdatfirst"
    output.write_bytes(first)
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: False)
    assert not mi.basic_generated(root, trial, mi.basic_source(root, trial), output)
    assert not output.exists()
    assert not mi.basic_source(root, trial)
    assert mi.allow_basic_retry(root, trial)
    output.write_bytes(b"\0\0\0\x13mdatreplacement")
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: True)
    assert mi.basic_generated(root, trial, mi.basic_source(root, trial), output)
    assert next(root.glob("*.held")).read_bytes() == first
    assert not mi.can_release(root, output) and trial.exists()


@pytest.mark.asyncio
async def test_trial_holds_previously_queued_upload_and_auto_cleanup(trial, monkeypatch):
    monkeypatch.setattr(settings, "RCLONE_REMOTE", "dummy:")
    monkeypatch.setattr(mi, "can_release", lambda *args: True)
    monkeypatch.setattr(uploader, "_upload_verified", send := AsyncMock())
    await uploader.upload_file(str(trial), "demo")
    send.assert_not_called()
    manager = storage_manager.StorageManager
    monkeypatch.setattr(manager, "cleanup_old_files", lambda *a: pytest.fail("자동 삭제"))
    assert not manager.auto_cleanup_if_needed(threshold=0)["triggered"]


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
