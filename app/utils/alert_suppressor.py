"""채널·키별 실패/임계 알림 억제 게이트.

같은 키의 실패 연속(streak)당 첫 실패 1회만 발송하고 이어지는 실패는
조용히 하는 게이트 — 녹화 실패 알림, 디스크 임계 경고 등에서
한 사건 동안 수십 건의 알림 스팸을 막는다.

streak 초기화 시점: 녹화 성공, 방송 종료, 임계치 회복 등
"새로운 사건이 시작되는" 시점에 reset()을 호출해 알림 자격을 새로 얻는다.

상태는 메모리(재시작 시 소멸) — 재시작은 드물고, 초기화 손실은 알림이
1회 더 올 뿐 스팸 위험은 없다.
"""


class FailureStreakGate:
    """채널 키별 실패 streak 추적 — 첫 실패만 True, streak 내 이후는 False."""

    def __init__(self) -> None:
        self._failing: set[str] = set()

    def should_alert(self, key: str) -> bool:
        """streak 시작(첫 실패)일 때만 True — 호출 즉시 streak에 등록된다."""
        if key in self._failing:
            return False
        self._failing.add(key)
        return True

    def reset(self, key: str) -> None:
        """streak 초기화 — 녹화 성공 또는 방송 종료 시점에 호출한다."""
        self._failing.discard(key)

    def clear(self) -> None:
        """전체 초기화 — 테스트 격리 및 운영 리셋용."""
        self._failing.clear()
