"""티켓 B2 — SOOP 녹화 요청 상태 전이 계약 검증 (네트워크 불필요).

계약:
    - 요청 상태는 pending → accepted 또는 pending → cancelled 중 하나만 성공한다.
    - 워커는 탭 자리가 있고 인수 전이가 성공했을 때만 파일을 연다.
    - 앱은 큐 등록 성공만으로 위임 완료를 알리지 않는다(수락 제한 내 확인).
    - 취소가 확인되면 기존 경로로 폴백한다. Redis 장애로 인수 여부가
      불명확하면 즉시 폴백하지 않고 상태를 재확인한다.
"""

from app.utils.soop_request_state import (
    try_accept_request,
    try_cancel_request,
)


class TestAcceptTransition:
    def test_pending_to_accepted_succeeds_once(self):
        """pending → accepted는 한 번만 성공한다."""
        state = {"recording_id": "rec-A", "status": "pending"}
        assert try_accept_request(state, "rec-A") is True
        assert state["status"] == "accepted"

    def test_accepted_rejects_second_accept(self):
        """이미 accepted면 두 번째 인수는 실패한다(한 승자만)."""
        state = {"recording_id": "rec-A", "status": "accepted"}
        assert try_accept_request(state, "rec-A") is False
        assert state["status"] == "accepted"

    def test_cancelled_rejects_accept(self):
        """취소된 요청은 인수할 수 없다(늦은 워커는 버린다)."""
        state = {"recording_id": "rec-A", "status": "cancelled"}
        assert try_accept_request(state, "rec-A") is False

    def test_mismatched_recording_id_cannot_accept(self):
        """다른 녹화 ID의 인수 시도는 실패한다(티켓 B1 계약 유지)."""
        state = {"recording_id": "rec-A", "status": "pending"}
        assert try_accept_request(state, "rec-B") is False
        assert state["status"] == "pending"


class TestCancelTransition:
    def test_pending_to_cancelled_succeeds_once(self):
        """pending → cancelled는 한 번만 성공한다(폴백 확정)."""
        state = {"recording_id": "rec-A", "status": "pending"}
        assert try_cancel_request(state, "rec-A") is True
        assert state["status"] == "cancelled"

    def test_accepted_rejects_cancel(self):
        """이미 워커가 인수했으면 취소가 성공하지 않는다(경합 시 인수 우선)."""
        state = {"recording_id": "rec-A", "status": "accepted"}
        assert try_cancel_request(state, "rec-A") is False
        assert state["status"] == "accepted"

    def test_mismatched_recording_id_cannot_cancel(self):
        """다른 녹화 ID의 취소는 실패한다."""
        state = {"recording_id": "rec-A", "status": "pending"}
        assert try_cancel_request(state, "rec-B") is False

    def test_unknown_status_is_rejected(self):
        """알 수 없는 상태는 안전하게 거부한다(테이블 정의 외 상태 차단)."""
        state = {"recording_id": "rec-A", "status": "weird"}
        assert try_accept_request(state, "rec-A") is False
        assert try_cancel_request(state, "rec-A") is False
