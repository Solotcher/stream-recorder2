import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import settings
from app.core.logger import logger
from app.services.job_status import report_job, start_job_heartbeat
from app.utils.async_tasks import spawn_background_task
from app.utils.media_timeout import compute_remux_timeout
from app.utils.telegram_bot import send_error_alert, send_telegram_message
from scripts import media_integrity as integrity


def _ffmpeg_timeout(path: str) -> int:
    """크기 비례 타임아웃 — 파일이 없으면 기본값(300초)으로 계산한다."""
    try:
        return compute_remux_timeout(os.path.getsize(path))
    except OSError:
        return compute_remux_timeout(0)


MIN_VALID_SIZE_BYTES = 1024  # 1KB
DEFAULT_REMUX_TIMEOUT = 120  # 120초


def resolve_ffmpeg_path() -> str:
    """FFmpeg 실행 파일 경로를 반환합니다."""
    configured = settings.FFMPEG_PATH
    if os.path.isabs(configured) and os.path.isfile(configured):
        return configured
    return shutil.which(configured) or configured


async def _run_ffmpeg_async(cmd: list, timeout: int = 300) -> tuple[int, str]:
    import subprocess

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    rc, stderr_bytes = await _wait_ffmpeg_proc(proc, timeout)
    if rc == -1 and stderr_bytes == b"":
        return -1, "Timeout"
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")[-2000:] if stderr_bytes else ""
    return rc, stderr_text


async def _wait_ffmpeg_proc(proc: subprocess.Popen, timeout: int) -> tuple[int, bytes]:
    import subprocess

    try:

        def _wait():
            try:
                out, err = proc.communicate(timeout=timeout)
                return proc.returncode, err
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate()
                return -1, err

        return await asyncio.wait_for(asyncio.to_thread(_wait), timeout=timeout + 10)
    except TimeoutError:
        logger.warning(f"FFmpeg 타임아웃 ({timeout}초). 강제 종료.")
        if proc.poll() is None:
            proc.kill()
        return -1, b""


async def _verify_output_or_revert(
    channel_name: str,
    output_path: str,
    source_paths: list,
    task_name: str,
    telegram_title: str,
    *,
    copy_seconds=None,
) -> int:
    """결과물의 크기를 검증하고, 성공 시 원본 삭제, 실패 시 결과물 삭제 및 알림을 전송하는 공통 헬퍼"""
    output_size = os.path.getsize(output_path) if os.path.exists(output_path) else 0
    if output_size < MIN_VALID_SIZE_BYTES:
        logger.error(
            f"[{channel_name}] {task_name} 결과 파일이 비정상적으로 작습니다 ({output_size}B). 원본 파일을 보존합니다."
        )
        await send_error_alert(channel_name, telegram_title, f"출력 파일 크기: {output_size}B")
        return -1

    inputs = [p for p in source_paths if not p.endswith(".txt")]
    if output_path.endswith(".ts"):
        if await asyncio.to_thread(
            integrity.finish_generated, settings.OUTPUT_DIR, inputs, output_path, retain=True
        ):
            return output_size
        await send_error_alert(
            channel_name,
            telegram_title,
            integrity.describe(settings.OUTPUT_DIR, *inputs, output_path),
        )
        return -1
    phase = "waiting_check"

    def report(value):
        nonlocal phase
        phase = value
        report_job("remux", inputs[0], "running", phase=value)

    def progress(sample):
        report_job("remux", inputs[0], "running", phase=phase, sample=sample)

    if not await asyncio.to_thread(
        integrity.finish_generated,
        settings.OUTPUT_DIR,
        inputs,
        output_path,
        on_phase=report,
        on_progress=progress,
        copy_seconds=copy_seconds,
    ):
        await send_error_alert(
            channel_name,
            telegram_title,
            integrity.describe(settings.OUTPUT_DIR, *inputs, output_path),
        )
        return -1

    logger.info(
        f"[{channel_name}] {task_name} 성공 ({output_size // (1024 * 1024)}MB). 임시 파일을 삭제합니다."
    )
    for path in inputs:
        if os.path.exists(path):
            try:
                integrity.remove_verified(settings.OUTPUT_DIR, path)
            except Exception as e:
                logger.warning(f"임시 파일 삭제 실패 {path}: {e}")
    return output_size


async def _handle_ffmpeg_error(
    channel_name: str, returncode: int, stderr_text: str, task_name: str, telegram_title: str
) -> None:
    """FFmpeg 실패 시 공통 에러 로깅/알람 헬퍼"""
    logger.error(
        f"[{channel_name}] {task_name} 실패 (Return Code: {returncode}). 원본 파일을 보존합니다."
    )
    if stderr_text:
        logger.error(f"[{channel_name}] FFmpeg stderr: {stderr_text}")
    await send_error_alert(channel_name, telegram_title, f"Return Code: {returncode}")


