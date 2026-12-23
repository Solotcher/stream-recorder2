import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.core import config_validator as validator
from app.services import monitor_service as monitor
from app.utils import cookie_manager


def test_failed_cookie_save_is_not_success(monkeypatch):
    monkeypatch.setattr(cookie_manager, "load_all_cookies", lambda **kw: {})
    monkeypatch.setattr(cookie_manager, "save_all_cookies", lambda _: False)
    with pytest.raises(OSError):
        cookie_manager.update_platform_cookies("kick", {})


def test_damaged_cookie_file_survives_update(tmp_path, monkeypatch):
    path = tmp_path / "cookies.json"
    path.write_bytes(b"{")
    monkeypatch.setattr(cookie_manager, "COOKIE_FILE", str(path))
    with pytest.raises(OSError):
        cookie_manager.update_platform_cookies("kick", {})
    assert path.read_bytes() == b"{"


def test_guard_shared_by_output_directory(tmp_path, monkeypatch):
    from scripts import remuxer

    monkeypatch.setattr(remuxer.RemuxConfig, "WATCH_DIR", str(tmp_path))
    with remuxer.integrity.claim(tmp_path, tmp_path / ".remuxer") as held:
        assert held
        with (
            patch.object(remuxer, "RemuxWorker", side_effect=AssertionError("duplicate")),
            pytest.raises(SystemExit),
        ):
            remuxer.main()


def test_channel_rows(monkeypatch):
    rows = [
        {"id": "one", "platform": "kick"},
        {"id": "chzzk:one", "platform": "chzzk"},
        {"id": "legacy", "platform": "retired"},
    ]
    monkeypatch.setattr("app.utils.channel_db.get_all_channels", lambda: rows)
    warnings = []
    assert validator._validate_channels(warnings, []) == 2
    assert not warnings
    rows.extend([rows[0], {"id": "", "platform": "kick"}, {"id": "two"}])
    validator._validate_channels(warnings, [])
    assert len(warnings) == 3


def test_rclone_only_when_configured(monkeypatch):
    monkeypatch.setattr(validator.settings, "RCLONE_PATH", "missing-tool-1602")
    for remote, expected in [("", False), ("   ", False), ("drive:", True)]:
        monkeypatch.setattr(validator.settings, "RCLONE_REMOTE", remote)
        warnings = []
        validator._validate_dependencies(warnings, [])
        assert any("rclone" in w for w in warnings) == expected


@pytest.mark.asyncio
async def test_first_worker_reply_suffices():
    with patch("app.worker.celery_app.celery_app") as worker:
        worker.control.ping.return_value = [{"w": {"ok": "pong"}}]
        assert (await monitor.check_celery_health())["status"] == "ok"
        worker.control.ping.assert_called_once_with(timeout=1.5, limit=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "free,expected,space",
    [
        (116, "healthy", "ok"),
        (10, "healthy", "ok"),
        (9, "degraded", "low"),
        (5, "degraded", "low"),
        (4, "degraded", "blocked"),
    ],
)
async def test_disk_advisory(monkeypatch, free, expected, space):
    for name in ("check_celery_health", "check_redis_health"):
        monkeypatch.setattr(monitor, name, AsyncMock(return_value={"status": "ok"}))
    gb = 1024**3
    total = round(free / 0.125)
    usage = SimpleNamespace(total=total * gb, used=(total - free) * gb, free=free * gb)
    monkeypatch.setattr(monitor.shutil, "disk_usage", lambda _: usage)
    health = await monitor.check_system_health()
    assert health["status"] == expected
    assert health["components"]["disk"]["status"] == "warning"
    assert health["components"]["disk"]["recording_space"] == space


@pytest.mark.asyncio
async def test_concurrent_dashboard_requests_share_one_probe(monkeypatch):
    from app.api import health

    async def probe():
        await asyncio.sleep(0)
        return {"status": "healthy", "components": {}}

    check = AsyncMock(side_effect=probe)
    monkeypatch.setattr(health, "check_system_health", check)
    monkeypatch.setattr(health, "_health_cache", None)
    monkeypatch.setattr(health, "_health_cached_at", 0)
    await asyncio.gather(health.health_check(), health.health_check())
    assert check.await_count == 1
    await health.health_ready()
    assert check.await_count == 2
