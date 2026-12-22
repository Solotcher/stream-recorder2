import asyncio
import os
import time
import uuid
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
from app.extractors.chzzk import ChzzkExtractor
from app.extractors.instagram import InstagramExtractor
from app.extractors.kick import KickExtractor
from app.extractors.soop import SoopExtractor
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
from app.utils.safe_stream_args import assert_safe_resolution, assert_safe_stream_url
from app.utils.soop_dispatcher import (
    SOOP_ACCEPT_LIMIT_SECONDS,
    await_soop_acceptance,
    declare_soop_request_pending,
    dispatch_soop_recording,
)
from app.utils.youtube_retry import should_retry_yt_dlp_failure

EXTRACTOR_MAP = {
    "chzzk": ChzzkExtractor,
    "twitch": TwitchExtractor,
    "soop": SoopExtractor,
    "youtube": YouTubeExtractor,
    "tiktok": TikTokExtractor,
    "instagram": InstagramExtractor,
    "kick": KickExtractor,
}

# 플랫폼 → 커맨드 빌더 매핑
YTDLP_PLATFORMS = {"youtube", "tiktok"}
FLV_PLATFORMS = frozenset({"tiktok"})

# 글로벌 스케줄러 인스턴스
scheduler = AsyncIOScheduler()
_shutdown_event = asyncio.Event()  # 종료 시그널 플래그

# SOOP 무기한 녹화(방송 종료까지)의 워커 duration 상한(초) — 24시간.
# 워커 메시지 스키마는 duration_seconds가 필수다. 상한은 안전망일 뿐이며
# 워커는 비디오 ended 감지로 방송 종료 시 상한 전에 자동 종료된다.
_SOOP_OPEN_ENDED_DURATION_SECONDS = 24 * 60 * 60


def init_scheduler() -> None:
    global _shutdown_event
    _shutdown_event.clear()

    if not scheduler.running:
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
            trigger=IntervalTrigger(seconds=60),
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
    recorder.session_part = session.part
    recorder.session_platform = session.platform
    recorder.session_channel_name = session.channel_name
    recorder.session_title = session.title
    recorder.session_category = session.category
    recorder.session_record_type = record_type

    # SOOP: 브라우저 워커 Redis 디스패치가 커맨드 조립보다 우선한다 (Ruling T6-2) —
    # dispatch 성공 시 커맨드 조립 자체가 불필요하다. 실패 시 아래 기존 streamlink
    # 경로가 100% 그대로 폴백된다 (기존 동작 무손대).
    if platform == "soop":
        dispatch_result = await _try_dispatch_soop(ch_id, ch_name, duration_seconds)
        if dispatch_result is not None:
            delegated_duration, recording_id = dispatch_result
            spawn_background_task(
                recorder.run_delegated_recording(
                    ch_id,
                    safe_text(ch_name),
                    delegated_duration,
                    record_type,
                    flag_pre_acquired=True,
                    recording_id=recording_id,
                )
            )
            return True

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
    if not cmd_output:
        recorder.release_recording_flag()
        SessionManager.end_session(ch_id)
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


