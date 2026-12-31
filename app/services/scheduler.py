import asyncio
import os
import time
from collections.abc import Callable
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.commands.ffmpeg_flv_builder import FfmpegFlvBuilder
from app.commands.filename_generator import (
    build_output_path,
    generate_filename,
    resolve_display_quality,
    safe_text,
)
from app.commands.streamlink_builder import StreamlinkCommandBuilder
from app.commands.ytdlp_builder import YtdlpCommandBuilder
from app.core.config import settings
from app.core.logger import logger

# Extractors
from app.extractors.base_extractor import ProbeError
from app.extractors.chzzk import ChzzkExtractor
from app.extractors.kick import KickExtractor
from app.extractors.tiktok import TikTokExtractor
from app.extractors.twitch import TwitchExtractor
from app.extractors.youtube import YouTubeExtractor
from app.services.direct_recovery import DirectRecovery, broadcast_key, sibling
from app.services.recorder import RecorderManager
from app.services.session_manager import SessionManager
from app.services.storage_manager import StorageManager
from app.services.uploader import upload_file
from app.utils.async_tasks import spawn_background_task
from app.utils.channel_db import get_all_channels
from app.utils.cookie_manager import get_platform_cookies
from app.utils.safe_id import external_channel_id
from app.utils.safe_stream_args import assert_safe_resolution, assert_safe_stream_url
from app.utils.youtube_retry import should_retry_yt_dlp_failure

EXTRACTOR_MAP = {
    "chzzk": ChzzkExtractor,
    "twitch": TwitchExtractor,
    "youtube": YouTubeExtractor,
    "tiktok": TikTokExtractor,
    "kick": KickExtractor,
}

# 플랫폼 → 커맨드 빌더 매핑
YTDLP_PLATFORMS = {"youtube", "tiktok"}
FLV_PLATFORMS = frozenset({"tiktok"})

# 글로벌 스케줄러 인스턴스
scheduler = AsyncIOScheduler()
_shutdown_event = asyncio.Event()  # 종료 시그널 플래그
_SWEEP_SECONDS = 60


def init_scheduler() -> None:
    global _shutdown_event
    _shutdown_event.clear()

    if not scheduler.running:
        _next_scheduled_check.clear()
        _probe_after.clear()
        scheduler.start()
        logger.info("APScheduler 백그라운드 모니터링 모듈이 시작되었습니다.")

        scheduler.add_job(
            check_all_channels,
            trigger=IntervalTrigger(seconds=30),
            id="main_channel_monitor",
            name="Periodic Channel Live Status Check",
            replace_existing=True,
        )

        # 앱 내 예약녹화: 60초 스윕이 채널별 주기에 맞춰 라이브 체크 후 수동 경로로 트리거
        scheduler.add_job(
            _scheduled_check_sweep,
            trigger=IntervalTrigger(seconds=_SWEEP_SECONDS),
            id="scheduled_check_sweep",
            name="In-App Scheduled Recording Check",
            replace_existing=True,
        )

        # B4: 디스크 자동 정리 (기본 24시간 간격)
        scheduler.add_job(
            _scheduled_disk_cleanup,
            trigger=IntervalTrigger(minutes=settings.STORAGE_AUTO_CLEANUP_INTERVAL_MINUTES),
            id="disk_cleanup",
            name="Periodic Disk Cleanup",
            replace_existing=True,
        )

        scheduler.add_job(
            run_scheduled_backup,
            trigger=IntervalTrigger(days=7),
            id="data_backup",
            name="Weekly Data Backup",
            replace_existing=True,
        )


def _backup_paths() -> tuple[str, str]:
    data_dir = os.path.normpath(settings.DATA_DIR)
    return data_dir, os.path.join(os.path.dirname(data_dir), "backups")


