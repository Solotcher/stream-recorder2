# Stream Recorder2

웹 대시보드에서 라이브 방송을 녹화하는 Linux · Docker Compose 기반 녹화 도구입니다.

## 검증된 녹화 결과

로그인 없이 공개 방송을 녹화하고 영상과 음성을 끝까지 디코딩했습니다. 아래 화질은 시험한 방송에서 실제로 저장된 값이며, 플랫폼별 최고 화질이나 장시간 녹화를 보장하지 않습니다.

| 플랫폼 | 화질 | 길이 | 비고 |
|--------|------|------|------|
| 치지직 | 1080p | 약 5분 | TS 원본과 MP4 확인 |
| Twitch | 720p | 5분 | TS 원본과 MP4 확인 |
| Kick | 1080p 60fps | 5분 | 제공 최고 해상도 선택, TS 원본과 MP4 확인 |
| YouTube | 1080p | 5분 · 30분 | 첫 30분 시험은 조기 종료, 재시험 성공 |

YouTube의 별도 Linux 컨테이너 시험에서는 제공 목록의 최고 해상도인 1080p를 선택했고, 저장된 MP4에서도 1920×1080, 60fps를 확인했습니다.

**사용자 실사용 확인:** 치지직·Twitch·TikTok에서 고화질 녹화를 확인했습니다. 이 결과는 위의 공개 방송 시험과 별개입니다.

**별도 격리 시험**에서는 손상·부분 녹화의 자동 처리 차단, 대시보드 상태 표시, HLS 단절 구간 복구와 복구 실패 시 원본 보존을 확인했습니다. 각 플랫폼의 실방송에서 단절을 재현한 것은 아닙니다.

## 빠른 시작 (Linux Docker)

Docker와 Docker Compose가 설치된 Linux에서 저장소 루트로 이동합니다. 다음은 **신규 설치용**입니다. 컨테이너 사용자(UID 1000)가 `data`, `output`, `backups`에 쓸 수 있어야 합니다.

```bash
mkdir -p data output backups bin
test -e data/.env || cp .env.example data/.env
```

`data/.env`의 `API_KEY`에 긴 무작위 문자열을 설정한 뒤 실행하세요. 빈 값이면 앱이 기동하지 않습니다. 포트 8000은 신뢰하는 네트워크에서만 접근하도록 제한하세요.

```bash
docker compose up -d --build
docker compose ps
```

서버에서 **http://localhost:8000** 을 열고 설정한 API 키를 입력합니다. 녹화 파일은 호스트의 `output/`에 저장됩니다.

기본 기동 서비스(7개): `stream-recorder`(웹 앱, 8000), `redis`(내부망 전용), `bgutil-pot`, `celery_worker`, `remuxer`, `recovery_init`, `recovery_worker`. `soop_worker`는 프로필로 분리되어 기본 기동에 포함되지 않습니다.

업데이트나 컨테이너 중지 전에는 녹화와 후처리가 끝났는지 확인하세요. `data/`에는 설정, 쿠키, DB와 암호화 키가 있으므로 비공개로 백업하고 Git에 올리지 마세요.

## 기본 비활성화: SOOP·Instagram

두 플랫폼 모두 로그인 여부와 관계없이 **방송 자동 감지, 예약 확인, 자동 녹화**를 기본으로 건너뜁니다. 기존 채널과 쿠키는 삭제하지 않으며 수동 녹화 경로는 유지합니다.

| 플랫폼 | `data/.env` 기본값 | 상태 |
|---|---|---|
| SOOP | `SOOP_AUTO_ENABLED=false` | Linux Docker에서 고화질 수신 미확인. 정기 쿠키 검사도 중지 |
| Instagram | `INSTAGRAM_AUTO_ENABLED=false` | 로그인 실방송 미검증. 세션 쿠키가 없으면 수동 시작 시 로그인 필요 안내 |

- 설정을 변경하면 녹화와 후처리가 끝난 뒤 앱을 재시작하세요.
- 기존 배포에서는 프로젝트 루트 `.env`의 `COMPOSE_PROFILES`에서 `soop`을 빼고, 진행 중인 녹화가 끝난 뒤 기존 SOOP 워커를 중지하세요. **이전 버전에서는 워커만 중지해도 일반 녹화 경로가 남습니다.**

## 라이선스

MIT

## 기여

이 프로젝트는 4개의 선행 프로젝트(Original / Deploy v1 / Deploy2 / Archived)를 통합했습니다.
버그 리포트나 기능 제안은 Issue로 환영합니다.
