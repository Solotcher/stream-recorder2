"""
실시간 로그 레벨 변경 API.
런타임에 애플리케이션 로그 레벨을 동적으로 제어한다.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.logger import logger

router = APIRouter(tags=["Log Level"])

VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


class LogLevelRequest(BaseModel):
    level: str = Field(..., description="변경할 로그 레벨 (DEBUG / INFO / WARNING / ERROR)")


@router.get("/log-level")
async def get_log_level() -> dict[str, Any]:
    """현재 루트 로거의 로그 레벨을 반환한다."""
    root_logger = logging.getLogger(settings.APP_NAME)
    level_name = logging.getLevelName(root_logger.level)
    return {
        "level": level_name,
        "debug_mode": settings.DEBUG,
    }


@router.post("/log-level")
async def set_log_level(req: LogLevelRequest) -> dict[str, Any]:
    """
    루트 로거와 모든 핸들러의 로그 레벨을 런타임에 변경한다.
    변경 사항을 .env 파일에도 영속화한다.
    """
    new_level = req.level.upper()
    if new_level not in VALID_LEVELS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid level '{req.level}'. Must be one of: {', '.join(sorted(VALID_LEVELS))}",
        )

    numeric_level = getattr(logging, new_level)

    # 루트 로거 레벨 변경
    root_logger = logging.getLogger(settings.APP_NAME)
    root_logger.setLevel(numeric_level)

    # 모든 핸들러 레벨 동기화
    for handler in root_logger.handlers:
        handler.setLevel(numeric_level)

    # Settings.DEBUG 동기화
    settings.DEBUG = new_level == "DEBUG"

    # .env 파일에 영속화
    _persist_log_level_to_env(new_level)

    logger.info(f"로그 레벨이 {new_level}(으)로 변경되었습니다.")
    return {
        "level": new_level,
        "debug_mode": settings.DEBUG,
    }


def _persist_log_level_to_env(level: str) -> None:
    """변경된 로그 레벨을 .env 파일에 기록한다."""
    env_path = os.path.join(settings.BASE_DIR, "data", ".env")
    if not os.path.exists(env_path):
        return

    try:
        with open(env_path, encoding="utf-8") as f:
            lines = f.readlines()

        found = False
        for i, line in enumerate(lines):
            if line.strip().startswith("LOG_LEVEL="):
                lines[i] = f"LOG_LEVEL={level}\n"
                found = True
                break

        if not found:
            lines.append(f"LOG_LEVEL={level}\n")

        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except Exception as exc:
        logger.warning(f"로그 레벨 .env 저장 실패 (무시): {exc}")
