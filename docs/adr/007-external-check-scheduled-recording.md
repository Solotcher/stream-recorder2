# ADR-007: 외부 체크 기반 예약녹화 아키텍처

날짜: 2026-09-24
상태: 채택

## 배경

- 자동 감지(폴링 → 즉시 캡처)는 방송 시작 직후 스트림이 안정화되기 전에 캡처를 시작해
  간헐적으로 A/V 싱크 드리프트가 발생했다 (사용자 실사용 관찰 + 참고 구현
  Michele0303/tiktok-live-recorder의 automatic 모드에서도 동일 증상 확인).
- 매뉴얼(안정화 후 시작) 녹화는 해당 증상이 관찰되지 않았다.

## 결정

1. **외부 체크 + 수동 트리거**: 녹화 트리거는 외부 시간 스케줄러(cron/작업 스케줄러)가
   `POST /api/records/manual/start`를 호출하는 구조로 한다. 해당 채널의 앱 내부
   자동 폴러는 대시보드에서 비활성화(`is_active=false`)해 이중 녹화를 방지한다.
2. **TikTok FLV 직접 수집**: HLS 세그먼트 조립 대신 webcast room info API에서 FLV
   pull URL을 받아 `ffmpeg -c copy`로 수집해 싱크를 구조적으로 보존한다.
   실패 시 yt-dlp 경로로 우아하게 강등한다 (CDN 후보 순회 + 4KB 검증).
3. **duration 제한**: `duration_seconds`(1~86400)로 녹화 길이를 제한한다.
   FLV는 `ffmpeg -t`, 전 플랫폼 공통으로 와치독(설정 시간 후 `stop_record`)을 병행한다.
   두 종료 경로의 중복은 의도된 안전장치다 (프로세스 종료가 먼저면 와치독은 no-op).
4. **기계 판정 응답**: 응답에 `code` 필드(`started` / `already_recording`)를 추가해
   외부 스크립트가 한국어 메시지 파싱 없이 상태를 판정한다.

## 대안

- **앱 내 예약 테이블(DB + APScheduler 잡)**: ~~향후 도입~~ → **당일 채택 (아래 갱신 참조)**.
- **yt-dlp HLS 유지**: 싱크 드리프트의 원인이므로 기각 (FLV 획득 실패 시에만 폴백 유지).

## 갱신 (2026-09-24, 동일일)

사용자 요청으로 **앱 내 예약**을 채널 단위로 지원한다:

- 채널에 `scheduled_check`(bool) / `check_interval_minutes`(int) / `duration_seconds`(int) 필드 추가.
- 60초 스윕 잡(`scheduled_check_sweep`)이 주기 도래 채널의 라이브를 체크해 **동일한
  수동 트리거 경로**(`trigger_recording` + duration)로 녹화한다 — 싱크 안전장치는 그대로.
- 예약 채널은 30초 자동 폴러(`check_all_channels`)에서 자동 제외된다 (이중 녹화 방지).
- 외부 스크립트(Option 2)는 대안으로 유지되며 두 방식은 예약 채널 여부로 상호 배타적이다.

## 결과

- 외부 체크 주기(예: 10분)마다 라이브 여부를 확인한 뒤 수동 트리거 → 안정화된
  스트림 캡처로 싱크 드리프트 회피.
- 녹화 중 중복 호출은 `already_recording`으로 흡수되고, 오프라인은 400으로 조용히 스킵된다.
- 실행 스크립트: `scripts/check_and_record.ps1` (Windows), `scripts/check_and_record.sh` (cron).
