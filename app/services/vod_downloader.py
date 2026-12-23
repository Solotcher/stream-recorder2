import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.logger import logger
from app.utils.telegram_bot import send_telegram_message


def _detect_platform(url: str) -> str:
    """URL에서 VOD 플랫폼을 판별한다 — 미지원 URL은 거부(기본 YouTube 처리 금지).

    Raises:
        ValueError: 어떤 플랫폼 패턴과도 일치하지 않는 URL
    """
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("지원하지 않는 주소입니다.")
    host = parsed.netloc.lower().removeprefix("www.")
    if host == "chzzk.naver.com" and parsed.path.startswith("/video/"):
        return "chzzk"
    if host in ("youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com"):
        return "youtube"
    if host in ("tiktok.com", "kick.com"):
        return host.split(".")[0]
    raise ValueError("지원하지 않는 VOD 주소입니다.")


def _build_vod_command(url: str, output_dir: str, platform: str) -> list[str]:
    """yt-dlp 명령어 조립 — --newline으로 진행률을 라인 단위로 출력한다.

    YouTube VOD는 bgutil-pot-provider에서 발급받은 PO 토큰을
    함께 주입한다 — PO 토큰 없이는 CDN URL이 다운로드 중 403으로
    차단된다 (2026-10-22 실측: 24.9% 진행 후 403).
    """
    from app.utils.youtube_pot import get_pot_args

    base_cmd = [settings.YTDLP_PATH, "--no-playlist", "--newline"]
    pot_args = get_pot_args() if platform == "youtube" else []

    if platform == "tiktok":
        output_template = os.path.join(output_dir, "TikTok", "%(uploader)s_%(title)s.%(ext)s")
        return base_cmd + ["-o", output_template, url]
    elif platform == "kick":
        output_template = os.path.join(output_dir, "Kick", "%(uploader)s_%(title)s.%(ext)s")
        return base_cmd + ["-o", output_template, url]
    elif platform == "chzzk":
        # 치지직 playback MPD는 바이트범위 SegmentList(<Initialization range=.../>)
        # 라서 yt-dlp 파서가 KeyError('sourceURL')로 죽는다(2026-10.26 실측, 업스트림
        # 미수정). MPD의 mp4 Representation BaseURL(완성 파일 하나)을 포맷으로
        # 승격하는 전용 래퍼로 실행한다 — 쿠키 주입도 래퍼 내부에서 처리.
        wrapper = os.path.join(
            str(Path(__file__).resolve().parents[2]),
            "scripts",
            "chzzk_vod_ytdlp.py",
        )
        output_template = os.path.join(output_dir, "%(uploader)s", "VOD_%(title)s.%(ext)s")
        return [sys.executable, wrapper, "-o", output_template, url]
    else:  # youtube
        output_template = os.path.join(output_dir, "%(uploader)s", "VOD_%(title)s.%(ext)s")
        return (
            base_cmd
            + pot_args
            + [
                "-f",
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "-S",
                "vcodec:h264,res,acodec:m4a",
                "--merge-output-format",
                "mp4",
                "-o",
                output_template,
                url,
            ]
        )


