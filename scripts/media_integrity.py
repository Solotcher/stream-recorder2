"""공유 출력 디렉터리의 녹화 보호 기록. 앱·Redis 없이도 동일하게 동작한다."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

logger = logging.getLogger("integrity")
FAILED = {"state": "failed"}
ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)
PROGRESS_INTERVAL = 3
MP4_BOX_LIMIT = 32
VIDEO_PACKET_LIMIT = 32
PROGRESS_FIELDS = (
    "track",
    "track_index",
    "track_count",
    "processed_seconds",
    "duration_seconds",
    "sampled_at",
)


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
                except PermissionError as exc:
                    if not wait:
                        raise BlockingIOError("파일 잠금 경합") from exc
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


def basic_trial():
    """Docker 시험 모드에서만 신규 녹화에 기본 검사를 적용한다."""
    return os.getenv("SR2_BASIC_TRIAL") == "1"


def _basic_identity(root, path):
    """기존 손상·실패·부분 녹화의 보호 기록은 덮어쓰지 않는다."""
    record = _read(root, path)
    identity = _identity(path)
    if not Path(path).is_file() or not identity[2]:
        return None
    if not record or record.get("phase") == "pending":
        return identity
    if (
        record.get("phase") == "held"
        and record.get("state") in ("basic_ok", "basic_pending")
        and not record.get("review_reason")
        and record.get("identity") == identity
    ):
        return identity
    return None


def basic_source(root, path):
    """변환 전 TS의 식별값을 고정하고 자동 정리·복구를 막는다."""
    with claim(root, path) as held:
        try:
            if held and (identity := _basic_identity(root, path)):
                _write(root, path, phase="held", state="basic_pending", identity=identity)
                return identity
        except ERRORS as exc:
            logger.warning("기본 검사 입력 보류: %s", type(exc).__name__)
    return None


def _retry_identity(root, path):
    """점유한 TS가 수동 확인을 기다리는 동일 원본인지 검증한다."""
    if not Path(path).is_file() or os.path.lexists(Path(path).with_suffix(".mp4")):
        return None
    record = _read(root, path)
    identity = _identity(path)
    if (
        record.get("review_reason")
        and record.get("phase") == "held"
        and record.get("state") == "basic_pending"
        and record.get("identity") == identity
    ):
        return identity
    return None


def retry_source(root, path):
    """앱은 변환에 실패해도 재시도할 수 있도록 접수만으로 보류를 해제하지 않는다."""
    with claim(root, path) as held:
        try:
            return _retry_identity(root, path) if held else None
        except ERRORS as exc:
            logger.warning("재시도 입력 확인 보류: %s", type(exc).__name__)
            return None


def allow_basic_retry(root, path, *, expected=None, output=None):
    """외부 워커는 재배정 시, 앱은 새 결과를 배타적으로 게시한 뒤 보류를 해제한다."""
    with claim(root, path) as held:
        try:
            identity = _retry_identity(root, path) if held else None
            if not identity or (output is not None and identity != expected):
                return False
            if output is not None:
                os.link(output, Path(path).with_suffix(".mp4"))
            _write(root, path, phase="held", state="basic_pending", identity=identity)
            return True
        except ERRORS as exc:
            logger.warning("변환 재시도 보류: %s", type(exc).__name__)
            return False


def _has_video(path):
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            path,
        ],
        capture_output=True,
        timeout=30,
    )
    return result.returncode == 0 and b"video" in result.stdout.splitlines()


def _mp4_extent(path, size):
    """일반 MP4의 첫 mdat 선언 범위만 확인한다. 본문과 중간 손상은 검사하지 않는다."""
    offset = 0
    with open(path, "rb", buffering=0) as media:
        for _ in range(MP4_BOX_LIMIT):
            media.seek(offset)
            header = media.read(8)
            if len(header) != 8 or header[4:] == b"moof":
                break
            length = int.from_bytes(header[:4], "big")
            if length == 1:
                extended = media.read(8)
                if len(extended) != 8:
                    break
                length = int.from_bytes(extended, "big")
                header += extended
            if length < len(header):
                break
            offset += length
            if header[4:8] == b"mdat":
                return "truncated" if offset > size else "fits"
            if offset >= size:
                break
    return "unknown"


def _usable_packet(packet):
    """ffprobe가 보고한 손상 표시 없는 양수 크기의 영상 패킷인지 확인한다."""
    if not isinstance(packet, dict) or not isinstance(packet.get("flags"), str):
        return False
    size = str(packet.get("size"))
    return size.isdecimal() and int(size) > 0 and "C" not in packet["flags"]


def _valid_sample(data):
    """영상 정보와 같은 조회에서 얻은 패킷 중 하나 이상이 유효해야 한다."""
    streams, packets = data["streams"], data["packets"]
    return (
        isinstance(streams, list)
        and len(streams) == 1
        and streams[0]["codec_type"] == "video"
        and isinstance(packets, list)
        and any(map(_usable_packet, packets[:VIDEO_PACKET_LIMIT]))
    )


def _has_video_packet(path):
    """표지 이미지를 제외한 첫 영상 스트림과 소량의 패킷을 한 번에 조회한다."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "V:0",
        "-read_intervals",
        f"%+#{VIDEO_PACKET_LIMIT}",
        "-show_entries",
        "stream=codec_type:packet=size,flags",
        "-of",
        "json",
        path,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=30)
        return result.returncode == 0 and _valid_sample(json.loads(result.stdout))
    except ERRORS as exc:
        logger.warning("영상 패킷 확인 보류: %s", type(exc).__name__)
        return False


