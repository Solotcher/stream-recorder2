"""
yt-dlp 기반 녹화 커맨드 빌더.
대상 플랫폼: 유튜브(YouTube), 틱톡(TikTok)

기존 scheduler.py L128-140의 유튜브/틱톡 커맨드 조립 로직을 이관합니다.
"""

import re

from app.commands.base import CommandBuilder
from app.core.config import settings
from app.utils.safe_id import assert_safe_for_url

# 시도 2 포맷: muxed best가 거부될 때의 분리 조합
# (kill-safe 정책은 시도 1의 muxed-first best가 담당)
_ATTEMPT2_FORMAT = "bestvideo[ext=mp4]+bestaudio[ext=m4a]"
# 시도 3 인자: 모바일 웹 클라이언트 — 기존 youtube: extractor-args에 세미콜론 병합
_ATTEMPT3_EXTRACTOR_ARG = "player_client=mweb"


def _replace_flag_value(args: list[str], flag: str, new_value: str) -> list[str]:
    """flag 다음 토큰(값)을 new_value로 교체한 복사본을 반환한다.

    쌍이 없으면 (flag, new_value) 쌍을 끝에 추가한다 — 호출부가 쌍 존재를
    보장하지 않는 경로(예: extra_args 없는 2인자 호출) 대비.
    """
    out = list(args)
    for i in range(len(out) - 1):
        if out[i] == flag:
            out[i + 1] = new_value
            return out
    out.extend([flag, new_value])
    return out


def _youtube_quality(args: list[str], resolution: str, *, split: bool = False) -> list[str]:
    """재시도에서도 선택한 영상 조건을 유지하고 음성은 별도로 선택한다."""
    if resolution == "best":
        return _replace_flag_value(args, "-f", _ATTEMPT2_FORMAT) if split else args
    if resolution == "worst":
        muxed, video = "worst", "worstvideo[ext=mp4]"
    else:
        match = re.fullmatch(r"(\d{3,4})p(60)?", resolution)
        if not match:
            raise ValueError("지원하지 않는 YouTube 화질입니다.")
        filters = f"[height={match[1]}]" + ("[fps>=59]" if match[2] else "")
        muxed, video = f"best{filters}", f"bestvideo[ext=mp4]{filters}"
    separate = f"{video}+bestaudio[ext=m4a]/{video}+bestaudio[ext=mp4]"
    return _replace_flag_value(args, "-f", separate if split else f"{muxed}/{separate}")


def _merge_extractor_arg(args: list[str], ie_key: str, arg_value: str) -> list[str]:
    """--extractor-args의 기존 IE 키 값에 새 인자를 세미콜론으로 병합한다.

    yt-dlp 2026.7.4는 같은 IE 키의 --extractor-args 플래그가 마지막 것만
    적용된다(options.py _dict_from_options_callback append=False 실측). 새 플래그를
    추가하면 기존 값(po_token 등)이 유실되므로 기존 쌍에 병합해야 한다.
    기존 키가 없을 때만 새 쌍을 추가한다. 같은 키가 여러 번 나오면 마지막
    플래그만 적용되므로 마지막 쌍에 병합한다.
    """
    out = list(args)
    marker = f"{ie_key}:"
    last_pair = None
    for i in range(len(out) - 1):
        if out[i] == "--extractor-args" and out[i + 1].startswith(marker):
            last_pair = i
    if last_pair is not None:
        out[last_pair + 1] = f"{out[last_pair + 1]};{arg_value}"
    else:
        out.extend(["--extractor-args", f"{ie_key}:{arg_value}"])
    return out


class YtdlpCommandBuilder(CommandBuilder):
    """yt-dlp CLI 커맨드를 조립하는 빌더"""

    def __init__(self, platform: str, channel_id: str = ""):
        self.platform = platform
        # channel_id는 URL 조립 전에 화이트리스트 검증 필수
        self.channel_id = assert_safe_for_url(platform, channel_id) if channel_id else ""

    def build_command(
        self,
        stream_url: str,
        output_path: str,
        resolution: str = "best",
        extra_args: list[str] | None = None,
    ) -> list[str]:
        if self.platform == "tiktok":
            return self._build_tiktok_command(output_path, extra_args)

        return self._build_youtube_command(
            stream_url, output_path, _youtube_quality(extra_args or [], resolution)
        )

    def build_command_attempts(
        self,
        stream_url: str,
        output_path: str,
        resolution: str = "best",
        extra_args: list[str] | None = None,
    ) -> list[dict]:
        """유튜브 403/포맷 오류 회복용 멀티어템프트 목록을 조립한다 (최대 3회).

        - 시도 1: extra_args 그대로 (muxed-first `best` — kill-safe 정책 보존,
          Task 2 pot 인자 포함)
        - 시도 2: -f 값을 분리 포맷으로 교체
        - 시도 3: muxed best 유지 + extractor-args에 mweb 클라이언트 병합

        각 원소는 {"cmd": list[str], "note": str} 형태. 유튜브 외 플랫폼(tiktok)은
        멀티어템프트 대상이 아니므로 단일 시도로 위임한다 (강등 경로 무손대).
        """
        if self.platform != "youtube":
            return [
                {
                    "cmd": self.build_command(stream_url, output_path, resolution, extra_args),
                    "note": "단일 시도",
                }
            ]

        base_args = _youtube_quality(list(extra_args or []), resolution)
        attempts = [
            {
                "cmd": self._build_youtube_command(stream_url, output_path, base_args),
                "note": "기본 muxed",
            },
            {
                "cmd": self._build_youtube_command(
                    stream_url,
                    output_path,
                    _youtube_quality(base_args, resolution, split=True),
                ),
                "note": "분리 포맷",
            },
            {
                "cmd": self._build_youtube_command(
                    stream_url,
                    output_path,
                    _merge_extractor_arg(base_args, "youtube", _ATTEMPT3_EXTRACTOR_ARG),
                ),
                "note": "mweb 클라이언트",
            },
        ]
        # 최대 3회 상한 — yt-dlp 403에서 무한 재시도 금지 (Review Focus #5)
        return attempts[:3]

    def _build_youtube_command(
        self, stream_url: str, output_path: str, extra_args: list[str] | None = None
    ) -> list[str]:
        """유튜브: yt-dlp + extractor.get_streamlink_args() 결과"""
        cmd = [settings.YTDLP_PATH]

        if extra_args:
            cmd.extend(extra_args)

        cmd.extend(["-o", output_path, stream_url])
        return cmd

    def _build_tiktok_command(
        self, output_path: str, extra_args: list[str] | None = None
    ) -> list[str]:
        """틱톡: @핸들/live URL + extractor 부가 인자(쿠키 등)"""
        tiktok_url = f"https://www.tiktok.com/@{self.channel_id}/live"
        cmd = [
            settings.YTDLP_PATH,
            "--no-playlist",
        ]
        if extra_args:
            cmd.extend(extra_args)
        cmd.extend(["-o", output_path, tiktok_url])
        return cmd

    def get_output_extension(self) -> str:
        return ".mp4"

    def needs_remuxing(self) -> bool:
        return False
