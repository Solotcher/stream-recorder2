"""YouTube 녹화 실패 재시도 판정 (403/포맷 오류 회복).

yt-dlp 녹화가 403/포맷 오류로 즉사하지 않도록 stderr에서 재시도 가능한
실패를 감지한다. Task 3 브리프 계약:

- 순수 함수 (파일 I/O 금지) — 판정 대상 문자열은 호출부가 전달한다.
- 재시도 가능 문구 상수 목록 + 대소문자 무시 부분문자열 매칭.
- SIGTERM 종료 문구는 사용자/와치독 정지이므로 절대 재시도하지 않는다
  (Ruling 2 — 정지시킨 녹화가 자동 재시작되는 버그 방지).
"""

# 재시도 가능한 yt-dlp 실패 문구 (전부 소문자로 비교)
YOUTUBE_STALL = b"YOUTUBE_STALL\n"

RETRYABLE_YTDLP_FAILURE_PHRASES: tuple[str, ...] = (
    "403 forbidden",  # PO 토큰/쿠키 거부
    "http error 403",
    "no video formats",  # 포맷 조회 실패
    "requested format is not available",  # -f 조건 미충족
    "failed to open segment",  # HLS/DASH 세그먼트 실패
    "error when loading first segment",
)

# 사용자/와치독(_duration_watchdog) 정지 시 남는 종료 문구 (소문자 비교).
# 이 마커가 있으면 403 로그가 섞여 있어도 의도적 종료로 판정한다 (Ruling 2).
SIGTERM_MARKER = "_sigterm received"


def should_retry_yt_dlp_failure(stderr_tail: str) -> bool:
    """stderr 꼬리에서 재시도 가능한 yt-dlp 실패(403/포맷/세그먼트)를 감지한다.

    Args:
        stderr_tail: stderr 디코드 결과(또는 그 꼬리). 전체를 부분문자열 검색한다.

    Returns:
        True면 다음 어템프트로 재시도, False면 순회 중단(세션 종료).
        SIGTERM 마커가 포함되면 무조건 False (Ruling 2).
    """
    if not stderr_tail:
        return False
    lowered = stderr_tail.lower()
    if SIGTERM_MARKER in lowered:
        return False
    return any(phrase in lowered for phrase in RETRYABLE_YTDLP_FAILURE_PHRASES)
