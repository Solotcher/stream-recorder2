"""
외부 의존성(FFmpeg, Streamlink) 자동 감지 및 다운로드 관리자.
서버 시작 시 필요한 바이너리가 없으면 자동으로 다운로드하여
프로젝트 내 bin/ 디렉토리에 저장합니다.
"""

import asyncio
import os
import platform
import shutil
import sys
import tarfile
import urllib.request
import zipfile

from app.core.config import settings
from app.core.logger import logger
from app.utils.async_tasks import spawn_background_task
from app.utils.verify_download import verify_ffmpeg_integrity, verify_ytdlp_gpg

# 프로젝트 내부 bin 디렉토리 (다운로드된 바이너리 저장 위치)
BIN_DIR = os.path.join(settings.BASE_DIR, "bin")

# FFmpeg 다운로드 URL (플랫폼별)
FFMPEG_URLS = {
    "Windows": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "Linux": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
}


def _get_bin_path(binary_name: str) -> str:
    """bin 디렉토리 내 바이너리의 전체 경로를 반환합니다."""
    ext = ".exe" if platform.system() == "Windows" else ""
    return os.path.join(BIN_DIR, f"{binary_name}{ext}")


def find_binary(binary_name: str, config_path: str = "") -> str:
    """
    바이너리를 다음 순서로 탐색합니다:
    1) config에 설정된 절대 경로
    2) 프로젝트 bin/ 디렉토리
    3) 시스템 PATH (shutil.which)

    찾으면 전체 경로를 반환, 못 찾으면 빈 문자열 반환.
    시스템에 설치된 다른 프로그램(Jellyfin 등)의 ffmpeg에 의존하지 않습니다.
    """
    # 1) config에 절대 경로가 설정되어 있으면 우선
    if config_path and os.path.isabs(config_path) and os.path.isfile(config_path):
        return config_path

    # 2) 프로젝트 bin/ 디렉토리
    bin_path = _get_bin_path(binary_name)
    if os.path.isfile(bin_path):
        return bin_path

    # 3) 시스템 PATH
    found = shutil.which(config_path or binary_name)
    if found:
        return found

    return ""


def _download_with_progress(url: str, dest: str) -> None:
    """URL에서 파일을 다운로드합니다 (진행률 로깅 포함)."""
    logger.info(f"📥 다운로드 시작: {url}")

    req = urllib.request.Request(url, headers={"User-Agent": "StreamRecorder/2.0"})

    with urllib.request.urlopen(req, timeout=120) as response:
        total = int(response.headers.get("Content-Length", 0))
        downloaded = 0
        chunk_size = 1024 * 256  # 256KB

        with open(dest, "wb") as f:
            while True:
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = int(downloaded / total * 100)
                    if pct % 20 == 0:
                        logger.info(
                            f"  ⏳ 다운로드 진행: {pct}% ({downloaded // (1024 * 1024)}MB / {total // (1024 * 1024)}MB)"
                        )

    logger.info(f"✅ 다운로드 완료: {dest}")


def _extract_ffmpeg(archive_path: str) -> None:
    """다운로드된 FFmpeg 아키이브에서 ffmpeg 바이너리만 추출합니다."""
    os.makedirs(BIN_DIR, exist_ok=True)
    system = platform.system()

    if system == "Windows":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for name in zf.namelist():
                basename = os.path.basename(name)
                if basename in ("ffmpeg.exe", "ffprobe.exe"):
                    target = os.path.join(BIN_DIR, basename)
                    with zf.open(name) as src, open(target, "wb") as dst:
                        dst.write(src.read())
                    logger.info(f"  추출: {basename} -> {BIN_DIR}")
    elif system == "Linux":
        with tarfile.open(archive_path, "r:xz") as tf:
            for member in tf.getmembers():
                basename = os.path.basename(member.name)
                if basename in ("ffmpeg", "ffprobe"):
                    member.name = basename
                    tf.extract(member, BIN_DIR)
                    target = os.path.join(BIN_DIR, basename)
                    os.chmod(target, 0o755)
                    logger.info(f"  추출: {basename} -> {BIN_DIR}")


