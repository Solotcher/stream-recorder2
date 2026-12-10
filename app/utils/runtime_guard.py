"""
Process-level runtime guard that prevents duplicate execution via file locking.
"""

import atexit
import contextlib
import json
import os
import socket
import sys
import time
from datetime import datetime

from app.core.config import settings
from app.core.logger import logger


class RuntimeAlreadyRunningError(RuntimeError):
    """Raised when another instance is already running with the lock held."""

    pass


class RuntimeGuard:
    """File-based exclusive lock to prevent concurrent process execution.

    Usage:
        guard = RuntimeGuard(mode="worker")
        try:
            guard.acquire()
            # … main logic …
        except RuntimeAlreadyRunning:
            logger.warning("Already running, exiting.")
        finally:
            guard.release()
    """

    def __init__(self, mode: str = "app", data_dir: str | None = None) -> None:
        self.mode = mode
        self.data_dir = data_dir or settings.DATA_DIR
        self.lock_path = os.path.join(self.data_dir, f"runtime_{mode}.lock")
        self.info_path = os.path.join(self.data_dir, f"runtime_{mode}.json")
        self._file = None
        self._locked = False

    def acquire(self) -> "RuntimeGuard":
        """Acquire the exclusive file lock. Raises RuntimeAlreadyRunning if held."""
        os.makedirs(self.data_dir, exist_ok=True)
        self._file = open(self.lock_path, "a+", encoding="utf-8")  # noqa: SIM115  # file must stay open for locking

        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            self._file.close()
            self._file = None
            raise RuntimeAlreadyRunningError(self._build_running_message()) from None

        self._locked = True
        self._write_info()
        atexit.register(self.release)
        return self

    def release(self) -> None:
        """Release the lock and clean up the info file."""
        if not self._file:
            return

        try:
            if self._locked:
                if os.name == "nt":
                    import msvcrt

                    self._file.seek(0)
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except Exception as e:
            logger.debug(f"RuntimeGuard unlock error: {e}")

        with contextlib.suppress(Exception):
            self._file.close()

        self._file = None
        self._locked = False

        try:
            if os.path.exists(self.info_path):
                os.remove(self.info_path)
        except Exception:
            pass

    def _write_info(self) -> None:
        info = {
            "mode": self.mode,
            "pid": os.getpid(),
            "python": sys.executable,
            "host": socket.gethostname(),
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "time": time.time(),
        }
        try:
            with open(self.info_path, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.debug(f"RuntimeGuard write_info error: {e}")

    def _build_running_message(self) -> str:
        info = None
        try:
            with open(self.info_path, encoding="utf-8") as f:
                info = json.load(f)
        except Exception:
            info = None

        if info:
            return (
                f"이미 {self.mode} 인스턴스가 실행 중입니다.\n"
                f"실행 모드: {info.get('mode')}\n"
                f"PID: {info.get('pid')}\n"
                f"시작 시간: {info.get('started_at')}"
            )
        return f"이미 {self.mode} 인스턴스가 실행 중이거나 이전 실행의 잠금이 남아 있습니다."

    def __enter__(self) -> "RuntimeGuard":
        return self.acquire()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
