"""
API 요청/응답 Pydantic 모델 통합 모듈.
기존 endpoints.py에 산재되어 있던 모델들을 한 곳에 모아 재사용성을 높입니다.
"""

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator


class ChannelCreateRequest(BaseModel):
    """채널 등록 전용 모델"""

    platform: str
    id: str
    name: str
    resolution: str | None = "best"
    is_active: bool = True
    scheduled_check: bool = False
    check_interval_minutes: int = Field(10, ge=1, le=1440)
    duration_seconds: int | None = Field(None, ge=1, le=86400)


class ChannelPatchRequest(BaseModel):
    """채널 부분 갱신 모델 (예약 체크 토글 등)"""

    scheduled_check: bool | None = None
    check_interval_minutes: int | None = Field(None, ge=1, le=1440)
    duration_seconds: int | None = Field(None, ge=1, le=86400)
    is_active: bool | None = None
    resolution: str | None = None


class ManualRecordRequest(BaseModel):
    """수동 즉시 녹화 전용 모델"""

    platform: str
    id: str
    name: str
    resolution: str | None = "best"
    duration_seconds: int | None = Field(None, ge=1, le=86400)


class CookieRequest(BaseModel):
    """쿠키 업데이트 요청 모델"""

    raw_cookie: str


class ConfigRequest(BaseModel):
    """시스템 설정 업데이트 요청 모델"""

    TELEGRAM_BOT_TOKEN: str | None = None
    TELEGRAM_CHAT_ID: str | None = None
    OUTPUT_DIR: str | None = None
    RCLONE_PATH: str | None = None
    RCLONE_REMOTE: str | None = None
    FILENAME_PATTERN: str | None = None

    @field_validator("RCLONE_PATH")
    @classmethod
    def _rclone_path_is_bare_binary(cls, v: str | None) -> str | None:
        if v and ("/" in v or "\\" in v or ".." in v):
            raise ValueError("RCLONE_PATH must be a bare command name")
        return v

    @field_validator("FILENAME_PATTERN")
    @classmethod
    def _pattern_is_filename_only(cls, v: str | None) -> str | None:
        if v and ("/" in v or "\\" in v or ".." in v):
            raise ValueError("FILENAME_PATTERN must not contain path separators")
        return v

    @field_validator("OUTPUT_DIR")
    @classmethod
    def _output_dir_no_traversal(cls, v: str | None) -> str | None:
        if v and any(part == ".." for part in Path(os.path.normpath(v)).parts):
            raise ValueError("OUTPUT_DIR must not contain '..' segments")
        return v


class FailureSelection(BaseModel):
    failure_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class RemuxRetryRequest(BaseModel):
    """리먹스/변환 재시도 요청 모델"""

    path: str


class VodDownloadRequest(BaseModel):
    """VOD 비동기 다운로드 요청 모델"""

    url: str

    @field_validator("url")
    @classmethod
    def url_must_be_http(cls, v: str) -> str:
        # yt-dlp 위치 인자에 "-"로 시작하는 토큰(--exec 등)이 오면 옵션으로
        # 해석되어 RCE가 가능하다(검수 C1). http(s) 절대 URL만 허용해 차단.
        # 빈값은 라우트의 400("URL is required") 계약을 유지하기 위해 통과시킨다.
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        return v
