"""
Celery Worker Task 모듈.
merger.py의 핵심 로직을 동기 래퍼로 호출하여 DRY 원칙을 준수합니다.
"""

from __future__ import annotations

import asyncio
import glob
import html
import os
from typing import Any

from celery import shared_task

from app.core.config import settings
from app.core.logger import logger

# shared_task가 Celery 기본 앱(amqp://localhost:5672)이 아닌 redis 브로커 앱에
# 바인딩되도록 앱 모듈을 먼저 임포트한다 — API 프로세스는 이 파일을 통해서만
# celery 앱을 접하므로 누락 시 apply_async가 전부 Connection refused가 됐다.
from app.worker.celery_app import celery_app  # noqa: F401

# --- 동기 유틸리티 (Celery Worker 컨텍스트용) ---


def _run_async(coro: Any) -> Any:
    """Celery sync worker 컨텍스트에서 async 함수를 안전하게 실행 (event loop 격리)"""
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _sync_send_telegram(msg: str) -> None:
    """비동기 텔레그램 봇 전송을 동기 컨텍스트에서 호출"""
    try:
        from app.utils.telegram_bot import send_telegram_message

        _run_async(send_telegram_message(msg))
    except Exception as e:
        logger.error(f"[Telegram Sync] 발송 실패: {e}")


def _sync_upload(file_path: str, channel_name: str) -> None:
    """비동기 업로드를 동기 컨텍스트에서 호출"""
    try:
        from app.services.uploader import upload_file

        _run_async(upload_file(file_path, channel_name))
    except Exception as e:
        logger.error(f"[Celery] 업로드 실패: {e}")


# --- Celery Tasks ---


@shared_task(name="tasks.download_vod")
def download_vod_celery_task(url: str, output_dir: str | None = None) -> None:
    """VOD 다운로드 Celery Task. 진행률 기록 스트리밍 러너를 공유 사용합니다.

    output_dir 기본값을 임포트 시점이 아닌 호출 시점에 평가한다 —
    모듈 임포트가 settings 패치 중에 일어나도 설정 변경이 반영된다.
    """
    from app.services.vod_downloader import _detect_platform, run_ytdlp_with_progress

    if output_dir is None:
        output_dir = settings.OUTPUT_DIR

    platform = _detect_platform(url)
    logger.info(f"[Celery] {platform} VOD 다운로드 시작: {url}")
    _sync_send_telegram(f"🎬 <b>{platform} VOD 다운로드 시작</b>\n- URL: {url}")

    try:
        returncode = run_ytdlp_with_progress(url, output_dir, platform)
        if returncode == 0:
            logger.info(f"[Celery] {platform} VOD 다운로드 완료: {url}")
            _sync_send_telegram(
                f"✅ <b>VOD 다운로드 완료</b>\n- URL: {url}\n서버 내 VOD 폴더에 저장되었습니다."
            )
        else:
            logger.error(f"[Celery] {platform} VOD 다운로드 실패. Code: {returncode}")
            _sync_send_telegram(
                f"❌ <b>VOD 다운로드 에러</b>\n- URL: {url}\n다운로드 도중 에러가 발생했습니다."
            )
    except Exception as e:
        logger.error(f"[Celery] VOD 다운로드 예외 발생: {e}")
        _sync_send_telegram(f"❌ <b>VOD 다운로드 예외 발생</b>\n- URL: {url}\n원인: {str(e)}")


@shared_task(name="tasks.process_remuxing")
def process_remuxing_celery_task(input_path: str, channel_name: str) -> None:
    """리먹싱(.ts → .mp4) Celery Task. merger.py의 로직을 동기 래퍼로 호출."""
    logger.info(f"[Celery] Remuxing 위임: {input_path}")
    try:
        from app.services.merger import process_remuxing

        _run_async(process_remuxing(input_path, channel_name))
    except Exception as e:
        logger.error(f"[Celery] Remuxing 위임 실패: {e}")
        _sync_send_telegram(f"❌ <b>{html.escape(channel_name)}</b> Celery Remuxing 예외: {str(e)}")


@shared_task(name="tasks.process_soop_concat")
def process_soop_concat_celery_task(chunks_dir: str, base_filename: str, channel_name: str) -> None:
    """SOOP 분할 녹화 병합 Celery Task. merger.py의 로직을 동기 래퍼로 호출."""
    logger.info(f"[Celery] SOOP 병합 위임: {base_filename}")
    try:
        from app.services.merger import process_soop_concat

        _run_async(process_soop_concat(chunks_dir, base_filename, channel_name))
    except Exception as e:
        logger.error(f"[Celery] SOOP 병합 위임 실패: {e}")
        _sync_send_telegram(
            f"❌ <b>{html.escape(channel_name)}</b> Celery SOOP 병합 예외: {str(e)}"
        )


@shared_task(name="tasks.retry_conversion")
def retry_conversion_celery_task(webm_path: str) -> None:
    """WebM 변환 수동 재시도 Celery Task — 전 파트 mp4화 시 SOOP 병합에 재진입."""
    logger.info(f"[Celery] WebM 변환 재시도: {webm_path}")
    if not os.path.exists(webm_path):
        # 재디스패치 오탐 방지 — 이미 처리되어 파일이 없으면 조용히 스킵 (deferred #8)
        logger.info(f"[Celery] 대상 webm 없음 — 스킵: {webm_path}")
        return
    try:
        from app.services.webm_converter import convert_webm_to_mp4

        mp4_path = convert_webm_to_mp4(webm_path)
        if mp4_path is None:
            logger.warning(f"[Celery] WebM 변환 재시도 실패 — 원본 보존: {webm_path}")
            _sync_send_telegram(f"❌ <b>WebM 변환 재시도 실패</b>\n- {webm_path}")
            return
        _maybe_merge_after_conversion(webm_path)
    except Exception as e:
        logger.error(f"[Celery] WebM 변환 재시도 예외: {e}")
        _sync_send_telegram(f"❌ <b>WebM 변환 재시도 예외</b>\n- {webm_path}\n원인: {str(e)}")


def _maybe_merge_after_conversion(webm_path: str) -> None:
    """전 파트가 mp4로 변환되었으면 process_soop_concat 병합 파이프라인에 재진입한다.

    brief는 merger.process_remuxing(base, ...)를 지시하지만 해당 함수는 단일 .ts→.mp4
    리먹서라 base명 입력에서 조용히 no-op 된다 — soop webm 파이프라인의 실제 병합
    진입점(recorder.py _handle_soop_parts와 동일)인 process_soop_concat을 쓴다.
    """
    from app.services.merger import process_soop_concat
    from app.services.webm_converter import derive_base_filename

    base = derive_base_filename(webm_path)
    parts_dir = os.path.dirname(webm_path)
    mp4_parts = glob.glob(os.path.join(parts_dir, f"{base}_part*.mp4"))
    residual_webm = glob.glob(os.path.join(parts_dir, f"{base}_part*.webm"))
    from app.core.config import settings
    from scripts.media_integrity import intermediate

    if (
        not settings.SOOP_AUTO_MERGE
        or not mp4_parts
        or any(
            not intermediate(settings.OUTPUT_DIR, p, os.path.splitext(p)[0] + ".mp4")
            for p in residual_webm
        )
    ):
        logger.info(
            f"[Celery] 병합 조건 미충족 — 변환만 완료 "
            f"(mp4 {len(mp4_parts)}개, webm 잔존 {len(residual_webm)}개): {base}"
        )
        return
    channel_name = os.path.basename(parts_dir)
    _run_async(process_soop_concat(parts_dir, base, channel_name))
