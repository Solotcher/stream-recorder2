"""
Health/Metrics API 엔드포인트 테스트.

health.py의 /api/health(시스템 상태, Docker HEALTHCHECK 대상)와
/api/metrics를 검증합니다.
"""

from unittest.mock import patch

import pytest


class TestConfigHealthEndpoint:
    """GET /api/health 공개 응답 검증(ADR-006: 무인증 허용)"""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_health_returns_ok(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        # 로컬 환경은 Redis/Celery 부재로 'degraded'일 수 있다(오류 시에만 unhealthy)
        assert data["status"] in {"ok", "degraded"}

    def test_health_includes_database_component(self, client):
        resp = client.get("/api/health")
        data = resp.json()
        components = data.get("components", {})
        if "database" in components:
            assert components["database"]["details"]["engine"] == "sqlite"

    def test_health_database_path_matches_db_session(self, client):
        """회귀(2026-12-23): STREAMREC_DB_DIR 격리 시 health가 실제 DB 세션
        모듈(app/db/session.py)과 같은 경로를 보고해야 한다 — 과거에는
        settings.DATA_DIR을 하드코딩해 격리 경로가 어긋났다."""
        import os

        from app.db.session import DB_PATH

        resp = client.get("/api/health")
        details = resp.json()["components"]["database"]["details"]
        assert details["path"] == DB_PATH
        assert os.path.normcase(os.path.dirname(DB_PATH)) == os.path.normcase(
            os.path.normpath(os.environ["STREAMREC_DB_DIR"])
        )


class TestHealthCache:
    """GET /api/health TTL 캐시 — kombu ping 2~6초가 대시보드 폴링마다
    반복되는 지연을 끊는다 (2026-11-13 실측: 2.1~6.5s/요청)."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture(autouse=True)
    def reset_cache(self):
        import app.api.health as health_mod

        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0
        yield
        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_second_call_within_ttl_skips_probe(self, client, monkeypatch):
        calls = {"n": 0}

        async def fake_probe():
            calls["n"] += 1
            return {"status": "healthy", "components": {"redis": {"status": "ok"}}}

        monkeypatch.setattr("app.api.health.check_system_health", fake_probe)
        r1 = client.get("/api/health")
        r2 = client.get("/api/health")
        assert r1.status_code == 200 and r2.status_code == 200
        assert calls["n"] == 1  # 두 번째 호출은 프로브 없이 캐시 반환

    def test_cache_expires_after_ttl(self, client, monkeypatch):
        import app.api.health as health_mod

        calls = {"n": 0}

        async def fake_probe():
            calls["n"] += 1
            return {"status": "healthy", "components": {"redis": {"status": "ok"}}}

        monkeypatch.setattr("app.api.health.check_system_health", fake_probe)
        client.get("/api/health")
        monkeypatch.setattr(health_mod, "_monotonic", lambda: health_mod._health_cached_at + 99)
        client.get("/api/health")
        assert calls["n"] == 2  # TTL 만료 후 재프로브

    def test_error_response_is_not_cached(self, client, monkeypatch):
        import app.api.health as health_mod

        calls = {"n": 0}

        async def failing_probe():
            calls["n"] += 1
            raise RuntimeError("probe failed")

        monkeypatch.setattr("app.api.health.check_system_health", failing_probe)
        r1 = client.get("/api/health")
        assert r1.json().get("status") == "unhealthy"
        # 에러 응답은 캐시되지 않아 다음 호출이 다시 프로브를 시도한다
        assert calls["n"] == 1
        assert health_mod._health_cache is None


class TestSystemHealthEndpoint:
    """health.py의 GET /api/api/health (시스템 상태)"""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture(autouse=True)
    def _reset_health_cache(self):
        """엔드포인트 TTL 캐시(8초)를 테스트 간 비운다 (2026-12-10 CI 실측).

        캐시가 살아 있으면 check_system_health 패치가 무시되어 실측 결과가
        대신 응답한다 — 빠른 러너에서 앞 테스트의 실측이 뒤 단언을 깬다.
        """
        from app.api import health as health_mod

        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0
        yield
        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_system_health_returns_200(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200

    def test_system_health_check_system_error(self, client):
        with patch(
            "app.api.health.check_system_health",
            side_effect=RuntimeError("DB connection failed"),
        ):
            resp = client.get("/api/health")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "unhealthy"
            assert "error" in data

    def test_system_health_no_components(self, client):
        with patch(
            "app.api.health.check_system_health",
            return_value={"status": "ok", "uptime": 123},
        ):
            resp = client.get("/api/health")
            data = resp.json()
            assert data["status"] == "ok"
            assert "components" not in data
            assert data["uptime"] == 123

    def test_system_health_includes_websocket(self, client):
        resp = client.get("/api/health")
        data = resp.json()
        components = data.get("components", {})
        if "websocket" in components:
            assert "connections" in components["websocket"]

    def test_system_health_includes_database(self, client):
        resp = client.get("/api/health")
        data = resp.json()
        components = data.get("components", {})
        if "database" in components:
            details = components["database"].get("details", {})
            assert details["engine"] == "sqlite"

    def test_system_health_error_timestamp(self, client):
        with patch(
            "app.api.health.check_system_health",
            side_effect=RuntimeError("Error"),
        ):
            resp = client.get("/api/health")
            data = resp.json()
            assert data["status"] == "unhealthy"
            assert "timestamp" in data


class TestReadinessEndpoint:
    """GET /api/health/ready — Docker HEALTHCHECK용 배포 준비 상태 (티켓 A2).

    대시보드 /api/health는 정보용 200을 유지하고, 준비 실패 시 503을
    반환해 curl -f 헬스체크가 장애를 정상으로 판정하지 않게 한다.
    """

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture(autouse=True)
    def _reset_health_cache(self):
        import app.api.health as health_mod

        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0
        yield
        health_mod._health_cache = None
        health_mod._health_cached_at = 0.0

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_readiness_returns_200_when_healthy(self, client, monkeypatch):
        async def ok_probe():
            return {
                "status": "healthy",
                "components": {"redis": {"status": "ok"}},
            }

        monkeypatch.setattr("app.api.health.check_system_health", ok_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"

    def test_readiness_reachable_without_api_key_for_docker_healthcheck(self, client, monkeypatch):
        """Docker HEALTHCHECK는 키를 실을 수 없다 — 키 설정 환경에서도 무인증 접근을 허용한다.

        2026-12-15 배포 실측: API_KEY가 설정된 운영에서 /api/health/ready가
        401로 막혀 컨테이너가 unhealthy가 됐다. 준비성 엔드포인트는 상태만
        반환하므로 대시보드 /api/health와 같은 공개 경계여야 한다.
        """
        monkeypatch.setattr("app.core.config.settings.API_KEY", "prod-key-123")

        async def ok_probe():
            return {
                "status": "healthy",
                "components": {"redis": {"status": "ok"}},
            }

        monkeypatch.setattr("app.api.health.check_system_health", ok_probe)
        resp = client.get("/api/health/ready")  # X-API-Key 헤더 없음
        assert resp.status_code == 200, resp.json()
        assert resp.json()["status"] == "healthy"

    def test_readiness_returns_503_when_unhealthy(self, client, monkeypatch):
        async def bad_probe():
            return {
                "status": "unhealthy",
                "components": {"redis": {"status": "error", "error": "down"}},
            }

        monkeypatch.setattr("app.api.health.check_system_health", bad_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "unhealthy"
        # 예외 원문은 노출하지 않는다 — 상태 필드만 유지
        assert "error" not in data

    def test_readiness_disk_warning_stays_ready(self, client, monkeypatch):
        """디스크 warning(80~95%)은 녹화 서버의 정상 상태 — 준비성을 유지한다.

        2026-12-15 배포 실측: 디스크 92%가 전체를 degraded로 만들어 503 →
        Docker 헬스체크 영구 실패. 필수 구성요소(redis/celery)가 살아 있으면
        degraded여도 준비됐다로 본다.
        """

        async def degraded_probe():
            return {
                "status": "degraded",
                "components": {
                    "redis": {"status": "ok"},
                    "celery": {"status": "ok"},
                    "disk": {"status": "warning", "percent_used": 92.47},
                },
            }

        monkeypatch.setattr("app.api.health.check_system_health", degraded_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 200, resp.json()

    def test_readiness_blocks_required_component_error_despite_degraded(self, client, monkeypatch):
        """필수 구성요소(redis/celery) 오류는 전체가 degraded여도 503이다."""

        async def redis_down_probe():
            return {
                "status": "degraded",
                "components": {
                    "redis": {"status": "error", "error": "down"},
                    "celery": {"status": "ok"},
                    "disk": {"status": "warning"},
                },
            }

        monkeypatch.setattr("app.api.health.check_system_health", redis_down_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 503
        assert resp.json()["status"] == "degraded"

    def test_readiness_blocks_disk_critical(self, client, monkeypatch):
        """디스크 critical(95% 초과)은 곧 녹화 실패 — 503이다."""

        async def disk_critical_probe():
            return {
                "status": "degraded",
                "components": {
                    "redis": {"status": "ok"},
                    "celery": {"status": "ok"},
                    "disk": {"status": "critical", "percent_used": 97.1},
                },
            }

        monkeypatch.setattr("app.api.health.check_system_health", disk_critical_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 503

    def test_readiness_returns_503_when_probe_raises(self, client, monkeypatch):
        async def failing_probe():
            raise RuntimeError("DB connection failed")

        monkeypatch.setattr("app.api.health.check_system_health", failing_probe)
        resp = client.get("/api/health/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "unhealthy"
        assert "DB connection failed" not in resp.text

    def test_readiness_not_cached(self, client, monkeypatch):

        states = iter(
            [
                {"status": "unhealthy", "components": {"redis": {"status": "error"}}},
                {"status": "healthy", "components": {"redis": {"status": "ok"}}},
            ]
        )

        async def flip_probe():
            return next(states)

        monkeypatch.setattr("app.api.health.check_system_health", flip_probe)
        assert client.get("/api/health/ready").status_code == 503
        assert client.get("/api/health/ready").status_code == 200

    def test_dashboard_health_body_unchanged(self, client, monkeypatch):
        """정보용 /api/health는 준비 상태 도입 전 계약을 그대로 유지한다."""

        async def bad_probe():
            raise RuntimeError("probe failed")

        monkeypatch.setattr("app.api.health.check_system_health", bad_probe)
        resp = client.get("/api/health")
        assert resp.status_code == 200  # 대시보드는 200 본문으로 상태 전달
        assert resp.json()["status"] == "unhealthy"


class TestSystemMetricsEndpoint:
    """health.py의 GET /api/api/metrics"""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_metrics_returns_200(self, client):
        resp = client.get("/api/metrics")
        assert resp.status_code == 200

    def test_metrics_error_response(self, client):
        with patch(
            "app.api.health.get_metrics",
            side_effect=RuntimeError("Metrics error"),
        ):
            resp = client.get("/api/metrics")
            data = resp.json()
            assert "error" in data


class TestHealthApiWithAuth:
    """API_KEY 설정 시 보호 검증"""

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_config_health_stays_public(self, client):
        """ADR-006: Docker HEALTHCHECK 대상 /api/health는 키 없이 공개."""
        resp = client.get("/api/health")
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_config_health_with_valid_key(self, client):
        resp = client.get("/api/health", headers={"X-API-Key": "supersecret"})
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_config_health_ignores_any_key(self, client):
        """ADR-006: /api/health는 공개 경로로 키 값과 무관하게 200."""
        resp = client.get("/api/health", headers={"X-API-Key": "wrong"})
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_system_health_stays_public_with_key_set(self, client):
        """ADR-006: API_KEY 설정 여부와 무관하게 /api/health는 공개된다."""
        resp = client.get("/api/health")
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_system_health_with_valid_key(self, client):
        resp = client.get("/api/health", headers={"X-API-Key": "supersecret"})
        assert resp.status_code == 200

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_metrics_requires_auth(self, client):
        """ADR-006: /api/metrics는 보호 대상이다(/metrics Prometheus와 별개)."""
        resp = client.get("/api/metrics")
        assert resp.status_code == 401

    @patch("app.core.config.settings.API_KEY", "supersecret")
    def test_metrics_with_valid_key(self, client):
        resp = client.get("/api/metrics", headers={"X-API-Key": "supersecret"})
        assert resp.status_code == 200
