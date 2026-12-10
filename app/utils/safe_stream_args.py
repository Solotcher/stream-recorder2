"""녹화 커맨드 argv에 삽입되는 외부 유입 값의 옵션 주입(option injection) 방지 검증.

subprocess가 list-form이라 셸 인젝션은 없지만, 위치 인자 자리에 '-'로 시작하는
값이 들어가면 streamlink/yt-dlp가 이를 옵션으로 해석한다(--player, --exec 등).
이 모듈은 scheduler가 커맨드를 조립하기 전에 반드시 통과시켜야 하는 게이트다.
"""

import re
from urllib.parse import urlparse

_RESOLUTION_RE = re.compile(r"^[A-Za-z0-9_]{1,20}$")


def assert_safe_resolution(resolution: str) -> str:
    """streamlink 포맷 선택자 자리에 들어갈 값만 허용한다.

    Args:
        resolution: 사용자 요청 또는 DB에서 유입된 화질 문자열.

    Returns:
        검증을 통과한 원본 문자열.

    Raises:
        ValueError: 영숫자/언더스코어 외의 문자가 포함된 경우.
    """
    if not resolution or not _RESOLUTION_RE.match(resolution):
        raise ValueError(f"unsafe resolution: {resolution[:50]!r}")
    return resolution


def assert_safe_stream_url(url: str) -> str:
    """extractor 메타데이터의 stream_url은 https 절대 URL만 허용한다.

    Args:
        url: extractor가 플랫폼 API/HTML에서 추출한 스트림 URL.

    Returns:
        검증을 통과한 원본 URL.

    Raises:
        ValueError: 스킴이 https가 아니거나 netloc이 없는 경우.
    """
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"unsafe stream_url: {(url or '')[:50]!r}")
    return url
