import asyncio
import contextlib
import glob
import os
import re
import shutil
import subprocess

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
    channel_name: str, output_path: str, source_paths: list, task_name: str, telegram_title: str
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
    if not await asyncio.to_thread(
        integrity.finish_generated, settings.OUTPUT_DIR, inputs, output_path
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


async def _remux_ts_to_mp4(
    channel_name: str, final_output: str, fallback_size: int
) -> tuple[str, int]:
    """ts 결과물을 mp4로 추가 변환하고 성공 시 원본 ts 삭제, 실패 시 원본 유지"""
    mp4_output = final_output[:-3] + ".mp4"
    logger.info(f"[{channel_name}] ts → mp4 리먹싱 시작: {final_output}")

    remux_cmd = [
        resolve_ffmpeg_path(),
        "-n",
        "-nostdin",
        "-i",
        final_output,
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        mp4_output,
    ]

    rc, err = await _run_ffmpeg_async(remux_cmd, timeout=_ffmpeg_timeout(final_output))
    if rc == 0:
        remux_size = await _verify_output_or_revert(
            channel_name, mp4_output, [final_output], "ts → mp4 변환", "변환 무결성 실패"
        )
        if remux_size > 0:
            return mp4_output, remux_size

    logger.warning(f"[{channel_name}] mp4 변환 실패 보완책으로 ts 원본을 유지합니다.")
    return final_output, fallback_size


def _notify_concat_success(
    channel_name: str, chunk_count: int, size_bytes: int, filename: str
) -> None:
    file_size_mb = round(size_bytes / (1024 * 1024), 1)
    final_ext = os.path.splitext(filename)[1].upper().replace(".", "")
    msg = f"<b>{channel_name}</b> 방송 녹화/병합이 완료되었습니다.\n- 총 {chunk_count}개 조각 병합\n- 파일 크기: {file_size_mb} MB\n- 최종 형식: {final_ext}"
    spawn_background_task(send_telegram_message(msg))


async def process_remuxing(input_path: str, channel_name: str) -> None:
    if not os.path.exists(input_path):
        logger.error(f"Remuxing 파일 누락: {input_path}")
        return
    if (await asyncio.to_thread(integrity.verify, settings.OUTPUT_DIR, input_path))[
        "state"
    ] != "ok":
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
        rc, err = await _run_ffmpeg_async(cmd, timeout=_ffmpeg_timeout(input_path))
        if rc != 0:
            # 터미널 기록 전 하트비트 정지 — running 키 되살림 경합 제거 (Task 2 패턴)
            stop_heartbeat()
            report_job("remux", input_path, "failed", detail=f"rc={rc}")
            await _handle_ffmpeg_error(
                channel_name, rc, err, "Remuxing", "FFmpeg Remuxing (.ts → .mp4)"
            )
            return
        if (
            await _verify_output_or_revert(
                channel_name, mp4_path, [input_path], "Remuxing", "FFmpeg Remuxing 무결성 실패"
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


async def process_soop_concat(chunks_dir: str, base_filename: str, channel_name: str) -> bool:
    """이번 호출에서 병합을 완료한 경우만 True를 반환한다."""
    logger.info(f"[{channel_name}] SOOP 조각 병합 검토 (Target: {base_filename})")
    parts = _gather_soop_parts(chunks_dir, base_filename)
    originals = [p for p in parts if p.lower().endswith(".webm")]
    if any(
        not integrity.intermediate(settings.OUTPUT_DIR, p, os.path.splitext(p)[0] + ".mp4")
        for p in originals
    ):
        return False
    parts = [p for p in parts if p not in originals]
    if not parts:
        return False
    ext = os.path.splitext(parts[0])[1]
    if any(os.path.splitext(p)[1] != ext for p in parts):
        logger.warning("다른 형식의 파트가 혼재하여 병합 보류")
        return False
    final_output = os.path.join(chunks_dir, f"{base_filename}{ext}")

    # 멱등성 가드 (검수 I7) — 방종 경로·스케줄러 일괄·celery 재시도 3개 진입점이
    # 같은 병합에 재진입하면 ffmpeg -y 경합/완성본 덮어쓰기가 발생한다.
    # 최종 파일 존재 + 진행 중 마커(O_EXCL)로 재진입을 조기 차단한다.
    marker = final_output + ".merging"
    if os.path.exists(final_output):
        logger.info(f"[{channel_name}] 최종 파일 이미 존재 — 병합 스킵: {final_output}")
        return False
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        logger.info(f"[{channel_name}] 병합이 이미 진행 중 — 스킵: {base_filename}")
        return False

    try:
        for part in parts:
            if (await asyncio.to_thread(integrity.verify, settings.OUTPUT_DIR, part))[
                "state"
            ] != "ok":
                await send_error_alert(
                    channel_name, "병합 검사 보류", integrity.describe(settings.OUTPUT_DIR, part)
                )
                return False
        if len(parts) == 1:
            os.link(parts[0], final_output)
            if not await asyncio.to_thread(
                integrity.finish_generated, settings.OUTPUT_DIR, parts + originals, final_output
            ):
                return False
            for path in parts + originals:
                integrity.remove_verified(settings.OUTPUT_DIR, path)
            await send_telegram_message(f"<b>{channel_name}</b> 단일 파일 처리 완료.")
            from app.services.uploader import upload_file

            spawn_background_task(upload_file(final_output, channel_name))
            return True

        if not integrity.has_space(settings.OUTPUT_DIR, parts):
            await send_error_alert(channel_name, "병합 보류", "저장 공간 부족 또는 확인 불가")
            return False
        return await _concat_soop_parts(
            parts, final_output, channel_name, base_filename, chunks_dir, originals=originals
        )
    finally:
        with contextlib.suppress(Exception):
            os.remove(marker)


def _gather_soop_parts(chunks_dir: str, base_filename: str) -> list:
    pattern = os.path.join(glob.escape(chunks_dir), f"{glob.escape(base_filename)}_part*.*")
    parts = [p for p in glob.glob(pattern) if re.search(r"_part\d+\.(?:ts|webm|mp4)$", p, re.I)]
    if not parts:
        logger.warning(f"병합할 파일 없음: {base_filename}")
        return []
    parts.sort(
        key=lambda p: int(
            re.search(r"_part(\d+)", os.path.basename(p)).group(1)
            if re.search(r"_part(\d+)", os.path.basename(p))
            else 0
        )
    )
    return parts


async def _concat_soop_parts(
    parts: list,
    final_output: str,
    channel_name: str,
    base_filename: str,
    chunks_dir: str,
    *,
    originals=(),
) -> bool:
    list_txt = os.path.join(chunks_dir, f"concat_list_{base_filename.replace(' ', '_')}.txt")
    try:
        _write_concat_list(list_txt, parts)
        cmd = [
            resolve_ffmpeg_path(),
            "-n",
            "-nostdin",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            list_txt,
            "-c",
            "copy",
            final_output,
        ]
        rc, err = await _run_ffmpeg_async(cmd)
        if rc == 0:
            output_size = await _verify_output_or_revert(
                channel_name,
                final_output,
                [*parts, *originals],
                "병합(Concat)",
                "SOOP Concat 무결성 실패",
            )
            if output_size > 0:
                if final_output.lower().endswith(".ts"):
                    final_output, output_size = await _remux_ts_to_mp4(
                        channel_name, final_output, output_size
                    )
                    if final_output.endswith(".ts"):
                        integrity.hold_generated(settings.OUTPUT_DIR, final_output)
                        return False
                    if not await asyncio.to_thread(
                        integrity.finish_generated,
                        settings.OUTPUT_DIR,
                        [*parts, *originals],
                        final_output,
                    ):
                        return False
                    for part in [*parts, *originals]:
                        integrity.remove_verified(settings.OUTPUT_DIR, part)
                _notify_concat_success(channel_name, len(parts), output_size, final_output)
                from app.services.uploader import upload_file

                spawn_background_task(upload_file(final_output, channel_name))
                return True
        else:
            await _handle_ffmpeg_error(channel_name, rc, err, "병합(Concat)", "SOOP FFmpeg Concat")
    except Exception as e:
        logger.error(f"[{channel_name}] 병합 에러: {e}")
        await send_error_alert(channel_name, "SOOP FFmpeg Concat 내부 에러", str(e))
    finally:
        if os.path.exists(list_txt):
            with contextlib.suppress(Exception):
                os.remove(list_txt)
    return False


def _write_concat_list(list_txt: str, parts: list) -> None:
    with open(list_txt, "w", encoding="utf-8") as f:
        for fp in parts:
            # ffmpeg concat 문법: 파일 경로의 '는 '\''로 이스케이프해야 한다
            safe = fp.replace(chr(92), "/").replace("'", "'\\''")
            f.write(f"file '{safe}'\n")
