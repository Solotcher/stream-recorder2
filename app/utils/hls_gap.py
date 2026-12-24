"""재연결 직후 확인된 MPEG-TS 누락 구간만 제한적으로 보충한다."""

import asyncio
import logging
import math
import os
import shutil
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import aiohttp

from app.utils.recovery_parts import _INVALID, _inspect
from scripts import media_integrity as integrity


@dataclass(frozen=True)
class Segment:
    sequence: int
    duration: float
    url: str = field(repr=False)


def media_url(url):
    if not isinstance(url, str) or "\\" in url or any(c.isspace() for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and not parsed.username
            and "@" not in parsed.netloc
            and not parsed.fragment
            and parsed.path.lower().endswith(".m3u8")
        )
    except ValueError:
        return False


def parse_media(text, url):
    """일반 미디어 목록 외에는 빈 목록을 반환한다."""
    lines = text.strip().splitlines()
    if not lines or lines[0] != "#EXTM3U" or not media_url(url):
        return []
    try:
        return _segments(lines[1:], url)
    except (ValueError, OverflowError):
        return []


def _segments(lines, url):
    sequence = duration = None
    result = []
    seen = set()
    for line in lines:
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:") and sequence is None and not result:
            sequence = int(line.split(":", 1)[1])
            if sequence < 0:
                return []
        elif line.startswith("#EXTINF:") and duration is None:
            duration = float(line.split(":", 1)[1].split(",")[0])
            if not 0 < duration <= 60:
                return []
        elif (
            line.startswith(
                (
                    "#EXT-X-VERSION:",
                    "#EXT-X-TARGETDURATION:",
                    "#EXT-X-PROGRAM-DATE-TIME:",
                    "#EXT-X-INDEPENDENT-SEGMENTS",
                    "#EXT-X-ALLOW-CACHE:",
                )
            )
            or not line
        ):
            continue
        elif line.startswith("#EXT"):
            return []
        elif not line.startswith("#"):
            link = urljoin(url, line)
            if (
                sequence is None
                or duration is None
                or link in seen
                or not _same_origin_ts(url, link)
            ):
                return []
            seen.add(link)
            result.append(Segment(sequence + len(result), duration, link))
            duration = None
    return result if duration is None else []


def _same_origin_ts(url, link):
    base, part = urlsplit(url), urlsplit(link)
    return (
        base.scheme == part.scheme
        and base.netloc == part.netloc
        and not part.fragment
        and part.path.lower().endswith(".ts")
        and "\\" not in link
        and not any(c.isspace() for c in link)
    )


def select_gap(segments, anchor, left, right, tolerance=0.04):
    """anchor는 첫 목록 구간의 영상 DTS. 두 경계가 유일하게 대응해야 한다."""
    if not math.isfinite(anchor + left + right) or not 0 < right - left <= 15:
        return []
    bounds = [anchor]
    for segment in segments:
        bounds.append(bounds[-1] + segment.duration)
    starts = [i for i, t in enumerate(bounds) if abs(t - left) <= tolerance]
    ends = [i for i, t in enumerate(bounds) if abs(t - right) <= tolerance]
    if len(starts) != 1 or len(ends) != 1 or not 1 <= ends[0] - starts[0] <= 6:
        return []
    return segments[starts[0] : ends[0]]


LIMIT = 32 * 1024**2
PREFIX = 2 * 1024**2
PACKET = 188


def slot(root):
    return integrity.claim(root, Path(root) / ".hls-gap-slot")


@dataclass
class Budget:
    remaining: int


async def _read_limited(content, limit):
    budget = Budget(limit) if isinstance(limit, int) else limit
    body = bytearray()
    async for block in content.iter_chunked(65536):
        if len(block) > budget.remaining:
            raise ValueError("크기 제한")
        budget.remaining -= len(block)
        body.extend(block)
    return body


async def _get(session, url, budget):
    async with session.get(url, allow_redirects=False) as response:
        if (
            response.status != 200
            or response.headers.get("Content-Encoding", "identity") != "identity"
        ):
            raise ValueError("응답 거부")
        return await _read_limited(response.content, budget)


def _is_ts(data):
    return (
        len(data) >= PACKET * 3
        and not len(data) % PACKET
        and all(b == 0x47 for b in data[::PACKET])
    )


