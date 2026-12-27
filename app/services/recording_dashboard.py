"""녹화 제어와 독립적인 세션별 저장 속도와 최근 검사 결과."""

import json
import math
import re
import time
from collections import deque
from pathlib import Path
from threading import Lock

from app.core.config import settings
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
    ids = set(names)
    output = []
    for job in jobs:
        path = Path(str(job.get("path", "")))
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


def active(recorder):
    sampler = getattr(recorder, "dashboard_sampler", None)
    if not isinstance(sampler, Sampler):
        sampler = recorder.dashboard_sampler = Sampler()
    size, rate = sampler.sample(recorder.output_path, time.monotonic())
    return dict(
        metrics(recorder.recovery),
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
    recorder.dashboard_parts = None
    files = []
    for path in paths:
        if path:
            try:
                files.append((path, integrity._identity(path)))
            except integrity.ERRORS:
                files.append((path, None))
    row = dict(
        metrics(recovery),
        name=name,
        ended_at=getattr(recorder, "capture_ended_at", time.time()),
        state=state,
    )
    if isinstance(getattr(recovery, "ticket", None), Path):
        row["_ticket"] = recovery.ticket
    rid = getattr(recorder, "recording_id", None)
    if getattr(recorder, "restored_retry", False) is True:
        row["state"] = "partial"
        row["missing_seconds"] = row["remaining_seconds"] = None
    with _refresh:
        if rid:
            for entry in list(_history):
                if entry[0].get("_rid") == rid:
                    _history.remove(entry)
            row["_rid"] = rid
        _history.appendleft((row, files))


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
    with _refresh:
        seen = {row.get("_rid") for row, _ in _history}
        for row in sorted(rows, key=lambda r: r["ended_at"]):
            if row["_rid"] not in seen:
                _history.appendleft((row, []))


def recent():
    """검사 중인 항목만 갱신하고 확정된 결과는 다음 녹화와 분리한다."""
    with _refresh:
        return _snapshot()


def _snapshot():
    rows = []
    for row, files in list(_history):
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
