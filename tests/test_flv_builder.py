"""FfmpegFlvBuilder: FLV pull URL를 -c copy로 수집하는 커맨드 조립 검증."""

from app.commands.ffmpeg_flv_builder import FfmpegFlvBuilder
from app.core.config import settings


def test_basic_copy_command():
    b = FfmpegFlvBuilder()
    cmd = b.build_command("https://pull-flv.tiktokcdn.com/x", "D:/out/TK_test.mp4")
    assert cmd == [
        settings.FFMPEG_PATH,
        "-i",
        "https://pull-flv.tiktokcdn.com/x",
        "-c",
        "copy",
        "-flush_packets",
        "1",
        "-movflags",
        "+frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration",
        "1000000",
        "-y",
        "D:/out/TK_test.mp4",
    ]


def test_duration_embeds_dash_t():
    b = FfmpegFlvBuilder(duration_seconds=7200)
    cmd = b.build_command("https://x.flv", "out.mp4")
    assert "-t" in cmd
    assert cmd[cmd.index("-t") + 1] == "7200"


def test_no_duration_no_dash_t():
    cmd = FfmpegFlvBuilder().build_command("https://x.flv", "out.mp4")
    assert "-t" not in cmd


def test_fragmented_mp4_flags_present():
    """크래시 내성: moov 선두 배치 + 1초 프래그먼트 + 패킷마다 플러시 —
    재부팅/재배포/SIGKILL 등 강제 종료에도 녹화된 구간까지 재생 가능해야 한다
    (2026-10-20 tiktok moov 파손 실증 + frag_duration 유실 실측)."""
    b = FfmpegFlvBuilder()
    cmd = b.build_command("https://x.flv", "out.mp4")
    assert "-movflags" in cmd
    flags = cmd[cmd.index("-movflags") + 1]
    assert "frag_keyframe" in flags
    assert "empty_moov" in flags
    assert "default_base_moof" in flags
    # 프래그먼트 확정 주기(없으면 다음 키 프레임까지 메모리 유보 — 실측 유실 원인)
    assert cmd[cmd.index("-frag_duration") + 1] == "1000000"
    # AVIO 버퍼 강제 플러시 (패킷마다)
    assert cmd[cmd.index("-flush_packets") + 1] == "1"
    # 출력 옵션은 모두 출력 직전에 위치
    assert cmd.index("-movflags") < cmd.index("-y")
    assert cmd.index("-flush_packets") < cmd.index("-y")


def test_extra_args_appended_before_output():
    b = FfmpegFlvBuilder()
    cmd = b.build_command("https://x.flv", "out.mp4", extra_args=["-user_agent", "UA"])
    assert cmd[cmd.index("-user_agent") + 1] == "UA"
    assert cmd[-1] == "out.mp4"


def test_extensions():
    b = FfmpegFlvBuilder()
    assert b.get_output_extension() == ".mp4"
    assert b.needs_remuxing() is False
