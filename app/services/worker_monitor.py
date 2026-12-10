import asyncio
import contextlib
import subprocess
import sys
from typing import Any

from app.core.logger import logger


class CeleryWorkerMonitor:
    """
    Celery 워커 프로세스 상태를 주기적으로 감시하고, 응답 없으면 자동 재시작한다.
    모듈 레벨 싱글턴(singleton) 패턴으로 사용한다.
    """

    _watchdog_job_id = "celery_worker_watchdog"
    _worker_process: subprocess.Popen | None = None

    @classmethod
    async def check_worker_health(cls) -> bool:
        """
        Celery 워커에 ping을 보내 응답하는지 확인한다.
        """
        try:
            from app.worker.celery_app import celery_app

            # control.ping()은 timeout 내 응답한 워커 목록을 반환한다
            result = celery_app.control.ping(timeout=5)
            return len(result) > 0
        except Exception as exc:
            logger.warning(f"[WorkerMonitor] Celery 워커 상태 확인 실패: {exc}")
            return False

    @classmethod
    async def restart_worker(cls) -> bool:
        await cls._terminate_existing_worker()
        try:
            cls._worker_process = cls._start_new_worker()
            logger.info(f"[WorkerMonitor] Celery 워커 재시작됨 (PID={cls._worker_process.pid})")
            return True
        except Exception as exc:
            logger.error(f"[WorkerMonitor] Celery 워커 재시작 실패: {exc}")
            return False

    @classmethod
    async def _terminate_existing_worker(cls) -> None:
        if cls._worker_process is None:
            return
        try:
            cls._worker_process.terminate()
            await asyncio.to_thread(cls._worker_process.wait, timeout=5)
        except Exception:
            with contextlib.suppress(Exception):
                cls._worker_process.kill()
        cls._worker_process = None

    @classmethod
    def _start_new_worker(cls) -> subprocess.Popen:
        worker_args = [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "app.worker.celery_app",
            "worker",
            "--loglevel=info",
            "--concurrency=2",
        ]
        return subprocess.Popen(
            worker_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @classmethod
    async def watchdog_tick(cls) -> None:
        healthy = await cls.check_worker_health()
        if not healthy:
            logger.warning("[WorkerMonitor] Celery 워커 응답 없음. 재시작 시도...")
            await cls.restart_worker()

    @classmethod
    def start_watchdog(cls, scheduler: Any) -> None:  # type: ignore[explicit-any]
        if scheduler.get_job(cls._watchdog_job_id):
            return

        scheduler.add_job(
            cls.watchdog_tick,
            trigger="interval",
            seconds=60,
            id=cls._watchdog_job_id,
            name="Celery Worker Health Watchdog",
            replace_existing=True,
        )
        logger.info("[WorkerMonitor] Celery 워커 워치독이 시작되었습니다 (60초 간격).")

    @classmethod
    def stop_watchdog(cls, scheduler: Any) -> None:  # type: ignore[explicit-any]
        if scheduler.get_job(cls._watchdog_job_id):
            scheduler.remove_job(cls._watchdog_job_id)
        logger.info("[WorkerMonitor] Celery 워커 워치독이 중지되었습니다.")
