"""config_validator 설정 검증 단위 테스트.

API_KEY 공백 처리는 2026-10-21 보안 검수 H-1에서 error(기동 차단 항목)로
이미 구현돼 있다 — 본 테스트는 그 동작의 회귀를 고정한다.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import config_validator as cv  # noqa: E402


def test_empty_api_key_reported_as_error(monkeypatch):
    """API_KEY 공백 = 인증 무력화 — 경고가 아니라 error로 보고돼야 한다(H-1)."""
    monkeypatch.setattr(cv.settings, "API_KEY", "")
    errors, warnings, info = [], [], []
    cv._validate_settings(errors, warnings, info)
    assert any("API_KEY" in e for e in errors)


def test_set_api_key_no_finding(monkeypatch):
    monkeypatch.setattr(cv.settings, "API_KEY", "secret-key")
    errors, warnings, info = [], [], []
    cv._validate_settings(errors, warnings, info)
    assert not any("API_KEY" in e for e in errors)
    assert not any("API_KEY" in w for w in warnings)