def _snapshot(path, folder):
    if not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as stream:
        data = stream.read(PREFIX)
    data = data[: len(data) // PACKET * PACKET]
    if not _is_ts(data):
        return None
    sample = folder / "prefix.sample"
    sample.write_bytes(data)
    return sample


async def _first_packets(path, folder, left):
    while True:
        try:
            sample = await asyncio.to_thread(_snapshot, path, folder)
        except PermissionError:
            sample = None
        if sample:
            try:
                right = await asyncio.to_thread(_inspect, sample)
                _gap(left, right)
                return right
            except _INVALID:
                if sample.stat().st_size >= PREFIX - PACKET:
                    raise
        await asyncio.sleep(0.2)


def _gap(left, right):
    values = []
    for track in ("video", "audio"):
        codec, _, end, frame = left[track]
        other, start, _, step = right[track]
        if codec != other:
            raise ValueError("형식 불일치")
        values.append((start - end, min(frame, step) + 1e-6))
    if abs(values[0][0] - values[1][0]) > sum(t for _, t in values):
        raise ValueError("시간축 불일치")
    return values


def _continuous(left, right):
    return all(abs(delta) <= tol for delta, tol in _gap(left, right))


async def _piece(session, segment, folder, budget):
    data = await _get(session, segment.url, budget)
    if not _is_ts(data):
        raise ValueError("TS 확인 실패")
    path = folder / f"{segment.sequence}.sample"
    await asyncio.to_thread(path.write_bytes, data)
    return path, await asyncio.to_thread(_inspect, path)


def _save(root, current, temp, report):
    # 감시 중인 리먹싱 워커가 보충 파일을 독립 녹화로 취급하지 않도록 구분한다.
    target = current.with_name(f"gap-{uuid4().hex}.piece")
    if not integrity.protect(root, target, "recording"):
        raise OSError("보호 불가")
    identity = integrity._identity(temp)
    os.link(temp, target)
    report.setdefault("identities", {})[str(target)] = identity
    report["saved"].append(str(target))
    if not integrity.protect(root, target, "pending"):
        raise OSError("보호 갱신 불가")


async def _download(items, fetch):
    # 한 복구 작업 안에서만 두 요청을 겹치고, 실패·취소 시 남은 요청을 회수한다.
    pool = asyncio.Semaphore(2)

    async def run(item):
        async with pool:
            return await fetch(item)

    tasks = [asyncio.create_task(run(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _fill(session, root, current, url, folder, left, right, report):
    text = await _get(session, url, 256 * 1024)
    segments = parse_media(text.decode("utf-8"), url)
    if not segments:
        return "unsupported"
    budget = Budget(LIMIT - len(text))
    anchor, tracks = await _piece(session, segments[0], folder, budget)
    selected = select_gap(
        segments,
        tracks["video"][1],
        left["video"][2],
        right["video"][1],
        min(left["video"][3], right["video"][3]) + 1e-6,
    )
    if not selected:
        return "expired_or_uncertain"

    async def fetch(item):
        if item == segments[0]:
            path, observed = anchor, tracks
            report["duplicates"] += 1
        else:
            path, observed = await _piece(session, item, folder, budget)
        _save(root, current, path, report)
        return report["saved"][-1], observed

    ordered = await _download(selected, fetch)
    for _, observed in ordered:
        if not _continuous(left, observed):
            return "mismatch"
        left = observed
    if not _continuous(left, right):
        return "mismatch"
    report["parts"] = [p for p, _ in ordered]
    return "candidate"


async def _recover(root, previous, current, url, folder, report, headers):
    left = await asyncio.to_thread(_inspect, previous)
    if shutil.disk_usage(root).free < 5 * 1024**3 + LIMIT:
        return "space"
    async with aiohttp.ClientSession(
        headers=headers, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False
    ) as session:
        right = await _first_packets(current, folder, left)
        reason = _measure(left, right, report)
        if reason:
            return reason
        return await _fill(session, root, current, url, folder, left, right, report)


def _measure(left, right, report):
    gaps = _gap(left, right)
    delta = gaps[0][0]
    if _continuous(left, right):
        report.update(missing_seconds=0, remaining_seconds=0)
        return "continuous"
    if delta <= 0:
        return "overlap"
    report.update(missing_seconds=delta, remaining_seconds=delta)
    if delta > 15:
        return "limit"
    return None


async def _run_until_stop(work, stop, seconds):
    task = asyncio.create_task(work)
    cancel = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({task, cancel}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            return "stopped"
        return task.result() if task.done() else "timeout"
    finally:
        task.cancel()
        cancel.cancel()
        await asyncio.gather(task, cancel, return_exceptions=True)


async def recover_gap(root, previous, current, url, stop, deadline, headers=None):
    """실시간 수집과 독립적으로 동작한다. 후보는 완성된 파트와 다시 대조한다."""
    report = dict(
        parts=[],
        saved=[],
        missing_seconds=None,
        recovered_seconds=0,
        remaining_seconds=None,
        duplicates=0,
        reason="unavailable",
    )
    seconds = 15 if deadline is None else min(15, deadline - time.monotonic())
    if not media_url(url) or stop.is_set() or seconds <= 0:
        return report
    try:
        with slot(root) as held:
            if not held:
                report["reason"] = "busy"
                return report
            with TemporaryDirectory(dir=root, prefix=".gap-") as tmp:
                work = _recover(
                    root, Path(previous), Path(current), url, Path(tmp), report, headers
                )
                report["reason"] = await _run_until_stop(work, stop, seconds)
    except (*_INVALID, aiohttp.ClientError) as exc:
        logging.getLogger(__name__).warning("누락 구간 확인 불가: %s", type(exc).__name__)
        report["reason"] = "unavailable"
    finally:
        if report["reason"] != "candidate":
            report["parts"] = []
            for path in report["saved"]:
                integrity.protect(root, path, "partial")
    return report


@asynccontextmanager
async def alongside(root, parts, current, url, reports, stop=None, deadline=None, headers=None):
    """수집 프로세스와 함께 시작하고, 새 파트가 없으면 보충 작업도 취소한다."""
    if not parts or not url or not media_url(url):
        yield
        return
    previous = parts[-1]

    async def observe():
        report = await recover_gap(
            root, previous, current, url, stop or asyncio.Event(), deadline, headers
        )
        reports.append(report)
        return report

    task = asyncio.create_task(observe())
    accepted = False
    try:
        yield
        if parts[-1] == current:
            report = await task
            parts[-1:-1] = report["parts"]
            accepted = True
    finally:
        task.cancel()
        (result,) = await asyncio.gather(task, return_exceptions=True)
        if not accepted and isinstance(result, dict) and result["reason"] == "candidate":
            for path in result["saved"]:
                if not integrity.protect(root, path, "partial"):
                    logging.getLogger(__name__).warning("보충 파일 보호 상태 갱신 실패")
            result.update(reason="aborted", parts=[])


def finalize(reports, success):
    """병합과 무결성 검사 전에는 보충 시간을 성공으로 집계하지 않는다."""
    for item in reports:
        if item["reason"] == "candidate":
            item["reason"] = "recovered" if success else "unverified"
            if success:
                item.update(recovered_seconds=item["missing_seconds"], remaining_seconds=0)
