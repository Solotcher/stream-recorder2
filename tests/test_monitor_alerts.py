"""디스크·쿠키 모니터 알림 계약 (quick-wins #2/#5)."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.mark.asyncio
async def test_disk_critical_alerts_once(monkeypatch):
    from app.services import monitor_service as ms

    async def fake_health():
        return {"status": "critical", "percent_used": 96.5, "free_gb": 1.0}

    monkeypatch.setattr(ms, "check_disk_health", fake_health)
    monkeypatch.setattr(ms, "_disk_alert_gate", ms.FailureStreakGate())
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_disk_usage_and_alert()
        await ms.check_disk_usage_and_alert()
    alert.assert_awaited_once()  # streak 내 1회만


@pytest.mark.asyncio
async def test_disk_warning_no_alert_and_resets_gate(monkeypatch):
    from app.services import monitor_service as ms

    async def fake_health():
        return {"status": "warning", "percent_used": 85.0, "free_gb": 20.0}

    gate = ms.FailureStreakGate()
    assert gate.should_alert("disk_critical") is True  # 이미 알림한 상태를 만들고
    monkeypatch.setattr(ms, "_disk_alert_gate", gate)
    monkeypatch.setattr(ms, "check_disk_health", fake_health)
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_disk_usage_and_alert()
    alert.assert_not_awaited()
    assert gate.should_alert("disk_critical") is True  # reset 후 다시 알림 자격


@pytest.mark.asyncio
async def test_disabled_soop_skips_background_cookie_probe(monkeypatch):
    from app.services import monitor_service as ms

    with patch.object(ms, "get_platform_cookies", return_value={}) as load:
        await ms.check_cookie_expiry()
        load.assert_called_once_with("chzzk")
        monkeypatch.setattr(ms.settings, "SOOP_AUTO_ENABLED", True)
        await ms.check_cookie_expiry()
        load.assert_any_call("soop")


@pytest.mark.asyncio
async def test_cookie_expired_alerts_failed_platform_only(monkeypatch):
    from app.services import monitor_service as ms

    monkeypatch.setattr(ms, "get_platform_cookies", lambda p: {"x": "y"})
    monkeypatch.setattr(
        ms,
        "_COOKIE_VALIDATORS",
        {
            "soop": lambda cookies: {"ok": True, "status": "ok"},
            "chzzk": lambda cookies: {"ok": False, "status": "expired"},
        },
    )
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_cookie_expiry()
    assert alert.await_count == 1
    assert "chzzk" in str(alert.await_args.args)


@pytest.mark.asyncio
async def test_cookie_empty_and_network_error_are_silent(monkeypatch):
    from app.services import monitor_service as ms

    monkeypatch.setattr(ms, "get_platform_cookies", lambda p: {} if p == "soop" else {"x": "y"})

    def boom(cookies):
        raise RuntimeError("net down")

    monkeypatch.setattr(ms, "_COOKIE_VALIDATORS", {"soop": lambda c: {"ok": True}, "chzzk": boom})
    with patch.object(ms, "send_error_alert", new=AsyncMock()) as alert:
        await ms.check_cookie_expiry()
    alert.assert_not_awaited()
