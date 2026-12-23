"""chzzk 쿠키 검증 엔드포인트 계약 테스트 (POST /api/cookies/{platform}/validate)."""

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


@pytest.mark.asyncio
async def test_validate_runs_in_worker_thread(monkeypatch):
    """쿠키 검증(동기 httpx/urlopen 포함)은 이벤트 루프가 아닌 스레드에서 실행된다."""
    from app.api import config_routes

    def fake_validator():
        return {
            "ok": True,
            "in_worker_thread": threading.current_thread() is not threading.main_thread(),
        }

    monkeypatch.setattr(config_routes, "validate_chzzk_cookie", fake_validator)
    result = await config_routes.validate_cookie("chzzk")
    assert result["in_worker_thread"] is True, "검증이 이벤트 루프 스레드에서 직접 실행됐다"