def _generated_issue(target, size):
    """일반 변환본의 보류 사유를 반환한다. 범위를 확인하지 못하면 추가 조회하지 않는다."""
    try:
        extent = _mp4_extent(target, size)
    except OSError:
        return "unknown"
    if extent != "fits":
        return extent
    return None if _has_video_packet(target) else "packet"


def _check_generated(root, source, expected, target, identity):
    """변환 결과의 판정만 TS에 연결한다. 교체된 입력·출력에는 판정을 쓰지 않는다."""
    reason = _generated_issue(target, identity[2])
    if _identity(target) != identity or _basic_identity(root, source) != expected:
        return False
    if reason:
        _write(
            root,
            source,
            phase="held",
            state="basic_pending",
            identity=expected,
            review_reason=reason,
        )
        return False
    _write(
        root,
        source,
        phase="held",
        state="basic_ok",
        identity=expected,
        output=_record(root, target)[1],
        output_identity=identity,
    )
    return True


def _check_basic_locked(root, target, identity, source, expected, copy_seconds):
    """점유한 출력에 기본 판정만 기록한다. 직접 녹화 파일은 기존 조회를 유지한다."""
    _write(root, target, phase="held", state="basic_pending", identity=identity)
    if source:
        if not _check_generated(root, source, expected, target, identity):
            return False
    elif not _has_video(target) or _identity(target) != identity:
        return False
    timings = {"copy": copy_seconds} if copy_seconds is not None else {}
    _write(root, target, phase="held", state="basic_ok", identity=identity, timings=timings)
    return True


def basic_finish(
    root, target, source=None, expected=None, *, copy_seconds=None, output_identity=None
):
    """기본 검사 성공은 정밀 검사 캐시나 해제 마커를 만들지 않는다."""
    paths = [source, target] if source else [target]
    try:
        with ExitStack() as stack:
            if not all(stack.enter_context(claim(root, p)) for p in paths):
                return False
            identity = _basic_identity(root, target)
            if not identity or (source and not expected):
                return False
            if output_identity is not None and identity != output_identity:
                return False
            if _check_basic_locked(root, target, identity, source, expected, copy_seconds):
                return True
        # 기록 쓰기 실패 시 최종 경로를 비우면 재시작 스캔이 같은 TS를 다시 변환한다.
        if output_identity is not None:
            hold_generated(root, target, output_identity)
        return False
    except ERRORS as exc:
        logger.warning("기본 검사 보류: %s", type(exc).__name__)
        return False


def basic_generated(root, source, expected, target, *, copy_seconds=None, output_identity=None):
    """이번에 생성한 결과만 실패 시 보관 이름으로 옮긴다."""
    return basic_finish(
        root,
        target,
        source,
        expected,
        copy_seconds=copy_seconds,
        output_identity=output_identity or _identity(target),
    )


def _duration_us(streams):
    """단일 스트림에서 신뢰할 수 있는 길이만 마이크로초로 반환한다."""
    if len(streams) != 1:
        return None
    try:
        length = int(float(streams[0].get("duration")) * 1_000_000)
        return length if length > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _track_percent(out_time_us, duration_us):
    if not duration_us or not 0 < out_time_us <= duration_us:
        return None
    return min(99.0, round(out_time_us / duration_us * 100, 1)) or None


@contextmanager
def _sample_publisher(publish):
    """검사 한 번에 표본 하나만 보관하고, 단계 변경 전 발행을 종료한다."""
    if not publish:
        yield None
        return
    wake = threading.Event()
    latest = None
    closed = False

    def push(sample):
        nonlocal latest
        if latest is None:
            writer.start()
        changed = latest is None or latest["track"] != sample["track"]
        latest = sample
        if changed:
            wake.set()

    def run():
        sent = None
        while True:
            wake.wait(PROGRESS_INTERVAL)
            wake.clear()
            if closed:
                return
            sample = latest
            if sample is not sent:
                try:
                    publish(sample)
                except Exception:
                    logger.warning("검사 진행 정보 발행 실패")
                sent = sample

    writer = threading.Thread(target=run, daemon=True)
    try:
        yield push
    finally:
        closed = True
        wake.set()
        if writer.ident is not None:
            writer.join()


