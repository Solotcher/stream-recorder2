"""SOOP HLS 직접 다운로드 녹화기 — 발급 프록시 우회(1080p+) 경로.

브라우저 캡처 경로(soop_browser_worker — 그리드 에이전트 연동)와 별개의
순수 다운로드 녹화기다. Chromium이 전혀 필요 없다:

    player_live_api.php  → BNO/채널 확인 (국내 IP 직접)
    player_live_api.php  → AID 발급 (직접 발급 결과가 1080p 미만이면 SOCKS5 프록시로 재발급)
    broad_stream_assign  → 마스터 m3u8 view_url (AID와 같은 경로로 재발급)
    마스터 파싱 → 최상위 레벨(원본 우선) → ffmpeg -c copy MPEG-TS 녹화

한국 IP로 발급하면 마스터에 hd(960x540)까지만 내려온다(SOOP 지역 정책).
해외 발급이 필요한 위 2요청만 프록시(tor 사이드카 등)로 보내고 마스터와
세그먼트는 국내 IP로 직접 받는다(2026-12-11 실측: original 세그먼트
ffprobe 2560x1440 확인). 프록시가 없거나 실패해도 540p로라도 녹화를
계속한다(폴백 계약 — 브라우저 워커의 데이터 회수 원칙과 동일).
"""

import asyncio
import json
import logging
import math
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from uuid import uuid4

if __package__:
    from scripts import media_integrity as integrity
else:
    import media_integrity as integrity

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.utils import hls_gap

logger = logging.getLogger("soop_hls_recorder")

BASE_API_URL = "https://live.sooplive.com/afreeca/player_live_api.php"
STREAM_ASSIGN_URL = "https://livestream-manager.sooplive.com/broad_stream_assign.html"
PAGE_REFERER = "https://play.sooplive.com/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
FFMPEG_BIN = os.environ.get("FFMPEG_PATH", "ffmpeg")

# 이 높이 미만이면(한국 IP 발급 결과) 프록시 재발급을 시도한다
MIN_HD_HEIGHT = 1080
# 운영(compose)에서는 SOOP_ISSUE_PROXY=socks5://tor:9050 로 주입한다
PROXY_ENV = "SOOP_ISSUE_PROXY"

_API_HEADERS = {
    "Referer": PAGE_REFERER,
    "Origin": PAGE_REFERER,
    "User-Agent": USER_AGENT,
    "Content-Type": "application/x-www-form-urlencoded",
}


def parse_master_levels(master_text: str) -> list[dict]:
    """마스터 플레이리스트 텍스트를 레벨 목록으로 파싱한다.

    각 레벨: {"name", "width", "height", "url"}. URL은 상대경로일 수 있다.
    #EXT-X-STREAM-INF(NAME=,RESOLUTION=) 다음의 비주석 라인이 레벨 URL이다.
    """
    levels = []
    pending = None
    for raw in master_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            name_m = re.search(r"NAME=([^,]+)", line)
            res_m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
            pending = {
                "name": name_m.group(1) if name_m else "",
                "width": int(res_m.group(1)) if res_m else 0,
                "height": int(res_m.group(2)) if res_m else 0,
                "url": None,
            }
        elif not line.startswith("#") and pending is not None:
            pending["url"] = line
            levels.append(pending)
            pending = None
    return levels


def pick_best_level(levels: list[dict]) -> dict | None:
    """픽셀 수가 가장 큰 레벨을 고른다(원본 화질 우선)."""
    if not levels:
        return None
    return max(levels, key=lambda level: level["width"] * level["height"])


def _proxy_connector(proxy_url: str | None):
    """SOCKS5 프록시 커넥터를 만든다(원격 DNS — tor 권장 구성)."""
    if not proxy_url:
        return None
    from aiohttp_socks import ProxyConnector, ProxyType

    parsed = urllib.parse.urlparse(proxy_url)
    return ProxyConnector(
        proxy_type=ProxyType.SOCKS5,
        host=parsed.hostname,
        port=parsed.port or 1080,
        rdns=True,
    )


