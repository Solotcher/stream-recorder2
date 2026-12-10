"""spawn_background_task 생명주기 검증(P3-T9)."""

import asyncio

import pytest

from app.utils.async_tasks import (
    _background_tasks,
    drain_background_tasks,
    spawn_background_task,
)


@pytest.fixture(autouse=True)
def clean_registry():
    _background_tasks.clear()
    yield
    _background_tasks.clear()


@pytest.mark.asyncio
async def test_spawn_tracks_task_until_completion():
    done = asyncio.Event()

    async def work():
        done.set()

    task = spawn_background_task(work(), name="tracked")
    assert task in _background_tasks
    await asyncio.wait_for(done.wait(), timeout=2)
    await asyncio.sleep(0)  # done 콜백 스케줄 소화
    assert task not in _background_tasks


@pytest.mark.asyncio
async def test_failed_task_is_discarded_not_lost():
    """예외로 끝난 태스크도 레지스트리에서 반납되어 GC 누수가 없다."""

    async def boom():
        raise RuntimeError("boom")

    task = spawn_background_task(boom(), name="boomer")
    with pytest.raises(RuntimeError):
        await task
    await asyncio.sleep(0)
    assert task not in _background_tasks


@pytest.mark.asyncio
async def test_drain_returns_immediately_when_empty():
    await drain_background_tasks(timeout=0.1)


@pytest.mark.asyncio
async def test_drain_waits_for_pending_tasks():
    finished = False

    async def quick():
        nonlocal finished
        await asyncio.sleep(0.05)
        finished = True

    spawn_background_task(quick(), name="quick")
    await drain_background_tasks(timeout=2)
    assert finished is True
    assert len(_background_tasks) == 0
