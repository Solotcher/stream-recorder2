from __future__ import annotations

import asyncio
import contextlib
import json
import os
from contextlib import contextmanager
from typing import Any

from app.core.config import settings
from app.core.logger import logger
from app.extractors.base_extractor import BaseExtractor
from app.utils.safe_id import validate_channel_id
from app.utils.youtube_pot import get_pot_args


def _build_ytdlp_cmd(url: str, cookie_file: str | None) -> list:
    cmd = [
        settings.YTDLP_PATH,
        "--dump-json",
        "--no-download",
        "--no-playlist",
        "--socket-timeout",
        "15",
    ]
    if cookie_file:
        cmd.extend(["--cookies", cookie_file])
    proxy_url = settings.YOUTUBE_PROXY or settings.GLOBAL_PROXY
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])
    ext_args = []
    if settings.YOUTUBE_PO_TOKEN:
        ext_args.append(f"po_token={settings.YOUTUBE_PO_TOKEN}")
    if settings.YOUTUBE_VISITOR_DATA:
        ext_args.append(f"visitor_data={settings.YOUTUBE_VISITOR_DATA}")
    if ext_args:
        cmd.extend(["--extractor-args", f"youtube:{';'.join(ext_args)}"])
    cmd.append(url)
    return cmd


async def _exec_ytdlp(cmd: list[str]) -> tuple[int, bytes, bytes]:
    import subprocess

    def _exec():
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = proc.communicate(timeout=30)
        return proc.returncode, out, err

    return await asyncio.to_thread(_exec)


def _build_ytdlp_extra_args() -> list:
    args = []
    proxy_url = settings.YOUTUBE_PROXY or settings.GLOBAL_PROXY
    if proxy_url:
        args.extend(["--proxy", proxy_url])
    # 자동 PO 토큰 인자 우선 — 활성 시 수동 토큰 주입은 스킵(두 소스 혼합은
    # 미정의 동작). 빈 리스트면 아래 기존 수동 토큰 경로가 그대로 작동한다.
    pot_args = get_pot_args()
    if pot_args:
        # 별개 키(youtubepot-bgutilhttp:)이므로 기존 youtube: 인자와 충돌 없음
        args.extend(pot_args)
        return args
    ext_args = []
    if settings.YOUTUBE_PO_TOKEN:
        ext_args.append(f"po_token={settings.YOUTUBE_PO_TOKEN}")
    if settings.YOUTUBE_VISITOR_DATA:
        ext_args.append(f"visitor_data={settings.YOUTUBE_VISITOR_DATA}")
    if ext_args:
        args.extend(["--extractor-args", f"youtube:{';'.join(ext_args)}"])
    return args


def _append_ytdlp_cookie_arg(args: list[str], cookies: dict[str, str]) -> None:
    cookies_dir = os.path.join(settings.DATA_DIR)
    os.makedirs(cookies_dir, exist_ok=True)
    cookie_path = os.path.join(cookies_dir, "youtube_cookies.txt")
    try:
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for name, value in cookies.items():
                f.write(f".youtube.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}\n")
        args.extend(["--cookies", cookie_path])
    except Exception as e:
        logger.warning(f"유튜브 쿠키 파일 생성 실패: {e}")


def _check_youtube_live_html(html: str, channel_id: str) -> bool:
    if '"isLive":true' in html or '"isLiveLiveStream":true' in html:
        logger.info(f"[YouTube] HTML 조회 생방송 감지 ({channel_id})")
        return True
    logger.debug(f"[YouTube] HTML 조회 결과: 오프라인 ({channel_id})")
    return False


def _available_qualities(formats: list[dict]) -> list[str]:
    """실제 영상이 있는 형식에서 해상도와 60fps 제공 여부를 추린다."""
    choices = set()
    for item in formats:
        if not item.get("url") or item.get("has_drm") or item.get("vcodec") == "none":
            continue
        height = item.get("height")
        if not isinstance(height, (int, float)) or height <= 0:
            continue
        choices.add(f"{height:g}p")
        fps = item.get("fps")
        if isinstance(fps, (int, float)) and fps >= 59:
            choices.add(f"{height:g}p60")
    return sorted(choices)


