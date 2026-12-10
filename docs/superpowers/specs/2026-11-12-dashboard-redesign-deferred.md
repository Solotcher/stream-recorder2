# 대시보드 리디자인 — 보류(deferred) 항목 대장

- 날짜: 2026-11-13
- 출처: 최종 전체 브랜치 리뷰(oracle) 트리아지 — 병합 전 3건은 이미 수정됨(폴러 사망 방지, remuxer 명령 경로 검증, 로그레벨 가드 → 커밋 53a9737/46c8a62/c4c96c3)
- 성격: 전부 SAFE 판정(기능·보안에 영향 없음). 다음 손볼 때 함께 처리 권장.
- 청산(2026-11-20): 실행 항목 전부 해소(#1·2·3·5·6·8·9·11·12·13·20·21·22·23). 잔여는 유지·조건부 판정(각 행 비고 참조).

| # | 항목 | 위치 | 비고 |
|---|------|------|------|
| 1 | meta theme-color 다크 미갱신(모바일 크롬만 라이트 유지) | index.html:6 | ✅ 해소(11-19): applyTheme에서 meta 갱신 |
| 2 | --accent-hover 무피드백(hover=rest) | style.css | ✅ 해소(11-20): color-mix hover 피드백(양 테마 공용) |
| 3 | --info 다크 변형 부재(라이트값 상속 — 다크에서 가독 가능) | style.css | ✅ 해소(11-19): 다크 --info #79b8ff 추가 |
| 4 | VOD 카드 배경 --bg vs --panel 시맨틱 | api.js | 유지(11-20 판정): 코스메틱, 시각 차이 미미 |
| 6 | _remove_status 무조건 publish(비대상 이벤트마다 불필요 SET) | scripts/remuxer.py | ✅ 해소(11-19): popped 가드 적용 |
| 7 | Redis 장애 시 서킷 브레이커 없음(op마다 최대 ~4s) | scripts/remuxer.py | 유지(11-20 판정): 오류 흡수됨, remux 지연 비중요 |
| 8 | 이미 변환된 webm 재디스패치 시 오탐 텔레그램 알림 | tasks.py | ✅ 해소(11-19): webm 부재 시 스킵 반환 |
| 9 | 채널명 sanitize 표기(텔레그램 문자열) | tasks.py | ✅ 해소(11-20): 예외 메시지 채널명 html.escape + 테스트 |
| 10 | 채널 2× DOM 중복 렌더(양뷰) | api.js | 조건부 유지: ~100채널 초과 시 가상화 검토(현재 미도달) |
| 11 | 탭 Home/End 키 미지원 | script.js | ✅ 해소(11-20): Home/End 첫/마지막 탭 이동 지원 |
| 12 | 설정 테마 안내 문구 불일치 가능(헤더 버튼도 저장함) | index.html:484 | ✅ 해소(11-20): 문구를 실동작(양쪽 모두 저장)과 일치 |
| 13 | 쿠키 status 실패 시 저장 폴백 chzzk | api.js:198 | ✅ 해소(11-19): select에 백엔드 동일 플랫폼 정적 기본 옵션 + 빈 status 응답 시 옵션 유지 — fetch 실패와 무관하게 선택 가능(접속 전 기본값 chzzk) |
| 14 | ul 직접 텍스트 노드(로딩 중 과도 상태) | index.html | 유지(11-20 판정): 실질 무영향 |
| 15 | Windows realpath 케이스 비정규화 | remux.py | 유지(11-20 판정): 운영은 Linux 컨테이너 |
| 16 | scan count=100 하우스 한계 | remux.py·vod_progress | 조건부 유지: 잡은 TTL로 유계 — 스캔 누락 관측 시 재검토 |
| 17 | 하트비트 정지 직후 Redis hang >2s 시 ≤60초 부활 이론 | job_status·vod_downloader | 유지(11-20 판정): pathological, TTL 자가치유 |
| 18 | percent 100 클램프(코스메틱) | api.js | 유지(11-20 판정): Math.min 이미 존재 |
| 19 | 첫 킥오프 실패 시 타이머 미생성 | script.js | 유지(11-20 판정): 수정 후 idle 폴링 복귀 — 잔여 가능성 낮음 |
| 20 | favicon 401(인증 미들웨어가 정적 아이콘 차단) | app/main.py | ✅ 해소(11-20): /favicon.ico 공개 경로 추가(link data-URI는 기존 존재) |
| 21 | **remuxer 텔레그램 알림 잠재 미동작** — env_file(data/.env)이 enc: 암호 토큰을 전달해 stdlib 컨테이너가 복호화 불능 → 발송 실패(무음) | scripts/remuxer.py·docker-compose.yml | ✅ 해소(11-19): recovery와 동일 호스트 env 평문 옵트인 배선(compose, environment>env_file) + enc: 토큰은 경고 1회 후 스킵(무음 제거) |
| 22 | **Dockerfile Deno 설치 단계 4090초(68분)** — PO 토큰 JS 런타임을 빌드마다 다운로드(네트워크 크롤링 수준). 11-16 배포 지연의 주 원인 | Dockerfile | ✅ 해소: deno 설치를 코드 복사 전 이동(커밋 58f85d9) |
| 23 | **베이스 이미지 이동 태그** `python:3.14-slim` — 업스트림 digest 갱신 시 전체 재빌드 폭발(11-16 발생) | Dockerfile | ✅ 해소(11-19): digest 핀(`@sha256:9aaa…`, 3.14.10 검증). 3.12 하향 대신 현재 버전 유지 — 보안 패치는 digest 수동 갱신 |
