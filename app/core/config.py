import os
from typing import Any

from pydantic import ConfigDict
from pydantic_settings import BaseSettings

from app.utils.secret_manager import decrypt_secret_value, is_encrypted

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Settings(BaseSettings):
    APP_NAME: str = "Stream Recorder Server"
    VERSION: str = "v2.0"
    DEBUG: bool = False

    BASE_DIR: str = _BASE_DIR
    DATA_DIR: str = os.path.join(_BASE_DIR, "data")
    OUTPUT_DIR: str = ""

    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    DISCORD_WEBHOOK_URL: str = ""

    REMUXER_ENABLED: bool = False
    FFMPEG_PATH: str = "ffmpeg"
    STREAMLINK_PATH: str = "streamlink"
    YTDLP_PATH: str = "yt-dlp"

    RCLONE_PATH: str = "rclone"
    RCLONE_REMOTE: str = ""

    # SOOP 19+ 쿠키 검증 프로브 채널(운영자가 확인한 상시 19+ 채널 ID) —
    # 미설정 시 soop 쿠키 검증은 unverifiable로 생략된다(네트워크 호출 없음).
    SOOP_PROBE_CHANNEL: str = ""
    SOOP_AUTO_ENABLED: bool = False
    # Instagram 자동 감지(폴러·예약 스윕) 허용 — 기본 차단, 수동 녹화는 항상 가능.
    INSTAGRAM_AUTO_ENABLED: bool = False

    FILENAME_PATTERN: str = "{date}_{time}_{streamer}_{title}_{quality}"

    API_KEY: str = ""
    ALLOWED_ORIGINS: str = ""

    USER_AGENT: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )

    GLOBAL_PROXY: str = ""
    TIKTOK_PROXY: str = ""
    YOUTUBE_PROXY: str = ""

    YOUTUBE_PO_TOKEN: str = ""
    YOUTUBE_VISITOR_DATA: str = ""

    # 유튜브 PO 토큰 자동 발급 (bgutil-pot-provider 플러그인 + HTTP 사이드카)
    YOUTUBE_AUTO_POT: bool = True
    # bgutil HTTP 서버(pot provider) 주소 — compose의 bgutil-pot 서비스명으로 DNS 도달
    YOUTUBE_POT_SERVER_URL: str = "http://bgutil-pot:4416"

    # SOOP 브라우저 워커(scripts/soop_browser_worker.py) 연동 설정 —
    # 워커 컨테이너는 자체 env(SOOP_SPLIT_SIZE_MB)을 읽지만, 앱 측 병합
    # 파이프라인(Task 7)이 이 기본값들을 참조한다.
    # 녹화 완료 후 WebM→MP4 변환 + process_soop_concat 자동 병합이 기본 동작(선택지 A).
    SOOP_AUTO_MERGE: bool = True
    # 파트 분할 크기(MB) — SOOPtalking 원본 기본값.
    SOOP_SPLIT_SIZE_MB: int = 500

    STORAGE_RETENTION_DAYS: int = 30
    STORAGE_CLEANUP_THRESHOLD: float = 95.0
    STORAGE_AUTO_CLEANUP_INTERVAL_MINUTES: int = 1440

    REDIS_URL: str = "redis://localhost:6379/0"
    LOG_LEVEL: str = ""

    model_config = ConfigDict(env_file=os.path.join(_BASE_DIR, "data", ".env"))

    def model_post_init(self, __context: Any) -> None:
        if not self.OUTPUT_DIR:
            self.OUTPUT_DIR = os.path.join(self.BASE_DIR, "output")
        self._decrypt_secrets()

    def _decrypt_secrets(self) -> None:
        """enc: 접두사가 붙은 시크릿 필드를 Fernet 키로 복호화한다.

        생성 시점에는 settings 싱글턴이 아직 대입 전이므로(secret_manager의
        lazy import가 실패함) 인스턴스의 DATA_DIR을 명시적으로 전달한다.
        """
        for field_name in ("TELEGRAM_BOT_TOKEN", "API_KEY", "RCLONE_REMOTE"):
            value = getattr(self, field_name, "")
            if is_encrypted(value):
                setattr(
                    self,
                    field_name,
                    decrypt_secret_value(value, data_dir=self.DATA_DIR),
                )


settings = Settings()

os.makedirs(settings.DATA_DIR, exist_ok=True)
os.makedirs(settings.OUTPUT_DIR, exist_ok=True)
