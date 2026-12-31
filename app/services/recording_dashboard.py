"""녹화 제어와 독립적인 세션별 저장 속도와 최근 검사 결과."""

import asyncio
import json
import math
import os
import re
import subprocess
import time
from collections import deque
from pathlib import Path
from threading import Lock

from app.core.config import settings
from app.core.logger import logger
from app.services import recording_history as history
from app.utils.async_tasks import spawn_background_task
from scripts import media_integrity as integrity
from scripts import preserved, recovery_job

_history = deque(maxlen=10)
_refresh = Lock()
_processing = {}


def begin_processing(result, name):
    _processing[result.recording_id] = dict(
        recording_id=result.recording_id,
        path=name,
        state="running",
        kind="recovery",
        phase="recovering",
        updated_at=result.capture_ended_at,
    )


def processing_jobs():
    return list(_processing.values())


def attach_recordings(jobs):
    """보호 작업은 실제 티켓으로 식별하고, 확인한 회차만 이름을 붙인다."""
    with _refresh:
        names = {row["_rid"]: row["name"] for row, _ in _history if "_rid" in row}
        sources = [(row["_rid"], p) for row, _ in _history for p in row.get("_sources", ())]
    ids = set(names)
    output = []
    for job in jobs:
        path = Path(str(job.get("path", "")))
        identity = job.pop("source_identity", None)
        if identity and job.get("state") in ("running", "queued", "remuxing"):
            matches = [
                rid
                for rid, p in sources
                if p["_id"] == identity and Path(settings.OUTPUT_DIR) / p["_path"] == path
            ]
            if len(matches) == 1:
                job.update(recording_id=matches[0], name=names[matches[0]])
        if path.suffix in (".preserve", ".recover") and re.fullmatch("[a-f0-9]{32}", path.stem):
            if path.suffix == ".preserve":
                ids.add(path.stem)
                continue
            job.update(recording_id=path.stem, path=names.get(path.stem, "병합 복구"), kind="merge")
        output.append(job)
    for rid in ids:
        if status := preserved.status(settings.OUTPUT_DIR, rid):
            status["name"] = names.get(rid)
            output.append(status)
    return output


def finish_processing(result, name):
    _processing.pop(result.recording_id, None)
    remember(result, name)


class Sampler:
    def __init__(self):
        self.samples = deque()
        self.key = self.rate = None
        self.delayed = False
        self.probed = None
        self.quality = {}

    async def probe(self, key):
        values = await asyncio.to_thread(header_quality, settings.OUTPUT_DIR, key)
        if self.key == self.probed == key:
            self.quality = values

    def sample(self, path, now):
        """현재 파일 크기와 초당 저장 바이트를 반환한다. 중복 조회는 표본을 유지한다."""
        try:
            if not path:
                raise ValueError
            stat = Path(path).stat()
        except (OSError, ValueError, TypeError):
            self.samples.clear()
            self.delayed = False
            return None, None
        key = (path, stat.st_dev, stat.st_ino)
        size = stat.st_size
        if self.samples:
            at, last = self.samples[-1]
            if self.key != key or size < last or not 0 <= now - at <= 15:
                self.samples.clear()
            elif now - at < 1:
                return size, self.rate
        if not self.samples or size > self.samples[-1][1]:
            self.last_growth = now
        self.key = key
        self.delayed = now - self.last_growth >= 30
        self.samples.append((now, size))
        while now - self.samples[0][0] > 15:
            self.samples.popleft()
        start, initial = self.samples[0]
        self.rate = (size - initial) / (now - start) if now > start else None
        return size, self.rate


def estimate(free_gb, rates):
    """모든 활성 녹화의 속도가 유효할 때만 5GiB를 남기는 예상 초를 반환한다."""
    if free_gb is None or not rates or not all(rates):
        return None
    return int(max(0, free_gb - 5) * 1024**3 / sum(rates))


def metrics(recovery):
    count = getattr(recovery, "reconnects", None)
    gaps = recovery.gaps if isinstance(count, int) else []
    result = {"reconnects": count if isinstance(count, int) else None}
    reason = getattr(recovery, "end_reason", None)
    if isinstance(reason, str):
        result["end_reason"] = reason
    for key in ("missing_seconds", "recovered_seconds", "remaining_seconds"):
        values = [gap.get(key) for gap in gaps]
        result[key] = (
            sum(values) if len(values) == result["reconnects"] and None not in values else None
        )
    if (
        not gaps
        or reason in ("end_unknown", "reconnect_failed")
        or getattr(recovery, "empty_retry", False)
    ):
        result["remaining_seconds"] = result["missing_seconds"] = None
    return result