async def run_scheduled_backup() -> None:
    """주 1회 data/ 백업 + 원격 보관 — 실패가 스케줄러 잡을 죽이지 않는다."""
    from scripts.backup_data import run_backup

    data_dir, backup_dir = _backup_paths()
    try:
        archive = await asyncio.to_thread(run_backup, data_dir, backup_dir, 20)
    except Exception as exc:
        logger.error(f"[Scheduler] 백업 실패: {exc}")
        return
    logger.info(f"[Scheduler] 백업 완료: {archive}")
    try:
        spawn_background_task(upload_file(archive, "backup"), name="backup-upload")
    except Exception as exc:
        logger.warning(f"[Scheduler] 백업 원격 보관 실패(무시): {exc}")


async def _scheduled_disk_cleanup() -> None:
    """주기적 디스크 자동 정리 (APScheduler 태스크)"""
    import asyncio

    from app.services.storage_manager import StorageManager

    # os.walk+대량 삭제는 수십 초 걸릴 수 있다 — 루프 봉쇄 방지(검수 I4)
    result = await asyncio.to_thread(
        StorageManager.auto_cleanup_if_needed,
        threshold=settings.STORAGE_CLEANUP_THRESHOLD,
        retention_days=settings.STORAGE_RETENTION_DAYS,
    )
    if result.get("triggered"):
        logger.info(
            f"[Scheduler] 디스크 자동 정리 실행: {result.get('deleted_count', 0)}개 파일, "
            f"{result.get('freed_mb', 0)}MB 확보"
        )
    else:
        logger.debug(f"[Scheduler] 디스크 정리 불필요 (현재 {result.get('percent_used', 0):.1f}%)")


def shutdown_scheduler() -> None:
    global _shutdown_event
    _shutdown_event.set()

    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("APScheduler가 안전하게 종료되었습니다.")


# YouTube 재시도 판정에 전달할 stderr 꼬리 길이(문자) — yt-dlp 오류는 꼬리에 남는다
_YOUTUBE_RETRY_STDERR_TAIL_CHARS = 4000


def _youtube_retry_gate(returncode: int, stderr_bytes: bytes) -> bool:
    """YouTube 멀티어템프트 재시도 게이트 (Ruling 1).

    stderr 꼬리를 디코드해 should_retry_yt_dlp_failure로 판정한다.
    403/포맷/세그먼트 오류면 True(다음 시도), 그 외는 False(순회 중단) —
    SIGTERM 정지를 재시도로 판정하면 안 된다 (Ruling 2).
    """
    tail = stderr_bytes.decode("utf-8", errors="replace")[-_YOUTUBE_RETRY_STDERR_TAIL_CHARS:]
    return should_retry_yt_dlp_failure(tail)


def _make_youtube_retry_gate(recorder: Any) -> Callable[[int, bytes], bool]:
    """정지 의도 클로저가 우선하는 게이트 래퍼 (T3 보강 — Fix Round 1).

    Task 8 실측 확정: duration watchdog의 psutil kill은 SIGKILL(rc=-9)이라
    '_SIGTERM received' 마커가 stderr에 남지 않는다. 마커 없는 kill에서 stderr
    꼬리에 우연히 재시도 가능 문구(403 등)가 남으면 사용자 정지가 자동
    재시작될 수 있다(T3 예견 엣지). stop_record()가 세팅하는
    recorder._stop_requested 플래그를 먼저 확인해 정지된 세션의 재시도를
    차단하고, 플래그가 없으면 기존 _youtube_retry_gate 판정을 그대로 쓴다.
    """

    def gate(returncode: int, stderr_bytes: bytes) -> bool:
        if getattr(recorder, "_stop_requested", False):
            logger.info("YouTube 재시도 게이트: 정지 요청 플래그 감지 — 재시도 금지")
            return False
        return _youtube_retry_gate(returncode, stderr_bytes)

    return gate