def run_ytdlp_with_progress(url: str, output_dir: str, platform: str) -> int:
    """yt-dlp를 스트리밍 실행하며 진행률을 파싱해 Redis에 기록한다 (sync).

    Celery 태스크와 async fallback이 공유하는 유일한 다운로드 경로다.
    yt-dlp는 진행 라인([download]/[Merger])을 STDOUT에 쓴다(D-5 실측) —
    stdout 드레인 스레드가 즉시 파싱하고 stderr도 호환을 위해 병렬 파싱한다.
    데몬 하트비트 스레드가 proc 생존 중 15초마다 TTL을 연장한다 —
    [Merger] 이후 ffmpeg 병합이 수 분간 무출력이어도 merging 상태가
    대시보드에서 소멸하지 않는다 (라인 도착과 무관). 텔레그램 알림은
    호출자 책임이며, Redis 기록 예외는 절대 전파하지 않는다 (다운로드 생존 우선).

    Returns:
        yt-dlp 종료 코드 (프로세스 예외 시 -1)
    """
    from app.services.vod_progress import (
        extract_ytdlp_title,
        parse_ytdlp_progress,
        touch_download_progress,
        update_download_progress_sync,
    )

    def _record(**kwargs) -> None:
        """진행률 기록 — Redis 예외를 흡수해 다운로드를 보호한다."""
        try:
            update_download_progress_sync(url=url, platform=platform, **kwargs)
        except Exception as exc:
            logger.warning(f"[VOD진행률] 기록 실패(무시): {exc}")

    stop_beat = threading.Event()

    def _heartbeat_loop() -> None:
        """proc 생존 중 15초마다 TTL 연장 (payload 보존) — 라인 도착과 무관."""
        while not stop_beat.wait(15):
            try:
                touch_download_progress(url)
            except Exception as exc:
                logger.warning(f"[VOD진행률] 하트비트 실패(무시): {exc}")

    _record(status="downloading")

    cmd = _build_vod_command(url, output_dir, platform)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    beat_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    beat_thread.start()

    # 진행 라인은 STDOUT으로 온다(D-5 실측) — stderr 병렬 파싱은 호환 유지
    returncode = 0
    stderr_tail = ""
    current_title = ""
    try:

        def _process_line(line: str) -> None:
            """[download]/[Merger]/[info] 라인 한 줄을 파싱해 기록한다.

            yt-dlp는 진행 라인을 STDOUT에 쓴다(D-5 실측) — stderr 루프와
            stdout 드레인 양쪽에서 호출된다. current_title 갱신은 두 스레드에서
            경합할 수 있으나 문자열 대입은 GIL 하 원자적이고, 최악의 경우 한 건의
            기록이 옛 제목을 달 뿐이다.
            """
            nonlocal current_title
            line = line.strip()
            if not line:
                return
            if line.startswith("[Merger]"):
                # 다운로드(100%) 후 병합 단계 — 진행 바는 가득 찬 상태 유지
                _record(title=current_title, status="merging", percent=100.0)
                return
            title_match = extract_ytdlp_title(line)
            progress = parse_ytdlp_progress(line)
            if title_match:
                current_title = title_match
            if title_match or progress:
                _record(
                    title=current_title,
                    status="downloading",
                    percent=progress["percent"] if progress else 0.0,
                    speed=progress["speed"] if progress else "",
                    eta=progress["eta"] if progress else "",
                    total_size=progress["total_size"] if progress else "",
                )

        # stdout은 별도 스레드에서 읽어 데드락 방지 + 진행 라인 즉시 파싱
        stdout_lines: list[str] = []

        def _drain_stdout() -> None:
            for line in proc.stdout:
                stdout_lines.append(line)
                _process_line(line)

        stdout_thread = threading.Thread(target=_drain_stdout, daemon=True)
        stdout_thread.start()

        for raw_line in proc.stderr:
            stripped = raw_line.strip()
            if stripped:
                stderr_tail = (stderr_tail + "\n" + stripped)[-2000:] if stderr_tail else stripped
                _process_line(stripped)
        proc.wait()
        # stdout 드레인 잔여 라인 처리 대기 — 터미널 기록이 마지막 진행률을
        # 덮어쓰지 않도록 순서를 보장한다
        stdout_thread.join(timeout=5)
        returncode = proc.returncode
    except Exception as e:
        logger.error(f"[VOD Download] 프로세스 예외: {e}")
        if proc.poll() is None:
            proc.kill()
        returncode = -1
    finally:
        # 프로세스 종료 = 하트비트 종료 — 완료/실패 기록과의 경합 제거
        stop_beat.set()
        beat_thread.join(timeout=2)

    # 완료/실패 상태 기록
    if returncode == 0:
        _record(status="completed", percent=100.0)
    else:
        _record(status="failed", percent=0.0)
        logger.error(f"[VOD Download] {platform} 실패 (code={returncode}): {stderr_tail[-1000:]}")
    return returncode


async def download_vod_task(url: str, output_dir: str = settings.OUTPUT_DIR) -> None:
    """VOD 다운로드 — 공유 러너로 진행률을 기록하고 텔레그램으로 알린다."""
    try:
        platform = _detect_platform(url)
    except ValueError as exc:
        logger.error(f"[VOD Download] {exc}")
        await send_telegram_message(f"<b>VOD 다운로드 거부</b>\n- URL: {url}\n{exc}")
        return
    logger.info(f"[VOD Download] {platform} 영상 다운로드 요청 시작: {url}")
    await send_telegram_message(f"<b>{platform} VOD 다운로드 시작</b>\n- URL: {url}")

    rc = await asyncio.to_thread(run_ytdlp_with_progress, url, output_dir, platform)

    if rc == 0:
        logger.info(f"[VOD Download] {platform} 완료: {url}")
        await send_telegram_message(f"<b>VOD 다운로드 완료</b>\n- URL: {url}")
    else:
        logger.error(f"[VOD Download] {platform} 실패 (code={rc})")
        await send_telegram_message(f"<b>VOD 다운로드 에러</b>\n- URL: {url}\ncode: {rc}")