def _progress_sink(track, count, duration, callback):
    """시간축이 역행하거나 길이를 초과하면 해당 트랙은 단계만 표시한다."""
    last = None

    def emit(value):
        nonlocal last, duration, callback
        if not callback or value == last:
            return
        if (last is not None and value < last) or (duration and value > duration):
            duration = None
        last = value
        percent = _track_percent(value, duration)
        try:
            callback(
                dict(
                    track=track,
                    track_index=1 if track == "video" else 2,
                    track_count=count,
                    sampled_at=time.time(),
                    progress_known=percent is not None,
                    percent=percent or 0.0,
                    processed_seconds=max(0, value) / 1e6,
                    duration_seconds=duration / 1e6 if duration else None,
                )
            )
        except Exception:
            callback = None
            logger.warning("진행 정보 전달 중단, 검사는 계속합니다")

    return emit


def _read_progress(stream, emit):
    """표시 여부와 무관하게 판정용 양수 시간과 마지막 손상 위치를 보존한다."""
    decoded, position = False, None
    for line in stream:
        if match := re.match(rb"out_time_us=(-?\d{1,20})\s*$", line):
            value = int(match[1])
            decoded |= value > 0
            emit(value)
        elif match := re.match(rb"out_time=(\d+:\d\d:\d\d)", line):
            position = match[1].decode()
    return decoded, position


def _read_errors(stream):
    """파이프 경계에 걸친 오류도 인식하되 전체 오류 로그는 보관하지 않는다."""
    tail, failed, damaged = b"", False, False
    while block := stream.read(8192):
        text = tail + block.lower()
        failed |= bool(block.strip())
        damaged |= bool(
            re.search(
                rb"corrupt|invalid data|error while decoding|error submitting packet|decode_slice_header",
                text,
            )
        )
        tail = text[-32:]
    return failed, damaged


