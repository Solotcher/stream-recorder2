# 숲토킹(SOOPtalking) v5.4.7 분석 — 적용 가능 항목

- 날짜: 2026-11-17
- 대상: https://github.com/musickiss/soop-streamer-alert (Chrome 확장 프로그램, 194 커밋, v5.5.5)
- 관계: 우리 SOOP 브라우저 워커의 캡처 JS(CAPTURE_JS)는 이 프로젝트의 content-main.js **v3.7.0을 이식**한 것 — v5.4.7은 그 후속 버전
- 라이선스 주의: **PolyForm Noncommercial + Commercial 듀얼 라이선스** — 코드 이식 시 개인 사용 목적 한정(현재 우리 운영은 개인 사용이라 충족)

## 1. v3.7.0(이식본) 대비 v5.4.7의 변화

| 버전 | 변화 |
|------|------|
| v3.7.1+ | **H.264(avc1) 하드웨어 가속 코덱 우선 적용** |
| v3.6.2 | requestData 인터벌(5초) 청크 플러시 |
| v4.x | 내 후원 탭, 다국어 |
| v5.x | **채팅 수집**(SQLite·검색·내보내기), Keep-Alive 개선 |
| v5.4.3 | findVideoElement 최대 면적 우선 + 속성 접근 캐싱 |
| v5.4.6+ | origin 검사에 play.sooplive.com 추가(신규 도메인 — 우리 D-6과 동일 이슈) |

## 2. 적용 가능 항목 (가치 순)

### A. H.264(avc1) 코덱 우선 — 변환 병목 제거 (가치 최상 / 노력 소)

**근거**: v5.4.7 `content-main.js` — `CODEC_PRIORITY: ['avc1.640028', 'avc1.4d0028', 'vp9', 'vp8']` (주석: "H.264 하드웨어 가속 코덱 우선 적용").

**우리 컨테이너 실측(2026-11-17)**: soop_worker Chromium에서 `MediaRecorder.isTypeSupported('video/webm;codecs=avc1.640028,opus')` = **true**, 실제 3초 녹화 → ffprobe **codec_name=h264** 확정.

**효과**: WebM에 H.264가 기록되면 WebM→MP4 변환이 `ffmpeg -c copy` 리먹스로 즉시 완료 — 현재 libx264 재인코딩으로 파트당 최장 1시간 걸리는 SOOP 변환이 **수 초**로 단축. 이전 보고의 GPU 후처리(recordWEB v1.3.0 분석 B안)보다 노력이 훨씬 적고 GPU 불필요.

**적용 형태**: (1) `soop_browser_worker.py` CODEC_PRIORITY를 avc1 우선으로 교체(vp9/vp8은 폴백 유지) (2) `webm_converter`가 입력 코덱을 probe해 **h264면 -c copy 리먹스, vp9/vp8이면 기존 재인코딩** 분기. 주의: A/V 싱크 검사·최소 크기 검증 등 품질 게이트는 copy 경로에도 유지.

### B. 채팅 수집 (가치 중 / 노력 중 — 수요 확인)

**근거**: `chat-collector.js` (v5.x) — 방송 페이지의 실시간 채팅 수집 → SQLite 저장 → 스트리머/닉네임/메시지 검색 → CSV/JSON 내보내기.

**적용**: 우리 워커도 방송 페이지를 Playwright로 열어두므로 채팅 DOM/WebSocket 접근 가능. 녹화 파일과 별도로 `{base}_chat.json` 저장하는 형태. **사용자가 채팅 아카이브를 원하는지가 선행** — 녹화 본문과 별개 부가 기능.

### C. findVideoElement 최대 면적 우선 (가치 소-중 / 노력 소)

**근거**: v5.4.3 — 비디오 후보 중 **가장 큰 면적(videoWidth×videoHeight)**을 우선 선택 + 속성 접근 캐싱.

**적용**: 우리 findVideoElement는 첫 번째 매칭 반환 — 광고→본방송 전환 시 광고/본방송 비디오가 공존하는 순간이 있으면 본방송(대형)을 우선 선택하는 게 안전. D-8 회복의 rescue 경로 보강용.

### D. 기타 (참고)

- requestData 인터벌(5초 플러시): 우리는 TIMESLICE 2000ms로 동일 커버 — 불필요
- Keep-Alive: 우리가 이미 이식(1Hz 무음 오실레이터)
- origin 검사에 play.sooplive.com: 우리 D-6 수정과 동일 이슈 — 상호 검증됨

## 3. 라이선스 주의

SOOPtalking은 PolyForm NC + Commercial 듀얼 라이선스. 우리 CAPTURE_JS(v3.7.0 이식)와 향후 이식분은 개인 사용 목적으로 충족되나, 상업화 시 라이선스 검토 필요. 이식 코드 주석에 출처 표기 유지.

## 근거 목록

- `content-main.js` (v5.4.7): CODEC_PRIORITY avc1 우선, requestData 인터벌, cleanup 오디오 선택 해제
- `chat-collector.js`·README v5.x (채팅 수집)
- 우리 컨테이너 실측: `MediaRecorder.isTypeSupported` 6종 전부 true, 3초 avc1 녹화 → ffprobe h264 확정(2026-11-17)
