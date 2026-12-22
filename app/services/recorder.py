import asyncio
import contextlib
import glob
import inspect
import json
import os
import shlex
import signal
from collections.abc import Callable
from typing import Any

import psutil

from app.commands.filename_generator import safe_text
from app.core.config import settings
from app.core.logger import logger
from app.services import recording_dashboard
from app.services.merger import process_soop_concat
from app.services.webm_converter import (
    convert_webm_to_mp4,
    derive_base_filename,
    should_auto_merge,
)
from app.utils.alert_suppressor import soop_failure_gate
from app.utils.async_tasks import spawn_background_task
from app.utils.event_bus import broadcast_event
from app.utils.process_state import register_process, unregister_process
from app.utils.recovery_parts import youtube_tracks_aligned
from app.utils.soop_dispatcher import await_soop_completion
from app.utils.telegram_bot import send_error_alert, send_telegram_message
from app.utils.youtube_retry import YOUTUBE_STALL
from scripts import media_integrity as integrity
from scripts.soop_browser_worker import DONE_RECORD_PREFIX, build_done_record_path

FLV_MIN_VALID_BYTES = 4096
YOUTUBE_START_SECONDS = 150  # 방송 준비 대기 최대 1회(120초)와 초기 수신 여유
YOUTUBE_STALL_SECONDS = 60
YOUTUBE_POLL_SECONDS = 5


# ── 티켓 C — SOOP 완료 기록 회수 (Redis 완료 통지 유실·앱 재시작 대비) ────────


def _validate_done_record(record: Any, output_dir: str, recording_id: str | None) -> dict | None:
    """완료 기록 구조·소유·경계 검증 — 불충분하면 None(회수 거부).

    recording_id가 지정되면 기록의 ID가 일치해야 하고, parts는 output_dir
    안의 경로여야 한다. 경계 밖이나 다른 요청의 기록은 절대 회수하지 않는다.
    """
    if not isinstance(record, dict):
        return None
    rid, bj_id, parts = record.get("recording_id"), record.get("bj_id"), record.get("parts")
    if not rid or not bj_id or not isinstance(parts, list) or not parts:
        return None
    if not all(isinstance(p, str) and p for p in parts):
        return None
    if recording_id is not None and rid != recording_id:
        return None
    base = os.path.abspath(output_dir)
    if any(not os.path.abspath(p).startswith(base + os.sep) for p in parts):
        return None
    return {"recording_id": rid, "bj_id": bj_id, "parts": list(parts)}


def load_done_record(output_dir: str, recording_id: str) -> dict | None:
    """녹화 ID로 완료 기록을 읽어 검증한다 — 없거나 불충분하면 None."""
    try:
        with open(build_done_record_path(output_dir, recording_id), encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return _validate_done_record(raw, output_dir, recording_id)


def _discard_done_record(output_dir: str, recording_id: str | None) -> None:
    """후처리 성공 후 완료 기록을 정리한다 — 기록이 없으면 조용히 넘어간다."""
    if not recording_id:
        return
    with contextlib.suppress(OSError):
        os.remove(build_done_record_path(output_dir, recording_id))


async def _recover_pending_done_records() -> None:
    """재시작 후 미처리 완료 기록을 스캔해 같은 후처리 경로로 회수한다(티켓 C).

    기록 파일의 위치(스트리머 디렉터리)가 곧 채널 디렉터리다 — 파일명 추측이나
    열려 있는 파트 검색은 하지 않는다. 검증 실패 기록은 판단 없이 보존한다.
    """
    root = os.path.abspath(settings.OUTPUT_DIR)
    pattern = os.path.join(root, "**", f"{DONE_RECORD_PREFIX}*.json")
    for path in glob.glob(pattern, recursive=True):
        record_dir = os.path.dirname(path)
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"SOOP 완료 기록 해석 실패 — 보존({path}): {exc}")
            continue
        record = _validate_done_record(raw, record_dir, None)
        if record is None:
            logger.warning(f"SOOP 완료 기록 검증 실패 — 보존({path})")
            continue
        channel_name = os.path.basename(record_dir)
        manager = RecorderManager.get_instance(record["bj_id"])
        if manager.is_recording and manager.session_recording_id == record["recording_id"]:
            continue
        logger.info(f"[{channel_name}] 재시작 완료 기록 회수 — 파트 {len(record['parts'])}개")
        await manager._handle_soop_parts(
            record["bj_id"],
            channel_name,
            record["parts"],
            recording_id=record["recording_id"],
        )


