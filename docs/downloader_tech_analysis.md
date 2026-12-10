# D:\Downloader 프로젝트 분석 — Stream Recorder2 적용 가능 기술 보고서

> 작성일: 2026-10-24 | 분석 대상: D:\Downloader 내 13개 프로젝트 전수
> 방법: REA 관리 코드 역분석(VDF.GUI), 설정 파일 해석(ChzzkDownloaderSuite),
> 소스 전수 분석(recordWEB/Chzzk 2종/TikTok/stream-recorder1/hitomi Readme, 병렬 subagent 4건),
> **우리 코드베이스 교차 검증** (subagent 주장 → grep으로 실제 부재/보유 확인)

---

## 0. 한 줄 요약

**13개 프로젝트에서 29건의 적용 가능 기술을 발굴했고, 이 중 11건은 "감지 지연으로 놓친 앞부분 소급 녹화",
"장시간 녹화 끊김 방지", "운영 무인화" 세 축에 수렴한다. 반면 틱톡 다중 CDN 후보·최소바이트 검증·
파일명 바이트 축약·디스크 자동 정리 등 다수의 후보는 우리가 이미 보유한 것으로 검증되어 제외했다.**

---

## 1. 프로젝트 정체 요약

| 프로젝트 | 정체 | 분석 방법 |
|---|---|---|
| recordWEB v1.2.9 (외 4버전) | 치지직+CIME 녹화 FastAPI/PyQt6/CLI 3모드 시스템 (가장 풍부한 소스) | 소스 전수 |
| Chzzk_recordGUI 0.9d | 치지직 자동녹화 GUI (streamlink+타임머신+VOD) | 소스 전수 |
| Chzzk-Rekoda-main | 치지직 녹화기 (hdnts 토큰 갱신 플러그인) | 소스 전수 |
| ChzzkDownloaderSuite | 치지직 Live/VOD/클립 3종 다운로더 + 하드웨어 트랜스코딩 + JSON-RPC | 설정 해석 |
| tiktok-live-recorder 7.7.1 | 틱톡 라이브 레코더 (curl_cffi WAF 우회) | 소스 전수 |
| VDF.GUI | **Video Duplicate Finder** (.NET 9, 영상 유사도 탐지) | REA 역분석 |
| hitomi_downloader_GUI | 멀티사이트 다운로더 (m3u8/DASH/자막/부분재개) | Readme 4,841줄 |
| stream-recorder | Stream Recorder1 (v2의 이전 세대) | 소스 전수 |
| YTliveDeck | 유튜브 라이브 덱 | 사전 분석 완료(PO 토큰) |
| recordWEB 2508d/v1.1.5b | recordWEB 구버전 | v1.2.9와 비교 |
| Chzzk-Rekoda 0MB 항목 | = Chzzk-Rekoda-main | — |

---

## 2. 테마 A: 소급 녹화 — "감지 지연으로 놓친 앞부분" 해소 ⭐ 최우선

**3중 수렴** (치지직 2개 프로젝트 + 유튜브 v1 회귀) — 가장 확실한 가치.

### A-1. 치지직 타임머신(DVR) 녹화 — 최대 1시간 소급 【높음 / 낮은 노력】
- **근거 2건 (수렴)**:
  - recordWEB `dependent/plugin/timemachine_plus/timemachine_plus.py`
  - Chzzk_recordGUI `dependent/plugin/timemachine/chzzk.py` L107, L190-212
- **기법**: `GET https://api.chzzk.naver.com/service/v1/live/{liveId}/playback/time-machine`
  → DVR 버퍼 포함 재생목록 → streamlink `--hls-start-offset {N}` (최대 3600초)
- **전제**: `liveId` 필요 → 감지 API를 `polling/v3/live-status`(현재)에서
  `service/v3/channels/{id}/live-detail`로 전환해야 함 (livePlaybackJson·liveId·adult 필드 동시 확보)
