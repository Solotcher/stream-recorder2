"""CORS 기본 정책 검증: 와일드카드 기본값 금지(보안 검수 P2-T5)."""

import pytest

from app.core.config import Settings


@pytest.fixture
def clean_settings(monkeypatch):
    """환경변수와 data/.env 양쪽의 간섭을 차단한 순수 기본값 Settings."""
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    return Settings(_env_file=None)


def test_default_allowed_origins_not_wildcard(clean_settings):
    """기본값 '*'는 자격증명 반사 취약점을 만드므로 금지한다."""
    assert "*" not in clean_settings.ALLOWED_ORIGINS


def test_default_allowed_origins_empty_means_same_origin(clean_settings):
    """빈 문자열 기본값 = 등록된 오리진 없음(동일출처만 허용)."""
    assert clean_settings.ALLOWED_ORIGINS == ""


def test_explicit_env_still_supported(monkeypatch):
    """운영자가 명시한 ALLOWED_ORIGINS 환경변수는 여전히 존중된다."""
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://localhost:8000")
    s = Settings(_env_file=None)
    assert s.ALLOWED_ORIGINS == "http://localhost:8000"
