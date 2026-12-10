"""기동 설정 검증 연결 검증(P4-T14)."""

import asyncio

import pytest

from app.core.config_validator import validate_runtime_environment


def test_empty_output_dir_blocks_startup(monkeypatch):
    """OUTPUT_DIR 미설정은 하드 에러(ok=False)로 기동을 차단해야 한다."""
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", "")

    report = validate_runtime_environment(mode="test", print_result=False)

    assert report["ok"] is False
    assert any("OUTPUT_DIR" in e for e in report["errors"])


def test_valid_output_dir_passes(monkeypatch, tmp_path):
    """OUTPUT_DIR 존재 + API_KEY 설정 시 ok=True. Redis 부재 등은 경고에 그친다.

    API_KEY 주입은 개발자 data/.env에 의존하지 않기 위함 — 신규 클론에서도
    이 테스트는 동일하게 통과해야 한다(2026-12-10 공개 저장소 클론 실측).
    """
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("app.core.config.settings.API_KEY", "test-key")

    report = validate_runtime_environment(mode="test", print_result=False)

    assert report["ok"] is True
    assert isinstance(report["warnings"], list)


def test_empty_api_key_blocks_startup(monkeypatch, tmp_path):
    """API_KEY 미설정은 기동 차단(H-1 보안 계약) — 신규 배포자가 반드시 만나는 검문."""
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("app.core.config.settings.API_KEY", "")

    report = validate_runtime_environment(mode="test", print_result=False)

    assert report["ok"] is False
    assert any("API_KEY" in e for e in report["errors"])


@pytest.mark.asyncio
async def test_validator_runs_inside_event_loop_via_thread(monkeypatch, tmp_path):
    """lifespan처럼 실행 중인 루프 안에서는 to_thread 경유 호출만 안전하다.

    validator 내부의 _check_redis가 asyncio.run을 사용하므로, 루프 안에서의 직접
    호출은 RuntimeError을 낸다. 본 테스트는 production 배선과 동일한 패턴을 고정한다.
    """
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr("app.core.config.settings.API_KEY", "test-key")

    report = await asyncio.to_thread(validate_runtime_environment, mode="test", print_result=False)

    assert report["ok"] is True
