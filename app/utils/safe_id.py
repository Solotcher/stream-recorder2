"""
채널 ID 화이트리스트 검증 유틸리티.
Command/URL Injection 방어를 위해 모든 extractor와 API 진입점에서 호출한다.

플랫폼별 허용 문자 집합 정의:
- 일반: a-z A-Z 0-9 _ . -
- 핸들 접두 @ 는 분리 후 검증
- 최대 길이 64자 (공격 표면 축소)
"""

import re

_MAX_LENGTH = 64

_SAFE_CHANNEL_ID = re.compile(r"^[A-Za-z0-9_\-\.]{1,64}$")

_PLATFORM_PLACEHOLDERS = {
    "chzzk": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": None},
    "twitch": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": None},
    "soop": {"regex": re.compile(r"^[A-Za-z0-9_\-\./:?=&%@]{1,256}$"), "prefix_strip": None},
    "youtube": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": "@"},
    "tiktok": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": "@"},
    "kick": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": None},
    "instagram": {"regex": _SAFE_CHANNEL_ID, "prefix_strip": "@"},
}


# 플랫폼별 clean_id (path segment) 검증용 strict regex
_STRICT_SEGMENT = re.compile(r"^[A-Za-z0-9_\-\.]{1,64}$")


def validate_clean_id(platform: str, clean_id: str) -> str:
    """
    URL parse 후 추출된 clean_id를 strict 정규식으로 검증한다.
    soop.py 같이 URL을 입력받은 뒤 parser로 ID를 추출하는 플랫폼용.

    Args:
        platform: 플랫폼 이름
        clean_id: 파싱 후 추출된 단일 channel ID (path segment 형태)

    Returns:
        검증 후 정제된 clean_id

    Raises:
        ValueError: 검증 실패
    """
    if not clean_id or not isinstance(clean_id, str):
        raise ValueError("clean_id must be non-empty string")
    stripped = clean_id.strip()
    if not stripped:
        raise ValueError("clean_id is empty after strip")
    if ".." in stripped:
        raise ValueError(f"Path traversal in clean_id: {stripped!r}")
    if not _STRICT_SEGMENT.match(stripped):
        raise ValueError(
            f"clean_id contains forbidden characters for {platform}: {stripped[:50]!r}"
        )
    return stripped


def validate_channel_id(platform: str, raw: str) -> str:
    if not raw or not isinstance(raw, str):
        raise ValueError(
            f"Invalid channel_id: must be non-empty string (got: {type(raw).__name__})"
        )

    rule = _PLATFORM_PLACEHOLDERS.get(platform)
    if rule is None:
        raise ValueError(f"Unsupported platform: {platform}")

    cleaned = _sanitize_channel_input(raw, rule)
    _validate_against_rules(cleaned, platform, rule, raw)
    return cleaned


def _sanitize_channel_input(raw: str, rule: dict) -> str:
    cleaned = raw
    if cleaned.startswith(" ") or cleaned.endswith(" "):
        cleaned = cleaned.strip(" ")
    if rule["prefix_strip"] and cleaned.startswith(rule["prefix_strip"]):
        cleaned = cleaned[len(rule["prefix_strip"]) :]
    return cleaned


def _validate_against_rules(cleaned: str, platform: str, rule: dict, raw: str) -> None:
    forbidden_chars = ("?", "#", "\n", "\r", "\t", "\\", " ", "=", "&", "%")
    for meta in forbidden_chars:
        if meta in cleaned:
            raise ValueError(
                f"channel_id contains forbidden character {meta!r} for {platform}: {raw[:50]!r}"
            )
    if not cleaned:
        raise ValueError(f"Empty channel_id after sanitization for platform {platform}")
    if len(cleaned) > _MAX_LENGTH:
        raise ValueError(f"channel_id too long for {platform}: {len(cleaned)} > {_MAX_LENGTH}")
    if not rule["regex"].match(cleaned):
        raise ValueError(f"channel_id contains forbidden characters for {platform}: {raw[:50]!r}")


def is_valid_channel_id(platform: str, raw: str) -> bool:
    """예외 대신 bool 반환이 필요한 호출부용 wrapper."""
    try:
        validate_channel_id(platform, raw)
        return True
    except ValueError:
        return False


def get_all_supported_platforms() -> list:
    """지원하는 플랫폼 목록 반환 (config 검증 등에 사용)."""
    return list(_PLATFORM_PLACEHOLDERS.keys())


def sanitize_basic(raw: str, max_length: int = 64) -> str:
    """
    플랫폼 컨텍스트가 없을 때 사용하는 기본 검증 함수.
    화이트리스트 [A-Za-z0-9_\\-.]{1,max_length} 만 허용.

    Args:
        raw: 원본 문자열
        max_length: 최대 길이

    Returns:
        검증·정제된 문자열

    Raises:
        ValueError: 검증 실패
    """
    if not raw or not isinstance(raw, str):
        raise ValueError(
            f"Invalid channel_id: must be non-empty string (got: {type(raw).__name__})"
        )
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("channel_id is empty after strip")
    if ".." in cleaned:
        raise ValueError(f"Path traversal sequence detected: {cleaned!r}")
    if len(cleaned) > max_length:
        raise ValueError(f"channel_id too long: {len(cleaned)} > {max_length}")
    if not _SAFE_CHANNEL_ID.match(cleaned) and len(cleaned) > max_length:
        raise ValueError(f"channel_id contains forbidden characters: {raw[:50]!r}")
    if not re.match(rf"^[A-Za-z0-9_\-\.]{{1,{max_length}}}$", cleaned):
        raise ValueError(f"channel_id contains forbidden characters: {raw[:50]!r}")
    return cleaned


# URL에 그대로 삽입해도 안전한지 최종 검증 (추가 단계)
def assert_safe_for_url(platform: str, raw: str) -> str:
    """
    URL 합성 직전에 한 번 더 검증하는 헬퍼.
    subprocess list 인자 또는 HTTPS URL 형태로 사용 가능한 문자열만 반환.

    Raises:
        ValueError: 검증 실패
    """
    cleaned = validate_channel_id(platform, raw)
    # URL path 안전성: 점 두 개 금지 (.. 트래버설 방지)
    if ".." in cleaned:
        raise ValueError(f"Path traversal sequence detected in channel_id: {cleaned!r}")
    return cleaned
