"""채널별 녹화 실패 streak 알림 억제 게이트 (P1 — 최종 리뷰 추적 1순위).

문제(2026-10-16 최종 리뷰 #3): 등록 SOOP 채널이 라이브인데 브라우저 워커가
지속적으로 실패하면(로그인 전용/지역 제한/캡챠 스트림 등) 30초 폴러가 매
사이클 재트리거하고 실패마다 텔레그램 에러 알림이 발송되어 한 방송 동안
수십~수백 건의 스팸이 된다.

설계 합의(2026-10-16, 사용자 선택 B): 재시도 빈도는 줄이지 않는다 — 방송을
최대한 붙잡는다. 대신 알림만 억제한다: 같은 채널의 실패 연속(streak)당
첫 실패 1회만 발송하고 이어지는 실패는 조용히 한다.

streak 초기화 시점 2가지:
  1. 녹화 성공(파트 변환·병합 완료) — recorder의 성공 경로
  2. 방송 종료(폴러의 오프라인 전이) — scheduler._handle_offline_channel 진입부
     방송이 끝났다가 재방송하면 새로운 사건이므로 알림 자격도 새로 얻는다.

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


# 앱 전역 단일 인스턴스 — recorder(알림 억제/성공 초기화)와
# scheduler(오프라인 전이 초기화)가 공유한다.
soop_failure_gate = FailureStreakGate()