def _safe_remove(path: str) -> None:
    """파일이 존재하면 삭제, 없으면 무시."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def ensure_ffmpeg() -> str:
    path = find_binary("ffmpeg", settings.FFMPEG_PATH)
    if path:
        return path
    system = platform.system()
    url = FFMPEG_URLS.get(system)
    if not url:
        logger.error(f"FFmpeg 자동 다운로드는 {system}을 지원하지 않습니다.")
        return "ffmpeg"
    if _download_and_extract_ffmpeg(system, url):
        return _get_bin_path("ffmpeg")
    return "ffmpeg"


def _download_and_extract_ffmpeg(system: str, url: str) -> bool:
    os.makedirs(BIN_DIR, exist_ok=True)
    ext = ".zip" if system == "Windows" else ".tar.xz"
    archive_path = os.path.join(BIN_DIR, f"ffmpeg_download{ext}")
    try:
        _download_with_progress(url, archive_path)
        if not verify_ffmpeg_integrity(archive_path):
            logger.error("FFmpeg 무결성 검증 실패")
            _safe_remove(archive_path)
            return False
        _extract_ffmpeg(archive_path)
        os.remove(archive_path)
        result = _get_bin_path("ffmpeg")
        if os.path.isfile(result):
            logger.info(f"FFmpeg 자동 설치 완료: {result}")
            return True
        logger.error("FFmpeg 추출 후 바이너리 없음")
    except Exception as e:
        logger.error(f"FFmpeg 다운로드 실패: {e}")
        _safe_remove(archive_path)
    return False


def ensure_streamlink() -> str:
    """Streamlink이 사용 가능한지 확인하고 자동 업데이트를 시도합니다."""
    path = find_binary("streamlink", settings.STREAMLINK_PATH)
    if path:
        logger.info(f"Streamlink 확인됨: {path}")
        return path

    logger.warning("Streamlink를 찾을 수 없습니다. 'pip install streamlink'으로 설치해주세요.")
    return "streamlink"


# yt-dlp 다운로드 URL (플랫폼별)
YTDLP_URLS = {
    "Windows": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe",
    "Linux": "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux",
}


def ensure_ytdlp() -> str:
    path = find_binary("yt-dlp", settings.YTDLP_PATH)
    if path:
        return path
    system = platform.system()
    url = YTDLP_URLS.get(system)
    if not url:
        logger.warning(f"yt-dlp 자동 다운로드는 {system}을 지원하지 않습니다.")
        return "yt-dlp"
    return _download_ytdlp(system, url)


def _download_ytdlp(system: str, url: str) -> str:
    os.makedirs(BIN_DIR, exist_ok=True)
    if system == "Windows":
        target_path = os.path.join(BIN_DIR, "yt-dlp.exe")
    else:
        target_path = os.path.join(BIN_DIR, "yt-dlp")
    try:
        _download_with_progress(url, target_path)
        if system == "Linux":
            os.chmod(target_path, 0o755)
        if not verify_ytdlp_gpg(target_path):
            logger.error("yt-dlp GPG 서명 검증 실패")
            _safe_remove(target_path)
            return "yt-dlp"
        if os.path.isfile(target_path):
            logger.info(f"yt-dlp 자동 설치 완료: {target_path}")
            return target_path
        logger.error("yt-dlp 다운로드 후 바이너리 없음")
    except Exception as e:
        logger.error(f"yt-dlp 다운로드 실패: {e}")
        _safe_remove(target_path)
    return "yt-dlp"


def check_all_dependencies() -> None:
    """
    서버 시작 시 호출되는 전체 의존성 검사 함수.
    FFmpeg, Streamlink, yt-dlp가 없으면 자동 다운로드하고, 찾은 경로를 settings에 반영합니다.
    """
    logger.info("외부 의존성 검사를 시작합니다...")

    # FFmpeg
    ffmpeg_path = ensure_ffmpeg()
    settings.FFMPEG_PATH = ffmpeg_path

    # Streamlink
    streamlink_path = ensure_streamlink()
    settings.STREAMLINK_PATH = streamlink_path

    # yt-dlp (유튜브 녹화용)
    ytdlp_path = ensure_ytdlp()
    settings.YTDLP_PATH = ytdlp_path

    logger.info("의존성 검사 완료.")


def _background_update_streamlink() -> None:
    """백그라운드에서 streamlink 업데이트 시도 (실패해도 무시)"""
    import subprocess

    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", "streamlink", "--quiet"],
            check=False,
        )
        logger.info("Streamlink 업데이트 체크 완료.")
    except Exception as e:
        logger.warning(f"Streamlink 업데이트 실패 (무시됨): {e}")


def _background_update_ytdlp(path: str) -> None:
    """백그라운드에서 yt-dlp 업데이트 시도 (실패해도 무시)"""
    import subprocess

    try:
        subprocess.run([path, "-U"], capture_output=True, text=True, check=False)
        logger.info("yt-dlp 업데이트 체크 완료.")
    except Exception as e:
        logger.warning(f"yt-dlp 업데이트 실패 (무시됨): {e}")


async def _background_update_streamlink_async() -> None:
    """asyncio task로 streamlink 업데이트 시도 (실패해도 무시)"""

    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "streamlink",
            "--quiet",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        logger.info("Streamlink 업데이트 체크 완료.")
    except Exception as e:
        logger.warning(f"Streamlink 업데이트 실패 (무시됨): {e}")


async def _background_update_ytdlp_async(path: str) -> None:
    """asyncio task로 yt-dlp 업데이트 시도 (실패해도 무시)"""

    try:
        proc = await asyncio.create_subprocess_exec(
            path,
            "-U",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        logger.info("yt-dlp 업데이트 체크 완료.")
    except Exception as e:
        logger.warning(f"yt-dlp 업데이트 실패 (무시됨): {e}")


async def schedule_background_updates_async() -> None:
    """서버 시작 후 asyncio task로 백그라운드 의존성 업데이트를 수행합니다."""
    spawn_background_task(_background_update_streamlink_async())
    if settings.YTDLP_PATH and settings.YTDLP_PATH != "yt-dlp":
        spawn_background_task(_background_update_ytdlp_async(settings.YTDLP_PATH))


def schedule_background_updates() -> None:
    """하위 호환용 동기 래퍼 — 기존 코드에서 호출 시 asyncio.run()으로 실행됩니다."""
    import threading

    threading.Thread(target=_background_update_streamlink, daemon=True).start()
    if settings.YTDLP_PATH and settings.YTDLP_PATH != "yt-dlp":
        threading.Thread(
            target=_background_update_ytdlp, args=(settings.YTDLP_PATH,), daemon=True
        ).start()
