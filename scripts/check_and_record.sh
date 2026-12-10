#!/usr/bin/env bash
# 예약녹화 외부 체크 스크립트 (cron용)
# 예: */10 * * * * /app/scripts/check_and_record.sh tiktok streamer 7200 http://localhost:8000 APIKEY
# 라이브면 녹화 시작, 녹화 중이면 스킵, 오프라인이면 조용히 스킵.
set -euo pipefail

PLATFORM="${1:?usage: $0 PLATFORM STREAMER [DURATION_SECONDS] [API_URL] [API_KEY]}"
STREAMER="${2:?usage: $0 PLATFORM STREAMER [DURATION_SECONDS] [API_URL] [API_KEY]}"
DURATION="${3:-0}"
API_URL="${4:-http://localhost:8000}"
API_KEY="${5:-}"

BODY="{\"platform\":\"$PLATFORM\",\"id\":\"$STREAMER\",\"name\":\"$STREAMER\""
if [ "$DURATION" -gt 0 ]; then
  BODY="$BODY,\"duration_seconds\":$DURATION"
fi
BODY="$BODY}"

# 배열로 인자 조립 - API_KEY에 공백이 있어도 헤더가 분할되지 않는다
CURL_ARGS=(-H "Content-Type: application/json")
if [ -n "$API_KEY" ]; then
  CURL_ARGS+=(-H "X-API-Key: $API_KEY")
fi

RESPONSE=$(curl -s -w $'\n%{http_code}' \
  "${CURL_ARGS[@]}" \
  -d "$BODY" \
  "$API_URL/api/records/manual/start") || { echo "API 접속 실패" >&2; exit 1; }

HTTP_CODE="${RESPONSE##*$'\n'}"
PAYLOAD="${RESPONSE%$'\n'*}"

stamp() { date +%H:%M:%S; }

case "$HTTP_CODE" in
  200)
    if grep -q '"code":"already_recording"' <<<"$PAYLOAD"; then
      echo "$(stamp) 녹화 중(스킵): $STREAMER"
    else
      echo "$(stamp) 녹화 시작: $STREAMER"
    fi
    ;;
  400) echo "$(stamp) 오프라인(스킵): $STREAMER" ;;
  401) echo "API 키 불일치(401)" >&2; exit 1 ;;
  *)   echo "API 오류: HTTP $HTTP_CODE" >&2; exit 1 ;;
esac
