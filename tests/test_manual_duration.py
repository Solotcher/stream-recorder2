"""duration 제한: 422 검증 + 와치독 정지 동작 검증."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def disable_api_key():
    with patch("app.core.config.settings.API_KEY", ""):
        yield


@pytest.mark.parametrize("bad", [0, -5, 90000])
def test_invalid_duration_rejected(bad):
    """duration_seconds는 1~86400 범위 밖이면 422로 거부된다."""
    resp = client.post(
        "/api/records/manual/start",
        json={"platform": "tiktok", "id": "u1", "name": "u1", "duration_seconds": bad},
    )
    assert resp.status_code == 422


def test_valid_duration_schema_accepted():
    """스키마 경계 확인: 최대 86400은 필드 검증을 통과한다(라이브 체크 전 오류 없어야 함)."""
    resp = client.post(
        "/api/records/manual/start",
        json={"platform": "tiktok", "id": "u1", "name": "u1", "duration_seconds": 86400},
    )
    # offline이면 400(라이브 아님), 스키마 오류(422)가 아니어야 한다
    assert resp.status_code != 422


@pytest.mark.asyncio
async def test_watchdog_stops_after_duration(monkeypatch):
    """와치독은 설정 시간 후 녹화 중이면 stop_record를 호출한다."""
    from app.services import scheduler as sch
    from app.services.recorder import RecorderManager

    rec = RecorderManager("ch_wd")
    rec.is_recording = True
    rec.session_platform = "tiktok"
    rec.process = object()
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("app.services.scheduler.asyncio.sleep", fake_sleep)
    with patch.object(RecorderManager, "stop_record", new=AsyncMock()) as mock_stop:
        await sch._duration_watchdog(rec, "ch_wd", 7200)
    mock_stop.assert_awaited_once_with("ch_wd", reason="deadline")
    assert slept == [7200]


@pytest.mark.asyncio
async def test_watchdog_noop_when_already_stopped(monkeypatch):
    """녹화가 이미 끝났으면 와치독은 아무것도 하지 않는다(이중 종료 방지)."""
    from app.services import scheduler as sch
    from app.services.recorder import RecorderManager

    rec = RecorderManager("ch_wd2")
    rec.is_recording = False

    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr("app.services.scheduler.asyncio.sleep", fake_sleep)
    with patch.object(RecorderManager, "stop_record", new=AsyncMock()) as mock_stop:
        await sch._duration_watchdog(rec, "ch_wd2", 10)
    mock_stop.assert_not_awaited()
