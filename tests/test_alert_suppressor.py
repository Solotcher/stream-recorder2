"""SOOP 위임 녹화 실패 streak 알림 억제 게이트 검증 (P1 — 최종 리뷰 추적 1순위).

설계 합의(2026-10-16, 사용자 선택 B): 재시도는 매 폴링 사이클 계속(방송을
최대한 붙잡음), 대신 텔레그램은 채널별 실패 연속(streak)당 첫 1회만 발송.
성공 또는 방송 종료(오프라인 전이)가 streak을 초기화한다.
"""

from app.utils.alert_suppressor import FailureStreakGate


def test_first_failure_alerts_then_subsequent_suppressed():
    """같은 채널의 연속 실패 — 첫 실패만 알림, 이후는 억제."""
    gate = FailureStreakGate()
    assert gate.should_alert("bj1") is True
    assert gate.should_alert("bj1") is False
    assert gate.should_alert("bj1") is False


def test_reset_clears_streak():
    """초기화(녹화 성공/방송 종료) 후 실패는 다시 알림 자격을 얻는다."""
    gate = FailureStreakGate()
    gate.should_alert("bj1")
    gate.reset("bj1")
    assert gate.should_alert("bj1") is True


def test_reset_on_healthy_channel_is_noop():
    """streak에 없는 채널의 reset은 조용히 무시된다."""
    gate = FailureStreakGate()
    gate.reset("unknown_bj")  # 예외 없음
    assert gate.should_alert("bj1") is True


def test_channels_are_independent():
    """한 채널의 streak이 다른 채널의 알림 자격을 침해하지 않는다."""
    gate = FailureStreakGate()
    gate.should_alert("bj1")
    assert gate.should_alert("bj2") is True
    assert gate.should_alert("bj1") is False
    assert gate.should_alert("bj2") is False


def test_clear_empties_all_streaks():
    """clear()는 전체 상태 초기화 — 테스트 격리/운영 리셋용."""
    gate = FailureStreakGate()
    gate.should_alert("bj1")
    gate.should_alert("bj2")
    gate.clear()
    assert gate.should_alert("bj1") is True
    assert gate.should_alert("bj2") is True
