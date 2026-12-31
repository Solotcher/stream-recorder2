"""회차별 복구 인계. 원본은 접수 시부터 부분 보호하며 완료 표식은 마지막에 쓴다."""

import json
import logging
import os
import re
import shutil
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from scripts import media_integrity as mi

logger = logging.getLogger(__name__)
_local_queue = threading.Lock()


def _publish(path, data):
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(data, tmp, allow_nan=False)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.link(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save_retry(root, rid, identities, current, count):
    """재접속 프로세스를 시작하기 전에 완료된 파트와 다음 경로를 남긴다."""
    if not re.fullmatch("[0-9a-f]{32}", rid):
        raise ValueError("회차 정보 오류")
    marker = Path(root) / ".integrity" / (rid + ".retry")
    entries = [
        dict(source=mi._record(root, p)[1], identity=identity) for p, identity in identities.items()
    ]
    relative = mi._record(root, current)[1]
    with NamedTemporaryFile(dir=marker.parent, mode="w", delete=False) as f:
        json.dump(
            dict(
                recording_id=rid,
                parts=entries,
                current=relative,
                reconnects=count,
                ended_at=os.stat(next(iter(identities))).st_mtime,
            ),
            f,
        )
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, marker)
    return marker


def save_handoff(root, rid, parts, reason, ended, identities):
    """수집을 해제하기 전에 중단 시 확인할 원본 목록을 확정한다."""
    if not re.fullmatch("[0-9a-f]{32}", rid):
        raise ValueError("잘못된 회차")
    entries = [dict(source=mi._record(root, p)[1], identity=identities[p]) for p in parts]
    ticket = Path(root) / ".integrity" / (rid + ".handoff")
    _publish(ticket, dict(recording_id=rid, parts=entries, end_reason=reason, ended_at=ended))
    return ticket


def _publish_reset(ticket, rid, entries, reason, ended, expected, parts):
    data = dict(recording_id=rid, parts=entries, end_reason=reason, ended_at=ended)
    if expected is not None:
        first = Path(parts[0])
        target = first.with_suffix(".mp4")
        if target.exists() or target.with_suffix(".segments.json").exists():
            target = first.with_name(f"{first.stem}_{rid[:12]}.mp4")
        data["output"] = target.name
    _publish(ticket, data)
    return ticket


def enqueue_recovery(root, rid, parts, reason, ended, expected=None):
    if not re.fullmatch("[0-9a-f]{32}", rid) or len(parts) < 2:
        raise ValueError("회차 정보 오류")
    ticket = Path(root) / ".integrity" / (rid + ".recover")
    entries = []
    for index, path in enumerate(parts):
        with mi.claim(root, path) as held:
            if not held or mi._read(root, path).get("phase") != "recording":
                raise ValueError("복구 소유권 불명")
            identity = mi._identity(path)
            if expected is not None and identity != expected[path]:
                raise ValueError("수집 이후 원본 변경")
            rel = mi._record(root, path)[1]
            mi._write(
                root,
                path,
                phase="partial",
                recording_id=rid,
                identity=identity,
                part_index=index,
                part_count=len(parts),
            )
            entries.append(dict(source=rel, identity=identity))
    return _publish_reset(ticket, rid, entries, reason, ended, expected, parts)


def _target(root, ticket, data):
    first = root / data["parts"][0]["source"]
    mi._record(root, first)
    if "output" in data:
        if data["output"] not in (
            first.with_suffix(".mp4").name,
            f"{first.stem}_{ticket.stem[:12]}.mp4",
        ):
            raise ValueError("잘못된 결과명")
        return first.with_name(data["output"])
    return first.with_name(f"{first.stem}-recovered-{ticket.stem}.mp4")


def _published(ticket):
    root = ticket.parent.parent
    try:
        data = json.loads(ticket.read_text("ascii"))
        saved = json.loads(ticket.with_suffix(".joined").read_text("ascii"))
        target = _target(root, ticket, data)
        report = target.with_suffix(".segments.json")
        return (
            not report.is_symlink()
            and mi._read(root, target).get("phase") == "partial"
            and mi._identity(target) == saved["media"]
            and mi._identity(report) == saved["report"]
        )
    except (*mi.ERRORS, IndexError, AttributeError):
        return False


def result(ticket):
    if ticket.suffix in (".handoff", ".retry"):
        return "needs_review"
    if ticket.with_suffix(".joined").is_file():
        return "joined_partial" if _published(ticket) else "needs_review"
    if ticket.with_suffix(".started").exists():
        try:
            with mi._lock(ticket.with_suffix(".running")):
                return "needs_review"
        except BlockingIOError:
            return "running"
        except OSError:
            return "needs_review"
    return "waiting"


