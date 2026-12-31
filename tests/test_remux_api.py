"""
리먹스 상태/재시도 API + 앱 내부 작업 보고(report_job) 단위 테스트.

test_api_modules.py 스타일: TestClient + mock, disable_api_key fixture.
모든 라우터는 app/main.py에서 prefix="/api"로 마운트됩니다.
"""

import hashlib
import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _remux_job_key(path: str) -> str:
    return f"remux_job:{hashlib.md5(path.encode()).hexdigest()}"


class TestRemuxStatusApi:
    """GET /api/remux/status — 앱 작업 + 리먹서 실패 통합 조회."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_bad_record_keeps_other_failures_visible(self, client):
        redis = AsyncMock()
        redis.scan.return_value = (0, [])
        redis.get.return_value = None
        redis.hgetall.return_value = {"bad.ts": "{", "old.ts": "null", "valid.ts": '{"retries":3}'}
        with patch("app.api.remux._get_redis", return_value=redis):
            data = client.get("/api/remux/status").json()
        assert [f["path"] for f in data["remuxer_failures"]] == ["valid.ts"]
        assert data["sources_ok"]["failures"] is False

    def test_merge_ticket_display(self, client):
        redis = AsyncMock()
        redis.scan.return_value = (0, [])
        redis.get.return_value = json.dumps([dict(file="a" * 32 + ".recover", state="running")])
        redis.hgetall.return_value = {}
        with patch("app.api.remux._get_redis", return_value=redis):
            job = client.get("/api/remux/status").json()["jobs"][0]
        assert job["kind"] == "merge"
        assert job["recording_id"] == "a" * 32
        assert ".recover" not in job["path"]

    def test_dismiss_keeps_retry_budget(self, client):
        from app.api import remux

        redis = AsyncMock()
        records = {"a.ts": json.dumps(dict(retries=3, next_retry=9999999999))}
        redis.hgetall.return_value = records
        redis.get.return_value = None

        def compare(script, num, key, path, before, after):
            if records[path] != before:
                return 0
            records[path] = after
            return 1

        redis.eval.side_effect = compare
        with patch.object(remux, "_get_redis", return_value=redis):

            def failures():
                return client.get("/api/remux/status").json()["remuxer_failures"]

            item = failures()[0]
            assert not item.get("next_retry")
            selection = [{k: item[k] for k in ("failure_id", "version")}]
            url = "/api/remux/failures/dismiss"
            assert client.post(url, json=selection).json()["dismissed"] == 1
            assert json.loads(records["a.ts"])["retries"] == 3
            assert not failures()
            records["a.ts"] = json.dumps(dict(retries=4))
            assert client.post(url, json=selection).json()["skipped"] == 1
            assert failures()[0]["retries"] == 4
            assert client.post(url, json=[{"path": "a.ts"}]).status_code == 422

    def test_status_aggregates_jobs_and_failures(self, client):
        """remux_job:* 스캔과 remuxer:failures 해시가 한 응답으로 집계된다."""
        redis = AsyncMock()
        redis.scan.return_value = (0, ["remux_job:abc"])
        redis.mget.return_value = [
            json.dumps(
                {
                    "kind": "conversion",
                    "path": "C:/out/a_part1.webm",
                    "state": "running",
                    "percent": 42.0,
                    "detail": "",
                    "updated_at": 1000.0,
                }
            )
        ]
        redis.hgetall.return_value = {
            "C:/out/b.ts": json.dumps(
                {"retries": 2, "last_error": "boom", "last_attempt": 1.0, "next_retry": 2.0}
            )
        }
        with patch("app.api.remux._get_redis", return_value=redis):
            resp = client.get("/api/remux/status")

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert data["jobs"][0]["state"] == "running"
        assert data["jobs"][0]["percent"] == 42.0
        assert data["remuxer_failures"][0]["path"] == "C:/out/b.ts"
        assert data["remuxer_failures"][0]["retries"] == 2

    def test_status_includes_remuxer_live_entries(self, client):
        """remuxer:status의 현재 작업도 jobs에 kind='remuxer'로 병합된다."""
        redis = AsyncMock()
        redis.scan.return_value = (0, [])
        redis.get.return_value = json.dumps(
            [
                {
                    "file": "C:/out/c.ts",
                    "state": "remuxing",
                    "percent": 33.5,
                    "phase": "remuxing",
                    "progress_known": True,
                    "sampled_at": 123,
                    "track": "video",
                    "track_index": 1,
                    "track_count": 2,
                    "processed_seconds": 33.5,
                    "duration_seconds": 100,
                    "output": "private.tmp.mp4",
                }
            ]
        )
        redis.hgetall.return_value = {}
        with patch("app.api.remux._get_redis", return_value=redis):
            resp = client.get("/api/remux/status")

        assert resp.status_code == 200
        jobs = resp.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["kind"] == "remuxer"
        assert jobs[0]["path"] == "C:/out/c.ts"
        assert jobs[0]["state"] == "remuxing"
        assert jobs[0]["percent"] == 33.5
        assert jobs[0]["phase"] == "remuxing"
        assert jobs[0]["progress_known"] is True
        assert jobs[0]["track"] == "video" and jobs[0]["sampled_at"] == 123
        assert resp.json()["server_time"] > 123
        assert jobs[0]["processed_seconds"] == 33.5 and jobs[0]["duration_seconds"] == 100
        assert jobs[0]["track_index"] == 1 and jobs[0]["track_count"] == 2
        assert "output" not in jobs[0]

    def test_status_tolerates_malformed_remuxer_status(self, client):
        """remuxer:status가 malformed/비배열이어도 200 + jobs는 유지된다."""
        redis = AsyncMock()
        redis.scan.return_value = (0, ["remux_job:abc"])
        redis.mget.return_value = [
            json.dumps(
                {
                    "kind": "conversion",
                    "path": "C:/out/a.webm",
                    "state": "running",
                    "percent": 10.0,
                    "detail": "",
                    "updated_at": 1.0,
                }
            )
        ]
        redis.get.return_value = "{not json"
        redis.hgetall.return_value = {}
        with patch("app.api.remux._get_redis", return_value=redis):
            resp = client.get("/api/remux/status")

        assert resp.status_code == 200
        jobs = resp.json()["jobs"]
        assert [job["kind"] for job in jobs] == ["conversion"]
        assert resp.json()["sources_ok"] == {"app_jobs": True, "remuxer": False, "failures": True}

    def test_status_redis_down_returns_empty_lists(self, client):
        """Redis 장애 시에도 200 + 빈 배열 (관측이 대시보드를 깨지 않는다)."""
        with patch("app.api.remux._get_redis", side_effect=ConnectionError("redis down")):
            resp = client.get("/api/remux/status")

        assert resp.status_code == 200
        data = resp.json()
        assert data["jobs"] == []
        assert data["remuxer_failures"] == []
        assert not any(data["sources_ok"].values())


class TestRemuxRetryApi:
    """POST /api/remux/retry — 확장자 분기 + OUTPUT_DIR 경로 게이트."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_retry_ts_pushes_command(self, client, tmp_path):
        """.ts는 remuxer:commands 리스트로 LPUSH (리먹서 대상)."""
        redis = AsyncMock()
        ts_path = str(tmp_path / "a.ts")
        with (
            patch("app.core.config.settings.OUTPUT_DIR", str(tmp_path)),
            patch("app.core.config.settings.REMUXER_ENABLED", True),
            patch("app.api.remux._get_redis", return_value=redis),
        ):
            resp = client.post("/api/remux/retry", json={"path": ts_path})

        assert resp.status_code == 200
        assert resp.json() == {"status": "queued", "target": "remuxer"}
        redis.lpush.assert_awaited_once()
        args = redis.lpush.await_args.args
        assert args[0] == "remuxer:commands"
        assert json.loads(args[1]) == {"action": "retry", "path": os.path.realpath(ts_path)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["sample", "녹" * 80], ids=["short", "long"])
    async def test_held_ts_without_external_worker_retries_locally(
        self, tmp_path, monkeypatch, name
    ):
        from pathlib import Path

        from fastapi import HTTPException

        from app.api import remux
        from app.core.config import settings
        from app.services import merger
        from app.utils.async_tasks import drain_background_tasks
        from scripts import media_integrity as mi

        monkeypatch.setenv("SR2_BASIC_TRIAL", "1")
        monkeypatch.setattr(settings, "REMUXER_ENABLED", False)
        monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
        monkeypatch.setattr(remux, "_get_redis", lambda: AsyncMock())
        src = tmp_path / f"{name}.ts"
        src.write_bytes(b"source")
        target = src.with_suffix(".mp4")
        target.write_bytes(b"bad")
        assert not mi.basic_generated(tmp_path, src, mi.basic_source(tmp_path, src), target)
        assert not target.exists()
        assert len(next(tmp_path.glob("*.held")).name.encode()) <= 255

        async def convert(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"\0\0\0\x0cmdatdata")
            return 0, ""

        monkeypatch.setattr(merger, "_run_ffmpeg_async", AsyncMock(return_value=(1, "failed")))
        monkeypatch.setattr(merger, "send_error_alert", AsyncMock())
        monkeypatch.setattr(merger, "send_telegram_message", AsyncMock())
        monkeypatch.setattr(mi, "_has_video_packet", lambda _: True)
        req = remux.RemuxRetryRequest(path=str(src))
        with mi.claim(tmp_path, src) as held, pytest.raises(HTTPException) as busy:
            assert held
            await remux.retry_remux(req)
        assert busy.value.status_code == 409 and mi._read(tmp_path, src)["review_reason"]
        assert (await remux.retry_remux(req))["target"] == "local"
        with pytest.raises(HTTPException) as duplicate:
            await remux.retry_remux(req)
        assert duplicate.value.status_code == 409
        await drain_background_tasks()
        assert mi._read(tmp_path, src).get("review_reason") and not target.exists()
        monkeypatch.setattr(merger, "_run_ffmpeg_async", convert)
        assert (await remux.retry_remux(req))["target"] == "local"
        await drain_background_tasks()
        assert mi._read(tmp_path, src)["state"] == "basic_ok" and target.exists()
        assert src.read_bytes() == b"source" and not mi.can_release(tmp_path, src)
        assert next(tmp_path.glob("*.held")).read_bytes() == b"bad"

    def test_retry_webm_dispatches_celery(self, client, tmp_path):
        """.webm은 Celery 변환 재시도 태스크로 디스패치."""
        webm_path = str(tmp_path / "a.webm")
        with (
            patch("app.core.config.settings.OUTPUT_DIR", str(tmp_path)),
            patch("app.worker.tasks.retry_conversion_celery_task") as mock_task,
        ):
            resp = client.post("/api/remux/retry", json={"path": webm_path})

        assert resp.status_code == 200
        assert resp.json() == {"status": "queued", "target": "conversion"}
        mock_task.delay.assert_called_once_with(os.path.realpath(webm_path))

    def test_retry_path_outside_output_dir_returns_400(self, client, tmp_path):
        """OUTPUT_DIR 밖(및 .. 탈출) 경로는 400 — 리먹서 명령 경로 보안 게이트."""
        outside = str(tmp_path.parent / "evil.ts")
        with patch("app.core.config.settings.OUTPUT_DIR", str(tmp_path)):
            resp = client.post("/api/remux/retry", json={"path": outside})
        assert resp.status_code == 400

    def test_retry_invalid_extension_returns_400(self, client, tmp_path):
        """.ts/.webm 외 확장자는 400."""
        with (
            patch("app.core.config.settings.OUTPUT_DIR", str(tmp_path)),
            patch("app.api.remux._get_redis", return_value=AsyncMock()),
        ):
            resp = client.post("/api/remux/retry", json={"path": str(tmp_path / "a.mp4")})
        assert resp.status_code == 400

    def test_retry_sibling_prefix_dir_returns_400(self, client, tmp_path):
        """OUTPUT_DIR 접두사가 겹치는 형제 디렉터리(output2)도 400 — gate 핵심 고정."""
        sibling = tmp_path.parent / (tmp_path.name + "2")
        with (
            patch("app.core.config.settings.OUTPUT_DIR", str(tmp_path)),
            patch("app.api.remux._get_redis", return_value=AsyncMock()),
        ):
            resp = client.post("/api/remux/retry", json={"path": str(sibling / "x.ts")})
        assert resp.status_code == 400


