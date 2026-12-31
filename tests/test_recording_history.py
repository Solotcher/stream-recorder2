import json
import shutil
import subprocess
from collections import deque
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import recording_dashboard as dash
from app.services import recording_history as history
from scripts import media_integrity as mi
from scripts import preserved


@pytest.fixture
def rec(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "DB_PATH", tmp_path / "history.db")
    monkeypatch.setattr(dash.settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(dash.settings, "API_KEY", "")
    monkeypatch.setattr(dash, "_history", deque(maxlen=10))
    history.initialize()
    path = tmp_path / "clip.ts"
    path.write_bytes(b"sample")
    return SimpleNamespace(
        recording_id="a" * 32, output_path=path, capture_ended_at=100, recovery=None
    )


def test_restart_partial(rec, tmp_path):
    rec.recovery = SimpleNamespace(status="partial", reconnects=0, gaps=[])
    path = rec.output_path
    mi.protect(tmp_path, path, "partial")
    ticket = preserved.record(
        tmp_path, rec.recording_id, {path: mi._identity(path)}, "end_unknown", 1, "not_joined"
    )
    dash.remember(rec, "첫 채널")
    target = path.with_suffix(".mp4")
    target.write_bytes(b"result")
    mi.protect(tmp_path, target, "partial")
    data = preserved.read(ticket)
    data.update(state="completed")
    data["parts"][0].update(
        result="ok",
        target=target.name,
        media=mi._identity(target),
        timings={"video": 2},
        quality={"height": 1080, "secret": "private"},
    )
    preserved.save(ticket, data)
    dash._history.clear()
    dash.refresh_history()
    dash.restore_recovery(tmp_path)
    (row,) = dash.recent()
    assert row["name"] == "첫 채널" and row["state"] == "partial" and row["copy_done"] == 1
    assert row["parts"][0]["quality"] == {"height": 1080}
    assert row["parts"][0]["timings"] == {"video": 2}
    assert "private" not in json.dumps(row)
    target.unlink()
    (row,) = history.search()["data"]
    assert row["parts"][0]["availability"] == "missing" and row["copy_done"] == 1
    target.write_bytes(b"another")
    assert history.search()["data"][0]["parts"][0]["availability"] == "different"


def test_history_filters(rec):
    for i, name in enumerate(("이전", "채널 A", "채널 B", "이후")):
        rec.capture_ended_at = [99, 100, 100, 101][i]
        rec.recording_id = str(i) * 32
        dash.remember(rec, name)
        dash.remember(rec, name)
    client = TestClient(app)
    url = "/api/records/history"
    data = client.get(url, params=dict(start=100, end=101, limit=1, page=2, state="unknown")).json()
    assert data["total"] == 2 and data["data"][0]["name"] == "채널 A"
    assert client.get(url, params=dict(channel="채널 B")).json()["total"] == 1
    assert client.get(url + "?limit=51").status_code == 422
    assert client.get(url + "?start=12&end=10").status_code == 422
    assert client.get(url + "?state=bogus").status_code == 422


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="미디어 도구 없음"
)
def test_authenticated_full_copy_history(rec, tmp_path, monkeypatch):
    path = rec.output_path
    path.unlink()
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x64:rate=25",
            "-f",
            "lavfi",
            "-i",
            "sine=r=48000",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "aac",
            path,
        ],
        check=True,
    )
    rec.recovery = SimpleNamespace(status="partial", reconnects=0, gaps=[])
    identity = mi._identity(path)
    assert mi.protect(tmp_path, path, "partial")
    preserved.close_writer(tmp_path, rec.recording_id, path, 111, 100.0, 1, observed=identity[:2])
    preserved.record(tmp_path, rec.recording_id, {path: identity}, "end_unknown", 1, "not_joined")
    dash.remember(rec, "검증 채널")
    assert preserved.run(tmp_path, rec.recording_id)["completed"] == 1
    monkeypatch.setattr(mi, "_inspect", lambda *a, **kw: pytest.fail("재검사"))
    dash.refresh_history()
    dash._history.clear()
    dash.restore_recovery(tmp_path)
    client = TestClient(app)
    monkeypatch.setattr(dash.settings, "API_KEY", "test-history")
    url = "/api/records/history?state=partial"
    assert client.get(url).status_code == 401
    headers = {"X-API-Key": "test-history"}
    (entry,) = client.get(url, headers=headers).json()["data"]
    assert entry == client.get("/api/records/active", headers=headers).json()["recent"][0]
    (part,) = entry["parts"]
    assert part["quality"]["height"] == 64 and part["quality"]["video_packets"] == 25
    assert part["result"] == "ok" and part["availability"] == "present"
    assert entry["copy_done"] == 1 and mi._identity(path) == identity


def test_match_running_reports_by_identity(rec):
    path = rec.output_path
    dash.remember(rec, "첫 채널")
    sample = dict(state="running", path=str(path), source_identity=mi._identity(path))
    first, second = dash.attach_recordings([sample, dict(sample, source_identity=[1, 2, 3, 4])])
    assert first["recording_id"] == rec.recording_id and first["name"] == "첫 채널"
    assert "recording_id" not in second and "source_identity" not in first


