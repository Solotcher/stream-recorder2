from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import sys
from collections.abc import Callable
from logging.handlers import RotatingFileHandler

from app.core.config import settings

trace_id: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")


def set_trace_id(value: str) -> contextvars.Token[str]:
    return trace_id.set(value)


def get_trace_id() -> str:
    return trace_id.get()


def reset_trace_id(token: contextvars.Token[str]) -> None:
    with contextlib.suppress(Exception):
        trace_id.reset(token)


class TraceIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = trace_id.get()  # type: ignore[attr-defined]
        return True


def setup_logger() -> logging.Logger:
    logger = logging.getLogger(settings.APP_NAME)

    if logger.hasHandlers():
        return logger

    logger.setLevel(logging.DEBUG if settings.DEBUG else logging.INFO)
    logger.addFilter(TraceIdFilter())

    formatter = logging.Formatter(
        "[%(asctime)s] [%(levelname)s] [%(trace_id)s] [%(module)s:%(lineno)d] - %(message)s"
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        filename=f"{settings.DATA_DIR}/app.log",
        encoding="utf-8",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
    )
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)

    return logger


_SECRET = re.compile(
    r"""(?i)(?:https?|socks[45]h?|rtmps?|redis)://[^\s"'<>]+|"""
    r"""(?:cookies?|authorization|x-api-key|api[_-]?key|ticket|token|signature|sig|visitor_data|base_url|password|passwd|proxy|username)["']?\s*[:=][^\r\n]*"""
)


def redact(text: str) -> str:
    return _SECRET.sub("***", text)


def _mask_query_secrets(record: logging.LogRecord) -> bool:
    """구버전 클라이언트의 인증 URL도 로그에 남지 않도록 인자 형태를 보존한다."""
    if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
        # AccessFormatter는 요청 정보와 숫자 상태 코드를 직접 해체한다.
        record.args = tuple(redact(arg) if isinstance(arg, str) else arg for arg in record.args)
    else:
        record.msg, record.args = redact(record.getMessage()), ()
    if record.exc_info:
        record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
    if hasattr(record, "trace_id"):
        record.trace_id = redact(str(record.trace_id))
    return True


logger: logging.Logger = setup_logger()
for _target in (logger, logging.getLogger("uvicorn.access"), logging.getLogger("uvicorn.error")):
    _target.addFilter(_mask_query_secrets)


# ─── Log throttling utilities ────────────────────────────────────────────────
_throttle_last: dict[str, float] = {}
_printed_once: set[str] = set()

_LogFn = Callable[[str], None]


def throttle_log(key: str, msg: str, min_secs: float = 30.0, log_fn: _LogFn | None = None) -> bool:
    import time

    now = time.monotonic()
    # prev 기본값 0.0 금지 — monotonic은 부팅 기준이라 가동 초기(now < min_secs)에
    # 첫 호출이 억제되는 버그가 있다(2026-12-10 CI Linux 실측). 부재 키는 즉시 허용.
    prev = _throttle_last.get(key)
    if prev is None or now - prev >= min_secs:
        _throttle_last[key] = now
        target = log_fn or logger.info
        target(msg)
        return True
    return False


def print_once(key: str, msg: str, log_fn: _LogFn | None = None) -> bool:
    if key in _printed_once:
        return False
    _printed_once.add(key)
    target = log_fn or logger.info
    target(msg)
    return True
