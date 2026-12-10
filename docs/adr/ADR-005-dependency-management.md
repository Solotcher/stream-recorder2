# ADR-005: 자동 의존성 관리 및 업데이트

## 상태
적용 완료 (2026-07)

## 맥락
FFmpeg, Streamlink, yt-dlp 3가지 외부 바이너리에 의존한다. 서버 실행 환경
(Windows/Linux)별로 설치 방법이 다르고, 각 도구의 버전 업데이트가 빈번하여
수동 관리가 어렵다. 또한 Streamlink는 치지직/트위치 등의 API 변경에 빠르게
대응해야 하므로 최신 버전 유지가 중요하다.

## 결정
- **탐색 순서** (find_binary): config 절대경로 → bin/ 디렉토리 → system PATH
- **bin/ 디렉토리**: 프로젝트 루트/bin 아래에 플랫폼별 바이너리 저장
- **자동 다운로드**: `ensure_ffmpeg()` / `ensure_ytdlp()`가 바이너리 미발견 시
  GitHub Releases에서 자동 다운로드+추출
- **비동기 업데이트**: 서버 시작 후 `schedule_background_updates_async()`가
  asyncio task로 Streamlink(pip upgrade)와 yt-dlp(self-update)를 백그라운드 업데이트
- **하위 호환**: 기존 동기 코드를 위한 `schedule_background_updates()` 유지
  (threading 기반)
- **프록시 지원**: GLOBAL_PROXY 설정값이 있으면 다운로드/업데이트에 적용

## 대안
- **Docker 이미지에 포함**: 업데이트를 위해 이미지 재빌드 필요
- **시스템 패키지 매니저(apt/brew)**: 크로스 플랫폼 비대응, 최신 버전 보장 불가
- **수동 설치**: 운영 부담 증가, 배포 자동화 불가

## 결과
- 서버 실행 한 번으로 모든 의존성이 자동으로 준비됨
- 비동기 업데이트로 서버 시작 지연 없이 최신 버전 유지
- 바이너리 다운로드 실패 시에도 시스템 PATH의 기존 바이너리로 fallback
- FFmpeg GitHub Release는 용량이 커서(Windows ~150MB) 초기 다운로드 시간이 길 수 있음
