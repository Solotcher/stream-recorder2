"""SOOP 브라우저 워커 WebM 파트의 MP4 변환 (Task 7).

브라우저 워커(scripts/soop_browser_worker.py)가 남긴 500MB 분할 WebM 파트를
H.264/AAC MP4로 트랜스코딩해 기존 SOOP 병합 파이프라인(merger.process_soop_concat)이
그대로 소화할 수 있게 한다.

계약 (Controller Rulings T7-2/T7-3/T7-5/T7-6):
    - convert_webm_to_mp4: -c:v libx264 -c:a aac 변환. 성공 시 원본 webm 삭제,
      실패 시 원본 보존 후 None 반환 (Review Focus #3).
    - should_auto_merge: soop + settings.SOOP_AUTO_MERGE일 때만 자동 병합 (선택지 C).
    - derive_base_filename: 파트명 `_part<N>.webm` 접미를 제거해 병합 base를 파생 —
      merger._gather_soop_parts의 `{base}_part*.*` glob과 호환.
    - ffmpeg 실행 프리미티브는 merger의 것(_run_ffmpeg_async/resolve_ffmpeg_path)을
      재사용한다 (중복 구현 금지). 커맨드는 list-form.

실변환 E2E(실제 ffmpeg 인코딩 속도/타임아웃 캘리브레이션)은 Task 8 실측 과제다.
"""

import asyncio
import json
import math
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import settings
from app.core.logger import logger
from app.services.job_status import report_job, start_job_heartbeat

# ffmpeg 실행 프리미티브 재사용 (Ruling T7-6 — 중복 구현 금지)
from app.services.merger import MIN_VALID_SIZE_BYTES, _run_ffmpeg_async, resolve_ffmpeg_path
from scripts import media_integrity as integrity

# 파트 1개(SOOP_SPLIT_SIZE_MB=500 상한) 트랜스코딩 여유 — libx264는 리먹스보다
# 수 배 느리므로 merger의 DEFAULT_REMUX_TIMEOUT(120초)을 쓰지 않는다.
# 실측 기준치는 Task 8에서 조정한다.
WEBM_CONVERT_TIMEOUT_SECONDS = 3600

# 파트명 접미 — 워커 T5 계약: <base>_part<N>.webm (Ruling T7-5)
_PART_SUFFIX_RE = re.compile(r"_part\d+\.webm$")


def _ffprobe_path() -> str:
    binary = Path(resolve_ffmpeg_path())
    return str(binary.with_name("ffprobe" + binary.suffix))


