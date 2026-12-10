"""TikTok FLV 후보 URL 해석 검증 (실네트워크 없이 파싱 로직만)."""

import json

import pytest

from app.extractors.tiktok import TikTokExtractor


@pytest.fixture
def extractor():
    return TikTokExtractor("testuser", cookies=None)


def test_parse_flv_candidates_quality_order(extractor):
    """레거시 flv_pull_url은 FULL_HD1→HD1→SD2→SD1 화질 내림차순으로 정렬된다."""
    stream_url = {
        "flv_pull_url": {
            "FULL_HD1": "https://cdn/a_fullhd.flv",
            "SD1": "https://cdn/a_sd.flv",
            "HD1": "https://cdn/a_hd.flv",
        }
    }
    urls = extractor._parse_flv_candidates(stream_url)
    assert urls == [
        "https://cdn/a_fullhd.flv",
        "https://cdn/a_hd.flv",
        "https://cdn/a_sd.flv",
    ]


def test_parse_sdk_stream_data_preferred(extractor):
    """sdk stream_data 후보가 화질순으로 우선하고, 이후 레거시 폴백이 붙는다."""
    sdk = json.dumps(
        {
            "data": {
                "FULL_HD1": {"main": {"flv": "https://cdn/sdk_fullhd.flv"}},
                "SD1": {"main": {"flv": "https://cdn/sdk_sd.flv"}},
            }
        }
    )
    stream_url = {
        "live_core_sdk_data": {
            "pull_data": {
                "stream_data": sdk,
                "options": {
                    "qualities": [
                        {"sdk_key": "FULL_HD1", "level": 3},
                        {"sdk_key": "SD1", "level": 1},
                    ]
                },
            }
        },
        "flv_pull_url": {"SD2": "https://cdn/legacy_sd2.flv"},
    }
    urls = extractor._parse_flv_candidates(stream_url)
    assert urls[0] == "https://cdn/sdk_fullhd.flv"
    assert urls[1] == "https://cdn/sdk_sd.flv"
    assert "https://cdn/legacy_sd2.flv" in urls


def test_parse_empty_returns_empty(extractor):
    assert extractor._parse_flv_candidates({}) == []


def test_parse_corrupt_sdk_falls_back_to_legacy(extractor):
    """sdk stream_data가 깨진 JSON이어도 레거시 후보로 동작한다."""
    stream_url = {
        "live_core_sdk_data": {"pull_data": {"stream_data": "{not json"}},
        "flv_pull_url": {"HD1": "https://cdn/only.flv"},
    }
    urls = extractor._parse_flv_candidates(stream_url)
    assert urls == ["https://cdn/only.flv"]


def test_html_fallback_flv_regex(extractor):
    """WAF 폴백: 페이지에서 .flv URL을 추출하며 _or4/_sd 변형을 우선한다."""
    page_html = (
        '<script>src:"https://pull-flv-y.tiktokcdn.com/live/master.flv", '
        'alt:"https://pull-flv-x.tiktokcdn.com/live/abc123_or4.flv?k=1"</script>'
    )
    urls = extractor._flv_urls_from_html(page_html)
    assert urls and urls[0].startswith("https://pull-flv-x.tiktokcdn.com")
    assert all(u.startswith("https://") for u in urls)


@pytest.mark.asyncio
async def test_ytdlp_fallback_stashes_room_id(extractor):
    """yt-dlp 폴백이 info['id']를 webcast roomId로 저장한다 (2026-09-26 실측 동등성)."""
    from unittest.mock import AsyncMock, patch

    with patch.object(
        extractor,
        "_extract_with_ytdlp",
        new=AsyncMock(
            return_value={"is_live": True, "url": "https://x", "id": "7689824463684209414"}
        ),
    ):
        assert await extractor._ytdlp_live_fallback() is True
    assert extractor._room_id == "7689824463684209414"


@pytest.mark.asyncio
async def test_get_flv_stream_urls_uses_stashed_room_id(extractor):
    """페이지 roomId 마커가 없어도 스태시된 roomId로 webcast를 조회한다."""
    from unittest.mock import AsyncMock, patch

    extractor._room_id = "7689824463684209414"
    fake_info = {
        "status_code": 0,
        "data": {
            "status": 2,
            "stream_url": {"flv_pull_url": {"FULL_HD1": "https://cdn/x.flv"}},
        },
    }
    with patch.object(extractor, "_fetch_webcast_room_info", new=AsyncMock(return_value=fake_info)):
        urls = await extractor.get_flv_stream_urls()
    assert urls == ["https://cdn/x.flv"]
