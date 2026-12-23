import os
from typing import Any

from pydantic import ConfigDict
from pydantic_settings import BaseSettings

from app.utils.secret_manager import decrypt_secret_value, is_encrypted

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(_BASE_DIR, "data")


class Settings(BaseSettings):
    APP_NAME: str = "Stream Recorder Server"
    VERSION: str = "v2.0"
    DEBUG: bool = False

    BASE_DIR: str = _BASE_DIR
    DATA_DIR: str = _DATA_DIR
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

    STORAGE_RETENTION_DAYS: int = 30
    STORAGE_CLEANUP_THRESHOLD: float = 95.0
    STORAGE_AUTO_CLEANUP_INTERVAL_MINUTES: int = 1440

    REDIS_URL: str = "redis://localhost:6379/0"
    LOG_LEVEL: str = ""

    # 기존 설정 파일에 지원이 끝난 옵션이 남아 있어도 기동한다.
    model_config = ConfigDict(env_file=os.path.join(_DATA_DIR, ".env"), extra="ignore")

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
