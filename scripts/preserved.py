"""회차별 보호 사본 작업. 경로는 출력 루트 기준으로만 보관한다."""

import json
import logging
import os
import re
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, TemporaryFile

from scripts import media_integrity as mi
from scripts import recovery_job

logger = logging.getLogger(__name__)


def retry_name(path):
    return bool(re.search(r"(?:^retry-[a-f0-9-]{32,36}|_retry\d{2,})\.ts$", Path(path).name, re.I))


def ticket(root, rid):
    if not isinstance(rid, str) or not re.fullmatch("[a-f0-9]{32}", rid):
        raise ValueError("recording_id")
    store = Path(root).resolve() / ".integrity"
    if store.is_symlink():
        raise ValueError("store")
    return store / (rid + ".preserve")


def save(path, data):
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(data, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def close_writer(root, rid, path, pid, created, code, *, observed):
    """직접 기다린 자식의 종료만 파일 신원에 결합한다."""
    ticket(root, rid)
    marker, source = mi._record(root, path)
    if (
        not isinstance(pid, int)
        or not isinstance(created, (float, int))
        or not isinstance(code, int)
    ):
        return
    identity = mi._identity(path)
    if not identity[1] or identity[:2] != observed:
        raise ValueError("writer_changed")
    save(
        marker.with_suffix(".closed"),
        dict(
            recording_id=rid,
            source=source,
            pid=pid,
            created=created,
            exit=code,
            identity=identity,
            closed_at=time.time(),
        ),
    )


def closed(root, rid, path, identity):
    try:
        marker, source = mi._record(root, path)
        data = json.loads(marker.with_suffix(".closed").read_text("ascii"))
        return (
            data["recording_id"] == rid
            and data["source"] == source
            and data["pid"] > 0
            and data["created"] > 0
            and isinstance(data["exit"], int)
            and mi._identity(path) == identity == data["identity"]
        )
    except mi.ERRORS:
        return False


def ts_sources(identities):
    """보호 티켓과 회차 이력에 쓸 TS 식별자 쌍을 빈 재연결 파일까지 순서대로 반환한다."""
    return [(p, i) for p, i in identities.items() if Path(p).suffix.lower() == ".ts"]


def record(root, rid, identities, reason, code, merge, gaps=()):
    """회차별 최초 인계만 발행한다. 접수와 완료는 작업자가 별도로 기록한다."""
    path = ticket(root, rid)
    sources = ts_sources(identities)
    parts = [
        dict(source=mi._record(root, p)[1], identity=i, phase=mi._read(root, p).get("phase"))
        for p, i in sources
    ]
    if not parts:
        return None
    data = dict(
        recording_id=rid,
        parts=parts,
        reason=reason,
        confirmed=reason == "confirmed_end",
        exit=code,
        merge=merge,
        ended_at=time.time(),
        state="review",
        gaps=[
            dict(
                after=i,
                missing=g.get("missing_seconds"),
                remaining=g.get("remaining_seconds"),
                pieces=[
                    mi._record(root, p)[1] for p in g.get("parts", []) if str(p).endswith(".piece")
                ],
            )
            for i, g in enumerate(gaps, 1)
        ],
    )
    if any(closed(root, rid, p, i) for p, i in sources):
        data["state"] = "waiting"
    with suppress(FileExistsError):
        recovery_job._publish(path, data)
    return path


def read(path):
    if path.is_symlink():
        raise ValueError("link")
    data = json.loads(path.read_text("ascii"))
    if (
        not isinstance(data, dict)
        or data["recording_id"] != path.stem
        or not isinstance(data["parts"], list)
        or not data["parts"]
        or any(
            not isinstance(p, dict) or not isinstance(p.get("source"), str) for p in data["parts"]
        )
    ):
        raise ValueError("ticket")
    return data


def packet_bounds(path, count):
    """TS 컨테이너의 추정 길이 대신 실제 표시 시각과 마지막 샘플을 센다."""
    bounds = [[0, float("inf"), float("-inf"), float("-inf")] for _ in range(count)]
    with TemporaryFile() as f:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_packets",
                "-show_entries",
                "packet=stream_index,pts_time,dts_time,duration_time",
                "-of",
                "csv=p=0",
                path,
            ],
            stdout=f,
            stderr=subprocess.PIPE,
            check=True,
            timeout=1800,
        )
        if result.stderr:
            raise ValueError("packet")
        f.seek(0)
        for line in f:
            if not line.strip():
                continue
            idx, p, d, length = line.split(b",")[:4]
            pts, dts, duration = float(p), float(d), float(length)
            if not 0 <= int(idx) < count or not duration > 0:
                raise ValueError("duration")
            row = bounds[int(idx)]
            if not dts > row[3]:
                raise ValueError("dts")
            row[:] = [row[0] + 1, min(row[1], pts), max(row[2], pts + duration), dts]
    return bounds


