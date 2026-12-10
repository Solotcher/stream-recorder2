"""SOOP/chzzk 쿠키 검증 엔드포인트 계약 테스트 (POST /api/cookies/{platform}/validate)."""

import threading
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def disable_api_key():
    with patch("app.core.config.settings.API_KEY", ""):
        yield


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_validate_soop_endpoint_valid(client):
    with patch(
        "app.api.config_routes.validate_soop_cookie",
        return_value={"ok": True, "status": "valid", "message": "쿠키가 유효합니다"},
    ):
        r = client.post("/api/cookies/soop/validate")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["status"] == "valid"


def test_validate_chzzk_endpoint_wired(client):
    with patch(
        "app.api.config_routes.validate_chzzk_cookie",
        return_value={"ok": True, "status": "valid", "message": "정상"},
    ):
        r = client.post("/api/cookies/chzzk/validate")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_validate_unknown_platform_400(client):
    r = client.post("/api/cookies/naver/validate")
    assert r.status_code == 400


# ── SOOP 프로브 채널 설정 계약 (공개 배포 기본 — 코드에 방송인 고정 없음) ──────


def test_soop_probe_without_config_is_unverifiable(monkeypatch):
    """SOOP_PROBE_CHANNEL 미설정 시 네트워크 호출 없이 unverifiable 반환."""
    from app.utils import cookie_manager as cm

    monkeypatch.setattr(cm.settings, "SOOP_PROBE_CHANNEL", "")
    with patch.object(cm, "_probe_live_api") as probe:
        result = cm.validate_soop_cookie(cookies={"AuthTicket": "v1"})
    assert result["ok"] is False
    assert result["status"] == "unverifiable"
    probe.assert_not_called()


def test_soop_probe_uses_configured_channel(monkeypatch):
    """설정된 프로브 채널로 player_live_api를 호출해 RESULT를 판정한다."""
    from app.utils import cookie_manager as cm

    captured = {}

    def fake_probe(bid, cookie_header):
        captured["bid"] = bid
        return {"CHANNEL": {"RESULT": 1}}

    monkeypatch.setattr(cm.settings, "SOOP_PROBE_CHANNEL", "probe_bj")
    with patch.object(cm, "_probe_live_api", side_effect=fake_probe):
        result = cm.validate_soop_cookie(cookies={"AuthTicket": "v1"})
    assert captured["bid"] == "probe_bj"
    assert result["ok"] is True
    assert result["status"] == "valid"


# ── 루프 봉쇄 방지 (검수 I5 — 동기 HTTP 검증을 워커 스레드로) ────────────────


@pytest.mark.asyncio
async def test_validate_runs_in_worker_thread(monkeypatch):
    """쿠키 검증(동기 httpx/urlopen 포함)은 이벤트 루프가 아닌 스레드에서 실행된다."""
    from app.api import config_routes

    def fake_validator():
        return {
            "ok": True,
            "in_worker_thread": threading.current_thread() is not threading.main_thread(),
        }

    monkeypatch.setattr(config_routes, "validate_soop_cookie", fake_validator)
    result = await config_routes.validate_cookie("soop")
    assert result["in_worker_thread"] is True, "검증이 이벤트 루프 스레드에서 직접 실행됐다"
