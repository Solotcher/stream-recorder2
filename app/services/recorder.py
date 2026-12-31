import asyncio
import contextlib
import inspect
import os
import shlex
import signal
from collections.abc import Callable
from copy import copy
from typing import Any
from uuid import uuid4

import psutil

from app.core.config import settings
from app.core.logger import logger
from app.services import recording_dashboard
from app.utils.async_tasks import spawn_background_task
from app.utils.event_bus import broadcast_event
from app.utils.process_state import register_process, unregister_process
from app.utils.recovery_parts import youtube_tracks_aligned
from app.utils.telegram_bot import send_error_alert, send_telegram_message
from app.utils.youtube_retry import YOUTUBE_STALL
from scripts import media_integrity as integrity
from scripts import preserved

FLV_MIN_VALID_BYTES = 4096
YOUTUBE_START_SECONDS = 150  # 방송 준비 대기 최대 1회(120초)와 초기 수신 여유
YOUTUBE_STALL_SECONDS = 60
YOUTUBE_POLL_SECONDS = 5


# 정지 grace(초): 1단계 SIGTERM 후 ffmpeg가 mp4 trailer(moov)를 기록하고
# 정상 마감할 때까지 기다리는 상한. 이 내에 종료하지 않으면 SIGKILL로 마무리한다.
# (2026-10-20 tiktok moov 파손 실증 — SIGKILL-only 정지가 파일 전체를 파손했다)
STOP_GRACE_SECONDS = 8.0


def _is_valid_recording(output_path: str) -> bool:
    """녹화 파일이 존재하고 최소 크기(4KB) 이상인지 (모듈 함수, 테스트 패치용)."""
    try:
        return os.path.exists(output_path) and os.path.getsize(output_path) >= FLV_MIN_VALID_BYTES
    except OSError:
        return False


def _discard_failed_output(output_path: str) -> None:
    """무효 녹화 시도의 찌꺼기 파일을 조용히 제거한다."""
    with contextlib.suppress(OSError):
        if os.path.exists(output_path):
            os.remove(output_path)


def _writer_identity(pid, created, output):
    proc = psutil.Process(pid)
    if created is None or proc.create_time() != created or os.path.islink(output):
        return None
    before = integrity._identity(output)[:2]
    for handle in proc.open_files():
        if os.path.normcase(handle.path) != os.path.normcase(os.path.abspath(output)):
            continue
        if (
            handle.fd < 0
            or not os.path.isdir("/proc/self/fd")
            or getattr(handle, "mode", None) not in ("w", "a", "r+", "w+", "a+")
            or integrity._identity(f"/proc/{pid}/fd/{handle.fd}")[:2] != before
        ):
            continue
        if proc.is_running() and integrity._identity(output)[:2] == before:
            return before
    return None


async def _observe_writer(child, output, created):
    """자식이 살아 있을 때 첫 파일의 장치와 inode를 고정한다."""
    if not os.path.isdir("/proc/self/fd"):
        return None
    while child.returncode is None:
        try:
            if os.path.isfile(output):
                identity = await asyncio.to_thread(_writer_identity, child.pid, created, output)
                if identity:
                    return identity
            await asyncio.sleep(0.1)
        except (OSError, psutil.Error):
            return None
    return None


