"""app.worker.tasks 텔레그램 메시지 단위 테스트 (deferred #9 — HTML 이스케이프).

Celery shared_task는 프록시.run()으로 원본 함수를 동기 실행한다.
브로커 없이 인라인 실행되므로 예외 경로의 텔레그램 메시지를 검증할 수 있다.
"""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.worker.tasks import (  # noqa: E402
    process_remuxing_celery_task,
    process_soop_concat_celery_task,
)


def test_remux_failure_escapes_channel_name():
    """리먹싱 예외 메시지의 채널명 HTML 특수문자가 이스케이프된다."""
    with (
        patch("app.services.merger.process_remuxing", side_effect=RuntimeError("boom")),
        patch("app.worker.tasks._sync_send_telegram") as mock_tg,
    ):
        process_remuxing_celery_task.run("/out/a.ts", "<b>채널&</b>")

    msg = mock_tg.call_args.args[0]
    assert "&lt;b&gt;채널&amp;&lt;/b&gt;" in msg


def test_soop_concat_failure_escapes_channel_name():
    """SOOP 병합 예외 메시지의 채널명 HTML 특수문자가 이스케이프된다."""
    with (
        patch("app.services.merger.process_soop_concat", side_effect=RuntimeError("boom")),
        patch("app.worker.tasks._sync_send_telegram") as mock_tg,
    ):
        process_soop_concat_celery_task.run("/chunks", "base", "<b>채널&</b>")

    msg = mock_tg.call_args.args[0]
    assert "&lt;b&gt;채널&amp;&lt;/b&gt;" in msg
