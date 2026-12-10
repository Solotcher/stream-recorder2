"""prom_exporter 계약 검증 (검수 I13 — 테스트 0 + 무음 실패 + 루프 위 asyncio.run)."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def _light_collect(monkeypatch):
    """수집기의 외부 의존(recorder/session)을 비워 렌더만 검증한다."""
    from app.services.recorder import RecorderManager

    monkeypatch.setattr(RecorderManager, "_instances", {})
    monkeypatch.setattr(
        "app.services.session_manager.SessionManager.get_all_active_sessions", lambda: []
    )


@pytest.mark.asyncio
async def test_get_metrics_response_renders_streamrecorder_metrics(_light_collect):
    from app.services.prom_exporter import get_metrics_response

    resp = await get_metrics_response()
    assert b"streamrecorder_" in resp.body
    assert resp.media_type.startswith("text/plain")


@pytest.mark.asyncio
async def test_disk_probe_failure_is_logged_not_silent(_light_collect, caplog, monkeypatch):
    """디스크 수집 실패는 debug 로그를 남긴다 — except:pass 무음 금지."""
    import logging

    import app.services.prom_exporter as pe

    caplog.set_level(logging.DEBUG)

    async def boom():
        raise RuntimeError("disk down")

    with patch("app.services.monitor_service.check_disk_health", new=boom):
        await pe.get_metrics_response()

    assert any("disk" in r.getMessage().lower() for r in caplog.records)


@pytest.mark.asyncio
async def test_redis_probe_failure_is_logged_not_silent(_light_collect, caplog, monkeypatch):
    """Redis/Celery 수집 실패도 debug 로그를 남긴다."""
    import logging

    import app.services.prom_exporter as pe

    caplog.set_level(logging.DEBUG)

    class BoomConn:
        def __enter__(self):
            raise RuntimeError("celery down")

        def __exit__(self, *a):
            return False

    with patch("app.worker.celery_app.celery_app.connection", return_value=BoomConn()):
        await pe.get_metrics_response()

    assert any(
        "redis" in r.getMessage().lower() or "celery" in r.getMessage().lower()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_dispatch_increments_recording_counters(monkeypatch):
    from app.services import post_processing as pp
    from app.services.prom_exporter import RECORDINGS_FAILED, RECORDINGS_TOTAL

    class OkHandler:
        async def handle(self, *args, **kwargs):
            return None

    class FailHandler:
        async def handle(self, *args, **kwargs):
            raise RuntimeError("boom")

    def value(counter, label):
        return counter.labels(label)._value.get()

    monkeypatch.setitem(pp._HANDLER_MAP, "unit-ok", OkHandler())
    monkeypatch.setitem(pp._HANDLER_MAP, "unit-fail", FailHandler())

    ok0 = value(RECORDINGS_TOTAL, "unit-ok")
    await pp.dispatch_post_processing("/tmp/x.ts", "ch", "unit-ok")
    assert value(RECORDINGS_TOTAL, "unit-ok") == ok0 + 1

    fail0 = value(RECORDINGS_FAILED, "unit-fail")
    with pytest.raises(RuntimeError):
        await pp.dispatch_post_processing("/tmp/x.ts", "ch", "unit-fail")
    assert value(RECORDINGS_FAILED, "unit-fail") == fail0 + 1
