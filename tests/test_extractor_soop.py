"""
SoopExtractor tests — _parse_target, get_metadata, is_live, get_channel_info, get_streamlink_args.
Uses mock to avoid real API calls.
Run: pytest tests/test_extractor_soop.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, patch

import pytest

from app.extractors.soop import SoopExtractor

# ─── _parse_target ───────────────────────────────────────────────────────────


def test_channel_id_kwarg_matches_factory_call_pattern():
    """SoopExtractor는 channel_id= kwarg로 생성 가능해야 한다 (Fix Round 1 — D-2).

    recordings.py/scheduler.py의 팩토리 호출 extractor_class(channel_id=..., cookies=...)
    이 TypeError(500)로 실패한 것이 Task 8 실측에서 발견됐다. 전 extractor 공통
    인터페이스(channel_id=)와의 정합을 직접 고정한다.
    """
    ext = SoopExtractor(channel_id="bj_kwarg", cookies=None)
    assert ext.stream_type == "LIVE"
    assert ext.clean_id == "bj_kwarg"
    # URL 입력 시맨틱도 그대로 보존된다
    ext_url = SoopExtractor(channel_id="https://play.sooplive.co.kr/bj_kwarg2")
    assert ext_url.stream_type == "LIVE"
    assert ext_url.clean_id == "bj_kwarg2"


# ─── 쿠키 헤더 전송 (2026-11-17 — 19+ 성인 인증 방송 상태 판별) ──────────────


@pytest.mark.asyncio
async def test_api_metadata_sends_cookie_header():
    """쿠키가 주입되면 player_live_api 요청에 Cookie 헤더가 실린다 (19+ 상태 판별).

    2026-11-17 실측: 19+ 채널은 쿠키 없이 RESULT=-6(오프라인 오판),
    쿠키 있고 RESULT=1(OPEN) — 상태 체크에 쿠키가 실리지 않던 결함의 회귀 감시.
    """
    captured = {}

    async def fake_fetch_json(url, method="GET", headers=None, data=None, timeout=10):
        captured["headers"] = headers
        return {"CHANNEL": {"RESULT": 1, "TITLE": "t", "BJNICK": "n", "CATE": ""}}

    ext = SoopExtractor(
        channel_id="qkrgkdms01", cookies={"AuthTicket": "v1", "AdultCheckedPass": "v2"}
    )
    ext._fetch_json = fake_fetch_json
    meta = await ext.get_metadata()

    assert meta["status"] == "OPEN"
    cookie = captured["headers"].get("Cookie", "")
    assert "AuthTicket=v1" in cookie
    assert "AdultCheckedPass=v2" in cookie


@pytest.mark.asyncio
async def test_api_metadata_without_cookies_has_no_cookie_header():
    captured = {}

    async def fake_fetch_json(url, method="GET", headers=None, data=None, timeout=10):
        captured["headers"] = headers
        return {"CHANNEL": {"RESULT": 1, "TITLE": "t", "BJNICK": "n", "CATE": ""}}

    ext = SoopExtractor(channel_id="qkrgkdms01", cookies=None)
    ext._fetch_json = fake_fetch_json
    await ext.get_metadata()

    assert "Cookie" not in captured["headers"]


@pytest.mark.asyncio
async def test_html_fallback_sends_cookie_header():
    captured = {}

    async def fake_fetch_json(url, method="GET", headers=None, data=None, timeout=10):
        return {}  # API 실패 → HTML 폴백 강제

    async def fake_fetch_text(url, headers=None, timeout=10):
        captured["headers"] = headers
        return 'var szBroadNo = "12345"; var szBjNick = "nick";'

    ext = SoopExtractor(channel_id="qkrgkdms01", cookies={"AuthTicket": "v1"})
    ext._fetch_json = fake_fetch_json
    ext._fetch_text = fake_fetch_text
    meta = await ext.get_metadata()

    assert meta["status"] == "OPEN"
    assert "AuthTicket=v1" in captured["headers"].get("Cookie", "")


def test_parse_target_live_id():
    """_parse_target identifies a plain string as LIVE."""
    ext = SoopExtractor("bj_nickname")
    assert ext.stream_type == "LIVE"
    assert ext.clean_id == "bj_nickname"


def test_parse_target_live_url():
    """_parse_target identifies play.sooplive URL as LIVE."""
    ext = SoopExtractor("https://play.sooplive.co.kr/bj_nick")
    assert ext.stream_type == "LIVE"
    assert ext.clean_id == "bj_nick"


def test_parse_target_vod_url():
    """_parse_target identifies vod.sooplive URL as VOD."""
    ext = SoopExtractor("https://vod.sooplive.co.kr/player/12345")
    assert ext.stream_type == "VOD"
    assert ext.clean_id == "12345"


def test_parse_target_vod_shorthand():
    """_parse_target identifies /vods/NNNN as VOD."""
    ext = SoopExtractor("/vods/54321")
    assert ext.stream_type == "VOD"
    assert ext.clean_id == "54321"


def test_parse_target_station():
    """_parse_target identifies station/bj pattern as LIVE."""
    ext = SoopExtractor("station/test_bj")
    assert ext.stream_type == "LIVE"
    assert ext.clean_id == "test_bj"


# ─── get_metadata (VOD) ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_metadata_vod():
    """get_metadata returns VOD status for VOD stream type."""
    ext = SoopExtractor("https://vod.sooplive.co.kr/player/9999")
    meta = await ext.get_metadata()
    assert meta["status"] == "VOD"
    assert "VOD 영상" in meta["title"]
    assert meta["channel_name"] == "9999"


# ─── get_metadata (LIVE via API) ─────────────────────────────────────────────


@pytest.fixture
def live_extractor():
    return SoopExtractor("test_bj")


@pytest.mark.asyncio
async def test_get_metadata_live_api_open(live_extractor):
    """get_metadata returns OPEN via API when RESULT=1."""
    api_response = {
        "CHANNEL": {"RESULT": 1, "TITLE": "방송 제목", "BJNICK": "테스트BJ", "CATE": "GAME"}
    }
    with patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value=api_response)):
        meta = await live_extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["title"] == "방송 제목"
    assert meta["channel_name"] == "테스트BJ"
    assert meta["category"] == "GAME"


@pytest.mark.asyncio
async def test_get_metadata_live_api_offline_then_html_fallback_open(live_extractor):
    """get_metadata falls back to HTML when API returns offline, then finds broad_no."""
    api_response = {"CHANNEL": {"RESULT": 0}}
    html_response = (
        '<html><body><script>var szBroadNo = "12345";</script>'
        '<meta property="og:title" content="test_bj - Live Stream" />'
        '<meta property="og:description" content="test_bj stream" />'
        "</body></html>"
    )
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value=api_response)),
        patch.object(live_extractor, "_fetch_text", new=AsyncMock(return_value=html_response)),
    ):
        meta = await live_extractor.get_metadata()
    assert meta["status"] == "OPEN"
    assert meta["title"] == "Live Stream"


@pytest.mark.asyncio
async def test_get_metadata_live_api_empty_then_html_is_inconclusive(live_extractor):
    """API 응답 누락과 일반 HTML은 방송 종료의 증거가 아니다."""
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value={})),
        patch.object(
            live_extractor,
            "_fetch_text",
            new=AsyncMock(return_value="<html><body>offline</body></html>"),
        ),
    ):
        meta = await live_extractor.get_metadata()
    assert meta["status"] == "ERROR"


@pytest.mark.asyncio
async def test_get_metadata_confirmed_offline_without_html_broadcast(live_extractor):
    with (
        patch.object(
            live_extractor, "_fetch_json", new=AsyncMock(return_value={"CHANNEL": {"RESULT": 0}})
        ),
        patch.object(live_extractor, "_fetch_text", new=AsyncMock(return_value="<html></html>")),
    ):
        meta = await live_extractor.get_metadata()
    assert meta["status"] == "CLOSE"


@pytest.mark.asyncio
async def test_get_metadata_html_fallback_error(live_extractor):
    """get_metadata returns ERROR when both API and HTML fail."""
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value=None)),
        patch.object(live_extractor, "_fetch_text", new=AsyncMock(return_value="")),
    ):
        meta = await live_extractor.get_metadata()
    assert meta["status"] == "ERROR"


# ─── is_live ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_is_live_returns_true_when_open(live_extractor):
    """is_live returns True when metadata status is OPEN."""
    with patch.object(
        live_extractor,
        "_fetch_json",
        new=AsyncMock(return_value={"CHANNEL": {"RESULT": 1, "TITLE": "Live", "BJNICK": "test"}}),
    ):
        result = await live_extractor.is_live()
    assert result is True


@pytest.mark.asyncio
async def test_is_live_returns_false_when_vod():
    """is_live returns False for VOD stream type."""
    ext = SoopExtractor("https://vod.sooplive.co.kr/player/12345")
    result = await ext.is_live()
    assert result is False


@pytest.mark.asyncio
async def test_is_live_returns_false_when_close(live_extractor):
    """is_live returns False when metadata status is CLOSE."""
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value={})),
        patch.object(
            live_extractor, "_fetch_text", new=AsyncMock(return_value="<html>offline</html>")
        ),
    ):
        result = await live_extractor.is_live()
    assert result is False


# ─── get_channel_info ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_channel_info_vod():
    """get_channel_info for VOD returns channel_id."""
    ext = SoopExtractor("https://vod.sooplive.co.kr/player/12345")
    info = await ext.get_channel_info()
    assert info["channel_name"] == "12345"


@pytest.mark.asyncio
async def test_get_channel_info_api_success(live_extractor):
    """get_channel_info returns BJNICK from API."""
    with patch.object(
        live_extractor, "_fetch_json", new=AsyncMock(return_value={"CHANNEL": {"BJNICK": "닉네임"}})
    ):
        info = await live_extractor.get_channel_info()
    assert info["channel_name"] == "닉네임"


@pytest.mark.asyncio
async def test_get_channel_info_html_fallback(live_extractor):
    """get_channel_info falls back to HTML scraping."""
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value=None)),
        patch.object(
            live_extractor,
            "_fetch_text",
            new=AsyncMock(return_value='<script>var szBjNick = "HTML_NICK";</script>'),
        ),
    ):
        info = await live_extractor.get_channel_info()
    assert info["channel_name"] == "HTML_NICK"


@pytest.mark.asyncio
async def test_get_channel_info_all_fail(live_extractor):
    """get_channel_info falls back to channel_id when everything fails."""
    with (
        patch.object(live_extractor, "_fetch_json", new=AsyncMock(return_value=None)),
        patch.object(live_extractor, "_fetch_text", new=AsyncMock(return_value="")),
    ):
        info = await live_extractor.get_channel_info()
    assert info["channel_name"] == "test_bj"


# ─── get_streamlink_args ─────────────────────────────────────────────────────


def test_get_streamlink_args_contains_soop_flags(live_extractor):
    """get_streamlink_args includes SOOP-specific flags."""
    args = live_extractor.get_streamlink_args()
    assert "--stream-segment-timeout" in args
    assert "--hls-live-restart" in args
    assert "--http-header" in args


def test_get_streamlink_args_returns_list(live_extractor):
    """get_streamlink_args returns a list."""
    args = live_extractor.get_streamlink_args()
    assert isinstance(args, list)
    assert len(args) > 0


@pytest.mark.asyncio
async def test_adult_gate_returns_adult_gate_status():
    """RESULT=-6(성인 게이트) → status ADULT_GATE로 반환해 대시보드 가시화한다 (D-6·19금)."""
    captured = {}

    async def fake_fetch_json(url, method="GET", headers=None, data=None, timeout=10):
        captured["headers"] = headers
        return {"CHANNEL": {"RESULT": -6}}

    ext = SoopExtractor(channel_id="probe_bj", cookies={"AuthTicket": "v1"})
    ext._fetch_json = fake_fetch_json
    meta = await ext.get_metadata()

    assert meta["status"] == "ADULT_GATE"
    # 쿠키 헤더가 실렸는지도 함께 검증 (W3)
    assert "AuthTicket=v1" in captured["headers"].get("Cookie", "")


@pytest.mark.asyncio
async def test_is_live_false_on_adult_gate():
    async def fake_fetch_json(url, method="GET", headers=None, data=None, timeout=10):
        return {"CHANNEL": {"RESULT": -6}}

    ext = SoopExtractor(channel_id="probe_bj", cookies={"AuthTicket": "v1"})
    ext._fetch_json = fake_fetch_json
    assert await ext.is_live() is False
    assert ext.last_metadata.get("status") == "ADULT_GATE"
