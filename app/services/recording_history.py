"""앱만 쓰는 회차별 이력. 원본·검사 기록에는 쓰지 않는다."""

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from app.core.config import settings
from app.core.logger import logger
from app.db.session import DB_PATH
from scripts import media_integrity as mi
from scripts import preserved, recovery_job

ERRORS = (*mi.ERRORS, sqlite3.Error, AttributeError, IndexError, OverflowError)
PENDING = ("unknown", "checking", "pending")
ORDER = " ORDER BY ended DESC, rid DESC"


def _db():
    return closing(sqlite3.connect(DB_PATH, timeout=0.1))


def initialize():
    """이력 초기화 실패가 기존 채널 DB 시작을 막지 않게 분리한다."""
    try:
        with _db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS recording_history(
                    rid TEXT PRIMARY KEY, ended REAL NOT NULL, name TEXT NOT NULL,
                    state TEXT NOT NULL, snapshot TEXT NOT NULL, due REAL);
                CREATE INDEX IF NOT EXISTS recording_ended ON recording_history(ended,rid);
                CREATE INDEX IF NOT EXISTS recording_due ON recording_history(due);
            """)
    except sqlite3.Error as exc:
        logger.warning("녹화 이력 초기화 실패: %s", type(exc).__name__)


def label(value):
    if not isinstance(value, str) or re.search(
        r"[/\\:?\x00-\x1f]|(?:token|cookie|key)=", value, re.I
    ):
        return "이름 미확인"
    return value[:240]


def _path(relative):
    root = Path(settings.OUTPUT_DIR).resolve()
    path = root / relative
    if path.is_symlink() or path.resolve().relative_to(root).as_posix() != relative:
        raise ValueError("path")
    if relative.startswith(".integrity/") or any(label(s) != s for s in Path(relative).parts):
        raise ValueError("name")
    return path


def _file(relative, identity):
    path = _path(relative)
    if (
        not isinstance(identity, list)
        or len(identity) != 4
        or not all(isinstance(i, int) for i in identity)
    ):
        raise ValueError("identity")
    return dict(filename=path.name, size_bytes=identity[2], _path=relative, _id=identity)


def sources(files):
    root = Path(settings.OUTPUT_DIR).resolve()
    for path, identity in files:
        try:
            yield _file(Path(path).absolute().relative_to(root).as_posix(), identity)
        except mi.ERRORS:
            continue


def _availability(part):
    try:
        current = mi._identity(_path(part["_path"]))
        return "present" if current == part["_id"] else "different"
    except FileNotFoundError:
        return "missing"
    except mi.ERRORS:
        return "unknown"


def public(row):
    """과거 판정은 보존하고 현재 위치의 파일 일치 여부만 새로 확인한다."""
    result = {k: v for k, v in row.items() if not k.startswith("_")}
    result["parts"] = [
        dict({k: v for k, v in p.items() if not k.startswith("_")}, availability=_availability(p))
        for p in row.get("parts", [])
    ]
    return result


def _quality(values):
    if not isinstance(values, dict):
        return {}
    keys = (
        "height",
        "video_seconds",
        "audio_seconds",
        "duration_delta_ms",
        "video_packets",
        "audio_packets",
    )
    quality = {k: values[k] for k in keys if preserved.number(values.get(k))}
    for key in ("audio_codec", "video_codec"):
        if re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", str(values.get(key, ""))):
            quality[key] = str(values[key])
    return quality


def _details(part, record):
    part.update(
        quality=_quality(record.get("quality")), timings=preserved.timings(record.get("timings"))
    )
    track = record.get("error_track", record.get("track"))
    if track in ("video", "audio"):
        part["error_track"] = track
    position = record.get("error_position", record.get("position"))
    if re.fullmatch(r"\d{1,6}:\d\d:\d\d", str(position)):
        part["error_position"] = position
    return part


def _ordinary(source):
    path = _path(source["_path"])
    if not (Path(settings.OUTPUT_DIR) / ".integrity").is_dir():
        return source
    record = mi._read(settings.OUTPUT_DIR, path)
    if record.get("identity") != source["_id"]:
        return source
    if record.get("output"):
        target = _file(record["output"], record["output_identity"])
        output = mi._read(settings.OUTPUT_DIR, _path(target["_path"]))
        if output.get("identity") != target["_id"]:
            return target
        return _details(target, output)
    return _details(source.copy(), record)


def _protected(source, item):
    if item.get("identity") != source["_id"] or item["source"] != source["_path"]:
        raise ValueError("source")
    result = item.get("result")
    part = source.copy()
    if result == "ok":
        part = _file(item["target"], item["media"])
    if result in (
        "ok",
        "unconfirmed",
        "locked",
        "space",
        "conflict",
        "empty",
        "changed",
        "protected",
        "input_failed",
        "probe_failed",
        "verify_failed",
        "publish_failed",
        "copy_failed",
    ):
        part["result"] = result
    return _details(part, item)


def _copy(row, ticket):
    data = preserved.read(ticket)
    if data["state"] not in ("completed", "waiting", "running", "review"):
        return
    if row.get("attempt", 0) > data.get("attempt", 0):
        return
    parts = [_protected(src, p) for src, p in zip(row["_sources"], data["parts"], strict=True)]
    row.update(
        parts=parts,
        copy_state=data["state"],
        copy_total=len(parts),
        copy_done=sum(p.get("result") == "ok" for p in parts),
        retryable=data["state"] == "review",
    )
    row["copy_error"] = next(
        (p["result"] for p in reversed(parts) if p.get("result") not in (None, "ok")), None
    )
    for key in ("attempt", "next_at", "accepted_at"):
        if preserved.number(data.get(key)):
            row[key] = data[key]


def _merge(row, ticket):
    data = preserved.read(ticket)
    for source, item in zip(row["_sources"], data["parts"], strict=True):
        if item.get("identity") != source["_id"] or item["source"] != source["_path"]:
            raise ValueError("part")
    row["recovery_result"] = recovery_job.result(ticket)
    if row["recovery_result"] == "joined_partial":
        joined = ticket.with_suffix(".joined")
        if joined.is_symlink():
            return
        marker = json.loads(joined.read_text("ascii"))
        target = recovery_job._target(ticket.parent.parent, ticket, data)
        part = _file(target.relative_to(ticket.parent.parent).as_posix(), marker["media"])
        row["parts"] = [_details(part, marker)]


def observe(row, state):
    """종료 시 보관한 원본 식별자가 일치하는 증거만 결합한다."""
    if not row.get("_sources"):
        return
    ticket = preserved.ticket(settings.OUTPUT_DIR, row["recording_id"])
    if ticket.exists() and not preserved.recovering(ticket):
        _copy(row, ticket)
        row.pop("recovery_result", None)
    elif ticket.with_suffix(".recover").exists():
        _merge(row, ticket.with_suffix(".recover"))
    elif row["state"] in PENDING:
        sources = row["_sources"]
        states = {state(_path(p["_path"]), p["_id"]) for p in sources}
        parts = [_ordinary(p) for p in sources]
        row["parts"] = list({p["_path"]: p for p in parts}.values())
        row["state"] = next(
            s for s in ("damaged", "failed", "partial", *PENDING, "basic_ok", "ok") if s in states
        )


def save(row):
    """기존 회차를 중복 종료 이벤트로 덮어쓰지 않는다."""
    try:
        with _db() as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO recording_history VALUES(?,?,?,?,?,0)",
                (
                    row["recording_id"],
                    row["ended_at"],
                    row["name"],
                    row["state"],
                    json.dumps(row, allow_nan=False),
                ),
            )
    except ERRORS as exc:
        logger.warning("녹화 이력 저장 실패: %s", type(exc).__name__)
        return False
    return True


def _due(row):
    if row.get("copy_state") in ("waiting", "running") or row.get("recovery_result") in (
        "waiting",
        "running",
    ):
        return time.time() + 10
    if row["state"] in PENDING and row["_sources"]:
        return time.time() + (30 if time.time() - row["ended_at"] < 86400 else 3600)
    return None


def retry(rid):
    try:
        with _db() as conn, conn:
            conn.execute("UPDATE recording_history SET due=0 WHERE rid=?", (rid,))
    except sqlite3.Error as exc:
        logger.warning("재시도 이력 갱신 실패: %s", type(exc).__name__)


def refresh(state):
    """미완료 건만 순환한다. 파일 확인 중에는 DB 쓰기 잠금을 잡지 않는다."""
    with _db() as conn:
        items = conn.execute(
            "SELECT rid,snapshot,due FROM recording_history WHERE due<=? ORDER BY due LIMIT 20",
            (time.time(),),
        ).fetchall()
        for rid, raw, due in items:
            try:
                row = json.loads(raw)
                observe(row, state)
                params = (row["state"], json.dumps(row, allow_nan=False), _due(row), rid, due)
                with conn:
                    conn.execute(
                        "UPDATE recording_history SET state=?,snapshot=?,due=? WHERE rid=? AND due=?",
                        params,
                    )
            except ERRORS as exc:
                logger.warning("회차 확인 보류: %s", type(exc).__name__)
                with conn:
                    conn.execute(
                        "UPDATE recording_history SET due=? WHERE rid=? AND due=?",
                        (time.time() + 300, rid, due),
                    )


def latest():
    with _db() as conn:
        return [
            json.loads(raw)
            for (raw,) in conn.execute(
                "SELECT snapshot FROM recording_history" + ORDER + " LIMIT 10"
            )
        ]


def search(channel="", start=None, end=None, state=None, page=1, limit=20):
    clauses, values = [], []
    for clause, value in (
        ("instr(lower(name),lower(?))", channel or None),
        ("ended>=?", start),
        ("ended<?", end),
        ("state=?", state),
    ):
        if value is not None:
            clauses.append(clause)
            values.append(value)
    sql = " FROM recording_history"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    with _db() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT count(*)" + sql, values).fetchone()[0]
        records = conn.execute(
            "SELECT snapshot" + sql + ORDER + " LIMIT ? OFFSET ?",
            [*values, limit, (page - 1) * limit],
        ).fetchall()
    return dict(
        total=total, page=page, limit=limit, data=[public(json.loads(raw)) for (raw,) in records]
    )
