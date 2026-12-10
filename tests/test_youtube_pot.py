"""YouTube PO 토큰 인자 조립 검증 (bgutil 2.x findings 기반)."""

from app.utils.youtube_pot import get_pot_args, has_pot_provider


def test_get_pot_args_returns_empty_when_disabled(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.YOUTUBE_AUTO_POT", False)
    assert get_pot_args() == []


def test_get_pot_args_contains_server_url_when_enabled(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.YOUTUBE_AUTO_POT", True)
    monkeypatch.setattr("app.utils.youtube_pot._plugin_available", lambda: True)
    args = get_pot_args()
    assert "--extractor-args" in args
    # 브리프 원문은 `in args`(리스트 원소 검사)였으나 Ruling 2 계약상
    # base_url과 URL이 한 원소로 조립되므로 원소별 부분문자열 검사로 의도를 보존.
    assert any("youtubepot-bgutilhttp:base_url=" in arg for arg in args)


def test_get_pot_args_empty_when_plugin_unavailable(monkeypatch):
    """플러그인 없으면 빈 리스트 — 즉사 방지 graceful 경로."""
    monkeypatch.setattr("app.core.config.settings.YOUTUBE_AUTO_POT", True)
    monkeypatch.setattr("app.utils.youtube_pot._plugin_available", lambda: False)
    assert get_pot_args() == []


def test_has_pot_provider():
    """호출 가능하고 bool을 반환하는 계약 검증."""
    result = has_pot_provider()
    assert isinstance(result, bool)