- **우리 상태**: 미보유 확인. 30초 폴링 + 녹화 기동 지연 = 항상 앞 1~2분 유실.

### A-2. 유튜브 `--live-from-start` 【높음 / 매우 낮은 노력】
- **근거**: v1 `app/extractors/youtube.py:143-154`에 존재 → v2에서 **누락된 유일한 실질 회귀**
- **검증**: v2 `app/extractors/youtube.py` L241에 `--wait-for-video`만 있음 확인
- yt-dlp DVR 버퍼로 감지 이전 분량 소급. 인자 1개 추가.

### A-3. ffmpeg 네이티브 HLS 프로브 폴백 (recordWEB) 【높음 / 중간 노력】
- API가 CLOSE로 오탐해도 `streamlink --stdout` 1바이트 읽기로 실제 스트림 실측 확인.
  세마포어로 동시 프로브 제한. — 감지 이중 안전망.

---

## 3. 테마 B: 장시간 녹화 안정성 — 3시간+ 끊김/손상 방지

### B-1. 치지직 hdnts 토큰 자동 갱신 커스텀 streamlink 플러그인 【높음 / 낮은 노력】
- **근거 2건 (수렴)**: Rekoda `plugin/chzzk.py` L53-127 + recordWEB timemachine_plus(5시간 리프레시, HTTP 400 시 즉시 재발급)
- **기법**: `exp=` 파라미터 만료 3시간 전 자동 재발급, `livecloud.pstatic.net`→`nlive-streaming.navercdn.com` 도메인 마이그레이션 대응, 재생목록 400 시 강제 리프레시
- **우리 상태**: 내장 streamlink 치지직 플러그인 사용(`--plugin-dirs` 없음) —
  **장시간 녹화 시 토큰 만료로 세그먼트 403, 재시도로도 복구 불가**. 플러그인 파일 1개 복사 + `--plugin-dirs` 인자만 추가.

### B-2. ffmpeg 네이티브 재접속 플래그 【높음 / 매우 낮은 노력】
- **근거**: recordWEB `module/cime_recorder.py:894`
- `-reconnect 1 -reconnect_streamed 1 -reconnect_on_network_error 1 -reconnect_on_http_error 4xx,5xx -reconnect_delay_max 30`
- **검증**: 우리 `app/commands/*.py`에 -reconnect 계열 없음 확인. 틱톡/인스타 직접 풀 계열에 즉시 적용 —
  **프로세스 재시작 없이 ffmpeg이 자체 재접속** → 재연결 단절/파일 새로 생성 없음.

### B-3. 일시 장애 vs 진짜 방종 구분 재연결 【높음 / 중간 노력】
- **근거**: recordWEB `live_recorder.py:825, 3475-3516`
- streamlink stderr 패턴 매칭(`Failed to fetch segment`+404/403, `No new segments`, `Read timeout`) →
  일시 장애 플래그 → 메타 OPEN+HLS 프로브 재확인 후 **쿨다운 없이 즉시 재시작**.
  진짜 방종이면 60초 쿨다운. 모든 streamlink 계열 플랫폼에 범용 적용 가능.

### B-4. TS 정상화 필터셋 (streamlink→ffmpeg 파이프 시) 【높음 / 중간 노력】
- **근거**: Rekoda `chzzk_record.py:330-396`
- `-mpegts_flags resend_headers` + `setts=pts=PTS-STARTPTS` + `-fflags +genpts+discardcorrupt+nobuffer` + `--hls-segment-stream-data`
- 손상 파일 **발생 자체를 예방** — untrunc 사후 복구 의존도 감소.

### B-5. tail-guard: 동일 liveId 재진입 방지 【높음 / 낮은 노력】
- **근거**: recordWEB `live_recorder.py:2934, 3046-3056`
- 방종 직후 API가 아직 OPEN을 반환하는 꼬리 상태에서 "끄트머리만 재녹화한 쓰레기 파일" 방지.
  liveId 변경 시 즉시 해제.

