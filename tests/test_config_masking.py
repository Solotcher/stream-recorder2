"""/api/config 시크릿 마스킹 일관화 검증 (D-12) — 조회 마스킹 + 저장 가드."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def disable_api_key():
    with patch("app.core.config.settings.API_KEY", ""):
        yield


@pytest.mark.parametrize(
    "field,raw",
    [
        ("TELEGRAM_BOT_TOKEN", "1234567890:AAHxx-super-secret-token"),
        ("TELEGRAM_CHAT_ID", "987654321"),
        ("RCLONE_REMOTE", "my-remote:secret-bucket"),
    ],
)
def test_get_config_masks_every_secret(field, raw):
    """모든 시크릿 필드가 마스킹되어 원문이 응답에 노출되지 않는다."""
    with patch(f"app.core.config.settings.{field}", raw):
        data = client.get("/api/config").json()["data"]

    assert raw not in data[field], f"{field} 원문 노출!"
    assert "***" in data[field]


def test_get_config_masks_short_token():
    """10자 이하 토큰도 마스킹된다 (구버전은 원문 그대로 반환)."""
    with patch("app.core.config.settings.TELEGRAM_BOT_TOKEN", "short1"):
        data = client.get("/api/config").json()["data"]

    assert data["TELEGRAM_BOT_TOKEN"] == "***"


def test_post_config_skips_masked_roundtrip(monkeypatch):
    """대시보드가 마스킹값을 그대로 POST해도 원본이 덮어써지지 않는다."""
    written = {}
    monkeypatch.setattr(
        "app.utils.env_manager.update_env_file", lambda updates: written.update(updates)
    )

    resp = client.post(
        "/api/config",
        json={
            "TELEGRAM_BOT_TOKEN": "123456789***",
            "TELEGRAM_CHAT_ID": "***",
            "RCLONE_REMOTE": "my-***",
            "FILENAME_PATTERN": "{date}_{streamer}",
        },
    )
    assert resp.status_code == 200
    assert "TELEGRAM_BOT_TOKEN" not in written
    assert "TELEGRAM_CHAT_ID" not in written
    assert "RCLONE_REMOTE" not in written
    assert written["FILENAME_PATTERN"] == "{date}_{streamer}"


def test_post_config_accepts_new_secret(monkeypatch):
    """새 시크릿 값(마스크 아님)은 정상적으로 기록된다."""
    written = {}
    monkeypatch.setattr(
        "app.utils.env_manager.update_env_file", lambda updates: written.update(updates)
    )

    resp = client.post("/api/config", json={"RCLONE_REMOTE": "new-remote:bucket"})
    assert resp.status_code == 200
    assert written["RCLONE_REMOTE"] == "new-remote:bucket"
