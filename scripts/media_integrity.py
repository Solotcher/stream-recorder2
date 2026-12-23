"""공유 출력 디렉터리의 녹화 보호 기록. 앱·Redis 없이도 동일하게 동작한다."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

logger = logging.getLogger("integrity")
FAILED = {"state": "failed"}
ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def _record(root, path):
    root = Path(root).resolve()
    path = Path(path)
    if path.is_symlink():
        raise ValueError("링크 대상 거부")
    rel = path.resolve().relative_to(root).as_posix()
    if rel.split("/")[0] == ".integrity":
        raise ValueError("검사 기록 경로 거부")
    store = root / ".integrity"
    if store.is_symlink():
        raise ValueError("검사 경로 오류")
    store.mkdir(exist_ok=True)
    key = hashlib.sha256(os.path.normcase(rel).encode()).hexdigest()
    return store / (key + ".json"), rel


@contextmanager
def _lock(path, wait=False):
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if not wait:
                        raise
                    time.sleep(0.2)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield


@contextmanager
def claim(root, path):
    """점유 실패 또는 보호 기록 접근 불가 시 False를 반환한다."""
    with ExitStack() as stack:
        try:
            record, _ = _record(root, path)
            stack.enter_context(_lock(record.with_suffix(".lock")))
        except ERRORS:
            yield False
            return
        yield True


def _identity(path):
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _read(root, path):
    record, rel = _record(root, path)
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if (
        not isinstance(data, dict)
        or data.get("path") != rel
        or data.get("phase")
        not in ("recording", "pending", "partial", "released", "checking", "held")
    ):
        raise ValueError("손상된 검사 기록")
    return data


def _write(root, path, **data):
    record, rel = _record(root, path)
    data.update(path=rel, updated=time.time())
    with NamedTemporaryFile(dir=record.parent, delete=False, mode="w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name, record)
    finally:
        Path(f.name).unlink(missing_ok=True)


def protect(root, path, state="pending"):
    with claim(root, path) as held:
        if not held:
            return False
        try:
            old = _read(root, path)
            if old.get("phase") == "partial" or (state == "recording" and os.path.lexists(path)):
                return False
            _write(root, path, phase=state)
            return True
        except ERRORS:
            return False


def _inspect(path):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", path],
        capture_output=True,
        timeout=30,
    )
    if probe.returncode:
        return {"state": "damaged" if b"Invalid data" in probe.stderr else "failed"}
    kinds = {s["codec_type"] for s in json.loads(probe.stdout)["streams"]}
    if "video" not in kinds:
        return {"state": "damaged", "track": "video"}
    for track in ("video", "audio"):
        if track not in kinds:
            continue
        cmd = [
            os.getenv("FFMPEG_PATH") or "ffmpeg",
            "-nostdin",
            "-nostats",
            "-v",
            "error",
            "-xerror",
            "-stats_period",
            "0.05",
            "-progress",
            "pipe:1",
            "-threads",
            "1",
            "-i",
            str(path),
            "-map",
            "0:" + track[0],
            "-f",
            "null",
            "-",
        ]
        result = subprocess.run(
            cmd, capture_output=True, timeout=max(600, path.stat().st_size // 100000)
        )
        if result.returncode or result.stderr.strip():
            return _diagnose(result, track)
        if not any(int(n) > 0 for n in re.findall(rb"(?m)^out_time_us=(\d+)", result.stdout)):
            return {"state": "damaged", "track": track}
    return {"state": "ok", "audio": "audio" in kinds}


def _diagnose(result, track):
    err = result.stderr.lower()
    if not re.search(
        rb"corrupt|invalid data|error while decoding|error submitting packet|decode_slice_header",
        err,
    ):
        return FAILED.copy()
    times = re.findall(rb"out_time=(\d+:\d\d:\d\d)", result.stdout)
    return {"state": "damaged", "track": track, "position": times[-1].decode() if times else None}


def _verify_locked(root, path, require_audio=False, on_phase=None, phase="checking_source"):
    path = Path(path)
    old = _read(root, path)
    if old.get("phase") in ("recording", "partial"):
        return FAILED.copy()
    identity = _identity(path)
    if old.get("identity") == identity and old.get("state") in ("ok", "damaged"):
        result = {k: old[k] for k in ("state", "audio", "track", "position", "source") if k in old}
    else:
        _write(root, path, phase="checking", identity=identity)
        try:
            if on_phase:
                on_phase("waiting_check")
            with _lock(_record(root, path)[0].parent / "decoder.lock", wait=True):
                if on_phase:
                    on_phase(phase)
                result = _inspect(path)
        except ERRORS as exc:
            result = {"state": "failed", "reason": type(exc).__name__}
        if _identity(path) != identity:
            result = FAILED.copy()
    if require_audio and result["state"] == "ok" and not result.get("audio"):
        result = {"state": "damaged", "track": "audio"}
    _write(root, path, phase="held", identity=identity, **result)
    if result["state"] != "ok":
        logger.warning(
            "녹화 검사 %s: %s %s %s",
            result["state"],
            path.name,
            result.get("track"),
            result.get("position"),
        )
    return result


def verify(root, path, require_audio=False, *, on_phase=None):
    """전체 디코딩 판정을 기록한다. 이것만으로 삭제를 허용하지 않는다."""
    with claim(root, path) as held:
        if held:
            try:
                return _verify_locked(root, path, require_audio, on_phase)
            except ERRORS as exc:
                logger.warning("녹화 검사 불가: %s", type(exc).__name__)
    return FAILED.copy()


def _matches(root, path, phase):
    data = _read(root, path)
    return (
        data.get("phase") == phase
        and data.get("state") == "ok"
        and data.get("identity") == _identity(path)
    )


def describe(root, *paths):
    for path in paths:
        try:
            data = _read(root, path)
            if data.get("state") == "damaged":
                return f"손상: {Path(path).name} {data.get('track', '미상')} {data.get('position') or '위치 미상'}"
        except ERRORS:
            continue
    return "검사 미완료: 원본 보존 및 업로드 보류"


def can_release(root, path):
    try:
        data = _read(root, path)
        group = data.get("group", "")
        if not re.fullmatch("[a-f0-9]{32}", group):
            return False
        marker = _record(root, path)[0].parent / (group + ".ready")
        return (
            data.get("phase") == "released"
            and data.get("state") == "ok"
            and data.get("identity") == _identity(path)
            and marker.is_file()
        )
    except ERRORS:
        return False


def has_space(root, inputs):
    """출력 예상량과 녹화용 최소 5GiB를 확보하지 못하면 보류한다."""
    try:
        required = sum(Path(p).stat().st_size for p in inputs)
        return shutil.disk_usage(root).free >= required + 5 * 1024**3
    except OSError:
        return False


def recoverable(root, path):
    try:
        data = _read(root, path)
        return not data or (
            data.get("phase") == "held"
            and data.get("state") == "damaged"
            and data.get("identity") == _identity(path)
        )
    except ERRORS:
        return False


def intermediate(root, source, target):
    try:
        return (
            _matches(root, source, "held")
            and _matches(root, target, "held")
            and _read(root, target).get("source") == _identity(source)
        )
    except ERRORS:
        return False


def hold_generated(root, path, identity=None):
    """이번 작업의 출력만 별도 이름으로 보존해 재시도 경로를 비운다."""
    path = Path(path)
    with claim(root, path) as held:
        try:
            if identity is None and held:
                identity = _read(root, path).get("identity")
            if not held or _identity(path) != identity or can_release(root, path):
                return False
            backup = path.with_name(f"{path.name}.{uuid4().hex}.held")
            os.link(path, backup)
            if _identity(path) != identity or not os.path.samefile(path, backup):
                return False
            path.unlink()
            logger.warning("검사 보류 파일 보존: %s", backup.name)
            return True
        except ERRORS as exc:
            logger.warning("출력 경로 유지: %s", type(exc).__name__)
            return False


def finish_generated(root, sources, target, **kwargs):
    """배타 생성한 결과의 검사 실패 시에도 기존 파일을 덮어쓰지 않는다."""
    try:
        identity = _identity(target)
    except ERRORS:
        return False
    if finish(root, sources, target, **kwargs):
        return True
    hold_generated(root, target, identity)
    return False


def finish(root, sources, target, *, retain=False, require_audio=False, on_phase=None):
    """모든 입력과 결과가 동일한 상태로 검사를 통과해야 해제한다."""
    paths = list(dict.fromkeys(Path(p) for p in [*sources, target]))
    target = Path(target)
    try:
        with ExitStack() as stack:
            if not all(stack.enter_context(claim(root, p)) for p in paths):
                return False
            for p in paths:
                old = _read(root, p)
                if (
                    p != target
                    and old.get("phase") == "held"
                    and old.get("identity") != _identity(p)
                ):
                    return False
            results = [_verify_locked(root, p, on_phase=on_phase) for p in paths if p != target]
            results.append(
                _verify_locked(
                    root,
                    target,
                    require_audio or any(r.get("audio") for r in results),
                    on_phase,
                    "checking_output",
                )
            )
            if any(r["state"] != "ok" for r in results) or not all(
                _matches(root, p, "held") for p in paths
            ):
                return False
            if retain:
                if len(paths) == 2:
                    data = _read(root, target)
                    data.pop("path")
                    data["source"] = _identity(paths[0])
                    _write(root, target, **data)
                return True
            group = uuid4().hex
            for p in paths:
                data = _read(root, p)
                data["phase"] = "released"
                data["group"] = group
                _write(root, p, **{k: v for k, v in data.items() if k != "path"})
            (_record(root, target)[0].parent / (group + ".ready")).touch(exist_ok=False)
            return True
    except ERRORS as exc:
        logger.warning("녹화 보호 유지: %s", type(exc).__name__)
        return False


def remove_verified(root, path):
    with claim(root, path) as held:
        if held and can_release(root, path):
            os.remove(path)
            return True
    return False
