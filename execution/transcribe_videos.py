"""영상 파일 → 대화 스크립트 텍스트 배치 변환 도구 (faster-whisper 기반).

사용 예 (faster-whisper가 설치된 Python으로 실행):
    python execution/transcribe_videos.py --folder "output/제티ジェティ"

faster_whisper/av 의존성은 변환 시점에 지연 임포트된다 —
경로/포맷/스킵 판정 등 순수 로직은 의존성 없이 어느 Python에서든 테스트 가능.
최초 large-v3 실행 시 HuggingFace에서 약 3GB 모델을 다운로드한다 (이후 캐시 재사용).
완성본은 영상과 같은 폴더의 {같은이름}.txt, 진행 중에는 .txt.part로 기록 후 이름 변경.
롱스트림 반복 루프(whisper 고질병) 방지를 위해 condition_on_previous_text=False.
faster-whisper 1.2.1은 PyAV 16+와 호환되지 않는다(av.open에서 metadata_errors 인자 제거됨) —
반드시 av<16(검증 버전: 15.1.0)을 사용할 것. GPU 없는 환경 기준 device=cpu, int8.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:  # faster_whisper는 지연 임포트 — 타입 검사용만 상수 임포트
    from faster_whisper import WhisperModel

DEFAULT_MODEL = "large-v3"
DEFAULT_LANGUAGE = "ko"
DEFAULT_COMPUTE_TYPE = "int8"
DEFAULT_BEAM_SIZE = 5
PROGRESS_LOG_INTERVAL = 50  # 세그먼트 N개마다 진행 로그 1줄


@dataclass(frozen=True)
class TranscribeConfig:
    """변환 옵션 묶음 — main에서 조립해 모델/세션에 전달한다."""

    model_id: str = DEFAULT_MODEL
    language: str = DEFAULT_LANGUAGE
    compute_type: str = DEFAULT_COMPUTE_TYPE
    beam_size: int = DEFAULT_BEAM_SIZE
    cpu_threads: int | None = None
    progress_interval: int = PROGRESS_LOG_INTERVAL


def format_timestamp(seconds: float) -> str:
    """초 단위 시각을 [HH:MM:SS] 문자열로 변환한다 (소수점 이하 버림, 음수는 0 처리)."""
    total = max(int(seconds), 0)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"[{hours:02d}:{minutes:02d}:{secs:02d}]"


def find_video_files(folder: Path) -> list[Path]:
    """폴더 안의 mp4 파일을 이름순으로 반환한다 (하위 폴더 비재귀)."""
    if not folder.is_dir():
        raise FileNotFoundError(f"대상 폴더가 없습니다: {folder}")
    return sorted(p for p in folder.glob("*.mp4") if p.is_file())


def transcript_path_for(video: Path) -> Path:
    """영상과 같은 폴더의 완성본 스크립트(.txt) 경로."""
    return video.with_suffix(".txt")


def partial_path_for(video: Path) -> Path:
    """변환 진행 중 임시 출력 경로(.txt.part) — 완료 시 .txt로 이름 변경."""
    return video.with_name(video.stem + ".txt.part")


def is_complete(video: Path) -> bool:
    """완성본 .txt가 이미 있으면 True (재실행 시 스킵 판정)."""
    return transcript_path_for(video).is_file()


def format_segment(start: float, text: str) -> str:
    """세그먼트를 '[HH:MM:SS] 대화' 한 줄 문자열로 포맷한다 (앞뒤 공백 제거)."""
    return f"{format_timestamp(start)} {text.strip()}"


def build_header(video: Path, model_id: str, language: str, compute_type: str) -> str:
    """스크립트 파일 머리 — 원본/모델/언어 메타데이터 블록."""
    return "\n".join(
        [
            "# 대화 스크립트",
            f"# 원본: {video.name}",
            f"# 모델: {model_id} (faster-whisper, {compute_type}) / 언어: {language}",
        ]
    )


def build_footer(segment_count: int, elapsed_sec: float) -> str:
    """스크립트 파일 꼬리 — 세그먼트 수/소요 시간 요약."""
    return f"# 완료: 세그먼트 {segment_count}개, 소요 {int(elapsed_sec)}초"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """CLI 인자를 파싱해 반환한다."""
    parser = argparse.ArgumentParser(
        description=(
            "영상 파일(mp4)을 faster-whisper로 변환해 타임스탬프 대화 스크립트(.txt)를 만든다."
        ),
    )
    parser.add_argument("--folder", required=True, help="변환 대상 mp4가 있는 폴더")
    parser.add_argument(
        "--model", default=DEFAULT_MODEL, help=f"whisper 모델 (기본: {DEFAULT_MODEL})"
    )
    parser.add_argument(
        "--language", default=DEFAULT_LANGUAGE, help=f"음성 언어 코드 (기본: {DEFAULT_LANGUAGE})"
    )
    parser.add_argument(
        "--compute-type",
        default=DEFAULT_COMPUTE_TYPE,
        help=f"CPU 양자화 방식 (기본: {DEFAULT_COMPUTE_TYPE})",
    )
    parser.add_argument(
        "--beam-size",
        type=int,
        default=DEFAULT_BEAM_SIZE,
        help=f"빔 서치 크기 (기본: {DEFAULT_BEAM_SIZE})",
    )
    parser.add_argument(
        "--cpu-threads",
        type=int,
        default=os.cpu_count(),
        help=f"CPU 스레드 수 (기본: 전체 논리 코어 {os.cpu_count()})",
    )
    parser.add_argument("--overwrite", action="store_true", help="완성본이 있어도 다시 변환")
    return parser.parse_args(argv)


def _ensure_utf8_stdout() -> None:
    """Windows 파이프(기본 cp949)에서 한글/가타카나 출력이 깨지지 않게 UTF-8로 재설정한다."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def load_model(config: TranscribeConfig) -> WhisperModel:
    """faster-whisper 모델을 지연 임포트해 생성한다 (최초 large-v3는 약 3GB 다운로드)."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise SystemExit(
            "faster-whisper가 설치되어 있지 않습니다. 먼저 설치하세요: pip install faster-whisper"
        ) from exc
    print(
        f"모델 로드 중: {config.model_id} "
        f"(device=cpu, compute={config.compute_type}, threads={config.cpu_threads or 4})",
        flush=True,
    )
    return WhisperModel(
        config.model_id,
        device="cpu",
        compute_type=config.compute_type,
        cpu_threads=config.cpu_threads or 4,
        num_workers=1,
    )


def _progress_line(
    video_name: str, count: int, cur_sec: float, total_sec: float, started: float
) -> str:
    """진행 상황 1줄 — 처리율 기반 남은 시간 예상을 포함한다."""
    elapsed = time.monotonic() - started
    if total_sec > 0 and cur_sec > 0:
        pct = cur_sec / total_sec * 100
        eta = elapsed / cur_sec * (total_sec - cur_sec)
        return (
            f"진행 {video_name}: {count} 세그먼트, "
            f"오디오 {cur_sec:.0f}/{total_sec:.0f}초 ({pct:.0f}%), "
            f"경과 {elapsed:.0f}초, 남음 약 {eta:.0f}초"
        )
    return f"진행 {video_name}: {count} 세그먼트, 경과 {elapsed:.0f}초"


def _write_segments(
    fh: TextIO,
    segments: object,
    config: TranscribeConfig,
    video_name: str,
    total_sec: float,
    started: float,
) -> int:
    """세그먼트를 순회하며 스크립트 줄을 기록한다. 기록된 세그먼트 수를 반환한다."""
    count = 0
    for seg in segments:
        if not seg.text.strip():
            continue
        fh.write(format_segment(seg.start, seg.text) + "\n")
        count += 1
        if count % config.progress_interval == 0:
            fh.flush()
            print(_progress_line(video_name, count, float(seg.end), total_sec, started), flush=True)
    return count


def transcribe_video(video: Path, model: WhisperModel, config: TranscribeConfig) -> int:
    """영상 1개를 변환해 .txt 완성본을 남긴다. 기록된 세그먼트 수를 반환한다."""
    started = time.monotonic()
    partial = partial_path_for(video)
    segments, info = model.transcribe(
        str(video),
        language=config.language,
        beam_size=config.beam_size,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    total_sec = float(info.duration or 0)
    with partial.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(build_header(video, config.model_id, config.language, config.compute_type))
        fh.write("\n\n")
        count = _write_segments(fh, segments, config, video.name, total_sec, started)
        fh.write("\n")
        fh.write(build_footer(count, time.monotonic() - started))
    partial.replace(transcript_path_for(video))
    return count


def _run_batch(
    videos: Sequence[Path],
    model: WhisperModel,
    config: TranscribeConfig,
    overwrite: bool,
) -> tuple[int, int, int]:
    """영상 목록을 순회 변환해 (완료, 스킵, 실패) 카운트를 반환한다."""
    done = skipped = failed = 0
    for video in videos:
        if is_complete(video) and not overwrite:
            print(f"스킵(완성본 존재): {transcript_path_for(video).name}")
            skipped += 1
            continue
        try:
            print(f"변환 시작: {video.name}", flush=True)
            count = transcribe_video(video, model, config)
            print(f"변환 완료: {transcript_path_for(video).name} (세그먼트 {count}개)", flush=True)
            done += 1
        except (
            Exception
        ) as exc:  # 개별 실패가 배치 전체를 중단시키지 않게 한다 (원인은 stderr 기록)
            failed += 1
            print(
                f"변환 실패: {video.name} — {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
    return done, skipped, failed


def main(argv: Sequence[str] | None = None) -> int:
    """배치 변환 진입점 — 성공/스킵만 있으면 0, 실패가 있으면 1, 폴더 오류는 2."""
    _ensure_utf8_stdout()
    args = parse_args(argv)
    folder = Path(args.folder)
    try:
        videos = find_video_files(folder)
    except FileNotFoundError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    if not videos:
        print(f"변환할 mp4 파일이 없습니다: {folder}")
        return 0
    config = TranscribeConfig(
        model_id=args.model,
        language=args.language,
        compute_type=args.compute_type,
        beam_size=args.beam_size,
        cpu_threads=args.cpu_threads,
    )
    model = load_model(config)
    done, skipped, failed = _run_batch(videos, model, config, overwrite=args.overwrite)
    print(f"요약: 완료 {done} / 스킵 {skipped} / 실패 {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
