"""VOD 다운로드 진행률 추적 계약 검증 (2026-10-22).

설계: yt-dlp --newline stderr를 라인 단위로 파싱해 Redis에 저장,
대시보드가 GET /vod/downloads로 폴링한다.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.vod_progress import (
    _make_redis_key,
    get_active_downloads,
    parse_ytdlp_progress,
    update_download_progress,
    update_download_progress_sync,
)

# ── yt-dlp stderr 진행률 파싱 계약 ──────────────────────────────────────


class TestParseYtdlpProgress:
    """yt-dlp --newline 출력에서 진행률 정보를 추출한다."""

    def test_standard_progress_line(self):
        """[download] 45.2% of ~100.00MiB at 2.50MiB/s ETA 00:15 → 파싱."""
        line = "[download]  45.2% of ~100.00MiB at 2.50MiB/s ETA 00:15"
        progress = parse_ytdlp_progress(line)
        assert progress is not None
        assert progress["percent"] == 45.2
        assert progress["total_size"] == "~100.00MiB"
        assert progress["speed"] == "2.50MiB/s"
        assert progress["eta"] == "00:15"

    def test_zero_percent(self):
        """0% 진행 → 유효한 진행률."""
        line = "[download]   0.0% of ~50.00MiB at 0B/s ETA --:--:--"
        progress = parse_ytdlp_progress(line)
        assert progress is not None
        assert progress["percent"] == 0.0
        assert progress["eta"] == "--:--:--"

    def test_hundred_percent(self):
        """100% 진행 → 다운로드 완료 직전."""
        line = "[download] 100.0% of ~100.00MiB at 2.48MiB/s ETA 00:00"
        progress = parse_ytdlp_progress(line)
        assert progress is not None
        assert progress["percent"] == 100.0

    def test_completion_summary_line(self):
        """[download] 100% of 100.00MiB in 00:40 — 완료 요약 라인."""
        line = "[download] 100% of 100.00MiB in 00:40"
        progress = parse_ytdlp_progress(line)
        assert progress is not None
        assert progress["percent"] == 100.0
        assert progress["total_size"] == "100.00MiB"

    def test_non_progress_line_returns_none(self):
        """진행률 라인이 아니면 None."""
        assert parse_ytdlp_progress("[youtube] Extracting URL: ...") is None
        assert parse_ytdlp_progress("[info] Downloading 1 format(s)") is None
        assert parse_ytdlp_progress("") is None
        assert parse_ytdlp_progress("ERROR: something went wrong") is None

    def test_parse_estimated_size_unknown_speed(self):
        """YouTube 추정 크기 라인: `of ~ 500.00MiB` (공백) + Unknown speed/ETA."""
        p = parse_ytdlp_progress("[download]   0.4% of ~ 500.00MiB at Unknown B/s ETA Unknown")
        assert p["percent"] == 0.4
        assert "500.00MiB" in p["total_size"]
        assert p["speed"] == "Unknown B/s"
        assert p["eta"] == "Unknown"

    def test_parse_partial_line_without_speed_eta(self):
        """speed/ETA 없는 부분 라인 → speed/eta는 빈 문자열."""
        p = parse_ytdlp_progress("[download]  12.3% of ~ 120.50MiB")
        assert p["percent"] == 12.3 and p["speed"] == "" and p["eta"] == ""

    def test_title_extraction(self):
        """yt-dlp가 출력하는 제목 라인에서 제목 추출."""
        from app.services.vod_progress import extract_ytdlp_title

        line = "[info] 내 테스트 영상 제목: Downloading 1 format(s)"
        title = extract_ytdlp_title(line)
        assert title == "내 테스트 영상 제목"

    def test_title_extraction_no_match(self):
        """제목 라인이 아니면 None."""
        from app.services.vod_progress import extract_ytdlp_title

        assert extract_ytdlp_title("[download] 45.2% of ...") is None


# ── Redis 진행률 저장소 계약 ──────────────────────────────────────────────


class TestVodProgressStore:
    """Redis 기반 진행률 저장 (vod_dl:{url} 해시, TTL 자동 소멸)."""

    @pytest.mark.asyncio
    async def test_update_and_query_roundtrip(self):
        """진행률 업데이트 → 목록 조회 → 방금 넣은 항목이 보인다."""
        mock_redis = MagicMock()
        mock_redis.set = AsyncMock()
        mock_redis.aclose = AsyncMock()
        mock_redis.scan = AsyncMock(return_value=("cursor", ["vod_dl:abc123"]))
        mock_redis.mget = AsyncMock(
            return_value=[
                json.dumps(
                    {
                        "url": "https://youtube.com/watch?v=abc",
                        "platform": "youtube",
                        "title": "테스트 영상",
                        "status": "downloading",
                        "percent": 45.2,
                        "speed": "2.50MiB/s",
                        "eta": "00:15",
                        "total_size": "~100.00MiB",
                        "updated_at": 12345.0,
                    }
                )
            ]
        )
        with patch("app.services.vod_progress._get_redis", return_value=mock_redis):
            await update_download_progress(
                url="https://youtube.com/watch?v=abc",
                platform="youtube",
                title="테스트 영상",
                status="downloading",
                percent=45.2,
                speed="2.50MiB/s",
                eta="00:15",
                total_size="~100.00MiB",
            )
            mock_redis.set.assert_awaited_once()

            downloads = await get_active_downloads()
            assert len(downloads) == 1
            assert downloads[0]["percent"] == 45.2
            assert downloads[0]["status"] == "downloading"

    @pytest.mark.asyncio
    async def test_redis_failure_returns_empty(self):
        """Redis 장애 시 빈 목록 — 워커 크래시 금지."""
        with patch(
            "app.services.vod_progress._get_redis",
            side_effect=Exception("redis down"),
        ):
            downloads = await get_active_downloads()
        assert downloads == []


# ── 하트비트: TTL 연장 (Task 1, 대시보드 리디자인) ────────────────────────


class FakeSyncRedis:
    """sync redis 최소 대역 — set/get/ttl/close만 흉내 (테스트 격리용)."""

    def __init__(self):
        self.store = {}
        self.expiries = {}

    def set(self, key, value, ex=None):
        self.store[key] = value
        self.expiries[key] = ex
        return True

    def get(self, key):
        return self.store.get(key)

    def ttl(self, key):
        if key not in self.store:
            return -2
        return self.expiries.get(key, -1)

    def close(self):
        pass


@pytest.fixture
def fake_redis(monkeypatch):
    """_get_sync_redis를 FakeSyncRedis로 대체 — 실 Redis 없이 하트비트 검증."""
    fake = FakeSyncRedis()
    monkeypatch.setattr("app.services.vod_progress._get_sync_redis", lambda: fake)
    return fake


class TestTouchDownloadProgress:
    """touch_download_progress: payload 보존 + TTL 30초 연장."""

    def test_touch_extends_ttl_and_preserves_payload(self, fake_redis):
        from app.services.vod_progress import touch_download_progress

        update_download_progress_sync(url="u", platform="youtube", percent=50.0)
        assert touch_download_progress("u") is True
        key = _make_redis_key("u")
        assert fake_redis.ttl(key) > 0
        assert json.loads(fake_redis.store[key])["percent"] == 50.0

    def test_touch_missing_key_returns_false(self, fake_redis):
        from app.services.vod_progress import touch_download_progress

        assert touch_download_progress("nope") is False

    def test_touch_redis_error_returns_false(self, monkeypatch, caplog):
        """Redis 예외 전파 금지 — warning 로그 후 False."""
        from app.services.vod_progress import touch_download_progress

        def _boom():
            raise Exception("redis down")

        monkeypatch.setattr("app.services.vod_progress._get_sync_redis", _boom)
        assert touch_download_progress("u") is False

    def test_merging_status_keeps_heartbeat_ttl(self, fake_redis):
        """merging 상태도 downloading과 같은 30초 하트비트 TTL."""
        update_download_progress_sync(url="m", platform="youtube", status="merging", percent=100.0)
        assert fake_redis.ttl(_make_redis_key("m")) == 30


# ── API 계약 (GET /vod/downloads) ───────────────────────────────────────


class TestVodDownloadsApi:
    """GET /vod/downloads → 활성/완료/실패 다운로드 목록."""

    @pytest.mark.asyncio
    async def test_downloads_endpoint_returns_list(self):
        """다운로드 목록이 JSON 배열로 반환된다."""
        from fastapi.testclient import TestClient

        from app.core.config import settings
        from app.main import app

        with patch(
            "app.api.vod.get_active_downloads",
            new=AsyncMock(
                return_value=[
                    {
                        "url": "https://youtube.com/watch?v=test",
                        "platform": "youtube",
                        "title": "테스트",
                        "status": "downloading",
                        "percent": 30.0,
                        "speed": "1.00MiB/s",
                        "eta": "00:20",
                        "total_size": "~50.00MiB",
                    }
                ]
            ),
        ):
            client = TestClient(app)
            resp = client.get(
                "/api/vod/downloads",
                headers={"X-API-Key": settings.API_KEY or "test"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert len(data["downloads"]) == 1
        assert data["downloads"][0]["percent"] == 30.0

    @pytest.mark.asyncio
    async def test_downloads_endpoint_empty(self):
        """활성 다운로드 없으면 빈 목록."""
        from fastapi.testclient import TestClient

        from app.core.config import settings
        from app.main import app

        with patch(
            "app.api.vod.get_active_downloads",
            new=AsyncMock(return_value=[]),
        ):
            client = TestClient(app)
            resp = client.get(
                "/api/vod/downloads",
                headers={"X-API-Key": settings.API_KEY or "test"},
            )
        assert resp.status_code == 200
        assert resp.json()["downloads"] == []