async def trigger_recording(
    ch_id: str,
    platform: str,
    ch_name: str,
    extractor: Any,
    recorder: Any,
    meta: dict,
    record_type: str = "scheduled",
    resolution: str = "best",
    duration_seconds: int | None = None,
    *,
    user_requested: bool = False,
) -> bool:
    # 티켓 ①(디스크 게이트): 플래그·세션 선점 전에 차단 — 차단 시 상태가 남지
    # 않아 누수가 없고, 회복 후 다음 트리거가 정상 시작된다.
    if not StorageManager.check_disk_before_recording(channel_name=ch_name):
        return False

    # 세션 생성 전에 플래그를 먼저 선점해 30초 폴러의 중복 트리거를 원천 차단한다.
    key = broadcast_key(meta)
    if platform == "youtube" and RecorderManager.recording_youtube_video(key):
        return False
    if (
        not user_requested
        and record_type == "scheduled"
        and key
        and recorder.blocked_broadcast == key
    ):
        return False
    if not recorder.try_mark_recording():
        logger.info(f"[{ch_name}] 녹화 플래그 선점됨. 중복 트리거 스킵.")
        return False

    session = SessionManager.start_session(
        channel_id=ch_id,
        platform=platform,
        channel_name=ch_name,
        meta=meta,
        record_type=record_type,
    )
    recorder.session_started_at = session.started_at
    recorder.requested_resolution = resolution
    recorder.session_part = session.part
    recorder.session_platform = session.platform
    recorder.session_broadcast_id = key
    recorder.session_channel_name = session.channel_name
    recorder.session_title = session.title
    recorder.session_category = session.category
    recorder.session_record_type = record_type

    owner = recorder.session_owner
    cmd_output = None
    try:
        cmd_output = await _build_recording_cmd(
            platform,
            ch_id,
            ch_name,
            meta,
            resolution,
            extractor,
            recorder,
            duration_seconds=duration_seconds,
        )
        if recorder.session_owner is not owner:
            return False
        if recorder._stop_requested is True:
            cmd_output = None
            recorder.blocked_broadcast = key
    finally:
        if not cmd_output and recorder.session_owner is owner:
            recorder.release_recording_flag()
            SessionManager.end_session(ch_id)
    if not cmd_output:
        return False
    cmds, output_path = cmd_output
    if os.path.lexists(output_path):
        new_path = sibling(output_path, "recording")
        cmds = [[new_path if a == output_path else a for a in cmd] for cmd in cmds]
        output_path = new_path
    if key:
        refresh = extractor.get_metadata
        if hasattr(type(extractor), "recovery_metadata"):
            refresh = extractor.recovery_metadata
        recorder.recovery = DirectRecovery(key, refresh, duration_seconds)
        if platform == "tiktok" and hasattr(type(extractor), "get_flv_stream_urls"):
            recorder.recovery.refresh_urls = extractor.get_flv_stream_urls
    # FLV 플랫폼은 후보 수와 무관하게 폴백 러너: 단일 후보도 4KB 검증·찌꺼기 정리를 받는다.
    if platform in FLV_PLATFORMS:
        spawn_background_task(
            recorder.start_record_with_fallback(
                cmds, output_path, safe_text(ch_name), record_type, flag_pre_acquired=True
            )
        )
    elif platform == "youtube":
        # YouTube: 폴백 러너 + 403/포맷 오류 재시도 게이트 (단일 시도도 동일 경로).
        # 정지 의도 클로저(_stop_requested)가 stderr 판정보다 우선한다 (T3 보강).
        spawn_background_task(
            recorder.start_record_with_fallback(
                cmds,
                output_path,
                safe_text(ch_name),
                record_type,
                flag_pre_acquired=True,
                should_continue=_make_youtube_retry_gate(recorder),
            )
        )
    else:
        spawn_background_task(
            recorder.start_record(
                cmds[0], output_path, safe_text(ch_name), record_type, flag_pre_acquired=True
            )
        )
    # TikTok은 ffmpeg -t가 먼저 끝내고 와치독은 no-op — 의도된 벨트&서스펜더스
    if duration_seconds:
        spawn_background_task(
            _duration_watchdog(
                recorder, safe_text(ch_name), duration_seconds, recorder.session_owner
            )
        )
    return True


