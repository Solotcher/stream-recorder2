"""직접 실행 녹화의 최초 유효 파트 이후 재연결을 한 세션으로 관리한다."""

import asyncio
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from app.core.logger import logger
from app.services.storage_manager import StorageManager
from app.utils.recovery_parts import merge_recovery_parts

DELAYS = (1, 2, 4)
_PERMANENT = re.compile(rb"\b(?:401|403)\b|Permission denied|No space left|Error writing", re.I)


def broadcast_key(meta):
    value = meta.get("broadcast_id") or meta.get("start_time")
    return str(value) if value and str(value) != "0" else None


def sibling(path, label):
    source = Path(path)
    return str(source.with_name(f"{label}-{uuid4().hex}{source.suffix}"))


class DirectRecovery:
    def __init__(self, key, refresh, seconds):
        self.key = key
        self.refresh = refresh
        self.deadline = time.monotonic() + seconds if seconds else None
        self.stop = asyncio.Event()
        self.status = "recording"

    def expired(self):
        return self.deadline is not None and time.monotonic() >= self.deadline

    async def _check(self, delay):
        """수동 정지 시 조회나 재시도 대기를 함께 취소한다."""

        async def lookup():
            await asyncio.sleep(delay)
            return await self.refresh()

        query = asyncio.create_task(lookup())
        stop = asyncio.create_task(self.stop.wait())
        limit = delay + 15
        if self.deadline is not None:
            limit = min(limit, max(0, self.deadline - time.monotonic()))
        try:
            await asyncio.wait({query, stop}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
            return query.result() if query.done() else {}
        except Exception as exc:
            logger.warning(f"재연결 상태 조회 실패: {type(exc).__name__}")
            return {}
        finally:
            query.cancel()
            stop.cancel()
            await asyncio.gather(query, stop, return_exceptions=True)

    def retry_command(self, cmd, original, path):
        """예약 기한이 지난 경우 새 프로세스를 시작하지 않는다."""
        retry = [path if arg == original else arg for arg in cmd]
        if retry[-2:] == ["-y", path]:
            retry[-2] = "-n"
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                return None
            if "-t" in retry and "-i" in retry:
                retry[retry.index("-t") + 1] = str(remaining)
        return retry

    async def _attempts(self, manager, cmd, name, parts, error):
        for delay in DELAYS:
            if self.stop.is_set() or self.expired():
                return "stopped"
            if not self.key or _PERMANENT.search(error) or parts[0] not in cmd:
                return "partial"
            meta = await self._check(delay)
            if self.stop.is_set() or self.expired() or not manager.is_recording:
                return "stopped"
            if meta.get("confirmed_end"):
                return "ended"
            if meta.get("status") != "OPEN":
                continue
            if broadcast_key(meta) != self.key:
                return "partial"
            if not StorageManager.check_disk_before_recording(channel_name=name):
                return "partial"
            path = sibling(parts[0], "retry")
            retry = self.retry_command(cmd, parts[0], path)
            if retry is None:
                return "stopped"
            manager.output_path = path
            _, error = await manager._execute_subprocess(retry, name)
            manager.process = None
            if os.path.isfile(path) and os.path.getsize(path):
                parts.append(path)
        return "stopped" if self.stop.is_set() or self.expired() else "partial"

    async def finish(self, manager, cmd, name, code, error):
        parts = [manager.output_path]
        manager.process = None
        self.status = await self._attempts(manager, cmd, name, parts, error)
        manager.output_path = parts[0]
        if len(parts) > 1:
            target = sibling(parts[0], "recovered")
            if await asyncio.to_thread(merge_recovery_parts, parts, target):
                manager.output_path = target
            else:
                self.status = "partial"
        if self.status == "partial":
            manager.blocked_broadcast = self.key
            logger.warning(f"[{name}] 부분 녹화: 원본 {len(parts)}개 보존, 정상 후처리 보류")
            return
        await manager._handle_completion(code, b"", name)
