"""동일 회차의 MP4 시간축 초기화 후보를 패킷 단위로 검증한다."""

import hashlib
import heapq
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from struct import Struct
from tempfile import TemporaryDirectory, TemporaryFile

from app.utils.recovery_parts import _probe

_CODEC = (
    "codec_name",
    "profile",
    "width",
    "height",
    "pix_fmt",
    "sample_rate",
    "channels",
    "channel_layout",
    "time_base",
    "extradata_hash",
)


@dataclass
class Track:
    codec: tuple
    count: int = 0
    start: float = float("inf")
    end: float = float("-inf")
    next_dts: float = 0
    step: float = 0

    def add(self, packet):
        pts, dts, step = (float(packet[k]) for k in ("pts_time", "dts_time", "duration_time"))
        if not 0 < step <= 1 or not abs(pts - dts) < 2:
            raise ValueError("패킷 시간 오류")
        if self.count and abs(dts - self.next_dts) > 0.00005:
            raise ValueError("파트 내부 불연속")
        if not self.count and "K" not in packet["flags"]:
            raise ValueError("시작 키프레임 없음")
        self.start = min(self.start, pts)
        self.end = max(self.end, pts + step)
        self.next_dts = dts + step
        self.step = max(self.step, step)
        self.count += 1


@dataclass(frozen=True)
class PartTiming:
    path: Path
    tracks: tuple[Track, ...]
    duration: float
    hashes: tuple


def _packets(path, *options):
    fields = "stream_index,pts_time,dts_time,duration_time,flags,data_hash"
    with TemporaryFile() as data, TemporaryFile() as errors:
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_packets",
                *options,
                "-show_entries",
                f"packet={fields}",
                "-show_data_hash",
                "sha256",
                "-of",
                "compact",
                path,
            ],
            stdout=data,
            stderr=errors,
            check=True,
            timeout=900,
        )
        if errors.tell():
            raise ValueError("패킷 조회 실패")
        data.seek(0)
        for line in data:
            yield dict(
                field.split("=", 1)
                for field in line.decode("ascii").strip().split("|")
                if "=" in field
            )


def _last_duration(path, stream, packet):
    # 일부 ffprobe는 MP4 편집 목록의 시작 지연을 마지막 샘플에서 다시 뺀다.
    start = float(stream["start_time"])
    end = float(packet["dts_time"]) + float(packet["duration_time"])
    if start <= 0 or abs(end - float(stream["duration"])) > 0.00005:
        return
    last = None
    count = 0
    for raw in _packets(path, "-ignore_editlist", "1", "-select_streams", str(stream["index"])):
        last = raw
        count += 1
    if (
        last
        and count == int(stream["nb_frames"])
        and last["data_hash"] == packet["data_hash"]
        and abs(float(last["duration_time"]) - float(packet["duration_time"]) - start) <= 0.00005
    ):
        packet["duration_time"] = last["duration_time"]


def _present(queue, previous):
    start, length = heapq.heappop(queue)
    if previous is not None and abs(start - previous) > 0.00005:
        raise ValueError("표시 시각 중복 또는 공백")
    return start + length


def inspect_part(path: Path, hashes=None, observe=None) -> PartTiming:
    meta = _probe(
        path,
        "-protocol_whitelist",
        "file",
        "-show_streams",
        "-show_format",
        "-show_data_hash",
        "sha256",
    )
    streams = meta["streams"]
    if "mp4" not in meta["format"]["format_name"].split(",") or [
        s["codec_name"] for s in streams
    ] != ["h264", "aac"]:
        raise ValueError("지원하지 않는 컨테이너 또는 트랙")
    tracks = tuple(Track(tuple(s.get(k) for k in _CODEC)) for s in streams)
    hashes = hashes or [hashlib.sha256() for _ in tracks]
    queues = [[], []]
    ends = [None, None]
    for packet in _packets(path):
        index = int(packet["stream_index"])
        if observe and tracks[index].count + 1 == int(streams[index].get("nb_frames", 0)):
            _last_duration(path, streams[index], packet)
        tracks[index].add(packet)
        heapq.heappush(queues[index], (float(packet["pts_time"]), float(packet["duration_time"])))
        if len(queues[index]) > 32:
            ends[index] = _present(queues[index], ends[index])
        if observe:
            observe(
                index,
                float(packet["pts_time"]),
                float(packet["dts_time"]),
                float(packet["duration_time"]),
            )
        hashes[index].update(bytes.fromhex(packet["data_hash"].split(":")[1]))
    for i, queue in enumerate(queues):
        while queue:
            ends[i] = _present(queue, ends[i])
    video, audio = tracks
    if not all(t.count and t.codec[-1] for t in tracks):
        raise ValueError("트랙 정보 부족")
    if (
        max(abs(video.start - audio.start), abs(video.end - audio.end))
        > max(video.step, audio.step) + 0.00005
    ):
        raise ValueError("트랙 경계 불일치")
    return PartTiming(path, tracks, video.end - video.start, tuple(h.digest() for h in hashes))