@pytest.mark.asyncio
async def test_partial_history_keeps_zero_byte_retry(rec, tmp_path, monkeypatch):
    from pathlib import Path
    from unittest.mock import AsyncMock

    from app.services import direct_recovery as dr
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(dash.settings, "REMUXER_ENABLED", True)
    monkeypatch.setattr(dr.StorageManager, "check_disk_before_recording", lambda **kw: True)
    monkeypatch.setattr(dr, "send_error_alert", AsyncMock())
    manager = RecorderManager("empty")
    assert manager.try_mark_recording()
    manager.output_path = str(rec.output_path)
    recovery = manager.recovery = dr.DirectRecovery("one", None, None)
    recovery._check = AsyncMock(
        side_effect=[{"status": "OPEN", "broadcast_id": "one"}, {"confirmed_end": True}]
    )

    async def disconnect(cmd, name):
        Path(cmd[-1]).touch()
        return 1, b""

    monkeypatch.setattr(manager, "_execute_subprocess", disconnect)
    await recovery.finish(manager, [manager.output_path], "demo", 0, b"")
    dash.remember(manager, "demo")
    dash.refresh_history()
    (row,) = history.search()["data"]
    assert row["state"] == "partial" and row.get("copy_total") == 2
    assert [part["size_bytes"] for part in row["parts"]] == [6, 0]
    assert row["copy_done"] == 0 and dash.recent()[0]["copy_state"] == row["copy_state"]


def test_partial_source_mismatch(rec, tmp_path):
    path = rec.output_path
    rec.recovery = SimpleNamespace(status="partial", reconnects=0, gaps=[])
    ticket = preserved.record(
        tmp_path, rec.recording_id, {path: [1, 2, 3, 4]}, "end_unknown", 1, "not_joined"
    )
    assert ticket
    dash.remember(rec, "원본")
    assert "copy_state" not in dash.recent()[0]


def test_failed_merge_shows_fallback_retry(rec, tmp_path):
    rec.recovery = SimpleNamespace(status="partial", reconnects=1, gaps=[])
    path = rec.output_path
    ticket = preserved.record(
        tmp_path, rec.recording_id, {path: mi._identity(path)}, "end_unknown", 1, "deferred"
    )
    ticket.with_suffix(".recover").write_bytes(ticket.read_bytes())
    ticket.with_suffix(".started").touch()
    assert not preserved.recovering(ticket)
    dash.remember(rec, "복구")
    dash.refresh_history()
    (row,) = history.search()["data"]
    assert row["state"] == "partial" and row["retryable"] is True
    assert dash.recent()[0]["copy_state"] == "review"


def test_basic_output_survives_source_removal(rec, tmp_path, monkeypatch):
    path = rec.output_path
    target = path.with_suffix(".mp4")
    target.write_bytes(b"\0\0\0\x0cmdatcopy")
    mi.protect(tmp_path, path)
    monkeypatch.setattr(mi, "_has_video_packet", lambda p: True)
    dash.remember(rec, "기본")
    assert mi.basic_generated(
        tmp_path, path, mi.basic_source(tmp_path, path), target, copy_seconds=1.25
    )
    path.unlink()
    dash.refresh_history()
    (row,) = history.search()["data"]
    assert row["state"] == "basic_ok" and row["parts"][0]["filename"] == target.name
    assert row["parts"][0]["timings"] == {"copy": 1.25}


def test_full_copy_time(rec, tmp_path, valid_media):
    path = rec.output_path
    target = path.with_suffix(".mp4")
    target.write_bytes(b"target")
    assert mi.protect(tmp_path, path)
    dash.remember(rec, "일반")
    assert mi.finish_generated(tmp_path, [path], target, copy_seconds=2.25)
    dash.refresh_history()
    (row,) = history.search()["data"]
    assert row["parts"][0]["timings"]["copy"] == 2.25


def test_delayed_result_outside_recent(rec, tmp_path, valid_media):
    path = rec.output_path
    assert mi.protect(tmp_path, path)
    dash.remember(rec, "처음")
    for i in range(11):
        rec.recording_id = f"{i:032x}"
        rec.capture_ended_at += 1
        rec.output_path = tmp_path / f"{i}.ts"
        dash.remember(rec, "다음")
    assert mi.finish(tmp_path, [], path)
    dash.refresh_history()
    assert history.search(channel="처음")["data"][0]["state"] == "ok"


def test_no_external_paths_and_failure_fallback(rec, tmp_path, monkeypatch):
    rec.output_path = tmp_path.parent / "secret.mp4"
    dash.remember(rec, "https://example.invalid/private")
    text = json.dumps(history.search())
    assert "private" not in text and "secret" not in text
    monkeypatch.setattr(history, "DB_PATH", tmp_path)
    rec.recording_id = "b" * 32
    dash.remember(rec, "안전")
    assert dash.recent()[0]["name"] == "안전"
    assert TestClient(app).get("/api/records/history").status_code == 503