async def _build_recording_cmd(
    platform: str,
    ch_id: str,
    ch_name: str,
    meta: dict,
    resolution: str,
    extractor: Any,
    recorder: Any,
    duration_seconds: int | None = None,
) -> tuple[list[list[str]], str] | None:
    resolution = assert_safe_resolution(resolution)
    stream_url = assert_safe_stream_url(meta.get("stream_url", ""))
    display_quality = await resolve_display_quality(
        resolution, stream_url, extractor.get_streamlink_args(), platform, ch_name
    )
    builder = (
        YtdlpCommandBuilder(platform, external_channel_id(platform, ch_id))
        if platform in YTDLP_PLATFORMS
        else StreamlinkCommandBuilder()
    )
    extension = builder.get_output_extension()

    filename = generate_filename(
        started_at=recorder.session_started_at,
        channel_name=ch_name,
        title=meta.get("title", ""),
        display_quality=display_quality,
        platform=platform,
        extension=extension,
        session_part=recorder.session_part,
    )
    output_path = build_output_path(ch_name, filename)

    if platform in FLV_PLATFORMS:
        flv_urls = await extractor.get_flv_stream_urls()
        if flv_urls:
            flv_builder = FfmpegFlvBuilder(duration_seconds=duration_seconds)
            candidates = [
                flv_builder.build_command(url, output_path, resolution) for url in flv_urls
            ]
            logger.info(f"[{ch_name}] FLV 직접 수집 후보 {len(candidates)}건")
            return candidates, output_path
        logger.info(f"[{ch_name}] FLV 후보 없음 - yt-dlp 경로로 강등")

    extra_args = extractor.get_streamlink_args()
    if platform == "youtube":
        # YouTube: 403/포맷 오류 회복용 멀티어템프트(최대 3회) 목록으로 조립한다.
        # 시도 1은 기존 build_command 결과와 동일하다 (kill-safe muxed-first 보존).
        attempts = builder.build_command_attempts(
            stream_url=stream_url,
            output_path=output_path,
            resolution=resolution,
            extra_args=extra_args,
        )
        return [attempt["cmd"] for attempt in attempts], output_path
    cmd = builder.build_command(
        stream_url=stream_url,
        output_path=output_path,
        resolution=resolution,
        extra_args=extra_args,
    )
    return [cmd], output_path


async def _duration_watchdog(recorder: Any, channel_name: str, seconds: int, owner=None) -> None:
    """설정 시간 도달 시 녹화를 자동 종료한다. 이미 종료됐으면 no-op (이중 종료 방지)."""
    await asyncio.sleep(seconds)
    if owner is not None and recorder.session_owner is not owner:
        return
    if recorder.is_recording:
        logger.info(f"[{channel_name}] 설정 시간({seconds}초) 도달. 녹화 자동 종료.")
        await recorder.stop_record(channel_name, reason="deadline")


_next_scheduled_check: dict[str, tuple[int, float]] = {}
_probe_after: dict[str, float] = {}
# 채널별 마지막 예약 체크 결과 — 대시보드 가시화용(C-7).
# {"checked_at": ISO시각, "result": offline|live|recording|error, "detail": str}
_scheduled_check_state: dict[str, dict] = {}


def scheduled_check_state() -> dict[str, dict]:
    """예약 체크 결과 상태의 읽기 전용 뷰 (API 노출용)."""
    return dict(_scheduled_check_state)


def _record_scheduled_result(ch_id: str, result: str, detail: str = "") -> None:
    from datetime import datetime

    _scheduled_check_state[ch_id] = {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "result": result,
        "detail": detail[:120],
    }


