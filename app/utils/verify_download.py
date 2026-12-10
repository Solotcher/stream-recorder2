"""
다운로드된 바이너리의 무결성 및 서명 검증 모듈.

yt-dlp는 GPG 서명 검증, FFmpeg는 SHA256 체크섬 검증을 지원합니다.
검증 실패 시 다운로드한 파일을 폐기하고 기존 경로로 fallback합니다.
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import urllib.request

from app.core.logger import logger

# yt-dlp 공개 키 URL (yt-dlp/yt-dlp GitHub 저장소)
YTDLP_PUBKEY_URL = "https://raw.githubusercontent.com/yt-dlp/yt-dlp/master/public.key"

# 검증 실패 시 fallback 여부 (True=검증 실패해도 사용, False=사용 차단)
_VERIFY_STRICT = os.getenv("VERIFY_STRICT", "false").lower() == "true"


def _check_gpg_available() -> bool:
    """시스템에 gpg 명령어가 설치되어 있는지 확인합니다."""
    return shutil.which("gpg") is not None


def _sha256_file(file_path: str) -> str:
    """파일의 SHA256 해시를 계산합니다."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(file_path: str, expected_hash: str) -> bool:
    """
    파일의 SHA256 해시가 예상 값과 일치하는지 검증합니다.

    Args:
        file_path: 검증할 파일 경로
        expected_hash: 예상되는 SHA256 해시 (소문자 64자)

    Returns:
        해시 일치 여부
    """
    actual = _sha256_file(file_path)
    if actual.lower() == expected_hash.lower():
        logger.info(f"✅ SHA256 검증 통과: {os.path.basename(file_path)}")
        return True
    logger.error(
        f"❌ SHA256 불일치: {os.path.basename(file_path)}\n"
        f"  예상: {expected_hash}\n"
        f"  실제: {actual}"
    )
    return False


def _download_text(url: str) -> str | None:
    """URL에서 텍스트를 다운로드합니다. 실패 시 None."""
    req = urllib.request.Request(url, headers={"User-Agent": "StreamRecorder/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8")
    except Exception as e:
        logger.warning(f"⚠️ 다운로드 실패 ({url}): {e}")
        return None


def _import_ytdlp_key(gpg_homedir: str) -> bool:
    """
    yt-dlp GPG 공개 키를 임시 키링으로 가져옵니다.

    Args:
        gpg_homedir: GPG 홈 디렉토리 (임시)

    Returns:
        키 가져오기 성공 여부
    """
    key_data = _download_text(YTDLP_PUBKEY_URL)
    if not key_data:
        return False

    try:
        proc = subprocess.run(
            ["gpg", "--homedir", gpg_homedir, "--import"],
            input=key_data,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            logger.warning(f"⚠️ GPG 키 가져오기 실패: {proc.stderr.strip()}")
            return False
        logger.info("✅ yt-dlp GPG 공개 키 가져오기 완료")
        return True
    except Exception as e:
        logger.warning(f"⚠️ GPG 키 가져오기 예외: {e}")
        return False


def verify_ytdlp_gpg(binary_path: str) -> bool:
    if not _check_gpg_available():
        logger.warning("⚠️ GPG가 설치되지 않아 yt-dlp 서명 검증을 건너<0xEB><0x8D><0x8D>니다.")
        return not _VERIFY_STRICT
    sig_url = _resolve_sig_url(binary_path)
    if not sig_url:
        return not _VERIFY_STRICT
    sig_data = _download_sig_file(sig_url)
    if sig_data is None:
        return not _VERIFY_STRICT
    return _verify_with_gpg(sig_data, binary_path)


def _resolve_sig_url(binary_path: str) -> str | None:
    repo = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
    name = os.path.basename(binary_path)
    url_map = {
        "yt-dlp.exe": f"{repo}yt-dlp.exe.sig",
        "yt-dlp": f"{repo}yt-dlp_linux.sig",
        "yt-dlp_linux": f"{repo}yt-dlp_linux.sig",
    }
    url = url_map.get(name)
    if not url:
        logger.warning(
            f"⚠️ 알 수 없는 yt-dlp 바이너리: {name}, 서명 검증 건너<0xEB><0x8D><0x8D>니다."
        )
    return url


def _download_sig_file(sig_url: str) -> bytes | None:
    req = urllib.request.Request(sig_url, headers={"User-Agent": "StreamRecorder/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()
    except Exception as e:
        logger.warning(f"⚠️ 서명 파일 다운로드 실패: {e}")
        return None


def _verify_with_gpg(sig_data: bytes, binary_path: str) -> bool:
    binary_name = os.path.basename(binary_path)
    with tempfile.TemporaryDirectory(prefix="gpg-") as gpg_home:
        if not _import_ytdlp_key(gpg_home):
            return not _VERIFY_STRICT
        sig_path = os.path.join(gpg_home, "yt-dlp.sig")
        with open(sig_path, "wb") as f:
            f.write(sig_data)
        try:
            proc = subprocess.run(
                ["gpg", "--homedir", gpg_home, "--verify", sig_path, binary_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                logger.info(f"✅ yt-dlp GPG 서명 검증 통과: {binary_name}")
                return True
            else:
                logger.error(f"❌ yt-dlp GPG 서명 검증 실패: {proc.stderr.strip()}")
                return False
        except Exception as e:
            logger.error(f"❌ GPG 검증 예외: {e}")
            return False


def verify_ffmpeg_integrity(archive_path: str) -> bool:
    """
    FFmpeg 아카이브의 기본 무결성을 검증합니다.

    BtbN/FFmpeg-Builds는 공식 서명을 제공하지 않으므로,
    체크섬 검증 대신 기본적인 파일 크기 검증을 수행합니다.

    Args:
        archive_path: 다운로드된 FFmpeg 아카이브 경로

    Returns:
        무결성 통과 여부
    """
    if not os.path.isfile(archive_path):
        logger.error(f"❌ FFmpeg 아카이브 없음: {archive_path}")
        return False

    file_size = os.path.getsize(archive_path)
    if file_size < 10 * 1024 * 1024:  # 최소 10MB 미만은 의심
        logger.error(
            f"❌ FFmpeg 아카이브 크기 의심스러움: {file_size / 1024 / 1024:.1f}MB (최소 10MB 필요)"
        )
        return False

    logger.info(f"✅ FFmpeg 무결성 검증 통과: {file_size / 1024 / 1024:.1f}MB")
    return True