async def _try_dispatch_soop(
    ch_id: str, ch_name: str, duration_seconds: int | None
) -> tuple[float, str] | None:
    """SOOP 워커 디스패치 시도 — 성공 시 (발행 duration, 녹화 ID) 튜플을 반환.

    실패 시 None을 반환하고 호출부는 기존 streamlink 경로로 폴백한다 (Ruling T6-1).
    duration이 없는 녹화(방송 종료까지)는 24시간 상한으로 발행한다 — 워커 메시지
    스키마는 duration_seconds가 필수이고, 워커는 비디오 ended 감지로 방송
    종료 시 상한 전에 자동 종료된다.

    녹화 ID(티켓 B1): uuid4로 생성해 요청과 결과·정지를 소유 단위로 묶는다.
    같은 채널의 이전 녹화 결과나 늦은 정지가 새 녹화를 건드리지 않게 한다.

    출력 경로 (Ruling T6-3): 앱과 워커가 ./output를 동일 /app/output에
    마운트하므로 앱의 경로 문자열을 그대로 발행한다. 파트는 기존 SOOP
    녹화 파일과 동일한 스트리머 디렉터리(OUTPUT_DIR/<safe_name>)에 기록된다 —
    T7 병합(process_soop_concat)과 기존 파이프라인이 같은 디렉터리를 본다.
    """
    effective_duration = float(duration_seconds or _SOOP_OPEN_ENDED_DURATION_SECONDS)
    recording_id = uuid.uuid4().hex
    output_dir = os.path.join(settings.OUTPUT_DIR, safe_text(ch_name))
    # 티켓 B2 — 상태 키(pending) 선점이 성공해야만 발행한다. 상태 없는 요청은
    # 워커가 폐기하므로 선점 실패 시 발행 자체를 하지 않고 폴백한다.
    if not await declare_soop_request_pending(ch_id, recording_id):
        logger.info(f"[{ch_name}] SOOP 요청 상태 선점 실패 — 기존 streamlink 경로로 폴백")
        return None
    if not await dispatch_soop_recording(
        ch_id, output_dir, effective_duration, recording_id=recording_id
    ):
        logger.info(f"[{ch_name}] SOOP 브라우저 워커 디스패치 실패 — 기존 streamlink 경로로 폴백")
        return None
    # 큐 등록 성공은 수락이 아니다 — 수락 제한 내 워커 인수를 확인한다(티켓 B2).
    outcome = await await_soop_acceptance(ch_id, recording_id)
    if outcome == "cancelled":
        logger.info(
            f"[{ch_name}] SOOP 워커 미수락 — 수락 제한({SOOP_ACCEPT_LIMIT_SECONDS}초) 경과 "
            "취소 확정, 기존 streamlink 경로로 폴백"
        )
        return None
    if outcome == "uncertain":
        # 소유권 불명확 — 폴백 녹화를 시작하지 않고 위임 대기를 유지한다.
        # 기존 대기 상한(duration+300초)이 세션을 회수하며 자동 재실행은 없다.
        logger.warning(f"[{ch_name}] SOOP 워커 소유권 불명확 — 폴백 없이 위임 대기 유지")
    else:
        logger.info(f"[{ch_name}] SOOP 워커 녹화 수락 확인 — 위임 대기 진행")
    return effective_duration, recording_id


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
        YtdlpCommandBuilder(platform, ch_id)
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
        is_soop=(platform == "soop"),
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
        await recorder.stop_record(channel_name)


_last_scheduled_check: dict[str, float] = {}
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


def _soop_detection_issue(extractor: SoopExtractor) -> str:
    """녹화 시작이나 종료를 판단할 수 없는 SOOP 응답의 사유를 반환한다."""
    status = extractor.last_metadata.get("status")
    if status == "ADULT_GATE":
        return "SOOP 접근 제한: 로그인·성인 인증 상태를 확인하세요."
    if status == "ERROR":
        return "SOOP 방송 상태 확인 실패"
    return ""


def _instagram_login_issue(extractor: InstagramExtractor) -> str:
    """미로그인(sessionid 무효) Instagram 감지의 사유를 반환한다 — 오프라인과 구별."""
    if extractor.last_metadata.get("status") == "LOGIN_REQUIRED":
        return "Instagram 로그인 필요: 유효한 sessionid 쿠키를 설정하세요."
    return ""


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
        extractor = extractor_class(channel_id=ch_id, cookies=get_platform_cookies(platform))
        is_live = await extractor.is_live()
        if platform == "soop" and (issue := _soop_detection_issue(extractor)):
            _record_scheduled_result(ch_id, "error", issue)
            return
        if platform == "instagram" and (issue := _instagram_login_issue(extractor)):
            _record_scheduled_result(ch_id, "error", issue)
            return
        if not is_live:
            _record_scheduled_result(ch_id, "offline")
            return
        recorder = RecorderManager.get_instance(ch_id)
        if recorder.is_recording:
            _record_scheduled_result(ch_id, "recording")
            return
        meta = await extractor.get_metadata()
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
    except Exception as e:
        logger.error(f"[{ch_name}] 예약 체크 중 오류: {e}")
        _record_scheduled_result(ch_id, "error", str(e))
    finally:
        reset_trace_id(token)