async def _probe_channel(platform: str, ch_id: str, extractor: Any) -> tuple[bool, dict | None]:
    """치지직 배경 조회만 채널별로 제한하고 같은 응답을 기동에 재사용한다."""
    if platform != "chzzk":
        return await extractor.is_live(), None
    if time.monotonic() < _probe_after.get(ch_id, 0):
        raise ProbeError("요청 제한")
    _probe_after.pop(ch_id, None)
    try:
        meta = await extractor.probe_live()
    except ProbeError as exc:
        if exc.retry_after:
            _probe_after[ch_id] = time.monotonic() + exc.retry_after
        raise
    return meta["status"] == "OPEN", meta


async def _monitor_probe(platform: str, ch_id: str, extractor: Any, recorder: RecorderManager):
    """사용자 명령과 겹친 감시 결과는 버리고 다음 주기에 새로 확인한다."""
    if recorder.pending_start is not None:
        return None
    generation = recorder.start_generation
    live, meta = await _probe_channel(platform, ch_id, extractor)
    if generation != recorder.start_generation:
        return None
    if live and not recorder.is_recording and meta is None:
        meta = await extractor.get_metadata()
        if generation != recorder.start_generation:
            return None
    return live, meta


async def _run_scheduled_check(ch: dict) -> None:
    """예약 채널 1건: 라이브면 duration 제한 녹화를 수동 트리거와 동일 경로로 시작한다."""
    from app.core.logger import reset_trace_id, set_trace_id
    from app.utils.cookie_manager import get_platform_cookies

    platform = ch.get("platform", "unknown")
    ch_id = ch.get("id", "unknown")
    ch_name = ch.get("name", ch_id)
    token = set_trace_id(f"SCH-SCHEDULED-{safe_text(ch_name)}")
    try:
        extractor_class = EXTRACTOR_MAP.get(platform)
        if not extractor_class:
            _record_scheduled_result(ch_id, "error", f"unsupported platform: {platform}")
            return
        extractor = extractor_class(
            channel_id=external_channel_id(platform, ch_id), cookies=get_platform_cookies(platform)
        )
        recorder = RecorderManager.get_instance(ch_id)
        result = await _monitor_probe(platform, ch_id, extractor, recorder)
        if result is None:
            return
        is_live, meta = result
        if not is_live:
            _record_scheduled_result(ch_id, "offline")
            return
        if recorder.is_recording:
            _record_scheduled_result(ch_id, "recording")
            return
        started = await trigger_recording(
            ch_id,
            platform,
            meta.get("channel_name", ch_name),
            extractor,
            recorder,
            meta,
            record_type="scheduled",
            resolution=ch.get("resolution", "best"),
            duration_seconds=ch.get("duration_seconds") or None,
        )
        if started:
            _record_scheduled_result(ch_id, "live")
        else:
            _record_scheduled_result(ch_id, "error", "녹화 시작 실패 — 서버 로그 확인")
    except ProbeError as exc:
        _record_scheduled_result(ch_id, "error", str(exc))
    except Exception as e:
        logger.error(f"[{ch_name}] 예약 체크 중 오류: {type(e).__name__}")
        _record_scheduled_result(ch_id, "error", "방송 정보 확인 실패")
    finally:
        reset_trace_id(token)


def _monitor_channels() -> list[dict]:
    return [
        ch
        for ch in get_all_channels()
        if ch.get("platform") in EXTRACTOR_MAP and ch.get("is_active", True)
    ]


