"""복구 파트에만 적용하는 보수적 시간축 검사와 비덮어쓰기 병합."""

import json
import math
import os
import re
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
    # 짧은 TS에서 구간 탐색이 끝부분을 누락하면 첫 3초가 끝으로 오인된다.
    tail = f"{start + duration - 10:.6f}%"
    packets = _packets(path, f"%+3,{tail}" if duration > 60 else "%")
    bounds = {s["codec_type"]: _bounds(s, packets) for s in streams}
    if duration > 60 and any(abs(end - start - duration) > 1 for _, _, end, _ in bounds.values()):
        packets.extend(_packets(path, tail))
        bounds = {s["codec_type"]: _bounds(s, packets) for s in streams}
        if any(abs(end - start - duration) > 1 for _, _, end, _ in bounds.values()):
            raise ValueError("끝 패킷 미확인")
    return bounds


def _packets(path, interval):
    return _probe(
        path,
        "-read_intervals",
        interval,
        "-show_entries",
        "packet=stream_index,dts_time,duration_time",
    )["packets"]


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


_CLOCK = re.compile(rb"Adjusted ts offset for Input #1 by (-?\d{1,10}) us to sync with Input #0\.")


def youtube_clock_evidence(stderr):
    """단일 입력 쌍의 FFmpeg 보정 기록만 전달한다."""
    matches = list(_CLOCK.finditer(stderr))
    return matches[0].group() if len(matches) == 1 else b""


def youtube_tracks_aligned(path, stderr=b""):
    """시작은 실제 보정량과 비교하고 끝은 기존 250ms 제한을 유지한다."""
    try:
        streams = _probe(path, "-show_entries", "stream=codec_type,start_time,duration")["streams"]
        edges = {}
        for stream in streams:
            kind = stream["codec_type"]
            if kind not in ("video", "audio"):
                continue
            start = float(stream["start_time"])
            duration = float(stream["duration"])
            if kind in edges or not math.isfinite(start + duration) or duration <= 0:
                return False
            edges[kind] = (start, start + duration)
        video, audio = edges["video"], edges["audio"]
        if abs(audio[1] - video[1]) > 0.25:
            return False
        delta = audio[0] - video[0]
        clock = _CLOCK.fullmatch(youtube_clock_evidence(stderr))
        if not clock:
            return abs(delta) <= 0.25
        expected = int(clock[1]) / 1_000_000
        # 한 세그먼트 수준을 넘는 공백은 보정 기록이 있어도 보호한다.
        return abs(expected) <= 2.05 and abs(delta - expected) <= 0.05
    except _INVALID:
        return False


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


def _order(path):
    streams = _probe(path, "-show_streams")["streams"]
    return tuple(s["codec_type"] for s in streams)


def _stage(path, destination, order):
    """concat은 인덱스로 연결하므로 트랙 순서가 다른 TS만 재배치한다."""
    if not order or _order(path) == order:
        os.link(path, destination)
        return
    if sorted(order) != ["audio", "video"]:
        raise ValueError("트랙 구성 불명")
    maps = [arg for kind in order for arg in ("-map", f"0:{kind[0]}:0")]
    subprocess.run(
        [
            os.getenv("FFMPEG_PATH") or "ffmpeg",
            "-nostdin",
            "-n",
            "-v",
            "error",
            "-xerror",
            "-copyts",
            "-protocol_whitelist",
            "file",
            "-f",
            "mpegts",
            "-i",
            path,
            *maps,
            "-c",
            "copy",
            "-mpegts_copyts",
            "1",
            "-f",
            "mpegts",
            destination,
        ],
        check=True,
        timeout=120,
        stderr=subprocess.DEVNULL,
    )


def merge_recovery_parts(parts: list[str], target: str) -> bool:
    """별도 출력에만 확정하고 모든 입력을 유지한다."""
    if os.path.lexists(target) or not continuous_parts(parts):
        return False
    try:
        with TemporaryDirectory(dir=Path(target).parent) as folder:
            root = Path(folder)
            names = []
            order = _order(parts[0]) if any(Path(p).suffix == ".piece" for p in parts) else None
            for n, path in enumerate(parts):
                name = f"part{n}"
                _stage(path, root / name, order)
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