def _monitor_channels() -> list[dict]:
    """등록 정보는 그대로 두고 자동 감지 대상만 제한한다 — 플랫폼별 게이트는 독립."""
    channels = get_all_channels()
    auto_enabled = {
        "soop": settings.SOOP_AUTO_ENABLED,
        "instagram": settings.INSTAGRAM_AUTO_ENABLED,
    }
    return [ch for ch in channels if auto_enabled.get(ch.get("platform"), True)]


async def _scheduled_check_sweep() -> None:
    """60초 스윕: scheduled_check 채널 중 주기가 도래한 것만 라이브 체크한다."""
    if _shutdown_event.is_set():
        return

    channels = _monitor_channels()
    now = time.monotonic()
    due = []
    for ch in channels:
        if not ch.get("scheduled_check"):
            continue
        interval = (ch.get("check_interval_minutes") or 10) * 60
        # 부재 키 기본값 0 금지 — monotonic 부팅 기준 시계 특성상 재시작 직후
        # uptime < interval 동안 첫 예약 체크가 아예 생략되는 버그(2026-12-10
        # CI Linux 신규 VM 실측). 부재 = 즉시 도래로 판정한다.
        prev = _last_scheduled_check.get(ch["id"])
        if prev is None or now - prev >= interval:
            _last_scheduled_check[ch["id"]] = now
            due.append(ch)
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
        extractor = extractor_class(channel_id=ch_id, cookies=cookies)
        is_live = await extractor.is_live()
        if platform == "soop" and (issue := _soop_detection_issue(extractor)):
            logger.debug(f"[{ch_name}] {issue}")
            return
        if platform == "instagram" and (issue := _instagram_login_issue(extractor)):
            # 미로그인은 오프라인이 아니다 — 방종 처리로 세션을 종료하지 않는다.
            logger.debug(f"[{ch_name}] {issue}")
            return
        recorder = RecorderManager.get_instance(ch_id)

        if is_live and not recorder.is_recording:
            await _handle_live_channel(ch_id, ch_name, platform, extractor, recorder, ch)
        elif not is_live:
            await _handle_offline_channel(ch_id, ch_name, recorder)
    except Exception as e:
        logger.error(f"[{ch_name}] 모니터링 중 오류 발생: {e}")
    finally:
        reset_trace_id(token)


async def _handle_live_channel(
    ch_id: str, ch_name: str, platform: str, extractor: Any, recorder: Any, ch: dict
) -> None:
    meta = await extractor.get_metadata()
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
    # P1(최종 리뷰 #3): 방송 종료는 실패 streak 초기화 — 재방송의 첫 실패는
    # 새로운 사건이므로 알림 자격도 새로 얻는다. 녹화 중 안전 중지 대기
    # 경로(아래 early return)에서도 방송은 끝나가는 중이므로 진입부에서 무조건 실행.
    from app.utils.alert_suppressor import soop_failure_gate

    soop_failure_gate.reset(ch_id)
    if recorder.is_recording:
        logger.info(f"[{ch_name}] 방종 감지. 레코더 자체 안전 중지(EOF)를 대기합니다.")
        return
    session = SessionManager.get_session(ch_id)
    if not session:
        return
    logger.info(f"[{ch_name}] 채널 오프라인 확정. 세션을 종료하고 후처리를 진행합니다.")
    if session.platform == "soop" and session.part > 0:
        _dispatch_soop_concat(session)
    SessionManager.end_session(ch_id)
    recorder.session_started_at = None
    recorder.session_part = 0


def _dispatch_soop_concat(session: Any) -> None:  # type: ignore[explicit-any]
    from app.worker.tasks import process_soop_concat_celery_task

    safe_name = safe_text(session.channel_name)
    base_filename = f"[{session.started_at.strftime('%y%m%d_%H%M')}] {safe_name}_{session.platform}"
    streamer_dir = os.path.join(settings.OUTPUT_DIR, safe_name)
    try:
        process_soop_concat_celery_task.apply_async(
            args=[streamer_dir, base_filename, session.channel_name], expires=300
        )
    except Exception as e:
        logger.warning(f"[{session.channel_name}] Celery 연동 실패({e}), 로컬 Fallback")
        from app.services.merger import process_soop_concat

        spawn_background_task(
            process_soop_concat(streamer_dir, base_filename, session.channel_name)
        )
