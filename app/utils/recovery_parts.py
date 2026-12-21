"""복구 파트에만 적용하는 보수적 시간축 검사와 비덮어쓰기 병합."""

import json
import math
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def _probe(path, *options):
    raw = subprocess.check_output(
        ["ffprobe", "-v", "error", *options, "-of", "json", path],
        timeout=30,
        stderr=subprocess.DEVNULL,
    )
    return json.loads(raw)


def _inspect(path):
    meta = _probe(path, "-show_streams", "-show_format")
    streams = meta["streams"]
    if len(streams) != 2 or {s["codec_type"] for s in streams} != {"video", "audio"}:
        raise ValueError("영상·음성 한 쌍 필요")
    start = float(meta["format"]["start_time"])
    duration = float(meta["format"]["duration"])
    if not math.isfinite(start + duration) or start <= 0 or duration <= 0:
        raise ValueError("원본 시간축 미확인")
    interval = f"%+3,{start + duration - 4}%" if duration > 7 else "%"
    packets = _probe(
        path,
        "-read_intervals",
        interval,
        "-show_entries",
        "packet=stream_index,dts_time,duration_time",
    )["packets"]
    return {s["codec_type"]: _bounds(s, packets) for s in streams}


def _bounds(stream, packets):
    selected = [p for p in packets if p["stream_index"] == stream["index"]]
    first, last = selected[0], selected[-1]
    frame = float(last["duration_time"])
    start, end = float(first["dts_time"]), float(last["dts_time"]) + frame
    if not 0 < frame <= 0.25 or not 0 < start < end or not math.isfinite(end):
        raise ValueError("패킷 시간축 미확인")
    codec = tuple(
        stream.get(k)
        for k in (
            "codec_name",
            "profile",
            "width",
            "height",
            "sample_rate",
            "channels",
            "time_base",
        )
    )
    return codec, start, end, frame


_INVALID = (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError)


def continuous_parts(parts: list[str]) -> bool:
    """두 트랙의 경계가 각각 한 프레임 이내인지 확인한다."""
    if len(parts) < 2:
        return False
    try:
        previous = _inspect(parts[0])
        for path in parts[1:]:
            current = _inspect(path)
            for track, (codec, _, end, frame) in previous.items():
                other, start, _, step = current[track]
                if codec != other or abs(start - end) > min(frame, step) + 1e-6:
                    return False
            previous = current
        return True
    except _INVALID:
        return False


def merge_recovery_parts(parts: list[str], target: str) -> bool:
    """별도 출력에만 확정하고 모든 입력을 유지한다."""
    if os.path.lexists(target) or not continuous_parts(parts):
        return False
    try:
        with TemporaryDirectory(dir=Path(target).parent) as folder:
            root = Path(folder)
            names = []
            for n, path in enumerate(parts):
                name = f"part{n}"
                os.link(path, root / name)
                names.append(f"file {name}\n")
            listing = root / "list.txt"
            listing.write_text("".join(names), encoding="ascii")
            output = root / ("merged" + Path(target).suffix)
            _join(listing, output, parts)
            os.link(output, target)
            return True
    except _INVALID:
        return False


def _join(listing, output, parts):
    subprocess.run(
        [
            os.getenv("FFMPEG_PATH") or "ffmpeg",
            "-nostdin",
            "-n",
            "-v",
            "error",
            "-xerror",
            "-f",
            "concat",
            "-safe",
            "1",
            "-i",
            listing,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            output,
        ],
        timeout=600,
        check=True,
        stderr=subprocess.DEVNULL,
    )
    meta = _probe(output, "-show_format", "-show_streams")
    expected = sum(float(_probe(p, "-show_format")["format"]["duration"]) for p in parts)
    actual = float(meta["format"]["duration"])
    if {s["codec_type"] for s in meta["streams"]} != {"video", "audio"} or not abs(
        actual - expected
    ) < 0.25:
        raise ValueError("병합 검증 실패")
