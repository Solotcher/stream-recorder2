"""앱 전체 lifespan 부팅/종료 통합 테스트 — 커버리지 43%의 핵심 공백(lifespan) 메우기.

실제 TestClient 컨텍스트로 기동/종료를 통과하며 다음 회귀를 잡는다:
- RuntimeGuard 교착/누수 (잠금 획득/해제)
- 설정 검증 실패로 인한 기동 중단 (SystemExit)
- DB 스키마/마이그레이션 오류
- APScheduler 잡 등록 누락 (main_channel_monitor, scheduled_check_sweep, disk_cleanup)
- 헬스체크 이벤트 루프 봉쇄 회귀 (monitor 핫픽스 — 응답 지연으로 감지)
"""

import time


def test_full_boot_and_shutdown(monkeypatch, tmp_path):
    """실제 lifespan 기동 → 검증 → 종료까지 완주한다."""
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app
    from app.services.scheduler import scheduler as aps
    from app.utils import dependency_manager

    # 호스트 네트워크/바이너리 의존 제거 — 부팅 자체의 정합성만 검증한다.
    # API_KEY 주입: H-1 기동 차단은 개발자 data/.env 의존이 아니라 계약 —
    # 신규 클론(빈 data/)에서도 동일하게 통과해야 한다.
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setattr(settings, "API_KEY", "test-key")
    monkeypatch.setattr(dependency_manager, "check_all_dependencies", lambda: None)
    monkeypatch.setattr(dependency_manager, "schedule_background_updates_async", AsyncMock())

    # 브로커 부재 환경(호스트/CI)의 redis/celery 프로브는 kombu 재시도로
    # ~10초씩 걸린다(실측: redis 10.4s). 프로브 자체는 monitor_service
    # 테스트가 담당 — 부팅 테스트는 lifespan 정합성에 집중한다.
    async def _fast_celery_status():
        return {"status": "error", "error": "no broker in test env", "workers": []}

    async def _fast_redis_status():
        return {"status": "error", "error": "no broker in test env"}

    monkeypatch.setattr("app.services.monitor_service.check_celery_health", _fast_celery_status)
    monkeypatch.setattr("app.services.monitor_service.check_redis_health", _fast_redis_status)

    guard_info = tmp_path / "runtime_app.json"

    with TestClient(app) as client:
        # 기동 검증: 가드 획득, 스케줄러 3잡 등록
        assert guard_info.exists(), "RuntimeGuard 잠금 획득 실패"
        assert aps.running, "APScheduler 기동 실패"
        job_ids = {job.id for job in aps.get_jobs()}
        assert "main_channel_monitor" in job_ids, "30초 폴러 잡 미등록"
        assert "scheduled_check_sweep" in job_ids, "예약 스윕 잡 미등록"
        assert "disk_cleanup" in job_ids, "디스크 정리 잡 미등록"

        # 헬스 응답 — 이벤트 루프 봉쇄 회귀 감지 (monitor 핫픽스)
        t0 = time.monotonic()
        resp = client.get("/api/health")
        elapsed = time.monotonic() - t0
        assert resp.status_code == 200
        assert elapsed < 8, f"헬스 응답 {elapsed:.1f}s — 이벤트 루프 봉쇄 회귀 의심"

    # 종료 검증: 가드 해제, 스케줄러 정지
    assert not guard_info.exists(), "RuntimeGuard 잠금 해제 실패(누수)"
    assert not aps.running, "APScheduler 종료 실패"