def header_quality(root, key):
    """한 파일에서 최대 512 KiB만 파이프로 전달한다. 원격 입력과 전체 검사는 금지한다."""
    path = Path(key[0])
    try:
        path.resolve().relative_to(Path(root).resolve())
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in (".mp4", ".ts"):
            return {}
        with path.open("rb") as file:
            stat = os.fstat(file.fileno())
            if (stat.st_dev, stat.st_ino) != key[1:]:
                return {}
            header = file.read(512 * 1024)
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "pipe",
                "-format_whitelist",
                "mpegts,mov",
                "-show_entries",
                "stream=codec_type,codec_name,height",
                "-of",
                "json",
                "pipe:0",
            ],
            input=header,
            capture_output=True,
            timeout=3,
            check=True,
        )
        return integrity.track_quality(json.loads(result.stdout)["streams"])
    except (*history.ERRORS, subprocess.SubprocessError):
        return {}


def active(recorder):
    sampler = getattr(recorder, "dashboard_sampler", None)
    if not isinstance(sampler, Sampler):
        sampler = recorder.dashboard_sampler = Sampler()
    size, rate = sampler.sample(recorder.output_path, time.monotonic())
    if size and size >= 512 * 1024 and sampler.probed != sampler.key:
        sampler.probed = sampler.key
        sampler.quality = {}
        spawn_background_task(sampler.probe(sampler.key), name="capture-header")
    resolution = getattr(recorder, "requested_resolution", None)
    return dict(
        metrics(recorder.recovery),
        quality=sampler.quality if size and sampler.key == sampler.probed else {},
        requested_resolution=resolution
        if isinstance(resolution, str) and re.fullmatch(r"[\w.+-]{1,32}", resolution)
        else None,
        size_bytes=size,
        bytes_per_second=rate,
        storage_delayed=sampler.delayed,
    )


def remember(recorder, name):
    """초기화 전 경로와 파일 식별자를 묶는다. 외부에는 표시 필드만 보낸다."""
    recorder.dashboard_sampler = None
    recovery = recorder.recovery
    state = "partial" if recovery and recovery.status == "partial" else "unknown"
    paths = getattr(recorder, "dashboard_parts", None) or [recorder.output_path]
    if state != "partial" and recorder.output_path and recorder.output_path not in paths:
        paths = [recorder.output_path]
    recorder.dashboard_parts = None
    files = []
    for path in paths:
        if path:
            try:
                captured = getattr(recorder, "dashboard_source", None)
                identity = (
                    captured[1]
                    if isinstance(captured, tuple) and captured[0] == path
                    else integrity._identity(path)
                )
                files.append((path, identity))
            except integrity.ERRORS:
                files.append((path, None))
    recorder.dashboard_source = None
    row = dict(
        metrics(recovery),
        name=history.label(name),
        ended_at=getattr(recorder, "capture_ended_at", time.time()),
        state=state,
    )
    if isinstance(getattr(recovery, "ticket", None), Path):
        row["_ticket"] = recovery.ticket
    rid = getattr(recorder, "recording_id", None)
    if getattr(recorder, "restored_retry", False) is True:
        row["state"] = "partial"
        row["missing_seconds"] = row["remaining_seconds"] = None
    if isinstance(rid, str) and re.fullmatch("[a-f0-9]{32}", rid):
        _archive(row, files, recorder, rid)
    with _refresh:
        if rid:
            for entry in list(_history):
                if entry[0].get("_rid") == rid:
                    _history.remove(entry)
            row["_rid"] = rid
        _history.appendleft((row, files))


def _archive(row, files, recorder, rid):
    try:
        identities = getattr(recorder.recovery, "identities", None)
        if row["state"] == "partial" and isinstance(identities, dict):
            files = preserved.ts_sources(identities) or files
        sources = list(history.sources(files))
        row.update(recording_id=rid, _sources=sources, parts=sources)
        started = getattr(recorder, "session_started_at", None)
        if hasattr(started, "timestamp") and preserved.number(value := started.timestamp()):
            row["started_at"] = value
        platform = getattr(recorder, "session_platform", None)
        if isinstance(platform, str) and re.fullmatch("[a-z0-9_-]{1,30}", platform):
            row["platform"] = platform
        if row.get("end_reason") and not re.fullmatch("[a-z_]{1,40}", row["end_reason"]):
            row.pop("end_reason")
        status = getattr(recorder.recovery, "status", None)
        if status in ("ended", "partial", "stopped"):
            row["capture_result"] = status
        if row.get("_ticket"):
            row["recovery_result"] = recovery_job.result(row["_ticket"])
            row["missing_seconds"] = row["remaining_seconds"] = None
        if not history.save({k: v for k, v in row.items() if k != "_ticket"}):
            row["_unsaved"] = True
    except history.ERRORS as exc:
        logger.warning("녹화 이력 보관 실패: %s", type(exc).__name__)


