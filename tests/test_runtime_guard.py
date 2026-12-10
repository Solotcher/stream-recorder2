"""RuntimeGuard 중복 실행 방지 검증(P4-T13): 모든 진입점이 잠금을 선점해야 한다."""

import pytest

from app.utils.runtime_guard import RuntimeAlreadyRunningError, RuntimeGuard


def test_second_acquire_raises(tmp_path):
    """같은 모드의 두 번째 인스턴스는 즉시 차단된다."""
    first = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    assert first.acquire() is first

    second = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    with pytest.raises(RuntimeAlreadyRunningError):
        second.acquire()

    first.release()


def test_release_allows_reacquire(tmp_path):
    """해제 후에는 다시 선점할 수 있다(재시작 시나리오)."""
    first = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    first.acquire()
    first.release()

    second = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    second.acquire()
    second.release()


def test_different_modes_do_not_conflict(tmp_path):
    """app/worker/remuxer는 서로 다른 잠금 파일을 쓰므로 독립 실행된다."""
    app_guard = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    worker_guard = RuntimeGuard(mode="worker", data_dir=str(tmp_path))
    remuxer_guard = RuntimeGuard(mode="remuxer", data_dir=str(tmp_path))

    app_guard.acquire()
    worker_guard.acquire()
    remuxer_guard.acquire()

    app_guard.release()
    worker_guard.release()
    remuxer_guard.release()


def test_context_manager_protocol(tmp_path):
    """with 구문으로도 선점/해제가 동작한다."""
    with RuntimeGuard(mode="app", data_dir=str(tmp_path)):
        probe = RuntimeGuard(mode="app", data_dir=str(tmp_path))
        with pytest.raises(RuntimeAlreadyRunningError):
            probe.acquire()
    # with 블록 종료 = 해제 → 재선점 가능
    reentrant = RuntimeGuard(mode="app", data_dir=str(tmp_path))
    reentrant.acquire()
    reentrant.release()