### B-6. 손상 세그먼트 3단계 폴백 리먹싱 【중간 / 보완 관계】
- **근거**: recordWEB `live_recorder.py:2359-2431` — ① 관대 remux(+genpts+discardcorrupt) →
  ② mpegts 강제 demux+재인코딩 구출 → ③ 마지막 세그먼트 0.7초 꼬리 트림 후 재시도.
- untrunc 실패 파일의 2차 방어선으로 유용 (우리 recovery_worker 보완).

### B-7. yt-dlp SABR 포크 + Deno 평가 【높음 가치 / 포크 의존성 주의】
- **근거**: recordWEB `autoInstall.py:324-331` — coletdjnz SABR 포크 + `formats=duplicate` +
  `--extractor-args youtube:player-client=default,mweb;formats=duplicate`
- 2025~26 유튜브 SABR 전환 대응 실전 사례. 우리의 정식 yt-dlp + PO 토큰 체계가 SABR 이슈를 만나면
  참조할 비상 계획. (선행 과업: SABR 관련 정식 yt-dlp 지원 여부 모니터링)

---

## 4. 테마 C: 녹화 파일 품질 / 관리

### C-1. 메타데이터 안정화 대기 — 파일명 오기 방지 【높음 / 낮은 노력】
- **근거**: recordWEB `live_recorder.py:631, 580` — (liveId, liveTitle, broadcast_time) 서명이
  **2회 연속 폴링에서 동일**할 때까지 대기 후 파일명 생성. 시작 직후 "제목 없음"/오화질 라벨 방지.
- 우리의 `{date}_{time}_{streamer}_{title}_{quality}` 패턴 품질 직결.

### C-2. {frame_rate} 파일명 변수 + 실측 화질 보정 【높음 / 낮은 노력】
- **근거 2건**: Chzzk_recordGUI (livePlaybackJson `videoFrameRate`, 픽셀수 곱셈 best 판별) +
  recordWEB (녹화 후 ffprobe 실측 높이/fps로 파일명 라벨 교정)
- 검증: 우리 패턴에 `{frame_rate}` 없음. "best 요청했는데 720p로 녹화됨" → 파일명 신뢰성 확보.

### C-3. 분할 녹화: 파이프 + 세그먼트 + 오버랩 이어붙임 【높음 / 구현량 큼】
- **근거 3중 수렴**: recordWEB (`-f segment -segment_time N` + 이전 세그먼트 꼬리 `-sseof` 오버랩 병합) +
  ChzzkGUI (autoStopInterval) + ChzzkSuite (watch-folder finalizer)
- 장방송 단일 수십 GB 파일 문제 해결. recordWEB의 **세그먼트 경계 오버랩**은 분할 이음새 프레임 유실
  방지하는 독창적 해법. (우리 SOOP 브라우저 워커 500MB 분할은 있으나 streamlink 계열은 없음 — 검증 완료)

### C-4. 썸네일/메타데이터 사이드카 저장 【중간 / 낮은 노력】
- **근거 2건**: ChzzkSuite(`save_thumbnail`, `save_metadata`) + hitomi(썸네일 다운로드)
- 녹화 완료 시 `liveImageUrl→thumb.jpg` + `.info.json` 사이드카. 대시보드 미리보기 가능.

### C-5. 하드웨어 트랜스코딩 프리셋 (용량 절감) 【중간 / 높은 노력】
- **근거 3중 수렴**: ChzzkSuite `.set` 8종(av1/hevc × nvenc/qsv/amf/sw) +
  recordWEB(QSV `child_device` 다중 GPU 문법) + ChzzkGUI(코덱별 품질 매핑: nvenc=`-cq`, qsv=`-global_quality`, amf=`-rc qvbr`)
- 예: `-c:v hevc_nvenc -cq 25 -c:a aac -b:a 128k`. Docker GPU 패스스루 선행 필요.
  CPU 폴백(av1_sw: libaom-av1 crf 30) 프리셋도 확보.

