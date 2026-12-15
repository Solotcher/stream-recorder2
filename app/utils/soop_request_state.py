"""SOOP 녹화 요청 상태 전이 — 인수/취소 경합의 단일 승자를 보장한다 (티켓 B2).

계약:
    - 상태는 pending → accepted 또는 pending → cancelled 중 하나만 성공한다.
    - accepted에서는 취소가 실패하고, cancelled에서는 인수가 실패한다 —
      경합 시 인수(녹화 진행)를 우선한다.
    - recording_id가 일치하지 않으면 어떤 전이도 실패한다(티켓 B1 소유 계약).

Redis 키 기반 운용 시 각 전이는 원자 연산(예: WATCH/SETNX 또는 Lua)으로
구현하고, 이 순수 함수는 전이 가능성 판정의 단일 진실이다.
"""

from typing import Any

VALID_STATUSES = {"pending", "accepted", "cancelled"}


def _ownership_ok(state: dict[str, Any], recording_id: str) -> bool:
    """요청의 녹화 ID가 일치하는지 검사한다(불일치 시 어떤 전이도 금지)."""
    return state.get("recording_id") == recording_id


def try_accept_request(state: dict[str, Any], recording_id: str) -> bool:
    """pending 요청을 accepted로 전이한다. 이미 인수/취소됐으면 False."""
    if not _ownership_ok(state, recording_id):
        return False
    if state.get("status") != "pending":
        return False
    state["status"] = "accepted"
    return True


def try_cancel_request(state: dict[str, Any], recording_id: str) -> bool:
    """pending 요청을 cancelled로 전이한다. 이미 인수됐으면 False(인수 우선)."""
    if not _ownership_ok(state, recording_id):
        return False
    if state.get("status") != "pending":
        return False
    state["status"] = "cancelled"
    return True
