"""FLV pull URL를 ffmpeg -c copy로 직접 수집하는 빌더.

HLS 세그먼트 조립은 긴 녹화에서 타임스탬프 누적 드리프트를 만들지만,
FLV 단일 인터리브 스트림의 copy는 A/V 싱크를 구조적으로 보존한다.
(방식 검증: Michele0303/tiktok-live-recorder, MIT)
"""

from app.commands.base import CommandBuilder
from app.core.config import settings


class FfmpegFlvBuilder(CommandBuilder):
    """ffmpeg -i <flv_url> -c copy [-t N] -y <output.mp4>"""

    def __init__(self, duration_seconds: int | None = None) -> None:
        self.duration_seconds = duration_seconds

    def build_command(
        self,
        stream_url: str,
        output_path: str,
        resolution: str = "best",
        extra_args: list[str] | None = None,
    ) -> list[str]:
        cmd = [settings.FFMPEG_PATH, "-i", stream_url, "-c", "copy"]
        if self.duration_seconds:
            cmd.extend(["-t", str(self.duration_seconds)])
        if extra_args:
            cmd.extend(extra_args)
        # fragmented mp4 (크래시 내성 — 2026-10-20 tiktok moov 파손 실증 대책):
        # mp4는 정상 종료 시점에 trailer(moov)를 파일 끝에 기록하는데, 재부팅/
        # 재배포/SIGKILL 등 시그널 없는 종료에서 moov가 못 쓰이면 파일 전체가
        # 재생 불능이 된다 (실패 파일 6건 전부 "moov atom not found").
        #   - flush_packets: AVIO 버퍼를 패킷마다 강제 플러시
        #   - empty_moov: moov를 선두에 배치해 어느 시점에 죽어도 읽힘
        #   - frag_keyframe+frag_duration(1초): 프래그먼트를 1초 단위로
        #     확정 기록 — 강제 종료 시 최대 1초만 유실, 나머지는 재생 가능.
        #     (프래그먼트는 다음 키 프레임까지 메모리에 남으므로 frag_duration
        #     없이 frag_keyframe만 쓰면 키 프레임 간격만큼 유실된다 — 실측)
        #   - 손상 예방이므로 정상 종료 파일과 재생/편집 호환 동일.
        #     하드킬 파일은 `ffmpeg -i x -c copy` 리먹스 1커맨드로 복구.
        cmd.extend(
            [
                "-flush_packets",
                "1",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration",
                "1000000",
                "-y",
                output_path,
            ]
        )
        return cmd

    def get_output_extension(self) -> str:
        return ".mp4"

    def needs_remuxing(self) -> bool:
        return False
