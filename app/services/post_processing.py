"""
Event-Driven 녹화 후처리 파이프라인.

recorder.py의 start_record() 내부에 하드코딩되어 있던 플랫폼별 후처리 분기를
전략(Strategy) 패턴 기반 핸들러로 분리합니다.

각 핸들러는 녹화 종료 이벤트를 수신하고, 플랫폼에 맞는 후처리를 수행합니다:
- RemuxingHandler: .ts → .mp4 리먹싱 (치지직, 트위치)
- DirectMp4Handler: 업로드만 수행 (유튜브, 틱톡)
"""

import asyncio
from abc import ABC, abstractmethod

from app.core.config import settings
from app.core.logger import logger
from app.services.job_status import report_job, start_job_heartbeat
from app.services.prom_exporter import RECORDINGS_FAILED, RECORDINGS_TOTAL
from app.utils.async_tasks import spawn_background_task
from app.utils.telegram_bot import send_error_alert, send_telegram_message
from scripts import media_integrity as integrity


async def resume_preserved():
    """작업자가 미수신한 인계와 중단된 작업을 회수한다."""
    import time

    from scripts import preserved

    while True:
        try:
            paths = await asyncio.to_thread(lambda: list(preserved.pending(settings.OUTPUT_DIR)))
            for path in paths:
                if time.time() - path.stat().st_mtime >= 300:
                    await asyncio.to_thread(preserved.run, settings.OUTPUT_DIR, path.stem)
        except integrity.ERRORS as exc:
            logger.warning("보호 작업 재검사 실패: %s", type(exc).__name__)
        await asyncio.sleep(30)


async def dispatch_preserved(rid):
    """컨테이너 비활성 시 동일한 회차 티켓을 Celery 또는 로컬에서 처리한다."""
    from app.worker.tasks import preserved_copy
    from scripts import preserved

    try:
        await asyncio.to_thread(preserved_copy.apply_async, args=[rid], expires=300)
    except Exception as exc:
        logger.warning("회차=%s 작업자 미접수: %s", rid, type(exc).__name__)
        await asyncio.to_thread(preserved.run, settings.OUTPUT_DIR, rid)


class PostProcessingHandler(ABC):
    """후처리 핸들러 추상 인터페이스"""

    @abstractmethod
    async def handle(
        self, output_path: str, channel_name: str, platform: str, session_part: int = 0
    ) -> None:
        """녹화 완료 후의 후처리를 수행합니다."""
        pass


class RemuxingHandler(PostProcessingHandler):
    """
    .ts → .mp4 리먹싱 후처리.
    대상: 치지직(Chzzk), 트위치(Twitch)
    Celery 우선, 실패 시 로컬 Fallback.
    """

    async def handle(
        self, output_path: str, channel_name: str, platform: str, session_part: int = 0
    ) -> None:
        from app.core.config import settings

        if settings.REMUXER_ENABLED:
            logger.info(
                f"[{channel_name}] remuxer 컨테이너 활성화. Celery 리먹싱 스킵 ({output_path})"
            )
            await send_telegram_message(
                f"<b>{channel_name}</b> 녹화 종료. remuxer 컨테이너에서 자동 후처리됩니다."
            )
            return

        celery_ok = await self._dispatch_celery_remux(output_path, channel_name)
        if not celery_ok:
            await self._fallback_local_remux(output_path, channel_name)

    async def _dispatch_celery_remux(self, output_path: str, channel_name: str) -> bool:
        from app.worker.tasks import process_remuxing_celery_task

        try:
            process_remuxing_celery_task.apply_async(args=[output_path, channel_name], expires=300)
            await send_telegram_message(
                f"<b>{channel_name}</b> 녹화 종료. Celery 후처리(Remuxing) 시작."
            )
            return True
        except Exception as e:
            logger.warning(f"[{channel_name}] Celery 연동 실패 ({e}), 로컬 폴백")
            return False

    async def _fallback_local_remux(self, output_path: str, channel_name: str) -> None:
        await send_telegram_message(
            f"<b>{channel_name}</b> 녹화 종료. 로컬에서 후처리(Remuxing) 시작."
        )
        from app.services.merger import process_remuxing

        spawn_background_task(process_remuxing(output_path, channel_name))


