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
    """OUTPUT_DIR 존재 시 ok=True. Redis 부재 등은 경고에 그친다."""
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))

    report = validate_runtime_environment(mode="test", print_result=False)

    assert report["ok"] is True
    assert isinstance(report["warnings"], list)


@pytest.mark.asyncio
async def test_validator_runs_inside_event_loop_via_thread(monkeypatch, tmp_path):
    """lifespan처럼 실행 중인 루프 안에서는 to_thread 경유 호출만 안전하다.

    validator 내부의 _check_redis가 asyncio.run을 사용하므로, 루프 안에서의 직접
    호출은 RuntimeError을 낸다. 본 테스트는 production 배선과 동일한 패턴을 고정한다.
    """
    monkeypatch.setattr("app.core.config.settings.OUTPUT_DIR", str(tmp_path))

    report = await asyncio.to_thread(validate_runtime_environment, mode="test", print_result=False)

    assert report["ok"] is True
