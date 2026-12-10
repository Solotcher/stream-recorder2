import os

from celery import Celery
from celery.signals import worker_ready

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

celery_app = Celery(
    "stream_recorder", broker=REDIS_URL, backend=REDIS_URL, include=["app.worker.tasks"]
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Seoul",
    enable_utc=False,
    broker_connection_retry_on_startup=True,
)


@worker_ready.connect
def _acquire_worker_guard(**_kwargs):
    """실제 워커 프로세스에서만 중복 실행 잠금을 선점한다.

    모듈 레벨 선점 금지: uvicorn 측 scheduler가 app.worker.tasks를 lazy import하는데,
    모듈 레벨에서 잠그면 앱 프로세스가 worker 잠금을 흡수해 진짜 워커를 차단한다.
    """
    import sys

    from app.core.logger import logger
    from app.utils.runtime_guard import RuntimeAlreadyRunningError, RuntimeGuard

    try:
        RuntimeGuard(mode="worker").acquire()
    except RuntimeAlreadyRunningError as exc:
        logger.error(f"워커 중복 실행 차단: {exc}")
        sys.exit(1)
