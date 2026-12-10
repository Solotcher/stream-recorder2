# recordWEB v1.3.0 분석 — 적용 가능 기술 보고서

- 날짜: 2026-11-17
- 대상: `D:\Downloader\recordWEB_v1.3.0` (소스 저장소 — py 59종 약 400KB, html/js 템플릿 24종)
- 방법: REA 스킬 라우팅 규칙에 따라 **완전 소스 저장소는 일반 저장소 도구**로 분석 (REA 엔진은 패키지/바이너리 대상). 근거는 파일:라인으로 인용.
- 선행 분석: recordWEB 2508d(2026-03 창립 근거), 다운로더 2종 기술 분석(2026-10-24, 29개 기능 — `docs/downloader_tech_analysis.md`)
- 본 문서의 초점: **v1.3.0에서 새로 생기거나 진화한 것** 중 Stream Recorder2에 적용 가능한 기술

## 1. v1.3.0 개요 — 2508d 대비 구조적 변화

| 영역 | v2508d (3월) | v1.3.0 (현재) |
|------|-------------|---------------|
| 플랫폼 | 치지직 라이브 | 치지직 + **씨미(ci.me)** 라이브 |
| 다시보기 | (없거나 초기) | **replayDownloader 독립 GUI** — 치지직·씨미·유튜브, SABR 지원 |
| yt-dlp | 단일 버전 | **SABR 전용 포크 채널 관리**(bashonly/yt-dlp) + deno JS 런타임 |
| 후처리 | CPU | **GPU(QSV/NVENC/AMF/VAAPI)** + 채널별 GPU 배정 |
| 배포 | 단일 스크립트 | 트레이/전용창/Headless 실행 모드, Linux GUI(ARM64 포함), **자기관리 런타임**(전용 Python 3.14.10) |
| 기준 버전 | — | Python 3.14.10 / Streamlink 8.6.3 / FFmpeg 8.1.3 |

## 2. 적용 가능 기술 (가치 × 노력 순)

### A. yt-dlp SABR 포크 채널 + deno 런타임 (가치 최상 / 노력 중)

**근거**: `module/replay_download.py:1088-1123` — `getCommonYtdlpAargs()`가 모든 yt-dlp 호출에 공통 인자를 부여:
- `--js-runtimes deno:{path}` (deno 바이너리 경로 주입)
- `--extractor-args youtube:player-client=default,mweb` + SABR 모드 시 `;formats=duplicate` 추가
- 유튜브 쿠키 파일 자동 부착

**관리 인프라** (`module/sabr_updater.py:15-161`): bashonly/yt-dlp의 `sabr` 태그 릴리스 채널 추적 → 설치 바이너리 **SHA-256 무결성 검증**(.recordweb-sabr.json 매니페스트) → **트랜잭션 설치**(실패 시 백업 복원, `InstallTransactionError`) → **사용 중 잠금**(yt-dlp/deno 프로세스 실행 중 교체 금지, msvcrt/fcntl 이중) → 다운그레이드 방지 → 1시간 캐시.

**우리에 적용하는 이유**: 우리 유튜브 VOD는 PO 토큰(bgutil) 방식으로 403을 겪어 왔음(10-22, 11-13 실측). SABR 포크+deno는 그 다음 세대 해결책이며, recordWEB이 운영에서 검증한 조합(`player-client=default,mweb` + `formats=duplicate`)을 그대로 시험할 수 있음. 우리 `get_pot_args` 주입 지점(`app/services/vod_downloader.py`)에 SABR 모드 분기를 추가하는 형태.

**적용 형태(제안)**: (1) yt-dlp를 SABR 포크로 교체하는 운영 실험(단일 컨테이너라 교체 쉬움) (2) `--js-runtimes deno:...` + `player-client=default,mweb` 인자를 `_build_vod_command`에 추가 (3) 무결성 매니페스트·잠금은 우리 health캐시/잠금 패턴으로 축소 이식. **리스크**: SABR 포크는 비공식 채널 — 녹화 본문(streamlink)에는 무영향, VOD 전용.

