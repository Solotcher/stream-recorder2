# 전체 검수 발견 항목 대장 (4팀, 2026-11-20)

- 출처: 4팀 병렬 검수(백엔드/워커/프론트/테스트·인프라) 통합 보고 — logs/work.log 2026-11-20 항목 참조.
- 성격 표기: ✅ 해소 / 🔲 미해소(우선순위) / 📦 유지·조건부.

## Critical
| # | 항목 | 위치 | 상태 |
|---|------|------|------|
| C1 | VOD URL 옵션 주입(→RCE) | app/api/schemas.py·vod.py | ✅ 해소(11-21): http(s) 스키마 검증 — 커밋 ca9ae30 |
| C2 | data-id 등 속성값 이스케이프 누락(저장형 XSS) | frontend/api.js·ui.js | ✅ 해소(11-21): data-id 9곳 + status/label/size/speed/eta + `'` 이스케이프 |
| C3 | ffmpeg 실패 시 부분 mp4 잔존 → 재시도 영구 차단 | scripts/remuxer.py | ✅ 해소(11-21): 실패·타임아웃·예외 분기 _remove_partial + 테스트 2건 |
| C4 | .dockerignore .env 누락(시크릿 베이킹 잠재) | .dockerignore | ✅ 해소(11-21): `.env` + `.venv-transcribe/` 추가 |

## Important
| # | 항목 | 위치 | 상태 |
|---|------|------|------|
| I1 | API_KEY 공백 기본값 무인증 | app/core/config_validator.py | ✅ 이미 구현(H-1, error 등급) — 11-21 회귀 고정 테스트 추가 |
| I2 | requirements-lock 미사용 + yt-dlp 드리프트 | requirements*.txt | ✅ 해소(11-21): 미사용·드리프트 lock 삭제 — requirements.txt 전항 `==` 핀으로 빌드 고정, transitive 재현 필요 시 릴리스 단계에서 이미지 freeze 권장 |
| I3 | XFF 무조건 신뢰 + _buckets 무한 성장 | app/utils/rate_limiter.py | ✅ 해소(11-21): XFF 기본 비신뢰(RATELIMIT_TRUST_XFF=true 시에만 신뢰) + 버킷 상한 5000 초과 시 만료 정리 — 테스트 4건 |
| I4 | 스케줄러 async 잡 동기 os.walk(루프 봉쇄) | app/services/scheduler.py | ✅ 해소(11-21): asyncio.to_thread + 테스트 |
| I5 | 쿠키 검증 async 라우트 동기 HTTP(루프 봉쇄) | app/api/config_routes.py:73 | ✅ 해소(11-21): asyncio.to_thread(validator) + 워커 스레드 단언 테스트 |
| I6 | 재시도 카운터 상한 부재(무한 재시도) | scripts/remuxer.py·recovery_worker.py | ✅ 해소(11-21): remuxer MAX_RETRIES(10, env) 초과 시 포기 / recovery 상한 5 + report exhausted — 테스트 3건 |
| I7 | 병합 재진입 멱등성 부재(완성본 덮어쓰기) | app/services/merger.py | ✅ 해소(11-21): final_output 존재 + .merging O_EXCL 마커 가드 — 테스트 3건 |
| I8 | celery/로컬 리먹스 고정 타임아웃(대용량 실패) | app/services/merger.py | ✅ 해소(11-21): app/utils/media_timeout.py 크기 비례 산식(300+120s/GB) 적용 — 테스트 2건 |
| I9 | soop 큐 duration 무상한·output_dir 무검증 | scripts/soop_browser_worker.py | ✅ 해소(11-21): duration 상한 24h + OUTPUT_DIR realpath 포함 검증(env 미설정 시 하위호환) + compose OUTPUT_DIR 전달 — 테스트 6건 |
| I10 | remuxer 파일당 스레드 무한 생성 | scripts/remuxer.py:418 | ✅ 해소(11-21): ThreadPoolExecutor(CONCURRENCY) 고정 풀 + SIGTERM shutdown |
| I11 | 폴링 레이스(느린 응답이 최신 덮어씀) | frontend/api.js | ✅ 해소(11-21): 3개 렌더러 응답 순번 가드(_pollSeq) |
| I12 | 모달 포커스 트랩 부재·label for 미연결 | frontend/ui.js·index.html | ✅ 해소(11-21): Tab/Shift+Tab 오버레이 내 순환 트랩 + 양쪽 모달 label for/aria-label 연결 — accessibility 스킬 패턴 적용 |
| I13 | prom_exporter 테스트 0 + 무음 실패 | app/services/prom_exporter.py | ✅ 해소(11-21): 실근본 수정 — /metrics(async) 내 asyncio.run 즉사가 except:pass로 흡수돼 디스크 메트릭이 한 번도 동작하지 않았음. 수집기를 워커 스레드로 분리(asyncio.to_thread) + except:pass→logger.debug + 테스트 3건 |

## Minor
- 데드코드: vod_downloader 3함수, notification.py(미사용), ui.js switchMainTab, config.js currentCookiePlatform — ✅ 해소(11-21)
- merger concat 리스트 `'` 이스케이프 — ✅ 해소(11-21) · psutil wait 루프 봉쇄 — ✅ 해소(11-21, to_thread 분기) · recovery finalize 카운터 리셋 — ✅ 해소(11-21, finalize 성공 후 카운터 제거)
- compose remuxer env_file required:false — ✅ 해소(11-21) · test_vod_downloader import 스모크 2건 — ✅ 삭제(11-21) · redis/ubuntu 태그 미핀 — ✅ 해소(11-21, digest 핀)
- soop 결과 발행 소실(백오프/아웃박스) — 📦 유지: 기능 작업 필요
- fetchSummary 중복 폴링 — 📦 유지: 요약 전용 엔드포인트 설계 필요
- 쿠키 파일 권한 0o777 경고(Windows 바인드마운트 특성 — 컨테이너 내 chmod는 바인드마운트에 무효, 문서화 권장) — 📦 유지

## 비고
- 2026-11-21 치지직 VOD 3종 결함(파서 우회 래퍼/경로/Celery 바인딩)은 본 대장 밖 개별 수정 — 커밋 ca9ae30·45832e4·293d447.
