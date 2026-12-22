"""
API 모듈별 엔드포인트 단위 테스트.

channels, recordings, vod, log-level 라우터의 요청/응답 구조와
에러 처리를 각 라우터 모듈 단위로 검증합니다.

참고: 모든 라우터는 app/main.py에서 prefix="/api"로 마운트됩니다.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ------------------------------------------------------------------
# Channels API tests
# ------------------------------------------------------------------


class TestChannelsApi:
    """GET/POST/DELETE /api/channels 엔드포인트 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    @patch("app.api.channels.get_all_channels")
    def test_get_channels_list(self, mock_get_all, client):
        """GET /api/channels가 채널 목록 + is_recording 상태를 반환."""
        mock_get_all.return_value = [
            {"id": "ch1", "platform": "twitch", "name": "Tester"},
            {"id": "ch2", "platform": "chzzk", "name": "테스터"},
        ]
        with patch("app.api.channels.RecorderManager.get_instance") as mock_get_rec:
            rec1 = MagicMock()
            rec1.is_recording = True
            rec2 = MagicMock()
            rec2.is_recording = False
            mock_get_rec.side_effect = [rec1, rec2]

            resp = client.get("/api/channels")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "success"
            assert len(data["data"]) == 2
            assert data["data"][0]["is_recording"] is True
            assert data["data"][1]["is_recording"] is False

    @patch("app.api.channels.validate_channel_id")
    @patch("app.api.channels.add_channel")
    @patch("app.api.channels.broadcast_event")
    def test_register_channel_success(self, mock_broadcast, mock_add, mock_validate, client):
        """POST /api/channels가 채널 등록 성공 시 200 + status=success."""
        mock_validate.return_value = "valid_channel_id"
        mock_add.return_value = True

        with patch("app.api.channels.get_platform_cookies") as mock_cookies:
            mock_cookies.return_value = {}
            with patch("app.services.scheduler.EXTRACTOR_MAP", {}):
                resp = client.post(
                    "/api/channels",
                    json={
                        "platform": "twitch",
                        "id": "testuser",
                        "name": "Test User",
                        "resolution": "best",
                    },
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["status"] == "success"
                mock_broadcast.assert_called_once()

    @patch("app.api.channels.validate_channel_id")
    @patch("app.api.channels.add_channel")
    def test_register_channel_duplicate(self, mock_add, mock_validate, client):
        """POST /api/channels가 중복 채널에 대해 400 반환."""
        mock_validate.return_value = "valid_channel_id"
        mock_add.return_value = False

        with (
            patch("app.api.channels.get_platform_cookies", return_value={}),
            patch("app.services.scheduler.EXTRACTOR_MAP", {}),
        ):
            resp = client.post(
                "/api/channels", json={"platform": "twitch", "id": "dupe", "name": "Dupe"}
            )
            assert resp.status_code == 400

    @patch("app.api.channels.validate_channel_id")
    def test_register_channel_invalid_id(self, mock_validate, client):
        """POST /api/channels가 validate_channel_id 예외에 대해 400 반환."""
        mock_validate.side_effect = ValueError("bad id")

        resp = client.post(
            "/api/channels", json={"platform": "chzzk", "id": "bad/id/string", "name": "Bad"}
        )
        assert resp.status_code == 400

    @patch("app.api.channels.delete_channel")
    @patch("app.api.channels.broadcast_event")
    def test_delete_channel(self, mock_broadcast, mock_delete, client):
        """DELETE /api/channels/{id}가 채널 삭제 성공 시 200 반환."""
        resp = client.delete("/api/channels/test_ch_123")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        mock_delete.assert_called_once_with("test_ch_123")
        mock_broadcast.assert_called_once()


# ------------------------------------------------------------------
# Recordings API tests
# ------------------------------------------------------------------


class TestRecordingsApi:
    """GET/POST /api/records/active, manual start/stop 등 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    @patch("app.api.recordings.RecorderManager._instances", new_callable=dict)
    @patch("app.api.recordings.SessionManager.get_session")
    def test_get_active_records_empty(self, mock_get_session, mock_instances, client):
        """GET /api/records/active가 녹화 없는 경우 빈 리스트 반환."""
        mock_instances.clear()
        resp = client.get("/api/records/active")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert data["data"] == []

    @patch("app.api.recordings.RecorderManager._instances", new_callable=dict)
    @patch("app.api.recordings.SessionManager.get_session")
    def test_get_active_records_with_entries(self, mock_get_session, mock_instances, client):
        """GET /api/records/active가 활성 녹화 정보를 반환."""
        rec = MagicMock()
        rec.is_recording = True
        mock_instances["ch_active"] = rec
        rec.output_path = "private-file.ts"
        rec.recovery = None

        session = MagicMock()
        session.started_at = MagicMock()
        session.started_at.isoformat.return_value = "2026-07-17T10:00:00"
        session.platform = "twitch"
        session.channel_name = "ActiveStreamer"
        session.title = "Live Now!"
        session.category = "Gaming"
        session.record_type = "scheduled"
        mock_get_session.return_value = session

        resp = client.get("/api/records/active")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["data"]) == 1
        entry = data["data"][0]
        assert entry["id"] == "ch_active"
        assert entry["is_recording"] is True
        assert entry["title"] == "Live Now!"
        assert entry["size_bytes"] is None and entry["reconnects"] is None
        assert "private-file" not in resp.text
        assert isinstance(data["recent"], list) and data["disk_seconds"] is None

    @patch("app.api.recordings.RecorderManager.get_instance")
    @patch("app.api.recordings.validate_channel_id")
    @patch("app.api.recordings.get_platform_cookies")
    def test_manual_record_start(self, mock_cookies, mock_validate, mock_get_rec, client):
        """POST /api/records/manual/start가 올바른 파라미터로 수동 녹화 시작."""
        mock_validate.return_value = "valid_id"
        mock_cookies.return_value = {}
        rec = MagicMock()
        rec.is_recording = False
        mock_get_rec.return_value = rec

        with patch("app.services.scheduler.EXTRACTOR_MAP", {"twitch": MagicMock()}):
            ext_instance = MagicMock()
            ext_instance.is_live = AsyncMock(return_value=True)
            ext_instance.get_metadata = AsyncMock(return_value={"channel_name": "LiveStreamer"})
            mock_cls = MagicMock(return_value=ext_instance)
            with (
                patch.dict("app.services.scheduler.EXTRACTOR_MAP", {"twitch": mock_cls}),
                patch("app.services.scheduler.trigger_recording"),
            ):
                resp = client.post(
                    "/api/records/manual/start",
                    json={
                        "platform": "twitch",
                        "id": "livestreamer",
                        "name": "Live Streamer",
                        "resolution": "720p",
                    },
                )
                assert resp.status_code == 200
                data = resp.json()
                assert data["status"] == "success"
                assert "녹화 시작됨" in data["message"]

    @patch("app.api.recordings.RecorderManager.get_instance")
    def test_manual_record_already_recording(self, mock_get_rec, client):
        """POST /api/records/manual/start가 이미 녹화 중이면 중복 방지."""
        mock_get_rec.return_value = MagicMock(is_recording=True)

        with (
            patch("app.api.recordings.validate_channel_id", return_value="v"),
            patch("app.api.recordings.get_platform_cookies", return_value={}),
            patch("app.services.scheduler.EXTRACTOR_MAP", {"twitch": MagicMock()}),
        ):
            resp = client.post(
                "/api/records/manual/start",
                json={"platform": "twitch", "id": "already_rec", "name": "Already"},
            )
            assert resp.status_code == 200
            assert "이미 녹화 중입니다" in resp.json()["message"]

    @patch("app.api.recordings.get_channel")
    @patch("app.api.recordings.RecorderManager.get_instance")
    @patch("app.api.recordings.validate_channel_id")
    @patch("app.api.recordings.get_platform_cookies")
    def test_channel_start(self, mock_cookies, mock_validate, mock_get_rec, mock_get_ch, client):
        """POST /api/channel/{id}/start가 DB 채널 조회 후 강제 녹화 시작."""
        mock_get_ch.return_value = {
            "platform": "soop",
            "name": "SoopStreamer",
            "resolution": "1080p",
        }
        mock_validate.return_value = "v"
        mock_cookies.return_value = {}
        rec = MagicMock()
        rec.is_recording = False
        mock_get_rec.return_value = rec

        ext_instance = MagicMock()
        ext_instance.is_live = AsyncMock(return_value=True)
        ext_instance.get_metadata = AsyncMock(return_value={"channel_name": "SoopStreamer"})
        mock_cls = MagicMock(return_value=ext_instance)
        with (
            patch.dict("app.services.scheduler.EXTRACTOR_MAP", {"soop": mock_cls}),
            patch("app.services.scheduler.trigger_recording") as trigger,
        ):
            resp = client.post("/api/channel/soop_user/start")
            assert resp.status_code == 200
            assert "녹화 시작됨" in resp.json()["message"]
            mock_get_ch.assert_called_once_with("soop_user")
            trigger.assert_called_once()

    @patch("app.api.recordings.get_channel")
    def test_channel_start_not_found(self, mock_get_ch, client):
        """POST /api/channel/{id}/start가 존재하지 않는 채널에 404 반환."""
        mock_get_ch.return_value = None
        resp = client.post("/api/channel/nonexistent/start")
        assert resp.status_code == 404

    @patch("app.api.recordings.sanitize_basic")
    @patch("app.api.recordings.RecorderManager.get_instance")
    def test_channel_stop_recording(self, mock_get_rec, mock_sanitize, client):
        """POST /api/channel/{id}/stop가 녹화 중인 채널을 종료."""
        mock_sanitize.return_value = "valid_id"
        rec = MagicMock()
        rec.is_recording = True
        rec.stop_record = AsyncMock()
        mock_get_rec.return_value = rec

        resp = client.post("/api/channel/my_channel/stop")
        assert resp.status_code == 200
        rec.stop_record.assert_called_once_with("사용자 강제 종료")

    @patch("app.api.recordings.sanitize_basic")
    @patch("app.api.recordings.RecorderManager.get_instance")
    @patch("app.api.recordings.SessionManager.end_session")
    @patch("app.api.recordings.broadcast_event")
    @patch("app.api.recordings.dispatch_soop_stop", new=AsyncMock(return_value=True))
    def test_channel_stop_delegated_requests_worker_stop(
        self, mock_broadcast, mock_end_session, mock_get_rec, mock_sanitize, client
    ):
        """POST /api/channel/{id}/stop 위임 녹화 → 워커 정지 요청 발행 (P2).

        위임 SOOP 녹화(process=None)는 요청 큐에 정지 제어 메시지를 발행한다.
        발행은 비동기 — 워커가 마감·변환·병합·텔레그램까지 기존 파이프라인으로
        처리하므로 세션 종료/방송은 여기서 하지 않는다 (awaiter 소유).
        """
        mock_sanitize.return_value = "valid_id"
        rec = MagicMock()
        rec.is_recording = True
        rec.process = None
        rec.stop_record = AsyncMock()
        mock_get_rec.return_value = rec

        resp = client.post("/api/channel/my_channel/stop")

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "stop_requested"
        # 효과 없는 stop_record 호출 금지 + 세션 종료는 워커 완료 후 러너가 수행
        rec.stop_record.assert_not_called()
        mock_end_session.assert_not_called()
        mock_broadcast.assert_not_called()

    @patch("app.api.recordings.sanitize_basic")
    @patch("app.api.recordings.RecorderManager.get_instance")
    @patch("app.api.recordings.SessionManager.end_session")
    @patch("app.api.recordings.broadcast_event")
    @patch("app.api.recordings.dispatch_soop_stop", new=AsyncMock(return_value=False))
    def test_channel_stop_delegated_publish_failure_reports_unsupported(
        self, mock_broadcast, mock_end_session, mock_get_rec, mock_sanitize, client
    ):
        """정지 요청 발행 실패(redis/워커 큐 불통) → unsupported — 정직한 실패 보고."""
        mock_sanitize.return_value = "valid_id"
        rec = MagicMock()
        rec.is_recording = True
        rec.process = None
        rec.stop_record = AsyncMock()
        mock_get_rec.return_value = rec

        resp = client.post("/api/channel/my_channel/stop")

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "unsupported"
        assert "전달 실패" in data["detail"]
        rec.stop_record.assert_not_called()
        mock_end_session.assert_not_called()
        mock_broadcast.assert_not_called()

    @patch("app.api.recordings.sanitize_basic")
    @patch("app.api.recordings.RecorderManager.get_instance")
    @patch("app.api.recordings.SessionManager.end_session")
    @patch("app.api.recordings.broadcast_event")
    def test_channel_stop_not_recording(
        self, mock_broadcast, mock_end_session, mock_get_rec, mock_sanitize, client
    ):
        """POST /api/channel/{id}/stop가 비녹화 상태에서도 방어 처리."""
        mock_sanitize.return_value = "valid_id"
        rec = MagicMock()
        rec.is_recording = False
        mock_get_rec.return_value = rec

        resp = client.post("/api/channel/my_channel/stop")
        assert resp.status_code == 200
        mock_end_session.assert_called_once_with("valid_id")
        mock_broadcast.assert_called_once()

    @patch("app.api.recordings.sanitize_basic")
    def test_channel_stop_invalid_id(self, mock_sanitize, client):
        """POST /api/channel/{id}/stop가 유효하지 않은 ID에 400 반환."""
        mock_sanitize.side_effect = ValueError("too long")
        resp = client.post("/api/channel/this_id_is_way_too_long_and_should_fail/stop")
        assert resp.status_code == 400


# ------------------------------------------------------------------
# VOD download API tests
# ------------------------------------------------------------------


class TestVodApi:
    """POST /api/vod/download 엔드포인트 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    @patch("app.core.config.settings.OUTPUT_DIR", "/tmp/output")
    def test_vod_download_success_celery(self, client):
        """POST /api/vod/download가 Celery 경로로 다운로드 시작."""
        with patch("app.worker.tasks.download_vod_celery_task") as mock_celery:
            mock_celery.apply_async = MagicMock()

            resp = client.post(
                "/api/vod/download", json={"url": "https://youtube.com/watch?v=test123"}
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "success"
            assert "Celery" in data["message"]
            mock_celery.apply_async.assert_called_once()

    @patch("app.core.config.settings.OUTPUT_DIR", "/tmp/output")
    def test_vod_download_fallback(self, client):
        """POST /api/vod/download가 Celery 실패 시 로컬 폴백으로 전환."""
        with patch("app.worker.tasks.download_vod_celery_task") as mock_celery:
            mock_celery.apply_async.side_effect = RuntimeError("No Redis")
            with patch("app.services.vod_downloader.download_vod_task") as mock_local:
                resp = client.post(
                    "/api/vod/download", json={"url": "https://youtube.com/watch?v=fallback_test"}
                )
                assert resp.status_code == 200
                data = resp.json()
                assert "로컬 시스템" in data["message"]
                mock_local.assert_called_once()

    @patch("app.worker.tasks.download_vod_celery_task")
    @patch("app.core.config.settings.OUTPUT_DIR", "/tmp/output")
    def test_vod_download_empty_url(self, mock_celery, client):
        """POST /api/vod/download가 빈 URL에 대해 400 반환."""
        resp = client.post("/api/vod/download", json={"url": ""})
        assert resp.status_code == 400

    def test_vod_download_missing_url_field(self, client):
        """POST /api/vod/download가 url 필드 누락 시 422 반환."""
        resp = client.post("/api/vod/download", json={})
        assert resp.status_code == 422


# ------------------------------------------------------------------
# Log Level API tests
# ------------------------------------------------------------------


class TestLogLevelApi:
    """GET/POST /api/log-level 엔드포인트 검증 (P3-T10 prefix 정리 후 실경로)."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    LOG_LEVEL_PATH = "/api/log-level"

    def test_get_log_level(self, client):
        """GET /api/api/log-level가 현재 로그 레벨과 debug_mode 반환."""
        with patch("app.api.log_level.logging.getLogger") as mock_get_logger:
            mock_logger = MagicMock()
            mock_logger.level = 20  # INFO
            mock_get_logger.return_value = mock_logger
            with patch("app.core.config.settings.DEBUG", False):
                resp = client.get(self.LOG_LEVEL_PATH)
                assert resp.status_code == 200
                data = resp.json()
                assert "level" in data
                assert "debug_mode" in data

    def test_set_log_level_valid(self, client):
        """POST /api/api/log-level가 유효한 레벨을 설정."""
        with patch("app.api.log_level.logging.getLogger") as mock_get_logger:
            mock_logger = MagicMock()
            mock_logger.handlers = [MagicMock()]
            mock_get_logger.return_value = mock_logger
            with (
                patch("app.api.log_level._persist_log_level_to_env") as mock_persist,
                patch("app.core.config.settings.DEBUG", False),
            ):
                resp = client.post(self.LOG_LEVEL_PATH, json={"level": "DEBUG"})
                assert resp.status_code == 200
                data = resp.json()
                assert data["level"] == "DEBUG"
                assert data["debug_mode"] is True
                mock_logger.setLevel.assert_called_once()
                for h in mock_logger.handlers:
                    h.setLevel.assert_called_once()
                mock_persist.assert_called_once_with("DEBUG")

    def test_set_log_level_invalid(self, client):
        """POST /api/api/log-level가 잘못된 레벨에 400 반환."""
        resp = client.post(self.LOG_LEVEL_PATH, json={"level": "TRACE"})
        assert resp.status_code == 400

    def test_set_log_level_info_disables_debug(self, client):
        """POST /api/api/log-level=INFO가 debug_mode를 False로 변경."""
        with patch("app.api.log_level.logging.getLogger") as mock_get_logger:
            mock_logger = MagicMock()
            mock_logger.handlers = []
            mock_get_logger.return_value = mock_logger
            with (
                patch("app.api.log_level._persist_log_level_to_env"),
                patch("app.core.config.settings.DEBUG", True),
            ):
                resp = client.post(self.LOG_LEVEL_PATH, json={"level": "INFO"})
                assert resp.status_code == 200
                data = resp.json()
                assert data["debug_mode"] is False


# ------------------------------------------------------------------
# API Key 인증 보호 테스트
# ------------------------------------------------------------------


class TestApiKeyProtection:
    """API_KEY 설정 시 모든 엔드포인트가 401을 반환하는지 검증."""

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_health_stays_public_for_docker_healthcheck(self, client):
        """ADR-006: Docker HEALTHCHECK 대상 /api/health는 키 없이도 공개."""
        resp = client.get("/api/health")
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_health_with_valid_auth(self, client):
        """API_KEY 설정 시 올바른 키로 접근 가능."""
        resp = client.get("/api/health", headers={"X-API-Key": "super-secret-key"})
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_channels_list_requires_auth(self, client):
        """API_KEY 설정 시 /api/channels가 401 반환."""
        resp = client.get("/api/channels")
        assert resp.status_code == 401

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_vod_download_requires_auth(self, client):
        """API_KEY 설정 시 /api/vod/download가 401 반환."""
        resp = client.post("/api/vod/download", json={"url": "https://..."})
        assert resp.status_code == 401

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_log_level_requires_auth(self, client):
        """API_KEY 설정 시 /api/api/log-level가 401 반환."""
        resp = client.get("/api/log-level")
        assert resp.status_code == 401

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_health_allows_with_correct_key(self, client):
        """API_KEY 설정 시 올바른 X-API-Key 헤더로 접근 가능."""
        resp = client.get("/api/health", headers={"X-API-Key": "super-secret-key"})
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "super-secret-key")
    def test_data_route_rejects_wrong_key(self, client):
        """ADR-006: API_KEY 설정 시 잘못된 키의 데이터 라우트 접근은 401."""
        resp = client.get("/api/channels", headers={"X-API-Key": "wrong-key"})
        assert resp.status_code == 401