def pending(root):
    store = Path(root) / ".integrity"
    if store.is_symlink():
        return
    for ticket in store.glob("*.recover"):
        if (
            not ticket.is_symlink()
            and not ticket.with_suffix(".started").exists()
            and not ticket.with_suffix(".joined").exists()
        ):
            yield ticket


def resume_pending(root):
    """독립 실행 시 미착수 티켓만 순서대로 재개한다."""
    with _local_queue:
        attempted = set()
        while True:
            waiting = []
            for ticket in pending(root):
                if ticket in attempted:
                    continue
                try:
                    waiting.append(
                        (float(json.loads(ticket.read_text("ascii"))["ended_at"]), ticket)
                    )
                except mi.ERRORS:
                    attempted.add(ticket)
                    logger.warning("인계 시각 확인 실패")
            if not waiting:
                return
            _, ticket = min(waiting)
            attempted.add(ticket)
            run_recovery(root, ticket)


def _inputs(root, data, stack):
    paths = []
    for index, entry in enumerate(data["parts"]):
        path = root / entry["source"]
        if mi._record(root, path)[1] != entry["source"] or not stack.enter_context(
            mi.claim(root, path)
        ):
            raise ValueError("원본 경로 또는 잠금 오류")
        record = mi._read(root, path)
        if record.get("part_index") != index or record.get("part_count") != len(data["parts"]):
            raise ValueError("원본 순서 또는 개수 변경")
        if record.get("phase") != "partial" or record.get("recording_id") != data["recording_id"]:
            raise ValueError("보호 상태 변경")
        if (
            not path.is_file()
            or mi._identity(path) != entry["identity"]
            or record.get("identity") != entry["identity"]
        ):
            raise ValueError("원본 변경")
        paths.append(path)
    return paths


def _report(data, plan):
    segments = []
    at = 0
    for i, part in enumerate(plan):
        segments.append(
            dict(
                index=i + 1,
                source=data["parts"][i]["source"],
                start=at,
                end=at + part.duration,
                utc=None,
                missing_seconds=None,
                remaining_seconds=None,
                recovered_seconds=0,
                evidence="start_jump" if i else None,
            )
        )
        at += part.duration
    return dict(
        recording_id=data["recording_id"],
        end_reason=data["end_reason"],
        ended_at=data["ended_at"],
        segments=segments,
        verification="packet_copy_and_boundary_decode",
        state="partial",
    )


def _join(root, ticket, data, paths):
    from app.utils import reset_timeline as rt

    target = _target(root, ticket, data)
    report = target.with_suffix(".segments.json")
    if target.exists() or report.exists() or mi._read(root, target):
        raise ValueError("결과 충돌")
    if shutil.disk_usage(root).free < sum(p.stat().st_size for p in paths) + 5 * 1024**3:
        raise ValueError("저장 공간 부족")
    start = time.monotonic()
    plan = rt.plan_join(tuple(rt.inspect_part(p) for p in paths))
    timings = {"analysis": round(time.monotonic() - start, 4)}
    with TemporaryDirectory(dir=ticket.parent) as folder:
        temp = Path(folder) / "output.mp4"
        start = time.monotonic()
        rt.join(plan, temp)
        timings["merge"] = round(time.monotonic() - start, 4)
        if [mi._identity(p) for p in paths] != [p["identity"] for p in data["parts"]]:
            raise ValueError("처리 중 원본 변경")
        if not mi.protect(root, target, "partial"):
            raise ValueError("결과 보호 실패")
        _publish(report, dict(_report(data, plan), timings=timings))
        os.link(temp, target)
        _publish(
            ticket.with_suffix(".joined"),
            dict(media=mi._identity(target), report=mi._identity(report), timings=timings),
        )


def run_recovery(root, ticket):
    root = Path(root).resolve()
    ticket = Path(ticket)
    try:
        if (
            ticket.is_symlink()
            or ticket.resolve().parent != root / ".integrity"
            or not re.fullmatch(r"[a-f0-9]{32}\.recover", ticket.name)
        ):
            raise ValueError("잘못된 인계 경로")
        if result(ticket) != "waiting":
            return result(ticket)
        with ExitStack() as stack:
            stack.enter_context(mi._lock(ticket.with_suffix(".running")))
            _publish(ticket.with_suffix(".started"), {})
            data = json.loads(ticket.read_text(encoding="ascii"))
            if data["recording_id"] != ticket.stem:
                raise ValueError("다른 회차")
            _join(root, ticket, data, _inputs(root, data, stack))
        return "joined_partial"
    except (*mi.ERRORS, IndexError, AttributeError) as exc:
        logger.warning("자동 복구 보류: %s", type(exc).__name__)
        return "needs_review"