class TestCookieStatusKick:
    """GET /api/cookies/status — kick 플랫폼 포함 검증."""

    @pytest.fixture(autouse=True)
    def disable_api_key(self):
        with patch("app.core.config.settings.API_KEY", ""):
            yield

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def test_kick_listed_in_cookie_status(self, client):
        with patch("app.api.config_routes.get_platform_cookies", return_value={"sessionid": "x"}):
            resp = client.get("/api/cookies/status")

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert "kick" in data["data"]
        assert data["data"]["kick"] == {"applied": True, "key_count": 1}


class TestReportJob:
    """report_job — TTL 선택, 키 포맷, Redis-absorb."""

    def test_report_job_running_uses_60s_ttl(self):
        from app.services.job_status import report_job

        redis = MagicMock()
        with patch("app.services.job_status._get_sync_redis", return_value=redis):
            report_job("conversion", "C:/out/a.webm", "running", percent=12.5)

        redis.set.assert_called_once()
        key, value = redis.set.call_args.args
        assert key == _remux_job_key("C:/out/a.webm")
        assert redis.set.call_args.kwargs["ex"] == 60
        payload = json.loads(value)
        assert payload["kind"] == "conversion"
        assert payload["state"] == "running"
        assert payload["percent"] == 12.5
        assert "updated_at" in payload

    def test_report_job_terminal_states_use_600s_ttl(self):
        from app.services.job_status import report_job

        for state in ("completed", "failed"):
            redis = MagicMock()
            with patch("app.services.job_status._get_sync_redis", return_value=redis):
                report_job("remux", "C:/out/b.ts", state, percent=0.0, detail="rc=1")

            assert redis.set.call_args.kwargs["ex"] == 600
            payload = json.loads(redis.set.call_args.args[1])
            assert payload["state"] == state
            assert payload["detail"] == "rc=1"

    def test_report_job_absorbs_redis_errors(self):
        from app.services.job_status import report_job

        with patch("app.services.job_status._get_sync_redis", side_effect=ConnectionError("down")):
            report_job("conversion", "C:/out/a.webm", "failed", detail="x")  # 예외 없어야 함
