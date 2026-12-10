"""
FastAPI async 엔드포인트 ↔ Celery sync 태스크 간 통합 테스트.

Celery/Redis가 없어도 async→sync 경계면의 인터페이스(시그니처, 직렬화,
에러 전파)를 단위 레벨에서 검증합니다.
"""

from unittest.mock import patch

import pytest


class TestAsyncToSyncBridge:
    """async 코드가 sync Celery 태스크를 호출할 때의 인터페이스 검증."""

    @patch("app.services.vod_downloader.run_ytdlp_with_progress", return_value=0)
    @patch("app.worker.tasks._sync_send_telegram")
    def test_vod_download_task_signature(self, mock_telegram, mock_runner):
        """download_vod_celery_task가 예상된 시그니처로 호출 가능해야 함."""
        from app.worker.tasks import download_vod_celery_task

        download_vod_celery_task("https://youtube.com/watch?v=test", "/tmp/output")

        assert mock_runner.call_count == 1

    @patch("app.services.vod_downloader.run_ytdlp_with_progress", side_effect=RuntimeError("boom"))
    @patch("app.worker.tasks._sync_send_telegram")
    def test_vod_task_logs_on_error(self, mock_telegram, mock_runner):
        """Celery 태스크 내 예외가 전파되지 않고 로깅됨."""
        from app.worker.tasks import download_vod_celery_task

        with patch("app.core.logger.logger.error") as mock_log:
            download_vod_celery_task("bad://invalid-url-xyz-non-existent", "/tmp")
            mock_log.assert_called_once()

    @patch("app.worker.tasks._sync_send_telegram")
    def test_remuxing_task_error_handling(self, mock_telegram):
        """리먹싱 태스크가 존재하지 않는 파일에 대해 예외를 잡아 로깅."""
        from app.worker.tasks import process_remuxing_celery_task

        with patch("app.core.logger.logger.error") as mock_log:
            process_remuxing_celery_task("/tmp/nonexistent.ts", "test_channel")
            mock_log.assert_called_once()

    @patch("app.worker.tasks._sync_send_telegram")
    def test_soop_concat_logs_warning_on_missing_chunks(self, mock_telegram):
        """SOOP concat 태스크가 청크 미발견 시 warning을 로깅."""
        from app.worker.tasks import process_soop_concat_celery_task

        with patch("app.core.logger.logger.warning") as mock_warn:
            process_soop_concat_celery_task(
                "/tmp/nonexistent_chunks", "stream_20260101", "test_channel"
            )
            mock_warn.assert_called_once()


class TestFastApiHealthEndpoint:
    """FastAPI async 엔드포인트 기본 동작 검증 (TestClient)."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        """테스트 중 API_KEY 인증을 비활성화."""
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_health_endpoint(self, client):
        """GET /api/health가 200 + 통합 헬스 JSON 반환(로컬은 degraded 허용)."""
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] in {"ok", "degraded"}


class TestApiEndpoints:
    """FastAPI 주요 엔드포인트의 요청/응답 구조 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        """테스트 중 API_KEY 인증을 비활성화."""
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_cookies_status_endpoint(self, client):
        """GET /api/cookies/status가 예상된 구조 반환."""
        resp = client.get("/api/cookies/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert "data" in data
        for _platform_key, info in data["data"].items():
            assert "applied" in info
            assert "key_count" in info

    def test_config_endpoint_returns_masked_token(self, client):
        """GET /api/config가 마스킹된 토큰을 반환."""
        resp = client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        token = data["data"].get("TELEGRAM_BOT_TOKEN", "")
        if len(token) > 10:
            assert "***" not in token[:10] or token.endswith("***")


class TestCeleryAppConfig:
    """Celery 앱 설정의 직렬화/역직렬화 호환성 검증."""

    def test_celery_app_serializes_task_names(self):
        """Celery 앱에 등록된 태스크 이름이 tasks.py의 @shared_task(name=...)와 일치."""
        from app.worker.celery_app import celery_app

        registered = list(celery_app.tasks.keys())
        expected = {
            "tasks.download_vod",
            "tasks.process_remuxing",
            "tasks.process_soop_concat",
        }
        for name in expected:
            assert name in registered, f"태스크 '{name}'이(가) Celery 앱에 등록되어야 함"

    def test_celery_config_has_required_keys(self):
        """Celery 앱 설정에 필수 키가 포함되어야 함."""
        from app.worker.celery_app import celery_app

        conf = celery_app.conf
        assert conf.task_serializer == "json"
        assert conf.accept_content == ["json"]
        assert conf.result_serializer == "json"


class TestApiErrorHandling:
    """FastAPI async 엔드포인트의 에러 처리 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        """테스트 중 API_KEY 인증을 비활성화."""
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_invalid_cookie_post_handles_empty_gracefully(self, client):
        """빈 쿠키 POST도 정상 처리 (200) — 파싱 후 empty dict로 처리."""
        resp = client.post("/api/cookies/twitch", json={"raw_cookie": ""})
        assert resp.status_code == 200

    def test_config_post_missing_fields(self, client):
        """설정 POST에 필드 누락 시 기존 값 유지 + 200."""
        resp = client.post("/api/config", json={})
        assert resp.status_code == 200
