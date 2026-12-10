"""인증 범위 확대 검증: /api 외 데이터 라우트도 X-API-Key를 요구해야 한다."""

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.mark.parametrize("path", ["/api/channels", "/api/config", "/metrics"])
def test_protected_routes_reject_missing_key(path, monkeypatch):
    """API_KEY 설정 시 무키 요청은 401이어야 한다(/metrics 포함)."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    resp = client.get(path)
    assert resp.status_code == 401


@pytest.mark.parametrize("path", ["/api/channels", "/metrics"])
def test_protected_routes_accept_valid_key(path, monkeypatch):
    """올바른 X-API-Key 헤더가 있으면 200이어야 한다."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    resp = client.get(path, headers={"X-API-Key": "secret-key"})
    assert resp.status_code == 200


def test_health_always_public(monkeypatch):
    """Docker HEALTHCHECK 대상 /api/health는 키 없이도 공개된다."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    assert client.get("/api/health").status_code == 200


def test_dashboard_shell_public(monkeypatch):
    """정적 셸(/, /static)은 브라우저 내비게이션 특성상 공개 유지한다(데이터 엔드포인트만 보호)."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    assert client.get("/").status_code == 200


def test_favicon_not_auth_gated(monkeypatch):
    """브라우저 자동 요청 /favicon.ico는 401로 막지 않는다(deferred #20)."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    assert client.get("/favicon.ico").status_code != 401


def test_auth_disabled_when_key_empty(monkeypatch):
    """API_KEY가 빈 값이면 기존 개발 모드대로 인증이 비활성화된다."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "")
    assert client.get("/api/channels").status_code == 200


def test_rate_limit_runs_before_auth(monkeypatch):
    """미들웨어 실행 순서 검증: 인증 실패 응답에도 trace id 헤더가 부착되어야 한다
    (trace가 auth보다 바깥에서 실행됨을 간접 확인)."""
    monkeypatch.setattr("app.core.config.settings.API_KEY", "secret-key")
    resp = client.get("/api/channels")
    assert resp.headers.get("x-trace-id", "").startswith("API-")