def plan_join(parts):
    if len(parts) < 2:
        raise ValueError("파트 부족")
    for left, right in zip(parts[:-1], parts[1:], strict=True):
        # 시작점이 같거나 증가하면 실제 구간 겹침과 구별할 수 없어 보류한다.
        for a, b in zip(left.tracks, right.tracks, strict=True):
            if a.codec != b.codec or b.start >= a.start or b.start > 3 or b.start < 0:
                raise ValueError("시간축 초기화 근거 부족")
    return parts


def _verified_output(plan, output, files):
    timing = Struct("ddd")
    hashes = [hashlib.sha256(), hashlib.sha256()]
    elapsed = 0

    def save(index, pts, dts, duration):
        files[index].write(timing.pack(pts + shift, dts + shift, duration))

    for part in plan:
        shift = elapsed - part.tracks[0].start
        if inspect_part(part.path, hashes, save).tracks != part.tracks:
            raise ValueError("입력 변경")
        elapsed += part.duration
    for stream in files:
        stream.seek(0)
    origin = None

    def check(index, pts, dts, duration):
        nonlocal origin
        raw = files[index].read(timing.size)
        if len(raw) != timing.size:
            raise ValueError("추가 패킷")
        p, d, length = timing.unpack(raw)
        if origin is None:
            origin = pts - p
        if max(abs(pts - p - origin), abs(dts - d - origin), abs(duration - length)) > 0.00005:
            raise ValueError("패킷 시간축 변경")

    result = inspect_part(output, observe=check)
    if result.hashes != tuple(h.digest() for h in hashes):
        raise ValueError("패킷 내용 불일치")
    return result


def verify_join(plan, output):
    with TemporaryFile() as video, TemporaryFile() as audio:
        result = _verified_output(plan, output, (video, audio))
    for i, track in enumerate(result.tracks):
        if track.codec != plan[0].tracks[i].codec or track.count != sum(
            p.tracks[i].count for p in plan
        ):
            raise ValueError("트랙 구성 변경")
        if abs(track.end - track.start - sum(p.duration for p in plan)) > track.step + 0.00005:
            raise ValueError("누적 시간 오차")
    elapsed = 0
    for part in plan[:-1]:
        elapsed += part.duration
        _ffmpeg(
            "-ss", str(max(0, elapsed - 1)), "-i", output, "-t", "2", "-map", "0", "-f", "null", "-"
        )


def _ffmpeg(*args):
    subprocess.run(
        [os.getenv("FFMPEG_PATH") or "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", *args],
        check=True,
        timeout=900,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def join(plan, output):
    """비공개 임시 경로에만 출력한다. 검증 실패 시 호출자가 공개를 막는다."""
    with TemporaryDirectory(dir=output.parent) as folder:
        listing = Path(folder) / "parts.txt"
        lines = []
        for i, part in enumerate(plan_join(plan)):
            os.link(part.path, listing.parent / f"part{i}")
            lines.append(f"file part{i}\nduration {part.duration:.9f}\n")
        listing.write_text("".join(lines), encoding="ascii")
        _ffmpeg(
            "-f",
            "concat",
            "-safe",
            "1",
            "-auto_convert",
            "0",
            "-i",
            listing,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-movie_timescale",
            "48000",
            output,
        )
        verify_join(plan, output)
