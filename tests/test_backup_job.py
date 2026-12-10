"""주간 백업 잡 계약 (quick-wins #1)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.asyncio
async def test_backup_creates_archive_and_spawns_upload(monkeypatch):
    from app.services import scheduler as sched

    monkeypatch.setattr(sched, "_backup_paths", lambda: ("/data", "/backups"))
    spawned = []

    def fake_spawn(coro, **kwargs):
        spawned.append(kwargs)
        coro.close()  # 미대기 코루틴 경고 방지

    with (
        patch("scripts.backup_data.run_backup", return_value="/backups/data-x.zip") as bk,
        patch.object(sched, "upload_file", new=AsyncMock()) as up,
        patch.object(sched, "spawn_background_task", side_effect=fake_spawn),
    ):
        await sched.run_scheduled_backup()

    bk.assert_called_once_with("/data", "/backups", 20)
    up.assert_called_once_with("/backups/data-x.zip", "backup")
    assert spawned == [{"name": "backup-upload"}]


@pytest.mark.asyncio
async def test_backup_failure_is_swallowed(monkeypatch):
    from app.services import scheduler as sched

    monkeypatch.setattr(sched, "_backup_paths", lambda: ("/data", "/backups"))
    with patch("scripts.backup_data.run_backup", side_effect=OSError("disk full")):
        await sched.run_scheduled_backup()  # 예외가 밖으로 나오면 FAIL