class RecorderManager:
    """
    FFmpeg / Streamlink 서브프로세스를 통합 관리하는 서비스 클래스
    """

    _instances: dict[str, "RecorderManager"] = {}

    @classmethod
    def recording_youtube_video(cls, video_id: str | None) -> bool:
        """채널 핸들과 고유 ID가 달라도 같은 영상의 시작 및 녹화 여부를 확인한다."""
        return bool(video_id) and any(
            manager.is_recording
            and manager.session_platform == "youtube"
            and manager.session_broadcast_id == video_id
            for manager in cls._instances.values()
        )

    @classmethod
    def get_instance(cls, channel_id: str) -> "RecorderManager":
        if channel_id not in cls._instances:
            cls._instances[channel_id] = RecorderManager(channel_id)
        return cls._instances[channel_id]

    @classmethod
    def get_all_instances(cls) -> dict[str, "RecorderManager"]:
        """모든 RecorderManager 인스턴스를 반환한다 (모니터링/디버깅용)."""
        return dict(cls._instances)

    @classmethod
    def restore_active_processes(cls) -> None:
        """서버 재부팅 시 OS에 살아있는 PID를 찾아서 메모리에 다시 부착(Re-attach) 처리"""
        from app.utils.process_state import cleanup_and_get_active_processes

        active_dict = cleanup_and_get_active_processes()

        for ch_id, info in active_dict.items():
            pid = info.get("pid")
            meta = info.get("metadata", {})
            try:
                proc = info["process"] if "process" in info else psutil.Process(pid)
                manager = cls.get_instance(ch_id)
                manager.is_recording = True
                manager.restore_pending = proc is None
                manager._restored = True
                manager.process = proc
                manager.process_created = info.get("created")
                manager.recording_id = meta.get("recording_id") or manager.recording_id
                manager.session_broadcast_id = meta.get("broadcast_id")
                filename = os.path.basename(meta.get("output_path") or "")
                manager.restored_retry = (
                    bool(meta.get("retry"))
                    or filename.startswith("retry-")
                    or preserved.retry_name(filename)
                )
                manager.session_platform = meta.get("platform", "unknown")
                manager.session_channel_name = meta.get("name", ch_id)
                manager.session_title = meta.get("title", "")
                manager.session_record_type = meta.get("record_type", "scheduled")
                manager.output_path = meta.get("output_path", "")
                manager.session_part = meta.get("part", 0)

                if proc is not None:
                    logger.info(f"재부착: [{ch_id}] PID={pid} ({manager.session_channel_name})")
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    continue
                spawn_background_task(manager._watch_restored(info), name=f"restore-{ch_id}")
            except psutil.NoSuchProcess:
                pass

    async def _watch_restored(self, info: dict) -> None:
        """권한 보류를 재확인하고, 원래 녹화 태스크가 없는 재부착 세션을 정리한다."""
        from app.utils.process_state import verified_process

        while self._restored:
            await asyncio.sleep(15)
            try:
                if self.restore_pending:
                    self.process = verified_process(info)
                    self.restore_pending = False
                if self.process is not None and self.process.is_running():
                    continue
            except psutil.AccessDenied:
                continue
            except psutil.NoSuchProcess:
                logger.info(f"[{self.channel_id}] 재부착 프로세스 종료")
            await self._finish_restored()

    async def _finish_restored(self) -> None:
        """재부착이 확인된 녹화만 후처리한다. 재시작 전 종료 코드는 알 수 없다."""
        from app.core.logger import set_trace_id

        name = self.session_channel_name
        token = set_trace_id(f"REC-{self.channel_id}-RESTORED")
        try:
            if self.restored_retry:
                if self.output_path:
                    integrity.protect(settings.OUTPUT_DIR, self.output_path, "partial")
                self.blocked_broadcast = self.session_broadcast_id
            elif self.process is not None and _is_valid_recording(self.output_path):
                await self._handle_completion(None, b"", name)
        except Exception as exc:
            self._handle_record_error(name, exc)
        finally:
            self.restore_pending = self._restored = False
            await self._finalize_recording(name, token)

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self.recording_id = uuid4().hex
        self.restore_pending = self._restored = False
        self.process: Any = None
        self.restored_retry = self.stop_failed = False
        self.process_created = None
        self.stop_reason = None
        self.recovery = None
        self.blocked_broadcast = None
        self.start_generation = 0
        self.pending_start: int | None = None
        self.session_owner = None
        self.is_recording = False
        self.output_path = ""
        # 사용자/와치독 정지 의도 플래그 — stop_record()가 세팅하고 새 세션
        # 선점(try_mark_recording) 시 해제된다. YouTube 재시도 게이트가 이
        # 플래그를 확인해 정지된 녹화의 자동 재시작을 차단한다 (T3 보강).
        self._stop_requested = False

        # 세션(연속 방송 연속성) 관리용 보조 변수
        self.session_started_at = None
        self.session_part = 0
        self.session_platform = ""
        self.session_broadcast_id: str | None = None
        self.session_channel_name = ""
        self.session_title = ""
        self.session_category = ""
        self.session_record_type = "scheduled"

    def _reset_session_state(self) -> None:
        """세션 관련 상태를 모두 초기화합니다."""
        from app.services.session_manager import SessionManager

        SessionManager.end_session(self.channel_id)

        unregister_process(self.channel_id)
        self.requested_resolution = None
        self.dashboard_source = None
        self.session_started_at = None
        self.session_part = 0
        self.session_title = ""
        self.session_category = ""
        self.output_path = ""

    @property
    def capture_state(self) -> str:
        if self.stop_failed:
            return "stop_failed"
        if self._stop_requested:
            return "stopping"
        if self.process is not None:
            return "recording"
        return "reconnecting" if self.recovery and self.output_path else "preparing"

    def try_mark_recording(self) -> bool:
        """녹화 플래그를 await 없이 동기 선점한다(30초 폴러 재진입 레이스 방지)."""
        if self.is_recording:
            return False
        self.is_recording = True
        self.recording_id = uuid4().hex
        self.session_owner = object()
        self.stop_reason = self.process_created = None
        self.stop_failed = self.restored_retry = False
        self.dashboard_sampler = None
        # 새 세션 시작 — 이전 세션의 정지 의도 플래그를 해제한다.
        self._stop_requested = False
        return True

    def release_recording_flag(self) -> None:
        """선점 후 실제 기동에 실패했을 때 플래그를 반납한다."""
        self.is_recording = False

    async def start_record(
        self,
        cmd: list[str],
        output_path: str,
        channel_name: str,
        record_type: str = "scheduled",
        *,
        flag_pre_acquired: bool = False,
    ) -> None:
        from app.core.logger import reset_trace_id, set_trace_id

        new_trace_id = f"REC-{self.session_platform.upper()}-{channel_name}"
        token = set_trace_id(new_trace_id)
        owns_recording = False

        try:
            if not flag_pre_acquired and not self.try_mark_recording():
                logger.warning(f"[{channel_name}] 이미 녹화 중입니다.")
                return
            owns_recording = self.session_owner

            self.output_path = output_path
            self.session_record_type = record_type

            await self._notify_start(channel_name, record_type)
            returncode, stderr_bytes = await self._execute_subprocess(cmd, channel_name)
            if self.recovery and _is_valid_recording(output_path):
                await self.recovery.finish(self, cmd, channel_name, returncode, stderr_bytes)
            else:
                await self._handle_completion(returncode, stderr_bytes, channel_name)

        except asyncio.CancelledError:
            logger.info(f"[{channel_name}] 강제 종료(Cancelled) 요청 받음.")
        except Exception as e:
            self._handle_record_error(channel_name, e)
        finally:
            # 조기 반환 시 플래그/세션은 다른 태스크의 소유물이므로 정리하지 않는다
            if owns_recording is self.session_owner and self.is_recording:
                await self._finalize_recording(channel_name, token)
            else:
                reset_trace_id(token)

    def _handle_record_error(self, channel_name: str, e: Exception, *, alert: bool = True) -> None:
        import traceback

        tb_str = traceback.format_exc()
        logger.error(f"[{channel_name}] 프로세스 실행 중 예외: {e}\n{tb_str}")
        if alert:
            spawn_background_task(
                send_error_alert(channel_name, "레코딩 프로세스(FFmpeg/Streamlink) 루프", str(e))
            )

    async def _record_until_valid(
        self,
        cmds: list[list[str]],
        output_path: str,
        channel_name: str,
        should_continue: Callable[[int, bytes], bool] | None = None,
    ) -> None:
        """후보를 순회: 유효 파일 확보 시 후처리 1회 후 종료. 전 실패 시 에러 로그.

        should_continue: 시도 실패(무효 파일) 후 다음 후보 진행 여부를 판정하는
        선택 게이트. (returncode, stderr_bytes)를 받는다. None(기본)이면 항상
        다음 후보로 진행한다(FLV 플랫폼 시맨틱 100% 보존). False면 순회를
        중단하고 세션을 종료한다 (예: SIGTERM 정지 — Ruling 2).
        """
        recorded = False
        for index, cmd in enumerate(cmds, start=1):
            if self._stop_requested:
                break
            returncode, stderr_bytes = await self._execute_subprocess(cmd, channel_name)
            if stderr_bytes.startswith(YOUTUBE_STALL) and not _is_valid_recording(output_path):
                if not integrity.protect(settings.OUTPUT_DIR, output_path, "partial"):
                    logger.warning("[%s] 정체 파일 부분 보호 갱신 실패", channel_name)
                if self.recovery:
                    self.recovery.status = "partial"
                    self.blocked_broadcast = self.recovery.key
                return
            if _is_valid_recording(output_path):
                recorded = True
                if self.recovery:
                    await self.recovery.finish(self, cmd, channel_name, returncode, stderr_bytes)
                else:
                    await self._handle_completion(returncode, stderr_bytes, channel_name)
                break
            if should_continue is not None and not should_continue(returncode, stderr_bytes):
                # 게이트 중단: 재시도 불가 오류 — 세션을 종료하고 찌꺼기만 정리
                logger.info(
                    f"[{channel_name}] 후보 {index}/{len(cmds)} 실패(rc={returncode}). "
                    "재시도 게이트가 중단을 판정. 세션을 종료한다."
                )
                _discard_failed_output(output_path)
                break
            logger.warning(
                f"[{channel_name}] 후보 {index}/{len(cmds)} 무효(rc={returncode}). 다음 후보로 재시도."
            )
            _discard_failed_output(output_path)
        if not recorded:
            logger.error(f"[{channel_name}] 모든 CDN 후보 실패. 녹화 파일을 생성하지 못했습니다.")

    async def start_record_with_fallback(
        self,
        cmds: list[list[str]],
        output_path: str,
        channel_name: str,
        record_type: str = "scheduled",
        *,
        flag_pre_acquired: bool = False,
        should_continue: Callable[[int, bytes], bool] | None = None,
    ) -> None:
        """후보를 순회하며 녹화한다 (FLV 후보/YouTube 멀티어템프트 공용 러너).

        should_continue: 시도 실패 후 진행 여부를 판정하는 선택 게이트.
        None(기본)이면 후보 전부를 순회한다(FLV 시맨틱 보존).
        """
        from app.core.logger import reset_trace_id, set_trace_id

        token = set_trace_id(f"REC-{self.session_platform.upper()}-{channel_name}")
        owns_recording = False
        try:
            if not flag_pre_acquired and not self.try_mark_recording():
                logger.warning(f"[{channel_name}] 이미 녹화 중입니다.")
                return
            owns_recording = self.session_owner
            self.output_path = output_path
            self.session_record_type = record_type

            await self._notify_start(channel_name, record_type)
            await self._record_until_valid(
                cmds, output_path, channel_name, should_continue=should_continue
            )
        except asyncio.CancelledError:
            logger.info(f"[{channel_name}] 강제 종료(Cancelled) 요청 받음.")
        except Exception as e:
            self._handle_record_error(channel_name, e)
        finally:
            if owns_recording is self.session_owner and self.is_recording:
                await self._finalize_recording(channel_name, token)
            else:
                reset_trace_id(token)

    def detach_capture(self, parts, name, ended):
        """수집이 끝난 회차의 후처리용 사본을 반환한다."""
        result = copy(self)
        result.dashboard_parts = tuple(parts)
        result.capture_ended_at = ended
        recording_dashboard.begin_processing(result, name)
        self.blocked_broadcast = self.recovery.key
        self._reset_session_state()
        self.recovery = self.process = self.session_owner = self.dashboard_sampler = None
        self.is_recording = False
        return result

    async def notify_detached(self, name):
        await broadcast_event(
            "recording_stopped",
            {
                "id": self.channel_id,
                "name": name,
                "recording_id": self.recording_id,
                "ended_at": self.capture_ended_at,
                "status": "recovering",
            },
        )

    async def _finalize_recording(self, channel_name: str, token) -> None:
        from app.core.logger import reset_trace_id

        self.is_recording = False
        self.process = None
        recording_dashboard.remember(self, channel_name)
        self._reset_session_state()
        event = {"id": self.channel_id, "name": channel_name, "recording_id": self.recording_id}
        if self.recovery:
            event["status"] = (
                "failed" if self.recovery.status == "recording" else self.recovery.status
            )
            self.recovery = None
        await broadcast_event("recording_stopped", event)
        reset_trace_id(token)

    async def _notify_start(self, channel_name: str, record_type: str) -> None:
        """녹화 시작 알림 및 이벤트 브로드캐스트를 전송한다."""
        logger.info(f"[{channel_name}] 녹화 프로세스 시작")
        await send_telegram_message(f"<b>{channel_name}</b> 채널 라이브 감지. 녹화를 시작합니다.")
        await broadcast_event(
            "recording_started",
            {
                "id": self.channel_id,
                "recording_id": self.recording_id,
                "platform": self.session_platform,
                "name": channel_name,
                "record_type": record_type,
            },
        )

    async def _execute_subprocess(self, cmd: list[str], channel_name: str) -> tuple[int, bytes]:
        """서브프로세스를 실행하고 (returncode, stderr_bytes)를 반환한다."""
        logger.info(
            f"[{channel_name}] CMD: "
            f"{' '.join(shlex.quote(x) for x in self._mask_sensitive_args(cmd))}"
        )

        if self._stop_requested:
            return -1, b""
        if self.output_path and not integrity.protect(
            settings.OUTPUT_DIR, self.output_path, "recording"
        ):
            raise RuntimeError("녹화 경로 보호 실패")
        owner, rid, output = self.session_owner, self.recording_id, self.output_path
        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        child = self.process
        self.process_created = None
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            self.process_created = psutil.Process(self.process.pid).create_time()
        meta_info = {
            "recording_id": self.recording_id,
            "broadcast_id": self.session_broadcast_id,
            "retry": bool(self.recovery and self.recovery.reconnects),
            "platform": self.session_platform,
            "name": channel_name,
            "title": self.session_title,
            "record_type": self.session_record_type,
            "output_path": self.output_path,
            "part": self.session_part,
        }
        registered = register_process(self.channel_id, self.process.pid, meta_info)
        if self.process_created is None:
            self.process_created = registered
        if self._stop_requested and self.process.returncode is None:
            await self._stop_current(channel_name)

        observe = (
            asyncio.create_task(_observe_writer(child, output, self.process_created))
            if output and str(output).lower().endswith(".ts") and output in cmd
            else None
        )
        try:
            if self.session_platform == "youtube" and self.output_path:
                stderr_bytes = await self._youtube_output(channel_name)
            else:
                _, stderr_bytes = await self.process.communicate()
        except asyncio.CancelledError:
            if self.process.returncode is None:
                await self._kill_process_tree(channel_name)
                await self.process.wait()
            raise
        finally:
            observed = None
            if observe:
                if not observe.done():
                    observe.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    observed = await observe
            if (
                self.process is child
                and self.session_owner is owner
                and rid == self.recording_id
                and output
                and observe
                and output in cmd
                and os.path.isfile(output)
            ):
                try:
                    if not observed:
                        # 기존 정상 완료 경로는 유지하되 핸들 검증 없는 보호 복사 증명은 발급하지 않는다.
                        from app.utils.process_state import _recording_command

                        if not _recording_command(cmd, output) or (
                            os.path.isdir("/proc/self/fd") and child.returncode != 0
                        ):
                            raise ValueError("writer_changed")
                        logger.warning("회차=%s 쓰기 핸들 검증 불가: 보호 복사 보류", rid)
                    else:
                        preserved.close_writer(
                            settings.OUTPUT_DIR,
                            rid,
                            output,
                            child.pid,
                            self.process_created,
                            child.returncode,
                            observed=observed,
                        )
                except ValueError:
                    integrity.protect(settings.OUTPUT_DIR, output, "partial")
                    raise
                except integrity.ERRORS as exc:
                    logger.warning("회차=%s 종료 근거 저장 실패: %s", rid, type(exc).__name__)
        returncode = child.returncode
        logger.info(f"[{channel_name}] 프로세스 종료. Return Code: {returncode}")
        return returncode, stderr_bytes

    async def _youtube_output(self, name):
        """출력 증가가 멈추면 해당 프로세스만 종료하고 기존 세션 복구로 넘긴다."""
        process = self.process
        done = asyncio.create_task(process.communicate())
        clock = asyncio.get_running_loop().time
        deadline = clock() + YOUTUBE_START_SECONDS
        size = 0
        try:
            while not done.done():
                await asyncio.wait({done}, timeout=YOUTUBE_POLL_SECONDS)
                if done.done() or self._stop_requested or process is not self.process:
                    break
                try:
                    current = os.path.getsize(self.output_path)
                except OSError:
                    current = 0
                if current > size:
                    size, deadline = current, clock() + YOUTUBE_STALL_SECONDS
                elif clock() >= deadline and process.returncode is None:
                    logger.warning("[%s] YouTube 저장 정체: 수집 종료", name)
                    await self._kill_process_tree(name)
                    return YOUTUBE_STALL + (await done)[1]
            return (await done)[1]
        finally:
            done.cancel()
            await asyncio.gather(done, return_exceptions=True)

    @staticmethod
    def _mask_sensitive_args(cmd: list[str]) -> list[str]:
        """CMD 로깅용 민감값 마스킹 (보안 검수 H-2, 2026-10-21).

        쿠키·OAuth 토큰·방송 비밀번호·PO 토큰이 커맨드라인 인자로 조립되므로
        로그에 남기기 전에 값 부분을 ***로 치환한다. 실측: 마스킹 전
        data/app.log*에서 Cookie= 포함 14건 유출 확인.
        """
        from app.core.logger import redact

        masked = []
        hide = False
        for arg in cmd:
            masked.append("***" if hide else redact(arg))
            hide = arg.lower() in {
                "--proxy",
                "-http_proxy",
                "--cookies",
                "--cookie",
                "--username",
                "--password",
                "--api-key",
                "--token",
                "-headers",
                "--add-header",
            }
        return masked

    async def _handle_completion(
        self, returncode: int | None, stderr_bytes: bytes, channel_name: str
    ) -> None:
        """프로세스 종료 후 상태 로깅 및 후처리를 디스패치한다."""
        if (
            self.session_platform == "youtube"
            and self.output_path
            and (
                stderr_bytes.startswith(YOUTUBE_STALL)
                or not await asyncio.to_thread(
                    youtube_tracks_aligned, self.output_path, stderr_bytes
                )
            )
        ):
            if self.recovery:
                self.recovery.status = "partial"
                self.blocked_broadcast = self.recovery.key
            if not integrity.protect(settings.OUTPUT_DIR, self.output_path, "partial"):
                logger.warning("YouTube 부분 녹화 보호 상태 갱신 실패")
            logger.warning("YouTube 수신 정체 또는 트랙 시간축 미확인: 원본 보존, 후처리 중단")
            return
        if returncode != 0 and stderr_bytes:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")[-1000:]
            logger.warning(f"[{channel_name}] 프로세스 stderr: {stderr_text}")

        from app.services.post_processing import dispatch_post_processing

        if self.output_path and os.path.isfile(self.output_path):
            try:
                self.dashboard_source = (self.output_path, integrity._identity(self.output_path))
            except integrity.ERRORS as exc:
                logger.debug("녹화 파일 식별 실패: %s", type(exc).__name__)
            if not integrity.protect(settings.OUTPUT_DIR, self.output_path, "pending"):
                logger.warning("보호 상태 유지: 자동 후처리 보류")
                return
            if not self._restored:
                spawn_background_task(
                    dispatch_post_processing(
                        self.output_path, channel_name, self.session_platform, self.session_part
                    )
                )
                return
        await dispatch_post_processing(
            output_path=self.output_path,
            channel_name=channel_name,
            platform=self.session_platform,
            session_part=self.session_part,
        )

    async def stop_record(self, channel_name: str, *, reason="user_stop") -> None:
        from app.core.logger import reset_trace_id, set_trace_id

        # 정지 의도 플래그 — YouTube 재시도 게이트가 SIGKILL(rc=-9) 후에도
        # stderr tail의 우연한 재시도 문구(403 등)로 재시작하지 못하게 막는다
        # (T3 보강 — '_SIGTERM received' 마커는 SIGKILL에서 남지 않음, Task 8 실측).
        self.stop_reason = self.stop_reason or reason
        self.stop_failed = False
        self._stop_requested = True
        if self.session_broadcast_id:
            self.blocked_broadcast = self.session_broadcast_id
        if self.recovery:
            self.recovery.stop.set()
            self.blocked_broadcast = self.recovery.key

        new_trace_id = f"REC-{self.session_platform.upper()}-{channel_name}-STOP"
        token = set_trace_id(new_trace_id)

        try:
            if not self.is_recording or not self.process:
                logger.warning(f"[{channel_name}] 녹화 중이 아닙니다.")
                return

            logger.info(f"[{channel_name}] 녹화 프로세스 트리를 강제 종료합니다.")
            await self._stop_current(channel_name)
        finally:
            reset_trace_id(token)

    async def _stop_current(self, channel_name: str) -> None:
        """종료 확인 실패는 요청 당시 회차와 프로세스에만 반영한다."""
        process, rid = self.process, self.recording_id
        stopped = await self._kill_process_tree(channel_name)
        if stopped and self.process is process and self.recording_id == rid:
            stopped = await self._async_safe_kill(channel_name)
        if self.process is process and self.recording_id == rid and self.is_recording:
            self.stop_failed = not stopped

    async def _kill_process_tree(self, channel_name: str) -> bool:
        process = self.process
        restored = self._restored
        created, output = self.process_created, self.output_path

        def _graceful_then_force() -> bool:
            try:
                parent = process if restored else psutil.Process(process.pid)
                if (
                    created is None
                    or parent.create_time() != created
                    or not output
                    or output not in parent.cmdline()
                    or not parent.is_running()
                ):
                    logger.warning("프로세스 신원 불일치: 종료 신호 보류")
                    return False
                targets = [parent, *parent.children(recursive=True)]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                return False
            # 1단계: SIGTERM — ffmpeg가 mp4 trailer(moov)를 기록하고
            # 정상 마감할 기회를 준다 (2026-10-20 tiktok moov 파손 대책).
            for proc in targets:
                with contextlib.suppress(Exception):
                    proc.send_signal(signal.SIGTERM)
            try:
                # 2단계: grace 내 종료하지 않은 잔존만 SIGKILL —
                # 세션은 반드시 종료돼야 한다 (기존 동작 보존).
                _, alive = psutil.wait_procs(targets, timeout=STOP_GRACE_SECONDS)
                for proc in alive:
                    with contextlib.suppress(psutil.NoSuchProcess):
                        proc.kill()
                if alive:
                    _, remaining = psutil.wait_procs(alive, timeout=3)
                    return not remaining
            except Exception as e:
                logger.warning(f"[{channel_name}] 프로세스 종료 중 예외: {e}")
                return False

            return True

        return await asyncio.to_thread(_graceful_then_force)

    async def _async_safe_kill(self, channel_name: str) -> bool:
        try:
            # 강제 종료는 신원을 확인한 psutil 객체에서만 수행한다.
            # psutil.Process 재부착 시 wait()는 동기 — 스레드로 돌려 루프 봉쇄 방지
            if inspect.iscoroutinefunction(self.process.wait):
                await asyncio.wait_for(self.process.wait(), timeout=3.0)
            else:
                await asyncio.wait_for(asyncio.to_thread(self.process.wait), timeout=3.0)
        except Exception as exc:
            logger.warning("종료 확인 보류: %s", type(exc).__name__)
            return False
        logger.info(f"[{channel_name}] 프로세스 강제 완전 종료 완료.")
        return True
