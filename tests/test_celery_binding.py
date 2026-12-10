"""Celery 앱 바인딩 검증 (2026-11-21 — VOD 발행 실패 원인 RC-B).

shared_task는 임포트 시점의 current app에 바인딩된다. API 프로세스가
app.worker.celery_app을 import하지 않으면 Celery 기본 앱(amqp://localhost:5672)
에 붙어 apply_async마다 Connection refused가 발생했다.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_vod_task_bound_to_redis_broker():
    """VOD 태스크의 앱이 redis 브로커에 바인딩되어야 한다(기본 amqp 금지)."""
    from app.worker.tasks import download_vod_celery_task

    broker = download_vod_celery_task.app.conf.broker_url or ""
    assert broker.startswith("redis://"), f"브로커가 redis가 아님: {broker}"