def _valid_video(path: Path) -> bool:
    """크기와 실제 영상 스트림의 유한한 양수 재생 시간을 확인한다."""
    if not path.is_file() or path.stat().st_size < MIN_VALID_SIZE_BYTES:
        return False
    probe = subprocess.run(
        [
            _ffprobe_path(),
            "-v",
            "error",
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=codec_type,duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if probe.returncode:
        return False
    try:
        stream = json.loads(probe.stdout)["streams"][0]
        duration = float(stream["duration"])
        return stream["codec_type"] == "video" and math.isfinite(duration) and duration > 0
    except (ValueError, TypeError, KeyError, IndexError):
        return False


def _probe_video_codec(path: str) -> str | None:
    """ffprobe로 비디오 코덱을 조회한다 (실패 시 None — 재인코딩 폴백).

    워커 avc1 코덱 파트(H.264-in-WebM)는 copy 리먹스로 즉시 전환 가능하며
    VP9/VP8 파트는 기존 libx264 재인코딩이 필요하다(2026-11-17 실측).
    """
    ffprobe = _ffprobe_path()
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        codec = (result.stdout or "").strip().splitlines()[0].strip() if result.stdout else ""
        return codec or None
    except Exception as exc:
        logger.warning(f"ffprobe 코덱 조회 실패(재인코딩 폴백) ({path}): {exc}")
        return None


def _convert_and_publish(webm_path: str, mp4_path: str) -> tuple[int, str]:
    """임시 결과만 검증하고, 동시 작업의 결과를 덮지 않고 공개한다."""
    final = Path(mp4_path)
    if final.exists():
        return -1, "대상 파일이 이미 존재함"
    with TemporaryDirectory(dir=final.parent, prefix=".convert-") as temp:
        output = Path(temp) / "part.mp4"
        cmd = _conversion_command(webm_path, str(output))
        rc, detail = asyncio.run(_run_ffmpeg_async(cmd, timeout=WEBM_CONVERT_TIMEOUT_SECONDS))
        if rc:
            return rc, detail
        if not _valid_video(output):
            return -1, "변환 결과 영상 검증 실패"
        # 같은 볼륨에서 원자적으로 생성한다. 링크 미지원 시 원본을 보존한다.
        os.link(output, final)
        return 0, ""


def _conversion_command(webm_path: str, mp4_path: str) -> list[str]:
    video_args = [
        "-c:v",
        "copy" if _probe_video_codec(webm_path) in ("h264", "avc1") else "libx264",
    ]
    return [
        resolve_ffmpeg_path(),
        "-n",
        "-nostdin",
        "-i",
        webm_path,
        *video_args,
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        mp4_path,
    ]


def convert_webm_to_mp4(webm_path: str) -> str | None:
    """WebM 파트를 MP4로 변환한다. 성공 시 mp4 경로(원본 webm 삭제), 실패 시 None(원본 보존).

    동기 함수다 — 내부에서 asyncio.run으로 merger의 비동기 ffmpeg 프리미티브를
    실행한다. 실행 중인 이벤트 루프 위(예: 위임 러너)에서는 asyncio.to_thread로
    워커 스레드에서 호출해야 한다 (러너의 루프와 충돌 방지).
    """
    if not webm_path.lower().endswith(".webm"):
        logger.warning(f"WebM→MP4 변환 대상이 아님 — 스킵: {webm_path}")
        return None

    if integrity.verify(settings.OUTPUT_DIR, webm_path)["state"] != "ok":
        report_job(
            "conversion",
            webm_path,
            "failed",
            detail=integrity.describe(settings.OUTPUT_DIR, webm_path),
        )
        return None
    if not integrity.has_space(settings.OUTPUT_DIR, [webm_path]):
        report_job("conversion", webm_path, "failed", detail="저장 공간 부족 또는 확인 불가")
        return None
    report_job("conversion", webm_path, "running", 0.0)
    stop_heartbeat = start_job_heartbeat("conversion", webm_path)
    mp4_path = webm_path[: -len(".webm")] + ".mp4"

    stderr_text = ""
    failure_detail = ""
    try:
        rc, stderr_text = _convert_and_publish(webm_path, mp4_path)
    except Exception as e:
        # asyncio.run 실패(실행 중 루프 충돌 등) — 계약대로 원본을 보존한다
        logger.error(f"WebM→MP4 변환 실행 예외 ({webm_path}): {e}")
        rc, failure_detail = -1, str(e)
    finally:
        # 하트비트를 터미널 기록 전에 정지 — running 키가 완료 키를 덮는 경합 제거 (Task 2 패턴)
        stop_heartbeat()

    if rc != 0 or not os.path.exists(mp4_path):
        logger.error(f"WebM→MP4 변환 실패 (rc={rc}) — 원본 보존: {webm_path}")
        if stderr_text:
            logger.error(f"FFmpeg stderr: {stderr_text}")
        report_job("conversion", webm_path, "failed", detail=failure_detail or f"rc={rc}")
        return None

    logger.info(f"WebM→MP4 변환 성공 — 원본 webm 삭제: {webm_path}")
    retain = should_auto_merge("soop")
    if not integrity.finish_generated(settings.OUTPUT_DIR, [webm_path], mp4_path, retain=retain):
        report_job(
            "conversion",
            webm_path,
            "failed",
            detail=integrity.describe(settings.OUTPUT_DIR, webm_path, mp4_path),
        )
        return None
    try:
        if not retain:
            integrity.remove_verified(settings.OUTPUT_DIR, webm_path)
    except OSError as e:
        # 변환은 성공했다 — 삭제 실패는 경고만 (mp4는 이미 유효)
        logger.warning(f"변환 성공 원본 삭제 실패 ({webm_path}): {e}")
    report_job("conversion", webm_path, "completed", 100.0)
    return mp4_path


def should_auto_merge(platform: str) -> bool:
    """해당 플랫폼이 자동 병합 대상인지 — soop이고 SOOP_AUTO_MERGE가 켜져 있을 때만 True."""
    return platform == "soop" and settings.SOOP_AUTO_MERGE


def derive_base_filename(part_path: str) -> str:
    """파트 경로에서 병합 base 이름을 파생한다 — `_part<N>.webm` 접미 제거 (Ruling T7-5).

    결과는 merger._gather_soop_parts가 glob하는 `{base}_part*.*`의 base와
    정확히 일치해야 한다. 워커 네이밍 계약 밖 경로(접미 부재)는 확장자라도
    제거해 glob 패턴에 확장자가 새지 않게 한다.
    """
    # Windows에서 생성된 `\` 구분자 경로도 Linux에서 올바르게 파싱되도록 정규화
    # (2026-12-10 CI Linux 실측 — os.path.basename은 POSIX에서 `\`를 무시한다)
    basename = os.path.basename(part_path.replace("\\", "/"))
    stripped = _PART_SUFFIX_RE.sub("", basename)
    if stripped != basename:
        return stripped
    return os.path.splitext(basename)[0]
