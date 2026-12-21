# Stream Recorder2

> **다중 플랫폼 라이브 방송 자동 녹화 시스템** — 치지직 · 숲 · 트위치 · 유튜브 · 틱톡 · 킥 · 인스타그램

7개 플랫폼의 라이브 방송을 모니터링하고 자동으로 녹화하는 웹 기반 녹화 도구입니다.
Cloudflare 우회, 모바일 웹 파싱, A/V 싱크 보존(FLV 직접 수집), 채널별 예약 녹화 등 고도화된 엔진을 내장합니다.

---

## 목차

- [빠른 시작](#빠른-시작)
- [플랫폼별 녹화 방식](#플랫폼별-녹화-방식)
- [예약녹화](#예약녹화)
- [대시보드 사용법](#대시보드-사용법)
- [환경 변수](#환경-변수)
- [Linux 배포 가이드](#linux-배포-가이드)
- [백업 · 복원](#백업--복원)
- [보안 체크리스트](#보안-체크리스트)
- [프로젝트 구조](#프로젝트-구조)
- [문제 해결](#문제-해결)

---

## 빠른 시작

### Docker (권장 — 모든 OS 공통)

```bash
git clone <repo-url>
cd stream-recorder2
docker compose up -d --build
```

| 서비스 | 역할 |
|--------|------|
| `stream-recorder-app` | FastAPI 웹 서버 + 대시보드 (포트 8000) |
| `stream-recorder-redis` | Celery 메시지 브로커 (내부망만) |
| `stream-recorder-celery` | 비동기 후처리 워커 (리먹싱 · VOD 병합) |
| `stream-recorder-remuxer` | `.ts → .mp4` 자동 리먹서 |

대시보드 접속: **http://localhost:8000**

### Windows (수동 설치)

```powershell
# Python 3.11+ 필요
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt

# 설정
copy .env.example data\.env
notepad data\.env

# 실행
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### Linux (수동 설치)

```bash
# 1. 시스템 패키지
sudo apt update
sudo apt install -y ffmpeg redis-server

# 2. Python 환경
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. 설정
cp .env.example data/.env
nano data/.env

# 4. 실행
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> Linux 상시 구동 배포는 [Linux 배포 가이드](#linux-배포-가이드)를 참고하세요.

---

## 플랫폼별 녹화 방식

각 플랫폼은 서로 다른 우회/녹화 전략을 사용합니다:

| 플랫폼 | 녹화 엔진 | 핵심 방식 |
|--------|----------|----------|
| **치지직** | Streamlink → HLS | `polling/v3` 라이브 체크 → streamlink HLS 녹화 (`.ts` → 리먹싱) |
| **숲(SOOP)** | Streamlink → HLS | 라이브 페이지 파싱 → streamlink HLS 녹화 |
| **트위치** | Streamlink → HLS | GQL API 체크 → streamlink HLS 녹화 |
| **유튜브** | yt-dlp | HTML 체크 → yt-dlp HLS/DASH 녹화 (`.mp4`, 멀싱 우선) |
| **틱톡** | **ffmpeg FLV 직접 수집** | webcast API → FLV URL 추출 → `ffmpeg -c copy` (A/V 싱크 구조적 보존) |
| **킥(Kick)** | yt-dlp | curl_cffi TLS 지문 우회 → yt-dlp |
| **인스타그램** | Streamlink | 페이지 파싱 → streamlink |

**틱톡 싱크 무드리프트**: HLS 세그먼트 조립은 긴 녹화에서 타임스탬프 누적 오차(A/V 싱크 밀림)가 발생할 수 있어, 틱톡은 webcast room API에서 FLV URL을 직접 받아 `ffmpeg -c copy`로 수집합니다 — 실측 싱크 편차 **0.34초 이하** (기존 yt-dlp HLS 대비).

---

## 예약녹화

수동으로 버튼을 누르지 않아도 방송 시작을 감지해 자동 녹화합니다.

### 대시보드에서 (권장)

1. **채널 등록** 모달에서 플랫폼과 채널 ID/URL 입력
2. **"예약녹화 사용"** 체크
3. **체크 주기(분)** 설정 (기본 10분)
4. **자동 종료(초)** 설정 (0 = 무제한)
5. 저장

채널 목록에서 **⏱ 주기** 버튼으로 언제든 수정할 수 있습니다.
각 채널 행에 **"⏱ N분 전: 오프라인/녹화 시작"** 배지가 표시되어 예약 스윕이 도는지 실시간 확인 가능합니다.

### 외부 스케줄러로 (선택)

앱이 꺼져 있어도 cron/작업 스케줄러가 API를 호출해 녹화를 트리거할 수 있습니다:

```bash
# Linux cron — 10분마다 체크
*/10 * * * * /app/scripts/check_and_record.sh tiktok @streamer 7200 http://localhost:8000 <API키>
```

```powershell
# Windows 작업 스케줄러
powershell -File scripts\check_and_record.ps1 -Platform tiktok -User @streamer -Duration 7200 -ApiKey <API키>
```

---

## 대시보드 사용법

### 첫 접속 — API 키 입력

`data/.env`에 `API_KEY`를 설정한 경우, 대시보드 접속 시 API 키를 입력해야 합니다:
1. 브라우저에서 `http://localhost:8000` 접속
2. "API Key를 입력하세요" 프롬프트에 키 붙여넣기
3. 이후 브라우저에 자동 저장 (재입력 불필요)

`API_KEY`가 비어 있으면 앱이 기동을 거부합니다(`config_validator` 검증).
첫 기동 전 반드시 `data/.env`에 `API_KEY`를 설정하세요. 예시:
`API_KEY=change-me-to-a-long-random-string` (실제 사용 값 아님 — 긴 무작위
문자열로 교체). 예시 값을 그대로 쓰지 마세요.

대시보드는 `POST /api/ws-ticket`에 `X-API-Key` 헤더를 보내 30초짜리 일회용 티켓을 받습니다.
`/ws`에 연결한 뒤 5초 이내에 첫 메시지로 티켓을 보내며, 재연결할 때마다 새로 발급받습니다.
기존 `?api_key=...` 연결은 거부되므로 서버와 대시보드를 함께 업데이트하세요.

HTTPS 역프록시 뒤에서 서버가 보는 주소나 프로토콜이 브라우저와 다르면 `data/.env`에
`ALLOWED_ORIGINS=https://recorder.example.com`처럼 실제 공개 출처를 등록하세요.
기본 포트가 아니면 포트까지 포함하고 끝에 `/`를 붙이지 않습니다. `*`는 WebSocket 출처를 허용하지 않습니다.

SOOP WebM 자동 변환에는 하드링크를 지원하는 출력 볼륨이 필요합니다. 지원하지 않으면
기존 MP4를 덮거나 복사 중인 파일을 노출하지 않도록 변환을 중단하고 WebM 원본을 보존합니다.

### 주요 기능

상단 헤더의 탭 2개와 ☀/🌙 테마 토글, ⚙️ 설정 버튼으로 구성됩니다.

| 탭/요소 | 기능 |
|----|------|
| **📊 상태 대시보드** | URL 한 줄 붙여넣기 → 즉시 녹화 시작 (원클릭 바) |
| **진행률 표시** | 녹화 세션 · VOD 다운로드(퍼센트/속도/ETA) · 변환·병합 상태를 실시간 표시 |
| **작업 — 변환·병합** | 리먹서/변환 진행 상태 + 실패 파일 [재시도]·[전체 재시도] 버튼 |
| **📅 예약 (모니터링)** | 채널 목록 + 예약 토글 + 주기 설정 + 마지막 체크 상태 |
| **⚙️ 설정** | 녹화(출력 폴더·파일명) / 알림(텔레그램) / 업로드(rclone) / 보안(쿠키) / 시스템(테마·로그 레벨) |

테마는 라이트 기본이며 ☀/🌙 토글로 즉시 전환됩니다 (⚙️ 설정 → 시스템에서
기본값과 OS 연동 지정). 시스템 상태(`/api/health`)는 8초 캐시로 응답해
대시보드 폴링이 가볍습니다.

### 녹화 파일 저장 위치

```
output/{스트리머명}/{날짜}_{시각}_{스트리머}_{방송제목}_{화질}.mp4
```

`FILENAME_PATTERN` 환경 변수로 패턴을 변경할 수 있습니다.

### 녹화 파일 자동 복구 워커

강제 종료 등으로 손상된 녹화 파일(`moov` 없음 등)을 30분마다 자동 감지해
복구합니다 — untrunc 인덱스 재구축 + A/V 싱크 정렬 후
`<원본명>_recovered.mp4`로 저장하고, 깨진 원본은 같은 폴더의 `_손상원본/`
으로 이동합니다. 진행 중 녹화는 3중 안전 장치로 절대 건드리지 않습니다.

복구 결과는 텔레그램으로 통지할 수 있습니다 (옵트인): 복구 컨테이너는
암호화 키(`.key`)를 마운트하지 않으므로, `docker compose` 실행 전 호스트에
평문 토큰을 환경변수로 내보내야 합니다.

```powershell
# PowerShell 예시
$env:TELEGRAM_BOT_TOKEN = "123456:ABC-DEF..."
$env:TELEGRAM_CHAT_ID = "8754xxxxxx"
docker compose up -d --build recovery_worker
```

미설정 시 복구는 정상 동작하되 결과는 컨테이너 로그
(`docker logs stream-recorder-recovery`)로만 확인됩니다.

---

## 환경 변수

`data/.env` 파일에서 설정합니다 (`.env.example`을 복사 후 편집):

| 변수 | 기본값 | 설명 |
|------|--------|------|
| `API_KEY` | (필수) | API 인증 키. 빈 값이면 앱 기동 실패 — 첫 기동 전 설정 |
| `TELEGRAM_BOT_TOKEN` | (빈 값) | 텔레그램 봇 토큰 (녹화 시작/종료 알림) |
| `TELEGRAM_CHAT_ID` | (빈 값) | 텔레그램 채팅 ID |
| `OUTPUT_DIR` | `./output` | 녹화 파일 저장 경로 |
| `FILENAME_PATTERN` | `{date}_{time}_{streamer}_{title}_{quality}` | 파일명 패턴 |
| `ALLOWED_ORIGINS` | (빈 값 = 동일출처) | CORS 허용 오리진 (쉼표 구분) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis 연결 (Celery용) |
| `DEBUG` | `False` | 디버그 모드 (에러 상세 노출) |
| `STORAGE_RETENTION_DAYS` | `30` | 녹화 파일 자동 정리 (일수) |
| `RCLONE_REMOTE` | (빈 값) | rclone 클라우드 업로드 원격 이름 |
| `DISCORD_WEBHOOK_URL` | (빈 값) | Discord 웹훅 URL (설정 시 텔레그램과 동시 발송) |
| `SOOP_PROBE_CHANNEL` | (빈 값) | SOOP 19+ 쿠키 검증용 프로브 채널 ID (미설정 시 검증 생략) |
| `TIKTOK_PROXY` / `GLOBAL_PROXY` | (빈 값) | 프록시 설정 (필요 시) |

---

## Linux 배포 가이드

AWS EC2, 라즈베리파이, NAS 등 Linux 서버에 상시 배포하는 방법입니다.

### 1. 시스템 요구사항

| 항목 | 최소 | 권장 |
|------|------|------|
| OS | Ubuntu 20.04+ | Ubuntu 22.04 LTS |
| Python | 3.11 | 3.12 |
| RAM | 512MB | 1GB+ (녹화 동시성에 따라) |
| Disk | 10GB | 녹화 파일 크기에 따라 |
| 네트워크 | 채널 접근 가능 | 고정 IP 또는 VPN |

### 2. 설치

```bash
# 시스템 패키지
sudo apt update
sudo apt install -y ffmpeg redis-server python3.11 python3.11-venv

# 프로젝트 클론
git clone <repo-url> /opt/stream-recorder2
cd /opt/stream-recorder2

# Python 가상환경
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 설정
cp .env.example data/.env
nano data/.env
```

### 3. systemd 서비스 등록 (상시 구동)

**메인 서버** — `/etc/systemd/system/stream-recorder.service`:

```ini
[Unit]
Description=Stream Recorder2 — Multi-platform Live Recorder
After=network.target redis-server.service
Wants=redis-server.service

[Service]
Type=simple
User=recorder
Group=recorder
WorkingDirectory=/opt/stream-recorder2
Environment=REDIS_URL=redis://localhost:6379/0
ExecStart=/opt/stream-recorder2/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

**Celery 워커** (비동기 후처리 사용 시) — `/etc/systemd/system/stream-recorder-celery.service`:

```ini
[Unit]
Description=Stream Recorder2 — Celery Worker
After=stream-recorder.service

[Service]
Type=simple
User=recorder
Group=recorder
WorkingDirectory=/opt/stream-recorder2
Environment=REDIS_URL=redis://localhost:6379/0
ExecStart=/opt/stream-recorder2/.venv/bin/celery -A app.worker.celery_app.celery_app worker --loglevel=info --pool=threads --concurrency=4
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
# 서비스 등록 및 시작
sudo systemctl daemon-reload
sudo systemctl enable stream-recorder stream-recorder-celery
sudo systemctl start stream-recorder stream-recorder-celery

# 상태 확인
sudo systemctl status stream-recorder
```

### 4. 자동 백업 (앱 내장 또는 cron)

Docker Compose 배포에서는 앱 스케줄러가 **7일마다** `data/`를 `backups/`에 zip으로 백업합니다
(최근 20개 보존, `./backups` 볼륨으로 영속). `RCLONE_REMOTE`가 설정되어 있으면 백업 zip도
같은 원격으로 복제됩니다. systemd + venv 배포에서 cron을 쓰려면:

```bash
# crontab 편집
crontab -e

# 매일 03:00에 data/ 백업 + 로그 기록
0 3 * * * cd /opt/stream-recorder2 && .venv/bin/python scripts/backup_data.py >> logs/backup.log 2>&1
```

### 5. 네트워크 보안

```bash
# 방화벽 — 앱 포트만 허용
sudo ufw allow 8000/tcp
sudo ufw enable
```

**VPN 접속 권장** (WireGuard):

```bash
sudo apt install wireguard
# 또는 wg-easy 사용: https://github.com/wg-easy/wg-easy
# VPN 내부망에서만 대시보드 접속 → 포트 노출 최소화
```

### 6. 로그 확인

```bash
# systemd 저널
sudo journalctl -u stream-recorder -f

# 앱 로그 파일
tail -f /opt/stream-recorder2/data/app.log
```

### 7. Docker로 Linux 배포 (대안)

```bash
cd /opt/stream-recorder2
docker compose up -d --build
docker compose logs -f stream-recorder
```

Docker Compose는 8개 서비스(stream-recorder/redis/bgutil-pot/celery_worker/remuxer/
soop_worker/recovery_init/recovery_worker)를 모두 자동 관리하므로
systemd + venv 조합보다 간단하지만, 리소스 사용량이 약간 높습니다.

---

## 개발 · 배포 폴더 분리

이 저장소는 **개발 폴더**(커밋·푸시·CI)와 **배포 폴더**(서비스 구동)를 분리해 쓴다.

- **개발 폴더**: 이 저장소의 워킹 카피 — 코드 수정, 테스트, GitHub push. 시크릿 없음(`data/`는 이 폴더에 존재하지 않음)
- **배포 폴더**: 공개 저장소를 `git clone`한 별도 체크아웃 — `data/`(DB·키·쿠키·.env), `backups/`, `bin/`이 여기에만 존재
- **업데이트 흐름**: 개발 폴더 push → CI 그린 확인 → 배포 폴더에서 `git pull && docker compose build && docker compose up -d`

배포 폴더는 저장소를 수정하지 않는다. 녹화 결과물 경로 같은 호스트별 설정은
`docker-compose.override.yml`로 주입하고(예: `- "C:/streamrec:/app/output"` 5서비스 마운트),
이 파일은 `.git/info/exclude`에 등록해 pull을 항상 깨끗하게 유지한다.
SOOP 워커를 상시 기동하려면 배포 폴더 루트 `.env`에 `COMPOSE_PROFILES=soop`을 둔다.
`data/`는 gitignore 영역이라 **pull이 사용자 세팅을 절대 건드리지 않는다**.

### 코드 변경 3단계 흐름 (검증 안 된 코드는 서비스에 도달하지 않는다)

```
개발 폴더(여기)          스테이징 클론(test)           서비스 폴더(D:)
코드 수정 + 커밋   →     git pull dev main          →   push 확인 후
(푸시 금지)              venv pytest 전체 스위트         git pull && build && up
                         통과 → 개발 폴더에서 push
```

1. **개발**: 이 폴더에서 코드 수정 후 `git commit`(로컬 커밋만 — 아직 푸시 금지)
2. **스테이징 테스트**: 테스트 클론에서 `git pull dev main` → `venv pytest -q` 전체 통과 확인
   (필요시 이 클론에서 uvicorn을 다른 포트로 띄워 실부팅도 검증)
3. **업로드**: 개발 폴더에서 `git push origin main`
4. **배포**: 서비스 폴더에서 `git pull` → `docker compose build && up -d`
   (업데이트 전 활성 녹화 세션 0 확인 권장)

문서(README 등)·CI 설정 변경은 서비스 런타임에 영향이 없으므로 2단계 없이 바로 푸시할 수 있다.

---

## 백업 · 복원

`data/`에는 SQLite DB, Fernet 암호화 키(`.key`), 시크릿이 들어 있습니다.
`.key`를 잃으면 암호화된 모든 토큰이 복구 불능이므로 **정기 백업 필수**입니다.

```bash
# 수동 백업
python scripts/backup_data.py
# → ./backups/data-<타임스탬프>.zip 생성 (최근 20개 자동 보존)
```

**복원 절차**:
1. `docker compose down` (또는 systemd 서비스 중지)
2. `backups/`의 최신 zip을 `data/`에 해제 (기존 파일 교체)
3. `docker compose up -d` (또는 systemd 서비스 재시작)

SQLite는 backup API로 일관성 있게 스냅샷되며, 런타임 상태(lock/PID)는 복원 시 혼란을 방지하기 위해 자동 제외됩니다.

---

## 보안 체크리스트

배포 전 반드시 확인:

- [ ] `API_KEY` 설정 (빈 값이면 앱 기동 실패 — 배포 전 필수)
- [ ] `ALLOWED_ORIGINS` 명시적 설정 (기본: 동일출처만)
- [ ] Redis 내부망만 노출 (compose는 기본 6379 비게시)
- [ ] 시크릿 암호화 (`enc:` 접두사 확인)
- [ ] 방화벽/VPN으로 대시보드 접근 제한
- [ ] `data/` 디렉토리 정기 백업 등록
- [ ] Docker 컨테이너 non-root 실행 (uid 1000)
- [ ] 쿠키 파일 권한 경고(0o777)는 Windows 바인드마운트에서 정상 — Linux 배포 시 600 확인

---

## 프로젝트 구조

```
stream-recorder2/
├── app/
│   ├── api/            # REST API 라우터 (channels, config, health, vod, ...)
│   ├── commands/       # 커맨드 빌더 (Streamlink, yt-dlp, FFmpeg FLV)
│   ├── core/           # 설정(pydantic-settings), 로거, 검증
│   ├── db/             # SQLAlchemy 모델 + 세션 (SQLite WAL)
│   ├── extractors/     # 7플랫폼 익스랙터 (라이브 체크 + 메타데이터)
│   ├── services/       # 녹화, 스케줄러, 병합, 업로드, 모니터
│   ├── utils/           # RuntimeGuard, 백그라운드 태스크, 시크릿 관리
│   └── worker/         # Celery 비동기 태스크
├── frontend/           # 웹 대시보드 (HTML/JS/CSS, 모듈 방식)
├── scripts/            # 백업, 외부 체커, 마이그레이션
├── tests/              # 790+ pytest 테스트 (asyncio auto)
├── docs/               # 내부 문서(기획·ADR·분석) — 공개 저장소에서는 제외
├── Dockerfile           # python:3.14-slim, non-root appuser
├── docker-compose.yml  # 4서비스 (app, redis, celery, remuxer)
└── requirements.txt    # 전 버전 exact-pin (urllib3 2.5.0 포함)
```

---

## 문제 해결

### 치지직/트위치/숲 녹화가 "잠깐 떴다가 종료"됩니다

`streamlink`의 `urllib3` 호환성 버그일 수 있습니다. `requirements.txt`에 `urllib3==2.5.0`이 핀되어 있는지 확인하세요 (2026-10-09 수정 완료).

### 틱톡이 "오프라인"이라고 나옵니다

TikTok 페이지 구조가 자주 바뀝니다. 페이지에 라이브 마커가 없으면 자동으로 yt-dlp 폴백이 실행됩니다. yt-dlp 버전이 오래된 경우 `pip install -U yt-dlp`로 업데이트하세요.

### 대시보드가 비어 있습니다

API 키가 올바르지 않을 수 있습니다. F12 → Application → Local Storage → `sr2_api_key` 삭제 후 새로고침하면 재입력 프롬프트가 뜹니다.

### Celery 워커가 PermissionError를 냅니다

`data/runtime_worker.lock` 파일의 소유자가 root인 경우 발생합니다. 호스트에서 `data/runtime_*.lock` 파일을 삭제한 후 컨테이너를 재시작하면 appuser 소유로 재생성됩니다.

---

## 라이선스

MIT

## 기여

이 프로젝트는 4개의 선행 프로젝트(Original / Deploy v1 / Deploy2 / Archived)를 통합했습니다.
버그 리포트나 기능 제안은 Issue로 환영합니다.