async def _issue(bno: str, proxy_url: str | None) -> tuple[str, str]:
    """AID와 마스터 view_url을 발급받는다. proxy_url이 있으면 이 2요청만 경유한다."""
    import aiohttp

    async with aiohttp.ClientSession(connector=_proxy_connector(proxy_url)) as session:
        async with session.post(
            BASE_API_URL,
            data={"bno": bno, "stream_type": "common", "type": "aid", "quality": "master"},
            headers=_API_HEADERS,
        ) as response:
            body = await response.text()
            try:
                token = json.loads(body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"AID 응답이 JSON이 아님({len(body)}B): {body[:120]}") from exc
        aid = (token.get("CHANNEL") or {}).get("AID") or ""
        if not aid:
            raise RuntimeError(f"AID 발급 실패: {str(token)[:150]}")
        async with session.get(
            f"{STREAM_ASSIGN_URL}?return_type=gcp_cdn&broad_key={bno}-common-master-hls",
            headers=_API_HEADERS,
        ) as response:
            assign = json.loads(await response.text())
        view_url = assign.get("view_url")
        if not view_url:
            raise RuntimeError(f"stream assign 실패: {str(assign)[:150]}")
        return aid, view_url


def _with_aid(view_url: str, aid: str) -> str:
    separator = "&" if "?" in view_url else "?"
    return f"{view_url}{separator}aid={aid}"


def compose_variant_url(view_url: str, level_url: str) -> str:
    """채택 레벨의 상대 URL을 마스터 기준 URL로 해석한다(티켓 D).

    화질 선택과 기준 URL이 항상 한 쌍을 이루도록 — 선택된 레벨 자신의
    경로만 사용하고 다른 레벨 경로와 혼용하지 않는다.
    """
    return urllib.parse.urljoin(view_url, level_url)


def public_stream_result(info: dict) -> dict:
    """공개 결과에서 서명(aid 토큰) URL을 제거한다(티켓 D).

    채택 화질(name/width/height)과 기준 URL(base_url — aid 파라미터만
    제거한 채택 레벨 URL)의 쌍은 유지한다. 내부 녹화용 원본 url은 반환값에
    절대 포함하지 않는다.
    """
    public = {key: value for key, value in info.items() if key != "url"}
    parsed = urllib.parse.urlparse(info.get("url", ""))
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if key != "aid"
    ]
    public["base_url"] = urllib.parse.urlunparse(
        parsed._replace(query=urllib.parse.urlencode(query))
    )
    return public


async def resolve_recording_stream(bj_id: str, proxy_url: str | None = None) -> dict:
    """녹화 대상 스트림 URL을 확정한다 — (직접 발급 → 부족 시 프록시 재발급).

    반환: {"bno", "name", "width", "height", "url", "issued_via"}
    issued_via는 "direct"(1080p+ 확보 또는 프록시 없음) | "proxy" | "direct-fallback"
    (프록시가 있었으나 개선 없음) 중 하나다.
    """
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.post(
            BASE_API_URL,
            data={"bid": bj_id, "bno": "", "type": "live", "player_type": "html5"},
            headers=_API_HEADERS,
        ) as response:
            body = await response.text()
            try:
                channel = json.loads(body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"채널 응답이 JSON이 아님({len(body)}B): {body[:120]}") from exc
        info = channel.get("CHANNEL") or {}
        bno = str(info.get("BNO") or "")
        if not bno:
            raise RuntimeError(f"방송 번호 없음/비방송 (result={info.get('RESULT')})")

    issued_via = "direct"
    aid, view_url = await _issue(bno, None)
    async with (
        aiohttp.ClientSession() as session,
        session.get(_with_aid(view_url, aid), headers=_API_HEADERS) as response,
    ):
        master = await response.text()
    best = pick_best_level(parse_master_levels(master))
    if best is None:
        raise RuntimeError("마스터 플레이리스트 파싱 실패")

    if best["height"] < MIN_HD_HEIGHT and proxy_url:
        logger.info(
            f"직접 발급 최고 레벨 {best['name']}({best['width']}x{best['height']}) "
            f"< {MIN_HD_HEIGHT}p — 프록시 재발급 시도"
        )
        try:
            aid, view_url = await _issue(bno, proxy_url)
            async with (
                aiohttp.ClientSession() as session,
                session.get(_with_aid(view_url, aid), headers=_API_HEADERS) as response,
            ):
                master = await response.text()
            proxy_best = pick_best_level(parse_master_levels(master))
            if proxy_best is not None and proxy_best["height"] > best["height"]:
                best, issued_via = proxy_best, "proxy"
        except Exception as exc:
            logger.warning(f"프록시 재발급 실패(직접 발급 결과로 계속): {exc}")
            issued_via = "direct-fallback"
    elif best["height"] < MIN_HD_HEIGHT:
        issued_via = "direct-fallback"

    resolved = {
        "bno": bno,
        "name": best["name"],
        "width": best["width"],
        "height": best["height"],
        "url": compose_variant_url(view_url, best["url"]),
        "issued_via": issued_via,
    }
    logger.info(
        f"[{bj_id}] 녹화 레벨 확정: {resolved['name']} "
        f"({resolved['width']}x{resolved['height']}, 발급={issued_via})"
    )
    return resolved