class DirectMp4Handler(PostProcessingHandler):
    """
    MP4 직접 녹화 완료 후처리 (리먹싱 불필요).
    대상: 유튜브(YouTube), 틱톡(TikTok)
    완료 알림 + 클라우드 업로드 트리거.
    """

    PLATFORM_NAMES = {
        "youtube": "유튜브",
        "tiktok": "틱톡",
    }

    async def handle(
        self, output_path: str, channel_name: str, platform: str, session_part: int = 0
    ) -> bool:
        def report_phase(phase: str) -> None:
            report_job("integrity", output_path, "running", phase=phase)

        def report_progress(sample: dict) -> None:
            report_job("integrity", output_path, "running", phase="checking_output", sample=sample)

        basic = integrity.basic_trial()
        report_phase("basic_check" if basic else "waiting")
        stop = start_job_heartbeat("integrity", output_path)
        try:
            if basic:
                ok = await asyncio.to_thread(
                    integrity.basic_finish, settings.OUTPUT_DIR, output_path
                )
            else:
                ok = await asyncio.to_thread(
                    integrity.finish,
                    settings.OUTPUT_DIR,
                    [],
                    output_path,
                    on_phase=report_phase,
                    on_progress=report_progress,
                )
        finally:
            stop()
        if not ok:
            detail = integrity.describe(settings.OUTPUT_DIR, output_path)
            report_job(
                "integrity",
                output_path,
                "failed",
                detail=detail,
                phase="basic_check" if basic else None,
            )
            await send_error_alert(channel_name, "녹화 검사 보류", detail)
            return False
        if basic:
            report_job("integrity", output_path, "completed", phase="basic_ok")
            await send_telegram_message(
                f"<b>{channel_name}</b> MP4 기본 검사 통과 · 원본 보존 · 업로드 보류"
            )
            return True
        report_job("integrity", output_path, "completed", 100.0)
        platform_name = self.PLATFORM_NAMES.get(platform, platform)
        await send_telegram_message(f"<b>{channel_name}</b> {platform_name} 녹화 완료. (.mp4)")

        # 클라우드 자동 업로드 트리거
        from app.services.uploader import upload_file

        spawn_background_task(upload_file(output_path, channel_name))
        return True


# 플랫폼 → 핸들러 매핑 (Strategy 디스패치)
_HANDLER_MAP = {
    "youtube": DirectMp4Handler(),
    "tiktok": DirectMp4Handler(),
}

# 기본 핸들러 (치지직, 트위치 등 Streamlink 플랫폼)
_DEFAULT_HANDLER = RemuxingHandler()


async def dispatch_post_processing(
    output_path: str, channel_name: str, platform: str, session_part: int = 0
) -> None:
    """
    플랫폼에 맞는 후처리 핸들러를 선택하고 실행합니다.

    recorder.py에서 이 함수 하나만 호출하면 됩니다.
    새 플랫폼 추가 시 _HANDLER_MAP에 핸들러를 등록하기만 하면 됩니다 (OCP 준수).
    """
    handler = _HANDLER_MAP.get(platform, _DEFAULT_HANDLER)
    logger.info(
        f"[{channel_name}] 후처리 디스패치: {handler.__class__.__name__} (platform={platform})"
    )
    try:
        result = await handler.handle(output_path, channel_name, platform, session_part)
    except Exception:
        RECORDINGS_FAILED.labels(platform).inc()
        raise
    else:
        counter = RECORDINGS_FAILED if result is False else RECORDINGS_TOTAL
        counter.labels(platform).inc()