### B. GPU 후처리 — QSV/NVENC/AMF/VAAPI 인코더 추상화 (가치 최상 / 노력 중, 하드웨어 조건)

**근거**: `module/live_recorder.py:1460-1527` — 후처리 인코더 분기가 완성형:
- 입력 코덱 probe(`probeVcodec`) 후 **하드웨어 디코더 고정**(h264_cuvid/hevc_cuvid)
- 멀티 GPU: `qsv=qsv:hw,child_device={idx},child_device_type=d3d11va`(Windows), `cuda=cuda:{idx}`(NVENC), Linux는 PCI 순서 탐색(`module/linux_gpu.py:12-13`)
- **채널별 GPU 배정**: `channel_service.apply_gpu_assignments`(:73) + `gpu_index` 스키마 — GPU 1/2대 채널 분배 정책

**우리에 적용하는 이유**: SOOP WebM→MP4 변환이 CPU libx264로 **파트당 최장 1시간**(의무 #5 캘리브레이션). GPU 인코더로 수 분 단위 단축 가능. 작업 섹션(신규)에 GPU 사용률 표시도 자연스럽게 붙음.

**전제 조건(확인 필요)**: 녹화 서버에 NVIDIA(QSV는 Intel) GPU 존재 + Docker 컨테이너에 GPU 패스스루(`--gpus all` 또는 `/dev/dri`). GPU 없는 배포면 무용 — **사용자 환경 확인이 선행**. 적용 시 `webm_converter`의 ffmpeg 명령에 인코더 추상화를 이식하는 형태(레코드WEB 코드가 그대로 참조서가 됨).

### C. 씨미(ci.me) 라이브 플랫폼 지원 (가치 중 / 노력 중 — 수요 확인 필요)

**근거**: `module/cime_recorder.py` (47KB) — 완성 신규 플랫폼:
- HTML 내 `bodyData` JSON 파싱 → 라이브 메타·M3U8 추출(`extractCimeBodyDataJson:169`, `extractCimeM3u8Url:128`)
- ffmpeg 직접 녹화: reconnect 풀세트(`-reconnect_on_http_error 4xx,5xx`, `reconnect_max_retries 10`)+ `-extension_picky 0` + multitrack map(`0:v:0`+`0:a:0?`)(:897-923)
- **커스텀 SSL 컨텍스트**(`_createCimeSslContext:77`) + Referer/Origin/Cookie 헤더
- 로그 쿠키 마스킹(`_formatCimeCmdForLog:926` — 우리와 동일 관행)

**적용 판단**: 우리 Extractor 베이스 클래스에 8번째 플랫폼으로 추가 가능(기존 패턴과 일치). **다만 사용자가 씨미 방송을 보는지가 선행** — 수요 없으면 기술 채택 보류. ffmpeg 직접 녹화 방식은 치지직 방식(recordWEB 계열)과 유사해 이식 난이도는 중간.

### D. 치지직 VOD CDN 폴백 (가치 중 / 노력 소)

**근거**: `module/replay_download.py:59-85` — `CDN_FALLBACK_HOSTS = {"ex-nlive-slitvod-streaming.navercdn.com"}`, Akamai 라이트 주소 보존, CDN 호스트 교체 라우팅 + 컨텍스트에 경로 기록. "사전 조사에서 확인된 정확한 후보만 허용" 주석 — 검증된 CDN만 폴백하는 신중한 설계.

**적용**: 우리 치지직 VOD 다운로드(미구현 — 치지직은 라이브만) 또는 유튜브 403 폴백 사상으로 참조. 즉시 적용보다는 유튜브 CDN 이슈 재발 시 패턴 참조.

### E. 후처리 실패 재시도 + 최소 크기 검증 (가치 중 / 노력 소)

**근거**: `module/postprocess_recovery.py`(3.1KB)·`postprocess_store.py`(4.8KB) — "진단로그 → 현재 설정으로 재시도"(README:74). `module/media_validation.py` — `output_has_minimum_size` 다운로드 후 최소 크기 검증.

**적용**: 우리도 후처리 실패 시 원본 보존+알림까지만 있음(작업 섹션 재시도는 변환 한정). "현재 설정으로 재시도" 큐는 deferred의 자연 확장. `output_has_minimum_size`는 우리 복구 품질 게이트 보강(현재 duration>0 + A/V 2%)로 소규모 이식 가능.

### F. 채널 FSM — 대안 아키텍처 (가치 참고 / 전환 비권장)

**근거**: `module/channel_fsm.py` — 채널별 `STOPPED|WATCHING|RECORDING|ERROR` 상태, 채널별 asyncio.Lock·태스크, `backoffUntil`·`restartAttempts`, `recording_state_observers`.

**판단**: 우리는 스윕 스케줄러+선점(try_mark_recording)+실패 연쇄 게이트(P1) 방식으로 1055 테스트가 검증됨. FSM은 채널 상주 태스크 모델이라 전환 시 회귀 면적이 큼. **관찰자 패턴(recording_state_observers)**만 참조 가치 — 우리 ws.js 브로드캐스트와 유사 기능.

### G. 적용 비권장 (우리 아키텍처와 불일치)

- 자기관리 런타임(전용 Python 3.14.10 다운로드): 우리는 Docker 고정 이미지가 더 엄격함
- 트레이/GTK 전용창: 우리는 웹 대시보드가 이미 역할 수행
- 실행 모드(normal/lite/headless): Docker 환경에선 무의미
- 진단 로그 보관기간 UI: 우리는 STORAGE_RETENTION_DAYS + 디스크 정리 잡 존재

## 3. 유튜브 403 이슈와의 연결 (오늘의 핵심 발견)

우리의 유튜브 VOD 403(10-22 수정: PO 토큰+yt-dlp 갱신)은 유튜브 클라이언트 정책 변화의 연속 사건입니다. recordWEB v1.3.0의 답:
1. **SABR 포크 채널**을 별도 설치로 격리(메인 yt-dlp 오염 없음)
2. `--js-runtimes deno:` — PO 토큰 대신 JS 챌린지 해결
3. `player-client=default,mweb;formats=duplicate` — SABR 포맷 복제 전략
4. 업데이터가 **손상·무결성까지 자동 관리** — 우리의 "yt-dlp 수동 갱신+403 핫픽스" 사이클을 자동화

우리 Docker 환경에선 (1)의 격리가 오히려 쉽습니다(컨테이너 재빌드만). 다음 403 발생 시 1차 대응책으로 SABR 포크 전환 실험을 권합니다.

## 4. 후속 체크리스트

- [ ] 사용자 확인: 씨미(ci.me) 시청 수요 → 있으면 C 항목 스펙화(brainstorming 게이트)
- [ ] 사용자 확인: 녹화 서버 GPU 유무(NVIDIA/Intel) → 있으면 B 항목 스펙화
- [ ] 유튜브 403 재발 시: A 항목(SABR 포크+deno) 실험 — `_build_vod_command` 분기
- [ ] deferred와 연결: #22(Deno 설치 68분)은 A 항목과 같은 deno 의존 — 함께 설계

## 근거 목록

- `module/replay_download.py:1088-1123` (SABR/deno/extractor-args), `:59-85` (CDN 폴백), `:44-58` (progress/cancel ContextVar)
- `module/sabr_updater.py:15-19` (SABR 채널 소스), `:22-38` (설치 무결성), `:50-90` (캐시·매니페스트), `:93-134` (사용중·잠금), `:137-161` (트랜잭션)
- `module/live_recorder.py:1460-1527` (GPU 인코더 분기), `module/linux_gpu.py:12-13`, `module/channel_service.py:73-158` (GPU 배정)
- `module/cime_recorder.py:884-923` (씨미 ffmpeg), `:77`(SSL), `:169-238`(bodyData 파싱), `:926-942`(쿠키 마스킹)
- `module/channel_fsm.py:15-30` (FSM 구조), `module/media_validation.py` (최소 크기), `module/postprocess_recovery.py·store.py` (재시도)
