"""입력 크기에 비례한 ffmpeg 타임아웃 산식 (검수 I8).

scripts/remuxer.py 컨테이너(300초 + GB당 120초)와 동일 공식 — app 측
merger의 고정 타임아웃(120/300초)으로 대용량 녹화가 체계적으로 실패하던
문제를 해소한다. 순수 함수로 어디서든 테스트 가능.
"""

BASE_SECONDS = 300
SECONDS_PER_GB = 120


def compute_remux_timeout(size_bytes: int) -> int:
    """파일 크기(바이트)에 비례한 ffmpeg 리먹싱 타임아웃(초)을 반환한다."""
    gb = max(size_bytes, 0) / (1024**3)
    return BASE_SECONDS + int(gb * SECONDS_PER_GB)