async def record_hls(
    bj_id: str,
    output_path: str,
    duration_seconds: float,
    proxy_url: str | None = None,
) -> dict:
    """HLS를 MPEG-TS로 copy 녹화한다. 부분 데이터도 회수한다(방송 종료 대응)."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ValueError("녹화 시간은 양수여야 합니다")
    parts = []
    gaps = []
    info = await resolve_recording_stream(bj_id, proxy_url)
    try:
        async with asyncio.timeout(duration_seconds + 90):
            status = await _collect(
                info, bj_id, proxy_url, output_path, duration_seconds, parts, gaps
            )
    except TimeoutError:
        if not parts:
            raise
        status = "partial"
    if not parts:
        raise RuntimeError("ffmpeg 출력 없음")
    result_path = parts[0]
    if len(parts) > 1 and status != "partial":
        from app.utils.recovery_parts import merge_recovery_parts

        target = str(Path(output_path).with_name(f"recovered-{uuid4().hex}.ts"))
        if await asyncio.to_thread(merge_recovery_parts, parts, target):
            result_path = target
        else:
            status = "partial"
    root = Path(output_path).resolve().parent
    if status == "partial":
        for part in parts:
            if not integrity.protect(root, part, "partial"):
                logger.warning("부분 녹화 보호 상태 갱신 실패: 원본 유지")
    elif not await asyncio.to_thread(integrity.finish, root, parts, result_path):
        status = "damaged" if "손상:" in integrity.describe(root, *parts, result_path) else "failed"
    hls_gap.finalize(gaps, status in ("completed", "ended"))
    for gap in gaps:
        logger.info(
            "구간 복구: %s, 보충 %.2f초, 남은 누락 %s",
            gap["reason"],
            gap["recovered_seconds"],
            gap["remaining_seconds"],
        )
    return dict(
        info,
        gaps=gaps,
        output_path=result_path,
        bytes=os.path.getsize(result_path),
        parts=parts,
        status=status,
    )


def _duration(path):
    """측정 불가 시 완료를 추정하지 않는다."""
    try:
        raw = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        value = float(raw)
        return value if math.isfinite(value) and value > 0 else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


async def _collect(first, bj_id, proxy, output, remaining, parts, gaps):
    from aiohttp import ClientError

    info = first
    for delay in (0, 1, 2, 4):
        if delay:
            await asyncio.sleep(delay)
            try:
                info = await resolve_recording_stream(bj_id, proxy)
            except (OSError, ClientError):
                continue
            except RuntimeError:
                return "partial"
            if not first.get("bno") or info.get("bno") != first["bno"]:
                return "partial"
        target = Path(output)
        if delay or os.path.lexists(target):
            target = target.with_name(f"{target.stem}.retry-{uuid4().hex}{target.suffix}")
        same_level = all(
            first.get(k) and first[k] == info.get(k) for k in ("width", "height", "name")
        )
        url = info.get("url") if delay and same_level else None
        headers = {"Referer": PAGE_REFERER, "User-Agent": USER_AGENT}
        async with hls_gap.alongside(
            target.resolve().parent, parts, str(target), url, gaps, headers=headers
        ):
            capture_info = dict(info, recovery_probe=True) if url else info
            status, remaining = await _take(capture_info, str(target), remaining, parts)
        if status != "retry":
            return status
    return "partial"


async def _take(info, path, remaining, parts):
    root = Path(path).resolve().parent
    if not integrity.protect(root, path, "recording"):
        raise RuntimeError("녹화 경로 보호 실패")
    protected = True
    try:
        code, error = await _capture(info, path, remaining)
    finally:
        if os.path.isfile(path) and os.path.getsize(path):
            parts.append(path)
            if not integrity.protect(root, path, "pending"):
                logger.error("녹화 보호 상태 갱신 실패: 원본 유지")
                protected = False
    if not protected:
        return "partial", remaining
    if re.search(rb"\b(?:401|403)\b|Permission denied|No space left|Error writing", error):
        return "partial", remaining
    if not parts or parts[-1] != path:
        return ("retry" if parts else "failed"), remaining
    seconds = await asyncio.to_thread(_duration, path)
    if not seconds:
        return "partial", remaining
    remaining -= seconds
    if remaining <= 0.25:
        return ("completed" if not code and remaining >= -1 else "partial"), remaining
    if b"#EXT-X-ENDLIST" in error or await _ended(info.get("url")):
        return "ended", remaining
    return "retry", remaining


async def _ended(url):
    """조기 종료 시에만 동일 미디어 목록에서 명시적 종료를 확인한다."""
    import aiohttp

    if not url:
        return False
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.get(
                url,
                headers={"Referer": PAGE_REFERER, "User-Agent": USER_AGENT},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=3),
            ) as response,
        ):
            if response.status != 200:
                return False
            data = await response.content.read(256 * 1024)
            return b"#EXT-X-ENDLIST" in data.splitlines()
    except (aiohttp.ClientError, OSError):
        return False


async def _capture(info, output_path, duration_seconds):
    command = [
        FFMPEG_BIN,
        "-nostdin",
        "-n",
        "-loglevel",
        "error",
        "-user_agent",
        USER_AGENT,
        "-headers",
        f"Referer: {PAGE_REFERER}\r\n",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "5",
        "-reconnect_on_network_error",
        "1",
        "-reconnect_on_http_error",
        "5xx",
        "-copyts",
        "-t",
        str(duration_seconds),
        "-i",
        info["url"],
        "-c",
        "copy",
        "-mpegts_copyts",
        "1",
        *(["-flush_packets", "1"] if info.get("recovery_probe") else []),
        "-f",
        "mpegts",
        output_path,
    ]
    logger.info(f"ffmpeg 녹화 시작 — {duration_seconds}초, TS copy")
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=duration_seconds + 90)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    except asyncio.CancelledError:
        # 티켓 D — 취소 시 자식 ffmpeg를 정리한다. 부분 파일은 보존된다
        # (지우지 않는다) — 데이터 회수 원칙은 브라우저 워커와 동일하다.
        process.kill()
        await process.wait()
        raise

    return process.returncode, stderr or b""


def remux_ts_to_mp4(ts_path: str, delete_source: bool = True) -> str | None:
    """그리드/HLS 원본 MPEG-TS(H.264)를 MP4로 copy 리먹스한다. 성공 시 mp4 경로."""
    if not ts_path.lower().endswith(".ts"):
        logger.warning(f"TS→MP4 변환 대상이 아님 — 스킵: {ts_path}")
        return None
    mp4_path = ts_path[:-3] + ".mp4"
    root = Path(ts_path).resolve().parent
    if not integrity.has_space(root, [ts_path]) or integrity.verify(root, ts_path)["state"] != "ok":
        return None
    result = subprocess.run(
        [
            FFMPEG_BIN,
            "-nostdin",
            "-n",
            "-loglevel",
            "error",
            "-i",
            ts_path,
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            mp4_path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not os.path.exists(mp4_path):
        logger.error(f"TS→MP4 리먹스 실패: {result.stderr[-300:] if result.stderr else ''}")
        return None
    if not integrity.finish_generated(root, [ts_path], mp4_path):
        return None
    if delete_source:
        integrity.remove_verified(root, ts_path)
    return mp4_path


if __name__ == "__main__":
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] [soop_hls_recorder] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="SOOP HLS 직접 녹화기")
    parser.add_argument("bj_id", help="스트리머 ID")
    parser.add_argument("output_path", help="출력 .ts 경로")
    parser.add_argument("duration", nargs="?", type=float, default=120.0, help="녹화 시간(초)")
    parser.add_argument("--proxy", default=None, help="발급용 SOCKS5 (기본: SOOP_ISSUE_PROXY env)")
    args = parser.parse_args()
    proxy = args.proxy or os.environ.get(PROXY_ENV) or None
    result = asyncio.run(record_hls(args.bj_id, args.output_path, args.duration, proxy))
    # 티켓 D — 공개 경계에서 서명 URL을 제외한 결과만 출력한다
    print(json.dumps(public_stream_result(result), ensure_ascii=False, indent=1))
