"""직접 실행 녹화의 최초 유효 파트 이후 재연결을 한 세션으로 관리한다."""

import asyncio
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from app.core.config import settings
from app.core.logger import logger
from app.services import recording_dashboard
from app.services.storage_manager import StorageManager
from app.utils import hls_gap
from app.utils.recovery_parts import merge_recovery_parts, youtube_clock_evidence
from app.utils.telegram_bot import send_error_alert
from app.utils.youtube_retry import YOUTUBE_STALL
from scripts import media_integrity as integrity
from scripts import recovery_job

DELAYS = (1, 2, 4)
_PERMANENT = re.compile(rb"\b(?:401|403)\b|Permission denied|No space left|Error writing", re.I)


def broadcast_key(meta):
    value = meta.get("broadcast_id") or meta.get("start_time")
    return str(value) if value and str(value) != "0" else None


def direct_playlist(cmd):
    """직접 지정된 단일 TS 미디어 목록만 허용한다."""
    if not cmd or not cmd[-1].lower().endswith(".ts"):
        return None
    if len(cmd) >= 5 and cmd[-2] == "-o":
        url = cmd[-4]
    elif (
        cmd.count("-i") == 1
        and "-copyts" in cmd
        and "-mpegts_copyts" in cmd
        and cmd[cmd.index("-mpegts_copyts") + 1] == "1"
    ):
        url = cmd[cmd.index("-i") + 1]
    else:
        return None
    return url if hls_gap.media_url(url) else None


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
        self.end_reason = None
        self.gaps = []
        self.reconnects = 0
        self.unresolved_stall = False
        self.identities = {}
        self.empty_retry = False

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
        self.unresolved_stall = error.startswith(YOUTUBE_STALL)
        for attempt, delay in enumerate(DELAYS, start=1):
            if self.stop.is_set() or self.expired():
                return "stopped"
            query_only = getattr(manager, "session_platform", None) == "tiktok" and re.search(
                rb"\b403\b", error
            )
            if not self.key or (_PERMANENT.search(error) and not query_only) or parts[0] not in cmd:
                return "partial"
            meta = await self._check(delay)
            if self.stop.is_set() or self.expired() or not manager.is_recording:
                return "stopped"
            if meta.get("confirmed_end") and broadcast_key(meta) in (None, self.key):
                if query_only:
                    self.end_reason = "confirmed_end"
                    return "partial"
                return "ended"
            if meta.get("status") != "OPEN":
                self.end_reason = "end_unknown"
                continue
            self.end_reason = "reconnect_failed"
            if query_only or broadcast_key(meta) != self.key:
                return "partial"
            if not StorageManager.check_disk_before_recording(channel_name=name):
                return "partial"
            path = sibling(parts[0], "retry")
            retry = self.retry_command(cmd, parts[0], path)
            if retry is None:
                return "stopped"
            manager.output_path = path
            self.reconnects += 1
            if getattr(manager, "recovery", None) is self:
                self.retry_marker = await asyncio.to_thread(
                    recovery_job.save_retry,
                    settings.OUTPUT_DIR,
                    manager.recording_id,
                    self.identities,
                    path,
                    self.reconnects,
                )
            url = direct_playlist(retry)
            if meta.get("stream_url") and meta["stream_url"] != url:
                url = None
            async with hls_gap.alongside(
                settings.OUTPUT_DIR, parts, path, url, self.gaps, self.stop, self.deadline
            ):
                code, error = await manager._execute_subprocess(retry, name)
                manager.process = None
                if os.path.isfile(path) and os.path.getsize(path):
                    self.identities[path] = integrity._identity(path)
                    parts.append(path)
                    self.unresolved_stall = error.startswith(YOUTUBE_STALL)
                else:
                    self.empty_retry = True
                    self._protect_partial(path)
                    if error.startswith(YOUTUBE_STALL):
                        self.unresolved_stall = True
            for gap in self.gaps:
                for piece in gap["parts"]:
                    if piece in gap.get("identities", {}):
                        self.identities[piece] = gap["identities"][piece]
            if attempt == len(DELAYS):
                if getattr(manager, "session_platform", None) == "tiktok":
                    return await self._last_exit(
                        error, query_on_failure=True, failed=code != 0 or parts[-1] != path
                    )
                if parts[-1] == path and code == 0:
                    return await self._last_exit(error)
        return "stopped" if self.stop.is_set() or self.expired() else "partial"

    async def _last_exit(self, error, *, query_on_failure=False, failed=False):
        """마지막 수집 이후에는 방송 종료만 확인하고 추가 녹화하지 않는다."""
        if self.stop.is_set() or self.expired():
            return "stopped"
        failed = failed or self.unresolved_stall or bool(_PERMANENT.search(error))
        if failed and not query_on_failure:
            return "partial"
        meta = await self._check(0)
        if self.stop.is_set() or self.expired():
            return "stopped"
        if meta.get("confirmed_end") and broadcast_key(meta) in (None, self.key):
            if failed:
                self.end_reason = "confirmed_end"
                return "partial"
            return "ended"
        if meta.get("status") != "OPEN":
            self.end_reason = "end_unknown"
        return "partial"

    @staticmethod
    def _protect_partial(path):
        if not integrity.protect(settings.OUTPUT_DIR, path, "partial"):
            logger.warning("부분 녹화 보호 상태 갱신 실패: 후처리 금지")

    async def finish(self, manager, cmd, name, code, error):
        parts = [manager.output_path]
        try:
            manager.process = None
            self.identities[parts[0]] = integrity._identity(parts[0])
            self.status = await self._attempts(manager, cmd, name, parts, error)
            for path in parts:
                if path not in self.identities:
                    self.identities[path] = integrity._identity(path)
            if self.status == "stopped":
                self.end_reason = getattr(manager, "stop_reason", None) or (
                    "user_stop" if self.stop.is_set() else "deadline"
                )
            elif self.status == "ended":
                self.end_reason = "confirmed_end"
            elif not self.end_reason:
                self.end_reason = "reconnect_failed"
            if self.unresolved_stall or self.empty_retry or not self._unchanged():
                self.status = "partial"
            manager.output_path = parts[0]
            if (
                len(parts) > 1
                and self.status != "partial"
                and getattr(manager, "recovery", None) is self
            ):
                ended = time.time()
                self.ticket = await asyncio.to_thread(
                    recovery_job.save_handoff,
                    settings.OUTPUT_DIR,
                    manager.recording_id,
                    parts,
                    self.end_reason,
                    ended,
                    self.identities,
                )
                manager = manager.detach_capture(parts, name, ended)
                await manager.notify_detached(name)
            await self._finish(manager, name, code, error, parts)
            if hasattr(manager, "capture_ended_at") and (
                self.status != "partial" or self.ticket.suffix == ".recover"
            ):
                try:
                    self.ticket.with_suffix(".handoff").unlink(missing_ok=True)
                except OSError:
                    logger.warning("완료된 인계 표식 정리 실패")
                if self.status != "partial":
                    self.ticket = None
            hls_gap.finalize(self.gaps, self.status in ("ended", "stopped"))
            if hasattr(self, "retry_marker"):
                try:
                    self.retry_marker.unlink(missing_ok=True)
                except OSError:
                    logger.warning("재접속 표식 정리 실패")
        except (Exception, asyncio.CancelledError):
            self.status = "partial"
            manager.blocked_broadcast = self.key
            for path in dict.fromkeys([*parts, manager.output_path]):
                if path and os.path.isfile(path):
                    self._protect_partial(path)
            hls_gap.finalize(self.gaps, False)
            raise
        finally:
            if hasattr(manager, "capture_ended_at"):
                recording_dashboard.finish_processing(manager, name)
        if self.gaps and self.status == "partial":
            losses = [g["remaining_seconds"] for g in self.gaps]
            total = "미상" if None in losses else f"{sum(losses):.2f}초"
            await send_error_alert(name, "부분 녹화", f"누락 시간 {total}, 원본 보존")

    def _unchanged(self):
        try:
            return all(
                not os.path.islink(p) and integrity._identity(p) == identity
                for p, identity in self.identities.items()
            )
        except integrity.ERRORS:
            return False

    async def _finish(self, manager, name, code, error, parts):
        if len(parts) > 1 and self.status != "partial":
            target = sibling(parts[0], "recovered")
            joined = self._unchanged() and await asyncio.to_thread(
                merge_recovery_parts, parts, target
            )
            if not self._unchanged():
                self.status = "partial"
                if joined:
                    self._protect_partial(target)
            elif joined:
                manager.output_path = target
            else:
                self.status = "partial"
                if (
                    hasattr(manager, "capture_ended_at")
                    and manager.session_platform == "chzzk"
                    and self.key
                    and self.reconnects == len(parts) - 1
                    and not any(
                        g.get("parts")
                        or g.get("duplicates")
                        or g.get("reason") == "overlap"
                        or g.get("missing_seconds") is not None
                        for g in self.gaps
                    )
                ):
                    await self._queue_reset(manager, parts)
                    return
        if self.status == "partial":
            for path in parts:
                self._protect_partial(path)
            manager.blocked_broadcast = self.key
            logger.warning(f"[{name}] 부분 녹화: 원본 {len(parts)}개 보존, 정상 후처리 보류")
            return
        if len(parts) > 1 and not await asyncio.to_thread(
            integrity.finish,
            settings.OUTPUT_DIR,
            parts,
            manager.output_path,
            retain=True,
            expected=self.identities,
        ):
            self.status = "partial"
            for path in parts:
                self._protect_partial(path)
            integrity.protect(settings.OUTPUT_DIR, manager.output_path, "partial")
            return
        evidence = (
            youtube_clock_evidence(error)
            if len(parts) == 1 and manager.session_platform == "youtube"
            else b""
        )
        await manager._handle_completion(code, evidence, name)

    async def _queue_reset(self, manager, parts):
        ticket = await asyncio.to_thread(
            recovery_job.enqueue_recovery,
            settings.OUTPUT_DIR,
            manager.recording_id,
            parts,
            self.end_reason,
            manager.capture_ended_at,
            self.identities,
        )
        self.ticket = ticket
        if not settings.REMUXER_ENABLED:
            await asyncio.to_thread(recovery_job.resume_pending, settings.OUTPUT_DIR)