### C-6. 중복/유사 영상 탐지 (VDF 기법) 【중간 / 중간 노력】
- **근거**: VDF.GUI REA 역분석 — 그레이스케일 프레임 샘플 → 유사도 %(95% 임계) 비교, 기간차 20% 허용,
  하드링크/반영/흑백픽셀 옵션, protobuf 스캔 캐시. + recordWEB 후처리 지문(64KB 헤드 해시) 중복 큐 방지
- 활용: 재시작 반복 녹화로 쌓인 유사 파일 정리 대시보드. (hitomi `detect_downloaded`도 수렴)

---

## 5. 테마 D: 운영 무인화

### D-1. 쿠키 사전 검증 + 만료 알림 【높음 / 낮은 노력】 3중 수렴
- **근거**: recordWEB (`comm-api.game.naver.com/nng_main/v1/user/getUserStatus` → `loggedIn`, `cookie_checker.py`) +
  hitomi(오래된 쿠키 경고) + ChzzkGUI(Selenium 재로그인)
- **검증**: 우리 `app/utils/cookie_manager.py:138-145`는 401/403 **반응형** 감지만 존재.
  **주기적 사전 검증 → 텔레그램 경보** 없음. 쿠키 만료는 녹화 실패 1등 원인.

### D-2. 이벤트별 알림 토글 + Discord 웹훅 + dedupe 【높음 / 낮은 노력】
- **근거**: recordWEB `data_manager.py:51-73` — 이벤트 10종 개별 토글, `dedupe_seconds`(300초),
  채널별 중복 억제, **Discord 웹훅**(텔레그램 별도)
- 우리는 텔레그램 + 실패 연속 억제(FailureStreakGate)만 보유. 이벤트 단위 토글 UX가 정석 해법.

### D-3. 폴링 위상 분산 (결정론적 지터) + 채널 스태거링 【높음 / 낮은 노력】 2중 수렴
- **근거**: recordWEB (blake2b 채널 해시 → ±10% 고정 위상, 재시작에도 분산 유지) +
  Rekoda (delays.json 채널별 시작 지연)
- **검증**: 우리 scheduler에 지터/위상 분산 없음 확인. 다채널 API 레이트리밋/순간 부하 방어.

### D-4. 메타 캐시 가변 TTL + 에러 백오프 【중간 / 낮은 노력】
- **근거**: recordWEB `meta_cache.py` — 라이브 20초/오프라인 90초 가변 TTL, 에러 시 30→300초 지수 백오프, stale-while-revalidate.
- 폴링 API 비용 절감 (audit에서 지적된 recovery_worker 무백오프 재시도와도 시너지).

### D-5. 시스템 메트릭 대시보드 위젯 【중간 / 낮은 노력】
- recordWEB: CPU(이름 포함)/메모리/네트워크 bps/디스크별 2.5초 캐시. 우리 prometheus는 있으나
  WebSocket UI에 서버 상태 위젯 없음. + 에러 링 버퍼(recent_errors.json 100건 웹 열람).

---

## 6. 테마 E: VOD/다운로드 고도화 (hitomi + ChzzkGUI)