def _check_due(channel_id: str, minutes: int, now: float) -> bool:
    """가장 가까운 스윕 회차에 맞춰 지난 예약을 한 번으로 합친다."""
    interval = minutes * 60
    previous, due = _next_scheduled_check.get(channel_id, (minutes, now))
    if previous != minutes:
        due = now
    elapsed = now + _SWEEP_SECONDS / 2 - due
    if elapsed < 0:
        return False
    _next_scheduled_check[channel_id] = (minutes, due + (elapsed // interval + 1) * interval)
    return True


async def _scheduled_check_sweep() -> None:
    """60초 스윕: scheduled_check 채널 중 주기가 도래한 것만 라이브 체크한다."""
    if _shutdown_event.is_set():
        return

    channels = {ch["id"]: ch for ch in _monitor_channels() if ch.get("scheduled_check")}
    for inactive in _next_scheduled_check.keys() - channels.keys():
        del _next_scheduled_check[inactive]
        _scheduled_check_state.pop(inactive, None)
    now = time.monotonic()
    due = [
        ch
        for key, ch in channels.items()
        if _check_due(key, ch.get("check_interval_minutes") or 10, now)
    ]
    if due:
        await asyncio.gather(*[_run_scheduled_check(c) for c in due], return_exceptions=True)


async def check_all_channels() -> None:
    if _shutdown_event.is_set():
        logger.debug("[Scheduler] 종료 시그널 감지. 모니터링 사이클 스킵.")
        return

    from app.core.logger import reset_trace_id, set_trace_id

    clock_token = set_trace_id("SCH-GLOBAL-CLOCK")
    try:
        channels = _monitor_channels()
        # 예약 채널은 예약 스윕잡이 관리한다 — 30초 폴러와 이중 녹화하지 않는다
        active_channels = [
            ch
            for ch in channels
            if ch.get("is_active", True) and not ch.get("scheduled_check", False)
        ]
        if not active_channels:
            return
        await asyncio.gather(*[_check_single(ch) for ch in active_channels], return_exceptions=True)
    finally:
        reset_trace_id(clock_token)


async def _check_single(ch: dict) -> None:
    from app.core.logger import reset_trace_id, set_trace_id

    platform = ch.get("platform", "unknown")
    ch_id = ch.get("id", "unknown")
    ch_name = ch.get("name", ch_id)
    token = set_trace_id(f"SCH-{platform.upper()}-{safe_text(ch_name)}")
    try:
        extractor_class = EXTRACTOR_MAP.get(platform)
        if not extractor_class:
            return
        cookies = get_platform_cookies(platform)
        extractor = extractor_class(
            channel_id=external_channel_id(platform, ch_id), cookies=cookies
        )
        recorder = RecorderManager.get_instance(ch_id)
        result = await _monitor_probe(platform, ch_id, extractor, recorder)
        if result is None:
            return
        is_live, meta = result
        if is_live and not recorder.is_recording:
            await _handle_live_channel(ch_id, ch_name, platform, extractor, recorder, ch, meta)
        elif not is_live:
            await _handle_offline_channel(ch_id, ch_name, recorder)
    except ProbeError as exc:
        logger.warning(f"[{ch_name}] 방송 확인 보류: {exc}")
    except Exception as e:
        logger.error(f"[{ch_name}] 모니터링 중 오류 발생: {e}")
    finally:
        reset_trace_id(token)


async def _handle_live_channel(
    ch_id: str,
    ch_name: str,
    platform: str,
    extractor: Any,
    recorder: Any,
    ch: dict,
    meta: dict,
) -> None:
    resolution = ch.get("resolution", "best")
    real_name = meta.get("channel_name", ch_name)
    if real_name and real_name != ch_id:
        ch_name = real_name
        from app.utils.channel_db import update_channel

        update_channel(ch_id, {"name": ch_name})
    await trigger_recording(
        ch_id, platform, ch_name, extractor, recorder, meta, resolution=resolution
    )


async def _handle_offline_channel(ch_id: str, ch_name: str, recorder: Any) -> None:
    if recorder.is_recording:
        logger.info(f"[{ch_name}] 방종 감지. 레코더 자체 안전 중지(EOF)를 대기합니다.")
        return
    session = SessionManager.get_session(ch_id)
    if not session:
        return
    logger.info(f"[{ch_name}] 채널 오프라인 확정. 세션을 종료하고 후처리를 진행합니다.")
    SessionManager.end_session(ch_id)
    recorder.session_started_at = None
    recorder.session_part = 0