# 정지 grace(초): 1단계 SIGTERM 후 ffmpeg가 mp4 trailer(moov)를 기록하고
# 정상 마감할 때까지 기다리는 상한. 이 내에 종료하지 않으면 SIGKILL로 마무리한다.
# (2026-10-20 tiktok moov 파손 실증 — SIGKILL-only 정지가 파일 전체를 파손했다)
STOP_GRACE_SECONDS = 8.0

# SOOP 위임 녹화 결과 폴링 간격(초) — Ruling T6-1
SOOP_RESULT_POLL_SECONDS = 15
# 위임 녹화 최대 대기 버퍼(초) — 워커 duration + 여유 (워커 종료 처리 시간 흡수)
SOOP_AWAIT_BUFFER_SECONDS = 300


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


class RecorderManager:
    """
    FFmpeg / Streamlink 서브프로세스를 통합 관리하는 서비스 클래스
    """

    _instances: dict[str, "RecorderManager"] = {}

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

        # 티켓 C — 재시작 전 미처리 SOOP 완료 기록을 같은 처리기 경로로 회수한다.
        # 기동은 실행 루프가 필요하며 운영 호출부(lifespan)는 항상 루프 안이다.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("실행 루프 없는 복구 호출 — 완료 기록 회수 기동 생략")
        else:
            spawn_background_task(_recover_pending_done_records(), name="soop-done-recovery")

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
            if self.process is not None and _is_valid_recording(self.output_path):
                await self._handle_completion(None, b"", name)
        except Exception as exc:
            self._handle_record_error(name, exc)
        finally:
            self.restore_pending = self._restored = False
            await self._finalize_recording(name, token)

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        self.restore_pending = self._restored = False
        self.process: Any = None
        self.recovery = None
        self.blocked_broadcast = None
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
        self.session_channel_name = ""
        self.session_title = ""
        self.session_category = ""
        self.session_record_type = "scheduled"
        # SOOP 위임 녹화 소유 식별(티켓 B1) — 결과 매칭과 정지 대상 특정에 사용
        self.session_recording_id: str | None = None

    def _reset_session_state(self) -> None:
        """세션 관련 상태를 모두 초기화합니다."""
        from app.services.session_manager import SessionManager

        SessionManager.end_session(self.channel_id)

        unregister_process(self.channel_id)
        self.session_started_at = None
        self.session_part = 0
        self.session_title = ""
        self.session_category = ""
        self.output_path = ""
        self.session_recording_id = None

    def try_mark_recording(self) -> bool:
        """녹화 플래그를 await 없이 동기 선점한다(30초 폴러 재진입 레이스 방지)."""
        if self.is_recording:
            return False
        self.is_recording = True
        self.session_owner = object()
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
            owns_recording = True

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
            if owns_recording:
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
            owns_recording = True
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
            if owns_recording:
                await self._finalize_recording(channel_name, token)
            else:
                reset_trace_id(token)

    async def run_delegated_recording(
        self,
        bj_id: str,
        channel_name: str,
        duration_seconds: float,
        record_type: str = "scheduled",
        *,
        flag_pre_acquired: bool = False,
        recording_id: str | None = None,
    ) -> None:
        """브라우저 워커 위임 녹화 러너 — start_record와 동일한 세션 수명을 미러링한다.

        서브프로세스 대신 Redis 결과 큐 폴링으로 완료를 회수한다 (Ruling T6-1):
          플래그 소유 → _notify_start → await_soop_completion(duration+300초 상한)
          → completed: _handle_soop_parts seam 호출
          → error/타임아웃: 에러 알림(send_error_alert)
          → finally: _finalize_recording (recording_stopped 브로드캐스트 + 세션 정리)
        워커 무응답/크래시에도 세션이 영구 유지되지 않는다 (Review Focus #2).
        """
        from app.core.logger import reset_trace_id, set_trace_id

        token = set_trace_id(f"REC-{self.session_platform.upper()}-{channel_name}")
        owns_recording = False

        try:
            if not flag_pre_acquired and not self.try_mark_recording():
                logger.warning(f"[{channel_name}] 이미 녹화 중입니다.")
                return
            owns_recording = True

            self.session_record_type = record_type
            # 녹화 ID(티켓 B1) — 매개변수 우선, 없으면 발행부가 이미 설정한 값을 쓴다
            if recording_id:
                self.session_recording_id = recording_id

            await self._notify_start(channel_name, record_type)
            result = await await_soop_completion(
                bj_id,
                recording_id=self.session_recording_id,
                poll_seconds=SOOP_RESULT_POLL_SECONDS,
                max_wait_seconds=duration_seconds + SOOP_AWAIT_BUFFER_SECONDS,
            )
            if result is None:
                # 티켓 C — 발행 유실 가능성: 완료 기록이 남아 있으면 회수한다
                if await self._recover_soop_parts_from_record(bj_id, channel_name):
                    return
                # 타임아웃 — 워커 크래시/무응답: 세션을 회수해 재트리거를 허용한다
                max_wait = duration_seconds + SOOP_AWAIT_BUFFER_SECONDS
                logger.error(
                    f"[{channel_name}]({bj_id}) 워커 결과 대기 타임아웃({max_wait}초) — 세션 회수."
                )
                # P1: 실패 streak당 첫 알림만 — 30초 폴러의 재트리거마다 스팸 방지
                if soop_failure_gate.should_alert(bj_id):
                    await send_error_alert(
                        channel_name,
                        "SOOP 브라우저 워커 위임 녹화",
                        f"{max_wait}초 내 워커 완료 결과 없음",
                    )
            elif result.get("status") == "completed":
                parts = result.get("parts") or []
                await self._handle_soop_parts(
                    bj_id, channel_name, parts, recording_id=self.session_recording_id
                )
            else:
                reason = str(result.get("reason", "알 수 없는 오류"))
                logger.error(f"[{channel_name}]({bj_id}) 워커 녹화 오류: {reason}")
                # P1: 실패 streak당 첫 알림만 (재시도 자체는 계속 — 사용자 선택 B)
                if soop_failure_gate.should_alert(bj_id):
                    await send_error_alert(channel_name, "SOOP 브라우저 워커 위임 녹화", reason)

        except asyncio.CancelledError:
            logger.info(f"[{channel_name}] 위임 녹화 대기 중 강제 종료(Cancelled) 요청 받음.")
        except Exception as e:
            # 로그는 매번, 알림은 streak당 1회 (P1)
            self._handle_record_error(channel_name, e, alert=soop_failure_gate.should_alert(bj_id))
        finally:
            # 조기 반환 시 플래그/세션은 다른 태스크의 소유물이므로 정리하지 않는다
            if owns_recording:
                await self._finalize_recording(channel_name, token)
            else:
                reset_trace_id(token)

    async def _recover_soop_parts_from_record(self, bj_id: str, channel_name: str) -> bool:
        """대기 시간 초과 시 완료 기록으로 후처리를 회수한다(티켓 C).

        일치하는 기록이 있으면 기존 변환·병합 파이프라인(`_handle_soop_parts`)으로
        넘기고 True를 반환한다 — 오류 알림 대신 정상 후처리가 진행된다. 기록이
        없거나 검증에 실패하면 False(기존 타임아웃 알림 경로 유지).
        """
        if not self.session_recording_id:
            return False
        output_dir = os.path.join(settings.OUTPUT_DIR, safe_text(channel_name))
        record = load_done_record(output_dir, self.session_recording_id)
        if record is None or record["bj_id"] != bj_id:
            return False
        logger.info(
            f"[{channel_name}]({bj_id}) SOOP 완료 기록 회수 — 파트 {len(record['parts'])}개 후처리"
        )
        await self._handle_soop_parts(
            bj_id, channel_name, record["parts"], recording_id=self.session_recording_id
        )
        return True

    async def _handle_soop_parts(
        self, bj_id: str, channel_name: str, parts: list[str], recording_id: str | None = None
    ) -> None:
        """워커 완료 결과 처리 체인 (Ruling T6-1 seam → Task 7 완성 동작).

        WebM→MP4 변환 → 자동 병합 → 완료 텔레그램 연결 (Ruling T7-1):
          - 각 webm 파트를 순서대로 변환 (성공 → 원본 삭제, 실패 → 보존하고 계속)
          - 전 파트 변환 성공 + should_auto_merge("soop") → process_soop_concat 자동
            병합 (Ruling T7-1 수정 — 부분 실패 시 병합 금지). 병합+완료 텔레그램+
            업로드는 기존 merger가 이미 수행한다(L195 패턴).
          - 부분 실패(0 < 성공 < 전체) → 병합 스킵 + 카운트 error_alert.
            webm 잔존 상태로 glob 병합하면 `{base}_part*.*`가 mp4+webm을 모두
            수집해 혼합 코덱 concat(데이터 손실+허위 완료 알림)이 된다.
            성공 mp4는 보관한다(다음 기회에 수동 병합 가능).
          - 잔존 webm 이중 게이트(최종 리뷰 #1): 성공 카운트 게이트는 디스크
            상태를 보지 못한다 — os.remove 실패로 webm이 남아 있으면 병합 직전
            `{base}_part*.webm` glob으로 잡아내 부분 실패와 동일하게 병합 스킵 +
            카운트 error_alert로 우회한다.
          - SOOP_AUTO_MERGE=false → 병합 스킵 + 파트별 보관 안내 텔레그램 1회
          - 전멸(변환 0성공) / 병합 중 예외 → send_error_alert
        세션 종료는 러너 finally의 _finalize_recording이 담당한다.
        """
        logger.info(
            f"[{channel_name}]({bj_id}) SOOP 워커 녹화 완료 — 파트 {len(parts)}개 변환 시작"
        )

        converted: list[str] = []
        owner = self.session_owner
        current_session = self.is_recording and recording_id == self.session_recording_id
        for part in parts:
            # 티켓 C — 이미 변환된 파트(원본 없음+MP4 존재)는 재처리하지 않는다:
            # 재회수 재시도가 기존 결과물을 덮어쓰지 않게 하는 안전망이다.
            done_mp4 = os.path.splitext(part)[0] + ".mp4"
            if integrity.intermediate(settings.OUTPUT_DIR, part, done_mp4) or (
                not os.path.exists(part) and os.path.exists(done_mp4)
            ):
                converted.append(done_mp4)
                continue
            # convert_webm_to_mp4는 내부에서 asyncio.run을 쓰는 동기 함수 —
            # 러너의 실행 중 루프와 충돌하지 않도록 워커 스레드에서 실행한다
            mp4_path = await asyncio.to_thread(convert_webm_to_mp4, part)
            if mp4_path is not None:
                converted.append(mp4_path)

        # 시작 시 회수한 이전 녹화는 같은 채널의 현재 세션과 관리자를 공유한다.
        if (
            current_session
            and owner is self.session_owner
            and recording_id == self.session_recording_id
        ):
            self.dashboard_parts = converted + [
                p for p in parts if os.path.splitext(p)[0] + ".mp4" not in converted
            ]
        if not converted:
            # 0-파트와 변환 전멸은 알림 문구를 나눈다 (Fix Round 3 ③):
            # 파트가 애초에 없으면 "원본 WebM 보존됨"은 허위 단서가 된다.
            # P1: streak당 첫 알림만 — 폴러 재트리거마다 스팸 방지
            if soop_failure_gate.should_alert(bj_id):
                if parts:
                    # 전멸 — 원본 WebM은 보존되어 있다 (Review Focus #3)
                    await send_error_alert(
                        channel_name,
                        "SOOP WebM→MP4 변환",
                        f"변환 성공 0/{len(parts)} — 원본 WebM 보존됨",
                    )
                else:
                    await send_error_alert(
                        channel_name,
                        "SOOP 브라우저 워커 녹화",
                        "녹화된 파트 없음 — 워커에서 스트림 미감지/조기 종료",
                    )
            return

        if len(converted) < len(parts):
            # 부분 실패 — 혼합 glob 병합은 구조적으로 성공 불가능하므로 시도하지
            # 않는다 (Ruling T7-1 수정). 성공 mp4는 보존하고 실패 webm 원본도
            # 그대로 둔다 — 원본은 전부 디스크에 남아 수동 병합이 가능하다.
            failed_count = len(parts) - len(converted)
            if soop_failure_gate.should_alert(bj_id):
                await send_error_alert(
                    channel_name,
                    "SOOP WebM→MP4 변환",
                    f"부분 변환 실패 {failed_count}/{len(parts)} — 자동 병합 스킵, 원본 WebM 보존됨",
                )
            return

        if not should_auto_merge("soop"):
            # 파트별 보관 안내 — 정확히 1회 (완료 알림을 대신하는 유일한 발송)
            # 변환은 성공했으므로 실패 streak 초기화 (P1)
            soop_failure_gate.reset(bj_id)
            # 티켓 C — 검증된 변환 성공이므로 완료 기록을 정리한다
            _discard_done_record(os.path.dirname(parts[0]), recording_id)
            await send_telegram_message(
                f"<b>{channel_name}</b> WebM→MP4 변환 완료 — 자동 병합 비활성화(SOOP_AUTO_MERGE=false).\n"
                f"- 파트 {len(converted)}개를 MP4로 보관합니다"
            )
            return

        # base 파생은 워커가 보고한 원본 파트명으로 — 파일 삭제 여부와 무관하게
        # `{base}_part*.*` glob과 호환된다 (Ruling T7-5)
        output_dir = os.path.dirname(parts[0])
        base_filename = derive_base_filename(parts[0])

        # 잔존 webm 이중 게이트 (최종 리뷰 Important #1): 성공 카운트 게이트는
        # 디스크 상태를 보지 못한다. 변환은 성공했으나 os.remove가 실패해 webm이
        # 남아 있으면 glob 병합이 mp4+webm을 혼합 수집해 혼합 코덱 concat(미정의
        # 동작)이 된다 — 1KB 검증을 통과한 깨진 병합이 보존 webm까지 삭제하고
        # 허위 "병합 완료" 알림을 보내는 분기(RF#3/#6)를 여기서 막는다.
        residual_webm = glob.glob(os.path.join(output_dir, f"{base_filename}_part*.webm"))
        if any(
            not integrity.intermediate(settings.OUTPUT_DIR, p, os.path.splitext(p)[0] + ".mp4")
            for p in residual_webm
        ):
            if soop_failure_gate.should_alert(bj_id):
                await send_error_alert(
                    channel_name,
                    "SOOP WebM→MP4 변환",
                    f"변환 후 WebM 잔존 {len(residual_webm)}/{len(parts)} — "
                    "자동 병합 스킵, 원본 WebM 보존됨",
                )
            return

        try:
            if not await process_soop_concat(output_dir, base_filename, channel_name):
                return
            # 병합까지 성공 — 녹화 성공으로 실패 streak 초기화 (P1)
            soop_failure_gate.reset(bj_id)
            # 티켓 C — 최종 산출물까지 확인됐으므로 완료 기록을 정리한다
            _discard_done_record(output_dir, recording_id)
        except Exception as e:
            logger.error(f"[{channel_name}] SOOP 자동 병합 중 예외: {e}")
            if soop_failure_gate.should_alert(bj_id):
                await send_error_alert(channel_name, "SOOP 자동 병합", str(e))

    async def _finalize_recording(self, channel_name: str, token) -> None:
        from app.core.logger import reset_trace_id

        self.is_recording = False
        self.process = None
        recording_dashboard.remember(self, channel_name)
        self._reset_session_state()
        event = {"id": self.channel_id, "name": channel_name}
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
        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        meta_info = {
            "platform": self.session_platform,
            "name": channel_name,
            "title": self.session_title,
            "record_type": self.session_record_type,
            "output_path": self.output_path,
            "part": self.session_part,
        }
        register_process(self.channel_id, self.process.pid, meta_info)
        if self._stop_requested and self.process.returncode is None:
            await self._kill_process_tree(channel_name)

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
        returncode = self.process.returncode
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
        import re

        sensitive_patterns = re.compile(
            r"(Cookie=.*|Authorization=.*|po_token=\S+.*|visitor_data=\S+.*"
            r"|--soop-stream-password\s+\S+|base_url=\S+.*)"
        )
        masked: list[str] = []
        for i, arg in enumerate(cmd):
            if sensitive_patterns.search(arg):
                # 값 부분(= 다음)을 ***로 치환
                masked.append(re.sub(r"=(.*)$", "=***", arg))
            elif i > 0 and cmd[i - 1] == "--soop-stream-password":
                masked.append("***")
            else:
                masked.append(arg)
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
                or not await asyncio.to_thread(youtube_tracks_aligned, self.output_path)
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

    async def stop_record(self, channel_name: str) -> None:
        from app.core.logger import reset_trace_id, set_trace_id

        # 정지 의도 플래그 — YouTube 재시도 게이트가 SIGKILL(rc=-9) 후에도
        # stderr tail의 우연한 재시도 문구(403 등)로 재시작하지 못하게 막는다
        # (T3 보강 — '_SIGTERM received' 마커는 SIGKILL에서 남지 않음, Task 8 실측).
        self._stop_requested = True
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
            process = self.process
            await self._kill_process_tree(channel_name)
            if self.process is process:
                await self._async_safe_kill(channel_name)
        finally:
            reset_trace_id(token)

    async def _kill_process_tree(self, channel_name: str) -> None:
        process = self.process
        restored = self._restored

        def _graceful_then_force() -> None:
            try:
                parent = process if restored else psutil.Process(process.pid)
                targets = [parent, *parent.children(recursive=True)]
            except psutil.NoSuchProcess:
                return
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
                    with contextlib.suppress(Exception):
                        proc.kill()
            except Exception as e:
                logger.warning(f"[{channel_name}] 프로세스 종료 중 예외: {e}")

        await asyncio.to_thread(_graceful_then_force)

    async def _async_safe_kill(self, channel_name: str) -> None:
        try:
            self.process.kill()
            # psutil.Process 재부착 시 wait()는 동기 — 스레드로 돌려 루프 봉쇄 방지
            if inspect.iscoroutinefunction(self.process.wait):
                await asyncio.wait_for(self.process.wait(), timeout=3.0)
            else:
                await asyncio.wait_for(asyncio.to_thread(self.process.wait), timeout=3.0)
        except Exception:
            pass
        logger.info(f"[{channel_name}] 프로세스 강제 완전 종료 완료.")
