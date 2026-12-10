"""
Logger 모듈 테스트 — trace_id 관리, 로거 설정, 로그 쓰로틀링.

Run: pytest tests/test_logger.py -v
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# 저장소 루트 — subprocess 테스트의 cwd/sys.path 주입에 사용 (절대경로 하드코딩 금지)
REPO_ROOT = Path(__file__).resolve().parents[1]


class TestTraceId:
    """trace_id ContextVar 관리"""

    def test_set_and_get_trace_id(self):
        from app.core.logger import get_trace_id, set_trace_id

        token = set_trace_id("test-trace-123")
        try:
            assert get_trace_id() == "test-trace-123"
        finally:
            token.var.reset(token)

    def test_default_trace_id_is_hyphen(self):
        from app.core.logger import get_trace_id

        assert get_trace_id() == "-"

    def test_reset_trace_id(self):
        from app.core.logger import get_trace_id, reset_trace_id, set_trace_id

        token = set_trace_id("custom-id")
        assert get_trace_id() == "custom-id"
        reset_trace_id(token)
        assert get_trace_id() == "-"

    def test_nested_set_reset(self):
        from app.core.logger import get_trace_id, reset_trace_id, set_trace_id

        token1 = set_trace_id("first")
        token2 = set_trace_id("second")
        assert get_trace_id() == "second"
        reset_trace_id(token2)
        assert get_trace_id() == "first"
        reset_trace_id(token1)
        assert get_trace_id() == "-"

    def test_reset_to_default_after_nested_set(self):
        from app.core.logger import get_trace_id, reset_trace_id, set_trace_id

        token = set_trace_id("custom")
        set_trace_id("nested")
        reset_trace_id(token)  # token is from set("custom"), resets to default "-"
        assert get_trace_id() == "-"


class TestTraceIdFilter:
    """TraceIdFilter가 로그 레코드에 trace_id를 추가"""

    def test_filter_adds_trace_id(self):
        import logging

        from app.core.logger import TraceIdFilter, set_trace_id

        filter_inst = TraceIdFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
        token = set_trace_id("trace-in-filter")
        try:
            filter_inst.filter(record)
            assert record.trace_id == "trace-in-filter"
        finally:
            token.var.reset(token)

    def test_filter_always_returns_true(self):
        import logging

        from app.core.logger import TraceIdFilter

        filter_inst = TraceIdFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
        assert filter_inst.filter(record) is True


class TestSetupLogger:
    """setup_logger가 TraceIdFilter를 추가하는지 subprocess로 검증"""

    def test_logger_includes_trace_id_filter(self):
        import subprocess
        import sys

        code = (
            "import sys; sys.path.insert(0, '.'); "
            "from app.core.logger import logger; "
            "from app.core.logger import TraceIdFilter; "
            "print(any(isinstance(f, TraceIdFilter) for f in logger.filters))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
        )
        assert "True" in result.stdout

    def test_logger_has_console_handler(self):
        import subprocess
        import sys

        code = (
            "import sys; sys.path.insert(0, '.'); "
            "from app.core.logger import logger; "
            "from logging import StreamHandler; "
            "print(any(isinstance(h, StreamHandler) for h in logger.handlers))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
        )
        assert "True" in result.stdout

    def test_logger_has_file_handler(self):
        import subprocess
        import sys

        code = (
            "import sys; sys.path.insert(0, '.'); "
            "from app.core.logger import logger; "
            "from logging.handlers import RotatingFileHandler; "
            "print(any(isinstance(h, RotatingFileHandler) for h in logger.handlers))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
        )
        assert "True" in result.stdout

    def test_logger_formatter_contains_trace_id(self):
        import os
        import subprocess
        import sys
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        ) as script:
            script.write(
                "import sys\n"
                "sys.path.insert(0, r'" + str(REPO_ROOT) + "')\n"
                "from app.core.logger import logger\n"
                "found = False\n"
                "for h in logger.handlers:\n"
                "    if h.formatter and '%(trace_id)s' in h.formatter._fmt:\n"
                "        found = True\n"
                "        break\n"
                "print(found)\n"
            )
        try:
            result = subprocess.run(
                [sys.executable, script.name],
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert "True" in result.stdout
        finally:
            os.unlink(script.name)


class TestModuleLogger:
    """모듈 레벨 logger 인스턴스"""

    def test_logger_is_configured(self):
        from app.core.logger import logger

        assert logger is not None
        assert logger.handlers is not None

    def test_logger_has_valid_name(self):
        from app.core.logger import logger

        assert logger.name


class TestThrottleLog:
    """throttle_log 쓰로틀링 검증"""

    def test_first_call_returns_true(self):
        from app.core.logger import throttle_log

        with patch("app.core.logger._throttle_last", {}):
            with patch("app.core.logger.logger") as mock_logger:
                result = throttle_log("key1", "msg1", min_secs=999)
            assert result is True
            mock_logger.info.assert_called_once_with("msg1")

    def test_second_call_within_window_returns_false(self):
        import time

        from app.core.logger import throttle_log

        # monotonic 부팅 기준 시계 — 절댓값(999999.0)이 아닌 상대 시각으로
        # 시뮬레이션해야 머신 uptime과 무관하게 결정론적이다.
        with patch("app.core.logger._throttle_last", {"key2": time.monotonic() - 1.0}):
            with patch("app.core.logger.logger") as mock_logger:
                result = throttle_log("key2", "msg2", min_secs=30)
            assert result is False
            mock_logger.info.assert_not_called()

    def test_after_window_expiry_returns_true_again(self):
        import time

        from app.core.logger import throttle_log

        past = time.monotonic() - 999  # long ago
        with patch("app.core.logger._throttle_last", {"key3": past}):
            with patch("app.core.logger.logger") as mock_logger:
                result = throttle_log("key3", "msg3", min_secs=30)
            assert result is True
            mock_logger.info.assert_called_once_with("msg3")

    def test_uses_custom_log_fn(self):
        from app.core.logger import throttle_log

        custom_fn = MagicMock()
        with patch("app.core.logger._throttle_last", {}):
            result = throttle_log("key4", "msg4", log_fn=custom_fn)
        assert result is True
        custom_fn.assert_called_once_with("msg4")


class TestPrintOnce:
    """print_once 중복 방지 검증"""

    def test_first_call_prints(self):
        from app.core.logger import print_once

        with patch("app.core.logger._printed_once", set()):
            with patch("app.core.logger.logger") as mock_logger:
                result = print_once("unique1", "first time")
            assert result is True
            mock_logger.info.assert_called_once_with("first time")

    def test_second_call_skips(self):
        from app.core.logger import print_once

        with patch("app.core.logger._printed_once", {"unique2"}):
            with patch("app.core.logger.logger") as mock_logger:
                result = print_once("unique2", "second time")
            assert result is False
            mock_logger.info.assert_not_called()

    def test_uses_custom_log_fn(self):
        from app.core.logger import print_once

        custom_fn = MagicMock()
        with patch("app.core.logger._printed_once", set()):
            result = print_once("unique3", "custom log", log_fn=custom_fn)
        assert result is True
        custom_fn.assert_called_once_with("custom log")