def refresh_history():
    try:
        with _refresh:
            missed = [row.copy() for row, _ in _history if row.get("_unsaved")]
        for row in missed:
            if history.save(
                {k: v for k, v in row.items() if k not in ("_ticket", "_unsaved", "_rid")}
            ):
                with _refresh:
                    for item, _ in _history:
                        if item.get("_rid") == row["_rid"]:
                            item.pop("_unsaved", None)
        history.refresh(_state)
    except history.ERRORS as exc:
        logger.warning("녹화 이력 갱신 실패: %s", type(exc).__name__)


async def maintain_history():
    while True:
        await asyncio.to_thread(refresh_history)
        await asyncio.sleep(10)


def _state(path, identity):
    root = settings.OUTPUT_DIR
    try:
        if not identity or not (Path(root) / ".integrity").is_dir():
            return "unknown"
        data = integrity._read(root, path)
        if data.get("identity", identity) != identity:
            return "unknown"
        phase = data.get("phase")
        if phase == "released" and data.get("state") == "ok" and data.get("identity") == identity:
            # 검증 직후 정리된 원본도 종료 시점의 식별자와 완료 표식으로 확인한다.
            group = data.get("group")
            if (
                isinstance(group, str)
                and re.fullmatch("[a-f0-9]{32}", group)
                and (Path(root) / ".integrity" / (group + ".ready")).is_file()
            ):
                return "ok"
            return "unknown"
        if phase == "held" and data.get("state") == "basic_ok" and data.get("identity") == identity:
            return "basic_ok"
        if integrity._identity(path) != identity:
            return "unknown"
        if phase in ("pending", "checking", "partial"):
            return phase
        if phase == "held":
            return (
                data["state"]
                if data.get("state") in ("damaged", "failed", "basic_ok")
                else "pending"
            )
    except integrity.ERRORS:
        return "unknown"
    return "unknown"


def restore_recovery(root, active=()):
    """재시작 후 티켓이 남은 최근 회차를 복원한다. 중단된 인계는 자동 재실행하지 않는다."""
    store = Path(root) / ".integrity"
    if store.is_symlink():
        return
    rows = []
    for ticket in store.glob("*.*"):
        if ticket.stem in active:
            continue
        if (
            ticket.suffix not in (".recover", ".handoff", ".retry", ".preserve")
            or ticket.is_symlink()
        ):
            continue
        if ticket.suffix == ".preserve" and ticket.with_suffix(".recover").exists():
            continue
        if ticket.suffix in (".handoff", ".retry") and ticket.with_suffix(".preserve").exists():
            continue
        if ticket.suffix == ".retry" and any(
            ticket.with_suffix(ext).exists() for ext in (".handoff", ".recover")
        ):
            continue
        if ticket.suffix == ".handoff" and ticket.with_suffix(".recover").exists():
            continue
        try:
            data = json.loads(ticket.read_text(encoding="ascii"))
            ended = float(data["ended_at"])
            if data["recording_id"] != ticket.stem or not math.isfinite(ended):
                continue
            rows.append(
                dict(
                    name="복구 작업",
                    state="partial",
                    ended_at=ended,
                    end_reason=data.get("end_reason", data.get("reason")),
                    _ticket=ticket if ticket.suffix != ".preserve" else None,
                    _rid=ticket.stem,
                )
            )
        except integrity.ERRORS:
            continue
    try:
        saved = history.latest()
    except history.ERRORS:
        saved = []
    with _refresh:
        seen = {row.get("_rid") for row, _ in _history}
        combined = {row["_rid"]: row for row in rows}
        for row in saved:
            row["_rid"] = row["recording_id"]
            combined[row["_rid"]] = row
        for row in sorted(combined.values(), key=lambda r: (r["ended_at"], r["_rid"])):
            if row["_rid"] not in seen and row["_rid"] not in active:
                _history.appendleft((row, []))


def recent():
    """검사 중인 항목만 갱신하고 확정된 결과는 다음 녹화와 분리한다."""
    with _refresh:
        return _snapshot()


def _snapshot():
    rows = []
    for row, files in list(_history):
        if "_sources" in row:
            try:
                history.observe(row, _state)
            except history.ERRORS as exc:
                logger.debug("이력 상태 확인 보류: %s", type(exc).__name__)
            public = history.public(row)
            if row.get("_unsaved"):
                public["history_unavailable"] = True
            rows.append(public)
            continue
        if files and row["state"] in ("unknown", "checking", "pending"):
            states = {_state(*file) for file in files}
            row["state"] = next(
                s
                for s in (
                    "damaged",
                    "failed",
                    "partial",
                    "unknown",
                    "checking",
                    "pending",
                    "basic_ok",
                    "ok",
                )
                if s in states
            )
        public = row.copy()
        rid = public.pop("_rid", None)
        ticket = public.pop("_ticket", None)
        if ticket:
            public["recovery_result"] = recovery_job.result(ticket)
            public["missing_seconds"] = public["remaining_seconds"] = None
        copy = preserved.summary(settings.OUTPUT_DIR, rid)
        if copy:
            public.pop("recovery_result", None)
            public.update(copy)
        rows.append(public)
    return rows
