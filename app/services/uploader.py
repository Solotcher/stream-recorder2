import asyncio
import subprocess

from app.core.config import settings
from app.core.logger import logger
from scripts import media_integrity as integrity

_REMOTE_DISABLED_WARNING = "RCLONE_REMOTE가 설정되어 있지 않아 업로드를 건너뜁니다."


async def upload_file(file_path: str, channel_name: str) -> None:
    if integrity.basic_trial() and not file_path.lower().endswith(".zip"):
        logger.info("기본 검사 시험 기간: 녹화 자동 업로드 보류")
        return
    if not settings.RCLONE_REMOTE.strip():
        logger.info(_REMOTE_DISABLED_WARNING)
        return

    with integrity.claim(settings.OUTPUT_DIR, file_path) as held:
        if not held or not integrity.can_release(settings.OUTPUT_DIR, file_path):
            logger.warning("무결성 미확인: 자동 업로드 보류")
            return
        await _upload_verified(file_path, channel_name)


async def _upload_verified(file_path, channel_name):
    remote_dest = f"{settings.RCLONE_REMOTE}/{channel_name}"
    logger.info(f"[{channel_name}] 클라우드 업로드 시작 ({settings.RCLONE_REMOTE}): {file_path}")

    cmd = _build_rclone_cmd(file_path, remote_dest)
    rc, stdout_str, stderr_str = await _run_rclone_command(cmd)

    if rc == 0:
        logger.info(f"[{channel_name}] 업로드 성공: {file_path}")
        await _notify_upload_success(channel_name, settings.RCLONE_REMOTE)
    else:
        error_msg = stderr_str or "Unknown error"
        logger.error(f"[{channel_name}] 업로드 실패: {error_msg}")
        await _notify_upload_failure(channel_name, settings.RCLONE_REMOTE, error_msg)


def _build_rclone_cmd(file_path: str, remote_dest: str) -> list[str]:
    return [
        settings.RCLONE_PATH,
        "copy",
        file_path,
        remote_dest,
        "--ignore-existing",
    ]


async def _run_rclone_command(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _wait_proc():
        return proc.communicate()

    stdout, stderr = await asyncio.to_thread(_wait_proc)
    stdout_str = stdout.decode("utf-8", errors="replace") if stdout else ""
    stderr_str = stderr.decode("utf-8", errors="replace") if stderr else ""
    return proc.returncode, stdout_str, stderr_str


async def _notify_upload_success(channel_name: str, remote: str) -> None:
    from app.utils.telegram_bot import send_telegram_message

    msg = f"{channel_name} 영상이 클라우드({remote})에 백업되었습니다."
    await send_telegram_message(msg)


async def _notify_upload_failure(channel_name: str, remote: str, error: str) -> None:
    from app.utils.telegram_bot import send_error_alert

    await send_error_alert(channel_name, f"Rclone 업로드 실패 ({remote})", error)