class YouTubeExtractor(BaseExtractor):
    """
    유튜브 라이브 스트림 추출기.
    yt-dlp의 --dump-json 기능을 사용하여 API 키 없이 생방송 상태와 메타데이터를 조회합니다.
    녹화 시에는 Streamlink 대신 yt-dlp를 사용합니다.
    """

    # 채널 URL 패턴 (채널 ID 또는 핸들)
    CHANNEL_LIVE_URL = "https://www.youtube.com/channel/{}/live"
    HANDLE_LIVE_URL = "https://www.youtube.com/@{}/live"

    def __init__(self, channel_id: str, cookies: dict[str, str] | None = None) -> None:
        validated = validate_channel_id("youtube", channel_id)
        super().__init__(validated, cookies)
        # @핸들인지 채널 ID(UC로 시작)인지 판별하여 URL 결정
        self._is_handle = not validated.startswith("UC")
        self.video_id: str | None = None

    def _get_live_url(self) -> str:
        """채널의 라이브 URL을 반환합니다."""
        if self.video_id:
            return f"https://www.youtube.com/watch?v={self.video_id}"
        if self._is_handle:
            return self.HANDLE_LIVE_URL.format(self.channel_id)
        return self.CHANNEL_LIVE_URL.format(self.channel_id)

    @contextmanager
    def _cookie_file_context(self) -> str | None:
        """컨텍스트 매니저: Netscape 형식 임시 쿠키 파일 생성 후 컨텍스트 종료 시 cleanup."""
        if not self.cookies:
            yield None
            return

        cookies_dir = os.path.join(settings.DATA_DIR)
        os.makedirs(cookies_dir, exist_ok=True)
        cookie_path = os.path.join(cookies_dir, "youtube_cookies.txt")

        try:
            with open(cookie_path, "w", encoding="utf-8") as f:
                f.write("# Netscape HTTP Cookie File\n")
                for name, value in self.cookies.items():
                    f.write(f".youtube.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}\n")
            yield cookie_path
        except Exception as e:
            logger.warning(f"유튜브 쿠키 파일 생성 실패 (비인증 폴백): {e}")
            yield None
        finally:
            if os.path.exists(cookie_path):
                with contextlib.suppress(Exception):
                    os.remove(cookie_path)

    async def _run_ytdlp_json(self, url: str) -> dict:

        with self._cookie_file_context() as cookie_file:
            cmd = _build_ytdlp_cmd(url, cookie_file)
            if self.video_id:
                # 예약 방송은 아직 재생 형식이 없어도 상태를 확인해야 한다.
                cmd.insert(1, "--ignore-no-formats-error")
            try:
                rc, stdout_bytes, stderr_bytes = await _exec_ytdlp(cmd)
                if rc == 0 and stdout_bytes:
                    return json.loads(stdout_bytes.decode("utf-8", errors="replace"))
                stderr_text = (
                    stderr_bytes.decode("utf-8", errors="replace")[-500:] if stderr_bytes else ""
                )
                if "is not a video" not in stderr_text and "is offline" not in stderr_text:
                    logger.debug(f"yt-dlp 메타데이터 조회 실패 (code={rc}): {stderr_text}")
            except TimeoutError:
                logger.warning(f"yt-dlp --dump-json 타임아웃: {url}")
            except json.JSONDecodeError as e:
                logger.warning(f"yt-dlp JSON 파싱 실패: {e}")
            except Exception as e:
                logger.error(f"yt-dlp 메타데이터 조회 중 예외: {e}")
            return {}

    async def is_live(self) -> bool:
        url = self._get_live_url()
        headers = self._build_live_check_headers()
        proxy_url = settings.YOUTUBE_PROXY or settings.GLOBAL_PROXY or None
        try:
            html = await self._fetch_text(url, headers=headers, timeout=10, proxy=proxy_url)
            if html:
                return _check_youtube_live_html(html, self.channel_id)
        except Exception as e:
            logger.error(f"[YouTube] HTML 조회 에러: {e} - yt-dlp 폴백")
        meta = await self._run_ytdlp_json(url)
        return meta.get("is_live", False) is True

    def _build_live_check_headers(self) -> dict[str, str]:
        import random

        user_agents = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/119.0",
        ]
        headers = self.headers.copy()
        headers["User-Agent"] = random.choice(user_agents)
        headers["Accept"] = (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
        )
        headers["Accept-Language"] = "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"
        cookie_str = self.get_cookie_string()
        if cookie_str:
            headers["Cookie"] = cookie_str
        return headers

    async def get_metadata(self) -> dict[str, Any]:
        """방송 메타데이터를 반환합니다."""
        url = self._get_live_url()
        meta = await self._run_ytdlp_json(url)

        if not meta or (self.video_id and meta.get("id") != self.video_id):
            return {"status": "CLOSE", "channel_name": self.channel_id}

        is_live = meta.get("is_live", False)
        channel_name = meta.get("channel", meta.get("uploader", self.channel_id))
        categories = meta.get("categories", [])
        category = categories[0] if categories else ""

        return {
            "title": meta.get("title", "제목 없음"),
            "channel_name": channel_name,
            "category": category,
            "broadcast_id": meta.get("id"),
            "confirmed_end": meta.get("live_status") in ("was_live", "post_live"),
            "status": "OPEN" if is_live else "CLOSE",
            "thumbnail": meta.get("thumbnail", ""),
            "stream_url": url if self.video_id else meta.get("webpage_url", url),
            "channel_id": meta.get("channel_id"),
            "availability": meta.get("availability"),
            "live_status": meta.get("live_status"),
            "available_qualities": _available_qualities(meta.get("formats") or [meta]),
            "playable": any(
                f.get("url") and f.get("vcodec") != "none" and not f.get("has_drm")
                for f in meta.get("formats") or [meta]
            ),
        }

    async def get_channel_info(self) -> dict[str, Any]:
        """채널 고유 정보를 반환합니다."""
        url = self._get_live_url()
        meta = await self._run_ytdlp_json(url)

        channel_name = self.channel_id
        if meta:
            channel_name = meta.get("channel", meta.get("uploader", self.channel_id))

        return {"channel_name": channel_name}

    def get_streamlink_args(self) -> list:
        args = [
            "--no-part",
            "--no-playlist",
            "--socket-timeout",
            "15",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--wait-for-video",
            "30-120",
            "-f",
            "best/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio[ext=mp4]",
            # 라이브 기본 TS 대신 정지 시에도 완료된 조각을 읽을 수 있는 MP4로 저장한다.
            "--no-hls-use-mpegts",
            "--downloader-args",
            "ffmpeg_o:-bsf:a aac_adtstoasc -avoid_negative_ts make_non_negative "
            "-movflags +frag_keyframe+delay_moov+default_base_moof -flush_packets 1",
            # 분리 HLS의 공통 시계 유지. 각 입력을 따로 0초로 맞추면 음성이 앞당겨진다.
            "--downloader-args",
            "ffmpeg_i2:-isync 0",
            "--merge-output-format",
            "mp4",
        ]
        args.extend(_build_ytdlp_extra_args())
        if self.cookies:
            _append_ytdlp_cookie_arg(args, self.cookies)
        return args