| 기능 | 근거 | 우리 상태 | 적용성 |
|---|---|---|---|
| **자막(SRT)/썸네일/MP3 추출** | hitomi (`--write-subs`, `-x --audio-format mp3 --embed-thumbnail`) | 미보유 | **높음** — yt-dlp 옵션 수준 |
| **부분 재개(.part 이어받기)+완료 스킵** | hitomi 2.0/1.8c | 재요청 시 전면 재시도 | **높음** |
| **VOD 구간 다운로드** (`-ss`/`-t`) | recordWEB replay_download + ChzzkGUI | 미보유 | 중간 |
| **세그먼트 병렬 다운로드 + ffprobe 무결성 3중 검증** | ChzzkGUI VOD_downloader (duration>0, nb_frames>0, 오디오 스트림) | 검증 로직 없음 | 중간 — untrunc 철학과 시너지 |
| **자동 재시작 정책** (restart:30:00) | hitomi 3.8e | 미보유 | 중간 — 예약 녹화 고도화 |
| **m3u8/MPD URL 직접 VOD 입력** | hitomi (전용 폴더 운영) | 미보유 | 중간 — 범용성 확장 |
| **다운로드 속도/동시 작업 제한 + 자동녹화 일시정지** | hitomi 2.7e | VOD가 라이브 대역폭 잠식 가능 | 중간 |
| **클립보드/텔레그램 봇 URL 자동 등록** | hitomi 1.9b~ | 수동 입력 | 중간 |
| 치지직 클립 다운로더 | ChzzkSuite ChzzkClipDownloader | 미보유 | 중간 |
| 트위치 클립 일괄 + 음소거 복구 | hitomi 3.1/3.3a | 미보유 | 중간 |
| 숲 캐치 VOD | hitomi 3.8f | 미보유 | 낮음 |

---

## 7. 테마 F: 틱톡 방어 깊이 (tiktok-live-recorder 7.7.1)

**주의 — 검증 결과, 이 프로젝트가 제안한 다수의 "높음" 항목은 우리가 이미 보유**:
`_parse_flv_candidates`(다중 CDN 후보+화질 레벨 정렬), `FLV_MIN_VALID_BYTES=4096`(최소바이트 검증),
`status==2` stale URL 거부, `_or4/_sd` HTML 폴백 우선순위, 프록시 지원 — 전부 이미 구현됨.
녹화 엔진(유사 Python 직접 수신)은 우리 fMP4 방식이 우위. **실제 격차는 감지 계층 3건:**

| 기능 | 기법 | 적용성 |
|---|---|---|
| **curl_cffi TLS 지문 위장** | `impersonate="chrome136"`, HTTP/1 강제, TLSv1.2 고정 — 감지 API 호출 전체를 브라우저 수준으로 위장 | **높음** — pip install 후 세션 교체만 |
| **check_alive 배치 폴링** | `webcast/room/check_alive/?room_ids=a,b,c` 경량 다중 조회 → 통과 시에만 무거운 room/info | 중간 — 폴링 비용 절감 |
| **tt-target-idc 쿠키** | `useast2a` 등 IDC 강제 라우팅 → 지역 차단 회피 | 중간 — 쿠키 1개 |
| WAF 본문 스니핑 (`"Please wait" in content`) | 상태코드 아닌 응답 본문 기반 차단 판별 | 낮음 (우리는 4003110 코드 기반 이미 처리) |
| tikrec.com 서명 서비스 | 제3자 의존 — 최후 폴백으로만 | 낮음 |

---

## 8. 이미 보유 확인 (검증으로 제외된 후보)

| 후보 | 검증 결과 |
|---|---|
| 틱톡 다중 CDN 후보 + 최소바이트 검증 | ✅ `app/extractors/tiktok.py:276-302` + `app/services/recorder.py:26` |
| status==2 stale 거부 / _or4/_sd 우선 | ✅ `tiktok.py:134-139, 304-310` |
| 파일명 UTF-8 바이트 축약 | ✅ `app/services/filename_generator.py:13-24` (240바이트 캡) |
| 디스크 임계값/자동 정리 | ✅ `app/services/storage_manager.py` (auto_cleanup_if_needed + is_disk_critical) — ChzzkSuite 대비 "녹화 거부" 정책만 미세 격차 |
| PID 재부착/세션 영속화/remuxer 재시도/동적 타임아웃/쿠키 3포맷 파싱 | ✅ v1에서 충실 계승 (v1 분석 결론: 실질 회귀는 `--live-from-start` 하나) |
| fMP4 크래시 내성/SIGTERM 정료/untrunc 자동 복구 | ✅ 분석 대상 프로젝트 대비 **우리가 우위** |
| 파일 무결성 검증 | ✅ verify_download.py 존재 (ffprobe 3중 검증과 정책 통합만 하면 됨) |
| 채팅 저장/오디오 전용 녹화 | ❌ **12개 프로젝트 어디에도 없음** — 발굴 불가 (별도 자체 기획 필요) |