async def _run_basic_remux(cmd, timeout, source, retry_identity):
    """최종 경로를 덮지 않고, 게시 전에 고정한 이번 출력의 식별값을 반환한다."""
    target = Path(cmd[-1])
    if os.path.lexists(target):
        return -1, "대상 파일이 이미 존재함", None
    with TemporaryDirectory(dir=target.parent, prefix=".remux-") as temp:
        output = Path(temp) / "part.tmp.mp4"
        rc, err = await _run_ffmpeg_async([*cmd[:-1], str(output)], timeout=timeout)
        if rc:
            return rc, err, None
        identity = integrity._identity(output)
        if retry_identity is None:
            os.link(output, target)
        elif not await asyncio.to_thread(
            integrity.allow_basic_retry,
            settings.OUTPUT_DIR,
            source,
            expected=retry_identity,
            output=output,
        ):
            return -1, "재시도 원본 변경 또는 게시 실패", None
        return rc, err, identity


async def process_remuxing(
    input_path: str, channel_name: str, *, retry_identity: list[int] | None = None
) -> None:
    if not os.path.exists(input_path):
        logger.error(f"Remuxing 파일 누락: {input_path}")
        return
    basic = integrity.basic_trial()
    if retry_identity is not None:
        expected = await asyncio.to_thread(integrity.retry_source, settings.OUTPUT_DIR, input_path)
        valid = basic and expected == retry_identity
    elif basic:
        expected = await asyncio.to_thread(integrity.basic_source, settings.OUTPUT_DIR, input_path)
        valid = bool(expected)
    else:
        valid = (await asyncio.to_thread(integrity.verify, settings.OUTPUT_DIR, input_path))[
            "state"
        ] == "ok"
    if not valid:
        detail = integrity.describe(settings.OUTPUT_DIR, input_path)
        report_job("remux", input_path, "failed", detail=detail)
        await send_error_alert(channel_name, "원본 검사 보류", detail)
        return
    if not integrity.has_space(settings.OUTPUT_DIR, [input_path]):
        report_job("remux", input_path, "failed", detail="저장 공간 부족")
        await send_error_alert(channel_name, "변환 보류", "저장 공간 부족 또는 확인 불가")
        return
    report_job("remux", input_path, "running", 0.0)
    stop_heartbeat = start_job_heartbeat("remux", input_path)
    mp4_path = os.path.join(
        os.path.dirname(input_path), f"{os.path.splitext(os.path.basename(input_path))[0]}.mp4"
    )
    cmd = [
        resolve_ffmpeg_path(),
        "-n",
        "-nostdin",
        "-i",
        input_path,
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        mp4_path,
    ]

    try:
        started = time.monotonic()
        timeout = _ffmpeg_timeout(input_path)
        if basic:
            rc, err, output_identity = await _run_basic_remux(
                cmd, timeout, input_path, retry_identity
            )
        else:
            rc, err = await _run_ffmpeg_async(cmd, timeout=timeout)
        copy_seconds = round(time.monotonic() - started, 4)
        if rc != 0:
            # 터미널 기록 전 하트비트 정지 — running 키 되살림 경합 제거 (Task 2 패턴)
            stop_heartbeat()
            report_job("remux", input_path, "failed", detail=f"rc={rc}")
            await _handle_ffmpeg_error(
                channel_name, rc, err, "Remuxing", "FFmpeg Remuxing (.ts → .mp4)"
            )
            return
        if basic:
            report_job("remux", input_path, "running", phase="basic_check")
            ok = await asyncio.to_thread(
                integrity.basic_generated,
                settings.OUTPUT_DIR,
                input_path,
                expected,
                mp4_path,
                copy_seconds=copy_seconds,
                output_identity=output_identity,
            )
            stop_heartbeat()
            if not ok:
                report_job("remux", input_path, "failed", detail="기본 검사 실패 · 원본 보존")
                await send_error_alert(channel_name, "기본 검사 실패", "원본 보존 · 업로드 보류")
                return
            report_job("remux", input_path, "completed", phase="basic_ok")
            await send_telegram_message(
                f"<b>{channel_name}</b> MP4 기본 검사 통과 · 원본 보존 · 업로드 보류"
            )
            return
        if (
            await _verify_output_or_revert(
                channel_name,
                mp4_path,
                [input_path],
                "Remuxing",
                "FFmpeg Remuxing 무결성 실패",
                copy_seconds=copy_seconds,
            )
            < 0
        ):
            stop_heartbeat()
            report_job("remux", input_path, "failed", detail="무결성 검증 실패")
            return
        await send_telegram_message(f"<b>{channel_name}</b> 파일 후처리(Remuxing) 완료. (.mp4)")
        from app.services.uploader import upload_file

        spawn_background_task(upload_file(mp4_path, channel_name))
        stop_heartbeat()
        report_job("remux", input_path, "completed", 100.0)
    except Exception as e:
        stop_heartbeat()
        logger.error(f"[{channel_name}] Remuxing 예외: {e}")
        report_job("remux", input_path, "failed", detail=str(e))
        await send_error_alert(channel_name, "FFmpeg Remuxing 예외", str(e))
    finally:
        stop_heartbeat()  # 멱등 안전망 — 명시적 stop이 없는 예상 밖 경로의 스레드 누수 방지
