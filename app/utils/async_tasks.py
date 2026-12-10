"""fire-and-forget 태스크의 GC 소실과 예외 침묵을 막는 중앙 생성기.

CPython 문서상 create_task 결과를 보관하지 않으면 태스크가 실행 도중 수거될 수
있고, done callback이 없으면 예외가 로그 없이 사라진다. 프로젝트의 모든
일회성 백그라운드 코루틴은 이 유틸로 생성한다(P3-T9).
"""

import asyncio

from app.core.logger import logger

_background_tasks: set[asyncio.Task] = set()


def _on_done(task: asyncio.Task) -> None:
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception():
        logger.error(f"백그라운드 태스크 미처리 예외: {task.get_name()}: {task.exception()}")


def spawn_background_task(coro, *, name: str = "bg-task") -> asyncio.Task:
    """코루틴을 참조 보관 + 예외 로깅 콜백과 함께 태스크로 기동한다."""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_on_done)
    return task


async def drain_background_tasks(timeout: float = 10.0) -> None:
    """종료 시 남은 백그라운드 태스크를 유한 시간 내 정리한다."""
    if not _background_tasks:
        return
    pending = list(_background_tasks)
    logger.info(f"백그라운드 태스크 {len(pending)}건 종료 대기 중...")
    _, still_running = await asyncio.wait(pending, timeout=timeout)
    if still_running:
        names = [t.get_name() for t in still_running]
        logger.warning(f"종료 대기 초과로 남은 태스크: {names}")