def tracks(path):
    """복사 전후 트랙 순서·실제 패킷 수와 시작/끝을 비교한다."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-count_packets",
            "-show_entries",
            "format=format_name:stream=codec_type,codec_name,start_time,duration,nb_read_packets",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        check=True,
        timeout=1800,
    )
    info = json.loads(result.stdout)
    if result.stderr or not set(info["format"]["format_name"].split(",")) & {"mpegts", "mp4"}:
        raise ValueError("probe")
    items = info["streams"]
    if not any(s["codec_type"] == "video" for s in items):
        raise ValueError("video")
    return [
        (s["codec_type"], s["codec_name"], n, start, end - start)
        for s, (n, start, end, _) in zip(items, packet_bounds(path, len(items)), strict=True)
    ]


def _report(path, data, part, phase, sample=None):
    """검사와 분리된 임시 표시용 스냅샷. 티켓의 판정·복구에는 쓰지 않는다."""
    try:
        save(
            path.with_suffix(".progress"),
            dict(
                attempt=data["attempt"],
                part_index=data["part_index"],
                phase=phase,
                timings=part["timings"],
                updated_at=time.time(),
                **(sample or {}),
            ),
        )
    except mi.ERRORS as exc:
        logger.warning("보호 변환 진행 표시 실패: %s", type(exc).__name__)


def _snapshot(path, data):
    marker = path.with_suffix(".progress")
    if data["state"] != "running" or marker.is_symlink() or not marker.is_file():
        return {}
    sample = json.loads(marker.read_text("ascii"))
    if not isinstance(sample, dict) or sample.get("attempt") != data.get("attempt", 0):
        return {}
    if not number(sample.get("updated_at")) or not 0 <= time.time() - sample["updated_at"] <= 60:
        return {}
    return sample


def number(value):
    return isinstance(value, (float, int)) and 0 <= value <= 10**16


def timings(values):
    keys = (
        "probe",
        "copy",
        "verify",
        "video",
        "audio",
        "publish",
        "remuxing",
        "checking_source",
        "checking_output",
        "waiting_check",
        "finalizing",
        "merge",
        "analysis",
    )
    if not isinstance(values, dict):
        return {}
    return {k: values[k] for k in keys if number(values.get(k))}


def status(root, rid):
    """실행 중인 보호 작업의 경로 없는 표시 정보만 반환한다."""
    try:
        path = ticket(root, rid)
        data = read(path)
        if (
            data["state"] not in ("waiting", "running")
            or recovering(path)
            or not number(data.get("ended_at"))
        ):
            return None
        sample = _snapshot(path, data)
        index = sample.get("part_index", data.get("part_index", 1))
        if not isinstance(index, int) or not 1 <= index <= len(data["parts"]):
            return None
        part = data["parts"][index - 1]
        if mi._record(root, Path(root) / part["source"])[1] != part["source"]:
            return None
        return _status_fields(data, sample, index, part)
    except mi.ERRORS:
        return None


def _status_fields(data, sample, index, part):
    phase = sample.get("phase", "waiting" if data["state"] == "waiting" else "unconfirmed")
    if phase not in (
        "probe",
        "copy",
        "verify",
        "checking_output",
        "publish",
        "waiting",
        "unconfirmed",
    ):
        return None
    fields = {
        k: sample[k]
        for k in (*mi.PROGRESS_FIELDS, "percent", "progress_known")
        if number(sample.get(k))
    }
    if sample.get("track") in ("video", "audio"):
        fields["track"] = sample["track"]
    return dict(
        kind="preserved",
        recording_id=data["recording_id"],
        path=Path(part["source"]).name,
        state="running" if data["state"] == "running" else "queued",
        phase=phase,
        part_index=index,
        copy_total=len(data["parts"]),
        attempt=data["attempt"] if number(data.get("attempt")) else 0,
        updated_at=sample.get("updated_at", data["ended_at"]),
        queued_at=data["ended_at"],
        started_at=data.get("accepted_at") if sample and number(data.get("accepted_at")) else None,
        next_at=data.get("next_at") if number(data.get("next_at")) else None,
        timings=timings(sample.get("timings")),
        **fields,
    )


def verify(source, target, path, data, part):
    start = time.monotonic()
    _report(path, data, part, "verify")
    output = tracks(target)
    shift = output[0][3] - source[0][3]
    for a, b in zip(source, output, strict=True):
        # MP4 편집 목록 밀리초 단위 반올림: 양쪽 경계 합계 최대 2ms.
        if (
            a[:3] != b[:3]
            or a[2] <= 0
            or not a[4] > 0
            or not abs(b[3] - a[3] - shift) <= 0.002
            or not abs(b[4] - a[4]) <= 0.002
        ):
            raise ValueError("timeline")
    part["timings"]["verify"] = round(time.monotonic() - start, 4)
    _report(path, data, part, "checking_output")
    with mi._sample_publisher(
        lambda sample: _report(path, data, part, "checking_output", sample)
    ) as push:
        result = mi._inspect(target, on_progress=push)
    part["timings"].update(result.get("timings", {}))
    quality = result.get("quality", {})
    for kind in ("video", "audio"):
        counts = [row[2] for row in output if row[0] == kind]
        if len(counts) == 1:
            quality[kind + "_packets"] = counts[0]
    part["quality"] = quality
    if result["state"] != "ok":
        part["error_track"] = result.get("track")
        part["error_position"] = result.get("position")
        raise ValueError("decode")


def _publish(root, path, data, part, src, dst):
    part["stage"] = "probe"
    _report(path, data, part, "probe")
    start = time.monotonic()
    source = tracks(src)
    part["timings"]["probe"] = round(time.monotonic() - start, 4)
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "output.mp4"
        part["stage"] = "copy"
        _report(path, data, part, "copy")
        start = time.monotonic()
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-n",
                "-protocol_whitelist",
                "file",
                "-i",
                src,
                "-map",
                "0",
                "-c",
                "copy",
                temp,
            ],
            check=True,
            timeout=7200,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        part["timings"]["copy"] = round(time.monotonic() - start, 4)
        part["stage"] = "verify"
        verify(source, temp, path, data, part)
        _report(path, data, part, "publish")
        start = time.monotonic()
        if not closed(root, path.stem, src, part["identity"]):
            return "changed"
        part["reservation"] = mi._read(root, dst).get("identity")
        part.update(stage="publish", target=mi._record(root, dst)[1], media=mi._identity(temp))
        save(path, data)
        mi._write(
            root,
            dst,
            phase="partial",
            identity=part["media"],
            recording_id=path.stem,
            source=part["source"],
        )
        os.link(temp, dst)
        part["timings"]["publish"] = round(time.monotonic() - start, 4)
        return "ok"


def named(first, suffix, rid):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", first.stem).rstrip(". ") or "capture"
    if re.fullmatch(r"(?i:con|prn|aux|nul|com\d|lpt\d)", stem):
        stem = "_" + stem
    while len(stem.encode()) > 180:
        stem = stem[:-1]
    target = first.with_name(stem + suffix)
    if os.path.lexists(target):
        target = first.with_name(stem + "_" + rid[:12] + suffix)
    return target


def convert(root, path, data, index, part):
    src = root / part["source"]
    if src.suffix.lower() != ".ts" or not closed(root, path.stem, src, part["identity"]):
        return "unconfirmed"
    if not src.stat().st_size:
        return "empty"
    first = root / data["parts"][0]["source"]
    mi._record(root, first)
    suffix = ".mp4" if len(data["parts"]) == 1 else f"_part{index:02}.mp4"
    dst = named(first, suffix, path.stem)
    if part.get("target"):
        dst = root / part["target"]
        if (
            mi._record(root, dst)[1] != part["target"]
            or dst.parent != first.parent
            or dst.suffix != ".mp4"
        ):
            return "conflict"
    with mi.claim(root, src) as held, mi.claim(root, dst) as output:
        if not held or not output:
            return "locked"
        if mi._read(root, src).get("phase") != "partial":
            return "protected"
        time.sleep(0.25)
        if not closed(root, path.stem, src, part["identity"]):
            return "changed"
        if part.get("media") and os.path.lexists(dst):
            if (
                part.get("target") == mi._record(root, dst)[1]
                and part["media"] == mi._identity(dst)
                and mi._read(root, dst).get("phase") == "partial"
            ):
                verify(tracks(src), dst, path, data, part)
                if closed(root, path.stem, src, part["identity"]) and part["media"] == mi._identity(
                    dst
                ):
                    return "ok"
            return "conflict"
        old = mi._read(root, dst)
        reserved = (
            part.get("stage") == "publish"
            and old.get("phase") == "partial"
            and old.get("recording_id") == path.stem
            and old.get("identity")
            and old["identity"] in (part.get("media"), part.get("reservation"))
            and old.get("source") == part["source"]
        )
        if os.path.lexists(dst) or (old and not reserved):
            return "conflict"
        if not mi.has_space(root, [src]):
            return "space"
        return _publish(root, path, data, part, src, dst)


def pending(root):
    store = Path(root) / ".integrity"
    if store.is_symlink():
        return
    for path in store.glob("*.preserve"):
        try:
            data = read(path)
            if (
                data["state"] in ("waiting", "running")
                and data.get("next_at", 0) <= time.time()
                and not recovering(path)
            ):
                yield path
        except mi.ERRORS:
            logger.warning("보호 작업 읽기 실패")


def recovering(path):
    reset = path.with_suffix(".recover")
    if not reset.exists():
        return False
    if reset.with_suffix(".joined").exists() or recovery_job.result(reset) != "needs_review":
        return True
    try:
        target = recovery_job._target(path.parent.parent, reset, read(reset))
        return os.path.lexists(target) or os.path.lexists(target.with_suffix(".segments.json"))
    except (*mi.ERRORS, IndexError):
        return True


def run(root, rid):
    root = Path(root).resolve()
    path = ticket(root, rid)
    try:
        with mi._lock(path.parent / "preserved.lock"):
            data = read(path)
            if recovering(path):
                return {"state": "recovering"}
            if data["state"] not in ("waiting", "running") or data.get("next_at", 0) > time.time():
                return data
            data.update(state="running", accepted_at=time.time(), attempt=time.time_ns() // 1000)
            save(path, data)
            for index, part in enumerate(data["parts"], 1):
                data["part_index"] = index
                part["timings"] = {}
                for key in ("quality", "error_track", "error_position"):
                    part.pop(key, None)
                try:
                    part["result"] = convert(root, path, data, index, part)
                except mi.ERRORS as exc:
                    part["result"] = part.get("stage", "input") + "_failed"
                    logger.warning(
                        "회차=%s 단계=%s 오류=%s", rid, part["result"], type(exc).__name__
                    )
                save(path, data)
            data["completed"] = sum(p["result"] == "ok" for p in data["parts"])
            data["state"] = "completed" if data["completed"] == len(data["parts"]) else "review"
            if any(p["result"] in ("locked", "space") for p in data["parts"]):
                attempts = data.get("attempts", 0) + 1
                if attempts <= 4:
                    data.update(
                        state="waiting",
                        attempts=attempts,
                        next_at=time.time() + 30 * 2 ** (attempts - 1),
                    )
            save(path, data)
            with suppress(OSError):
                path.with_suffix(".progress").unlink(missing_ok=True)
            return data
    except BlockingIOError:
        return {"state": "locked"}


def retry(root, rid):
    path = ticket(root, rid)
    with mi._lock(path.parent / "preserved.lock"):
        data = read(path)
        if data["state"] not in ("review", "waiting") or recovering(path):
            raise ValueError("busy")
        data.update(state="waiting", attempts=0, next_at=0)
        save(path, data)


def _published(root, part):
    try:
        target = Path(root) / part["target"]
        return (
            mi._record(root, target)[1] == part["target"]
            and mi._identity(target) == part["media"]
            and mi._read(root, target).get("phase") == "partial"
        )
    except mi.ERRORS:
        return False


def summary(root, rid):
    try:
        path = ticket(root, rid)
        if not path.exists() or recovering(path):
            return {}
        data = read(path)
        failed = [p.get("result") for p in data["parts"] if p.get("result") not in (None, "ok")]
        done = [p for p in data["parts"] if p.get("result") == "ok"]
        count = sum(_published(root, p) for p in done)
        changed = count != len(done)
        return dict(
            recording_id=rid,
            copy_state="review" if changed else data["state"],
            copy_total=len(data["parts"]),
            copy_done=count,
            copy_error="conflict" if changed else failed[-1] if failed else None,
            next_at=data.get("next_at"),
            retryable=data["state"] == "review",
        )
    except mi.ERRORS:
        return {}


def restore(root, active):
    """시작 시 재부착 대상이 아닌 종료 증명만 복구한다. 파일명으로 합치지 않는다."""
    root = Path(root).resolve()
    store = root / ".integrity"
    if store.is_symlink():
        return
    groups = {}
    for marker in store.glob("*.closed"):
        try:
            if marker.is_symlink():
                continue
            item = json.loads(marker.read_text("ascii"))
            rid = item["recording_id"]
            if rid in active or ticket(root, rid).exists():
                continue
            src = root / item["source"]
            if src.suffix.lower() != ".ts" or not closed(root, rid, src, item["identity"]):
                continue
            with mi.claim(root, src) as held:
                if not held or mi._read(root, src).get("phase") not in ("partial", "recording"):
                    continue
                if not closed(root, rid, src, item["identity"]):
                    continue
                if mi._read(root, src)["phase"] == "recording":
                    mi._write(root, src, phase="partial", identity=item["identity"])
                groups.setdefault(rid, []).append((item["closed_at"], src, item["identity"]))
        except mi.ERRORS:
            logger.warning("종료 기록 확인 실패")
    for rid, items in groups.items():
        record(root, rid, {p: i for _, p, i in sorted(items)}, "end_unknown", None, "interrupted")


def preview(root):
    """기존 자료는 변경 없이 후보와 제외 사유만 반환한다."""
    root = Path(root).resolve()
    store = root / ".integrity"
    for src in root.rglob("*.ts"):
        if store in src.parents or src.is_symlink():
            continue
        reason = "unconfirmed"
        if store.is_dir() and not store.is_symlink():
            try:
                marker = mi._record(root, src)[0].with_suffix(".closed")
                if marker.is_file() and not marker.is_symlink():
                    rid = json.loads(marker.read_text("ascii"))["recording_id"]
                    if closed(root, rid, src, mi._identity(src)):
                        reason = "registered" if ticket(root, rid).exists() else "closed"
            except mi.ERRORS:
                reason = "invalid"
        yield dict(name=src.name, reason=reason)