---

## 9. 권고 로드맵

### Phase 1 — 즉시 적용 (저비용·고가치, 인자/옵션 수준)
1. 유튜브 `--live-from-start` 복원 (v1 회귀, 인자 1개)
2. ffmpeg `-reconnect` 계열 플래그 — 틱톡/인스타 직접 풀에 즉시
3. 틱톡 curl_cffi 감지 세션 교체
4. 치지직 hdnts 토큰 갱신 플러그인 복사 + `--plugin-dirs` (3시간+ 끊김 해결)
5. `{frame_rate}` 파일명 변수 + 메타데이터 안정화 대기(2폴링 서명)
6. 쿠키 주기 사전 검증(getUserStatus) → 텔레그램 만료 경보
7. 이벤트별 알림 토글 + Discord 웹훅 + dedupe_seconds
8. 폴링 위상 분산(blake2b 지터) — scheduler 폴링 루프에 수 줄 추가
9. VOD 자막/썸네일/MP3 옵션 + 부분 재개(`--continue`+완료 스킵)
10. tt-target-idc 쿠키 옵션

### Phase 2 — 핵심 기능 개발 (기능 단위, TDD 대상)
11. 치지직 타임머신 소급 녹화 (감지 API 전환 + timemachine 플러그인 — Phase 1-4와 통합)
12. 일시 장애/방종 구분 재연결 (stderr 패턴 + 즉시 재시작)
13. tail-guard (liveId 재진입 방지)
14. check_alive 배치 폴링
15. 썸네일/메타데이터 사이드카 저장
16. 녹화 후 ffprobe 실측 화질 보정
17. VOD 구간 다운로드 + ffprobe 3중 검증
18. 메타 캐시 가변 TTL + 백오프

### Phase 3 — 대형 기능 (구현량 큼, 별도 브랜치)
19. 분할 녹화 (파이프+세그먼트+오버랩)
20. 하드웨어 트랜스코딩 후처리 (Docker GPU 패스스루 + 8종 프리셋)
21. 중복/유사 영상 탐지 대시보드 (VDF gray-bytes)
22. m3u8/MPD 직접 입력 VOD 엔드포인트
23. SABR 포크 비상 계획 평가

---

## 10. 근거 파일 인덱스 (추적용)

- 타임머신: `D:\Downloader\recordWEB_v1.2.9\dependent\plugin\timemachine_plus\timemachine_plus.py`,
  `D:\Downloader\Chzzk_recordGUI_0.9d 0819\dependent\plugin\timemachine\chzzk.py`
- hdnts 갱신: `D:\Downloader\Chzzk-Rekoda-main\plugin\chzzk.py`
- 파이프/TS 필터/분할/오버랩/3단 폴백/tail-guard/메타 안정화/위상 분산/GPU:
  `D:\Downloader\recordWEB_v1.2.9\module\live_recorder.py` (141~156KB, 라인번호 본문 참조)
- ffmpeg 재접속: `D:\Downloader\recordWEB_v1.2.9\module\cime_recorder.py:894`
- VOD 구간+검증: `D:\Downloader\Chzzk_recordGUI_0.9d 0819\module\VOD_downloader.py`
- curl_cffi: `D:\Downloader\tiktok-live-recorder-7.7.1\tiktok-live-recorder-7.7.1\src\http_utils\http_client.py`
- HW 트랜스코딩 프리셋: `D:\Downloader\ChzzkDownloaderSuite\sets\*.set` + `ChzzkLiveDownloader.json`
- VDF 유사도: `D:\Downloader\VDF.GUI\VDF.Core.dll` (REA Evidence: ev_403cea67…, SHA-256: 1a3caaf1…)
- `--live-from-start`: v1 `D:\Downloader\stream-recorder\app\extractors\youtube.py:143-154`
