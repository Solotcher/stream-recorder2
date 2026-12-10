"""녹화 커맨드 argv 삽입 값(해상도/스트림 URL) 옵션 주입 방지 검증 테스트."""

import pytest

from app.utils.safe_stream_args import (
    assert_safe_resolution,
    assert_safe_stream_url,
)


@pytest.mark.parametrize(
    "bad",
    [
        "--player=calc",
        "-o /etc/passwd",
        "best;rm",
        "",
        "1080p60 extra",
        "-",
    ],
)
def test_resolution_rejects_option_like(bad):
    """'-' 시작/공백/특수문자 포함 해상도 값은 옵션 주입 위험으로 거부한다."""
    with pytest.raises(ValueError):
        assert_safe_resolution(bad)


@pytest.mark.parametrize("ok", ["best", "1080p60", "720p_best", "audio_only", "worst"])
def test_resolution_accepts_whitelist(ok):
    """영숫자/언더스코어 조합의 정상 해상도 값은 통과한다."""
    assert assert_safe_resolution(ok) == ok


@pytest.mark.parametrize(
    "bad",
    [
        "--exec=calc.exe",
        "http://evil.com/x",
        "file:///c:/windows/system32",
        "",
        "javascript:alert(1)",
    ],
)
def test_stream_url_rejects_non_https(bad):
    """https 절대 URL이 아닌 스트림 URL은 거부한다."""
    with pytest.raises(ValueError):
        assert_safe_stream_url(bad)


def test_stream_url_accepts_https():
    """정상 https URL은 그대로 반환된다."""
    url = "https://www.youtube.com/watch?v=x"
    assert assert_safe_stream_url(url) == url