def _decode_track(cmd, timeout, track, count, duration, on_progress):
    """두 파이프를 병렬로 비워 출력이 멎어도 검사 시간 제한을 유지한다."""
    emit = _progress_sink(track, count, duration, on_progress)
    with (
        subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc,
        ThreadPoolExecutor(max_workers=2) as readers,
    ):
        try:
            emit(0)
            stdout = readers.submit(_read_progress, proc.stdout, emit)
            stderr = readers.submit(_read_errors, proc.stderr)
            code = proc.wait(timeout=timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        decoded, position = stdout.result()
        failed, damaged = stderr.result()
    if damaged:
        return {"state": "damaged", "track": track, "position": position}
    if code or failed:
        return FAILED.copy()
    if not decoded:
        return {"state": "damaged", "track": track}
    return None


def track_quality(streams):
    """확인 가능한 단일 트랙의 속성과 길이만 표시한다."""
    quality = {}
    for kind in ("video", "audio"):
        group = [s for s in streams if s.get("codec_type") == kind]
        if len(group) != 1:
            continue
        stream = group[0]
        if re.fullmatch(r"[\w.-]{1,32}", str(stream.get("codec_name", ""))):
            quality[kind + "_codec"] = stream["codec_name"]
        if duration := _duration_us(group):
            quality[kind + "_seconds"] = duration / 1e6
        if kind == "video" and stream.get("height"):
            quality["height"] = stream["height"]
    if "video_seconds" in quality and "audio_seconds" in quality:
        delta = quality["video_seconds"] - quality["audio_seconds"]
        quality["duration_delta_ms"] = round(abs(delta) * 1000, 2)
    return quality


def _inspect(path, *, on_progress=None):
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,height,duration",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        timeout=30,
    )
    if probe.returncode:
        return {"state": "damaged" if b"Invalid data" in probe.stderr else "failed"}
    streams = json.loads(probe.stdout)["streams"]
    kinds = {s["codec_type"] for s in streams}
    if "video" not in kinds:
        return {"state": "damaged", "track": "video"}
    timings = {}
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
            "4" if track == "video" else "1",
            "-i",
            str(path),
            "-map",
            "0:" + track[0],
            "-f",
            "null",
            "-",
        ]
        duration = _duration_us([s for s in streams if s["codec_type"] == track])
        started = time.monotonic()
        error = _decode_track(
            cmd,
            max(600, path.stat().st_size // 100000),
            track,
            2 if "audio" in kinds else 1,
            duration,
            on_progress,
        )
        timings[track] = round(time.monotonic() - started, 4)
        if error:
            return dict(error, timings=timings, quality=track_quality(streams))
    return dict(state="ok", audio="audio" in kinds, timings=timings, quality=track_quality(streams))


def _verify_locked(
    root, path, require_audio=False, on_phase=None, phase="checking_source", on_progress=None
):
    path = Path(path)
    old = _read(root, path)
    if old.get("phase") in ("recording", "partial"):
        return FAILED.copy()
    identity = _identity(path)
    if old.get("identity") == identity and old.get("state") in ("ok", "damaged"):
        keys = ("state", "audio", "track", "position", "source", "quality", "timings")
        result = {k: old[k] for k in keys if k in old}
    else:
        _write(root, path, phase="checking", identity=identity)
        try:
            if on_phase:
                on_phase("waiting_check")
            with (
                _sample_publisher(on_progress) as push,
                _lock(_record(root, path)[0].parent / "decoder.lock", wait=True),
            ):
                if on_phase:
                    on_phase(phase)
                result = _inspect(path, on_progress=push) if push else _inspect(path)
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


def verify(root, path, require_audio=False, *, on_phase=None, on_progress=None):
    """전체 디코딩 판정을 기록한다. 이것만으로 삭제를 허용하지 않는다."""
    with claim(root, path) as held:
        if held:
            try:
                return _verify_locked(root, path, require_audio, on_phase, on_progress=on_progress)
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
            if data.get("review_reason"):
                reason = {"truncated": "선언 길이 초과", "packet": "영상 패킷 확인 실패"}.get(
                    data["review_reason"], "파일 구조 확인 불가"
                )
                return f"MP4 검사 보류({reason}): 원본 보존 · 수동 재시도 필요"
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


def generated_sibling(path, suffix):
    """같은 폴더에서 UUID와 접미사를 보존하고 파일명만 255바이트에 맞춘다."""
    path = Path(path)
    tail = f".{uuid4().hex}{suffix}"
    prefix = path.name.encode("utf-8")[: 255 - len(tail.encode("utf-8"))]
    return path.with_name(prefix.decode("utf-8", errors="ignore") + tail)


def hold_generated(root, path, identity=None):
    """이번 작업의 출력만 별도 이름으로 보존해 재시도 경로를 비운다."""
    path = Path(path)
    with claim(root, path) as held:
        try:
            if identity is None and held:
                identity = _read(root, path).get("identity")
            if not held or _identity(path) != identity or can_release(root, path):
                return False
            backup = generated_sibling(path, ".held")
            os.link(path, backup)
            if _identity(path) != identity or not os.path.samefile(path, backup):
                return False
            path.unlink()
            record = _read(root, path)
            if record.get("state") == "basic_pending" and record.get("identity") == identity:
                # 실패한 결과는 보존하고, 비워진 경로에서는 새 변환본을 검사할 수 있게 한다.
                _write(root, path, phase="pending")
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


def finish(
    root,
    sources,
    target,
    *,
    retain=False,
    require_audio=False,
    on_phase=None,
    on_progress=None,
    expected=None,
    copy_seconds=None,
):
    """모든 입력과 결과가 동일한 상태로 검사를 통과해야 해제한다."""
    paths = list(dict.fromkeys(Path(p) for p in [*sources, target]))
    target = Path(target)
    try:
        with ExitStack() as stack:
            if not all(stack.enter_context(claim(root, p)) for p in paths):
                return False
            if expected is not None and any(
                expected.get(str(p)) != _identity(p) for p in paths if p != target
            ):
                return False
            for p in paths:
                old = _read(root, p)
                if expected is not None and p != target and old.get("phase") == "recording":
                    _write(root, p, phase="pending", identity=expected[str(p)])
                if (
                    p != target
                    and old.get("phase") == "held"
                    and old.get("identity") != _identity(p)
                ):
                    return False
            results = [
                _verify_locked(root, p, on_phase=on_phase, on_progress=on_progress)
                for p in paths
                if p != target
            ]
            results.append(
                _verify_locked(
                    root,
                    target,
                    require_audio or any(r.get("audio") for r in results),
                    on_phase,
                    "checking_output",
                    on_progress,
                )
            )
            if expected is not None and any(
                expected.get(str(p)) != _identity(p) for p in paths if p != target
            ):
                return False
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
                if p != target:
                    data["output"] = _record(root, target)[1]
                    data["output_identity"] = _identity(target)
                elif copy_seconds is not None:
                    data.setdefault("timings", {})["copy"] = copy_seconds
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
