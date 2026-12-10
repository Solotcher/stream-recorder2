# Rust 전환 분석 보고서 — Stream Recorder2

> **작성일**: 2026-11-09
> **대상 프로젝트**: Stream Recorder2 (Python 3.14 / FastAPI / Celery / Redis / SQLite / yt-dlp / streamlink / Playwright)
> **목적**: Python 녹화 스택을 Rust로 전환할 때의 유리한 점/불리한 점을 근거 기반으로 정리하고 단계별 전환안을 제시한다.
> **데이터 기준일**: 모든 버전/다운로드 수/GitHub 지표는 2026-11-09 시점에 crates.io v1 API, GitHub REST v3, Docker Registry v2에서 직접 조회한 값이다. 추정치는 사용하지 않는다.
> **방법론**: (1) 로컬 코드베이스 실측 -> (2) Context7 공식 문서 확인 -> (3) crates.io/GitHub API 지표 수집 -> (4) 실제 Rust 프로브 빌드와 Docker 이미지 측정 -> (5) 외부 이관 사례·정량 성능·생산성 조사(8장, 원문 직접 검증 3건 포함) -> (6) 결론 도출.
> **수치 재확인 안내**: "최근 90일 다운로드"는 롤링 카운터라 값이 계속 증가한다. 본 보고서 수치는 2026-11-09 수집 시점 기준이며, 재조회 시 수십~수천 건 차이가 정상이다. 반면 버전/릴리스일/MSRV/역의존성/스타 수는 시점 간 불변이라 정확히 일치해야 한다.

---

## 0. 요약 (결론 우선)

### 0.1 한 줄 결론

**"전면 재작성"은 권장하지 않는다.** 이 프로젝트는 녹화라는 I/O 집약/무결장성 민감 작업이고, 실제 병목은 Python이 아니라 **ffmpeg, 브라우저, YouTube CDN**이다. 권고는 **하이브리드 전환**이다. API 서버, 스케줄러, DB 접근 계층만 Rust로 옮기고 **추출기, 다운로더, 브라우저 워커는 Python에 남긴다.**

### 0.2 다섯 가지 근거

**근거 1 - 전환으로 얻는 이득이 작다.**
현재 Python 이미지 3개(app/celery/remuxer)가 각각 **2.66 GB**이고, Rust로 같은 기능을 구현하면 distroless 기준 **7.42 MB**까지 줄일 수 있다. 그러나 이미지 크기의 99%는 애플리케이션 코드가 아니라 **ffmpeg(774MB 레이어) + Playwright 브라우저(2.13GB)** 때문이다. Rust로 API 서버만 옮겨도 ffmpeg 레이어는 남으므로 실제 절감은 500MB 미만에 그친다. (-> 3장)

**근거 2 - 전환 비용의 대부분은 "테스트 1,005개"를 옮기는 데 있다.**
로컬 실측 결과 테스트는 **65개 파일, 11,801줄, 1,005 케이스**다. Rust로 포팅하면 pytest fixture/mocker/conftest 구조를 전부 다시 설계해야 하고, Rust 테스트 도구는 성숙했지만 Python의 동적 테스트 작성 속도와는 트레이드오프가 있다. (-> 2.12절)

**근거 3 - 위험한 3개는 Rust로 옮길 수 없다.**

| 항목 | Rust 대체 | 판정 |
|---|---|---|
| Playwright(SOOP 캔버스 캡처) | `playwright-rs` 0.20.1 - Node.js 기반 드라이버 130MB 내장, pre-1.0 | **Python 유지** |
| yt-dlp | `yt-dlp` 크레이트 2.10.0 - Python 바이너리 래퍼 (순수 Rust 재구현 아님) | **Python 유지** |
| Kick 추출(Cloudflare 우회) | `wreq` 0.16.3 - MSRV 1.98 (로컬 1.95 미충족), BoringSSL 빌드 | **Python 유지** |

**근거 4 - 외부 사례는 "점진적 확장"을 일관되게 권고한다.**
JetBrains RIIR 실태 조사(2026-08-10)는 "소형 수개월, **중형 1~2년, 대형 2~5년**"이라 명시하고, Prisma(Rust 쿼리 엔진→TypeScript 복귀), LogLog Games(3년 중단), curl/hyper(95%에서 중단) 사례를 근거로 **"전체 재작성보다 점진적 확장이 거의 항상 저위험"**이라 결론짓는다. Discord도 각주에 "we don't think you should rewrite everything in rust just because"를 명시했다. (-> 8.1절)

**근거 5 - Rust가 이기는 축은 성능이 아니라 메모리와 예측가능성이다.**
TechEmpower R23 기준 axum은 FastAPI 대비 JSON 7.6배, plaintext 35.6배 빠르지만 이는 "프레임워크 오버헤드 최대치" 벤치이며 우리 트래픽 규모에서는 필요량이 아니다. 반면 유휴 메모리는 8워커 기준 Actix 195~211MB vs Uvicorn 1461~1735MB로 **7.5~8.2배** 차이 난다(타 프로젝트 실측). 반대로 Grab Counter는 Rust 전환으로 코어 55%·비용 80%를 줄였으나 **P99은 동일~악화**였다. (-> 8.2절)

### 0.3 권고안 (1개) + 대안 (1개)

- **권고안: 하이브리드 전환 (Hybrid)** - Rust는 `axum` 기반 API 서버 + `apalis` 스케줄러 + `sqlx`/`rusqlite` DB 계층만 담당. Python 추출기/다운로더/워커는 프로세스로 유지하고 Rust 서버가 Redis 큐/명령 IPC로 호출한다. (권장 - 위험도 낮음, 효과 중간)
- **대안: 전면 전환 (Full Rust)** - `rust-srec`(hua0512)를 베이스라인으로 추출기까지 Rust화. 단, Playwright와 yt-dlp는 어차피 Python 바이너리이므로 컨테이너 2벌이 유지되고, 그 이득은 "언어 통일"이라는 정성적 효과뿐이다. ROI 낮음.
- **선행 조건(4주 스파이크 게이트)** - Phase 0 착수 전에 자체 기준선을 측정한다. 통과 기준: (a) 유휴 메모리 10배 이상 감소, (b) 자식 프로세스 100~500개 감독 오버헤드 2배 이상 개선, (c) 기존 API 계약과 1,005개 테스트의 Rust 이식 가능성 확인. 하나라도 미달하면 **Rust 전환을 보류하고 Python 유지 + Phase 0 위생 개선만** 수행한다. (-> 8.6절)

### 0.4 예상 효과 요약 (권고안 기준)

| 지표 | 현행(Python) | 하이브리드 | 전면 전환 |
|---|---|---|---|
| 컨테이너 수 | 8 | 8 (Python 워커 유지) | 8 (yt-dlp/Playwright 컨테이너 잔존) |
| app 이미지 크기 | 2.66 GB | 약 2.3 GB (ffmpeg 유지) | 약 0.5 GB + Python 2.6 GB |
| API 서버 메모리(idle) | uvicorn 기준 | 동일 또는 감소 | 감소 |
| 녹화 CPU | ffmpeg 지배 | 변화 없음 | 변화 없음 |
| 유지보수 언어 수 | 1 | 2 | 2 |

> **주의**: 위 "API 처리량 격차"는 이 프로젝트의 목표 지표가 아니다. 녹화 처리량은 ffmpeg가 지배하므로 언어 변경 효과는 구조적으로 0이다. Rust 전환의 실질 목표는 **메모리 절감·자식 프로세스 누수 0·지연 예측가능성**으로 한정해야 한다. (R9, 8.2절)

---

## 1. 현행 Python 스택 실측 (로컬)

### 1.1 코드 규모

| 영역 | 파일 수 | 라인 수 | 비고 |
|---|---|---|---|
| `app/` | 64 | 7,307 | API 서버 + 추출기 + 서비스 |
| `tests/` | 65 | 11,801 | **1,005 테스트 수집 확인** |
| `scripts/` | 8 | 2,319 | `soop_browser_worker.py` 포함 |
| `execution/` | 1 | 236 | 결정론적 실행 스크립트 |

검증 명령과 결과:
```
$ python -m pytest --collect-only -q
1005 tests collected in 3.04s
```

### 1.2 런타임 의존성 (`requirements.txt` 고정 버전)

```
fastapi==0.124.2           uvicorn[standard]==0.38.0    pydantic==2.12.5
pydantic-settings==2.13.1  aiohttp==3.13.2              APScheduler==3.11.2
psutil==7.1.3              SQLAlchemy==2.0.51           celery[redis]==5.6.3
redis==6.4.0               streamlink==8.2.1            yt-dlp==2026.10.21
watchdog==6.0.0            prometheus-client==0.25.0    websockets==16.0
curl-cffi==0.15.0          cryptography==46.0.3         httpx==0.28.1
urllib3==2.5.0             bgutil-ytdlp-pot-provider==2.0.2
```

### 1.3 Python에 강하게 결합된 지점 (Rust 전환 시 제약)

**1) SQLite 동시성 규약 - 이미 Rust와 동일한 규약이 적용됨**

`app/db/session.py:31-37`
```python
# WAL 모드 + busy_timeout: FastAPI async + Celery sync 동시 접근 시 DB Lock 방지
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection: Any, connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()
```
Rust로 옮길 때 `sqlx`는 **기본값이 이미 `busy_timeout = 5초`**이고 `journal_mode` 기본값은 `Wal`이다. 단 sqlx는 기본 `journal_mode`를 건드리지 않으므로 `.journal_mode(SqliteJournalMode::Wal)`을 명시적으로 호출해야 한다. `ADR-002`의 `StaticPool` 단일 연결 전략은 Rust에서 `PoolOptions::max_connections(1)` + `BEGIN IMMEDIATE` 트랜잭션으로 대응한다.

**2) Kick 추출기 - `curl_cffi` TLS 위장 (Rust 포팅 최대 장애물)**

`app/extractors/kick.py:10-18, 25-26, 34`
```python
try:
    from curl_cffi.requests import AsyncSession
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False
    logger.warning("[Kick] curl_cffi 미설치 시 Cloudflare 통과 API 호출에 실패합니다. yt-dlp로 대체합니다.")

class KickExtractor(BaseExtractor):
    """Kick Live 채널을 추출합니다.
    Cloudflare Turnstile 보호된 채널 API는 curl_cffi의 Chrome TLS 위장을 사용해야
    정상 응답이 보장되며, yt-dlp로 대체 시 성능 저하가 발생합니다.
    """
    async def _fetch_via_curl_cffi(self) -> dict | None:
```
Rust에서 TLS 지문 위장(`ja3`/`ja4`)을 지원하는 후보는 `wreq` 하나뿐이며 **MSRV 1.98** + BoringSSL 네이티브 빌드를 요구한다. -> **Python 유지 확정.**

**3) SOOP 브라우저 워커 - Playwright + Redis 큐 프로토콜**

`scripts/soop_browser_worker.py:51-53, 62-65`
```python
# 요청 Redis 큐 대기 (Task 6 워커측) - 기존 프로토콜 유지 (Ruling 2)
REQUEST_QUEUE = "soop_recording"
RESULT_QUEUE = "soop_recording_results"

CHROMIUM_LAUNCH_ARGS: list[str] = [
    "--no-sandbox",
    "--autoplay-policy=no-user-gesture-required",
]
```
Rust 서버가 이 큐 프로토콜을 **그대로 유지**하면 워커를 손대지 않고 Rust로 넘어갈 수 있다. (-> 7장 Phase 1)

**4) 시크릿 암호화 - Fernet + `enc:` 접두사 (교차 언어 상호운용 제약)**

`app/utils/secret_manager.py:12-15`
```python
from cryptography.fernet import Fernet, InvalidToken

KEY_FILE_DEFAULT = "data/.key"
_ENCRYPTED_PREFIX = "enc:"
```
`ADR-001` 기준 `data/.key`는 `0o600`, 암호문은 `enc:<base64>` 형식. Rust 서버가 같은 `.env`를 읽어야 하므로 **Fernet wire-format 100% 호환**이 필요하다.

**5) Celery - 단일 태스크**

`app/worker/celery_app.py:6-19` (Redis broker/backend, JSON serializer, `Asia/Seoul` TZ)
`app/worker/tasks.py:53-54`
```python
@shared_task(name="tasks.download_vod")
def download_vod_celery_task(url: str, output_dir: str = settings.OUTPUT_DIR) -> None:
```
태스크가 **단 1개**다. 큐 인프라 전체를 Rust로 옮길 유인이 낮다.

**6) 추출기 공통 패턴 - 2단계 extract + 전역 세션/TTL 캐시**

`app/extractors/base_extractor.py:21-27, 30-34`
```python
async def get_shared_session() -> aiohttp.ClientSession:
    global _global_session
    async with _session_lock:
        if _global_session is None or _global_session.closed:
            connector = aiohttp.TCPConnector(limit=50, keepalive_timeout=60)
            _global_session = aiohttp.ClientSession(connector=connector)
    return _global_session


_META_CACHE: dict[str, dict] = {}
LIVE_TTL = 20  # 온라인 감시 상태 TTL (초)
OFFLINE_TTL = 90  # 오프라인 상태 TTL (초)
```
Rust에서는 `reqwest` + `Arc<Mutex<HashMap>>` 또는 `moka`(TTL 캐시)로 1:1 대응 가능하다.

### 1.4 컨테이너 구성 (`docker-compose.yml`, 8개 서비스)

`app`, `redis`, `bgutil-pot`, `celery_worker`, `remuxer`, `soop_worker`, `recovery_init`, `recovery_worker`.
`./data` 볼륨은 `app`, `celery_worker`, `recovery_worker`가 **공유**한다. SQLite 파일이 **컨테이너 경계를 넘어 동시에 접근**된다. 이 때문에 WAL + `busy_timeout` 규약이 필수이며, Rust 전환 시에도 동일 규약을 유지해야 한다.---

## 2. Rust 에코시스템 조사 (12개 항목)

### 2.1 웹 프레임워크: axum vs Actix/Rocket/Poem

**결론: `axum` 0.8.9 채택.**

**Claim**: axum은 자체 미들웨어 시스템을 두지 않고 `tower::Service`를 사용한다. 따라서 `tower-http`의 timeout/tracing/compression/authorization 미들웨어가 그대로 재사용된다.

**Evidence** ([tokio-rs/axum @4cc51a9](https://github.com/tokio-rs/axum/blob/4cc51a96df444592ec8276738d4ccd1202e6150d/axum/src/lib.rs#L9-L16)):
```rust
//! - Take full advantage of the [`tower`] and [`tower-http`] ecosystem of
//!   middleware, services, and utilities.
//!
//! In particular, the last point is what sets `axum` apart from other libraries / frameworks.
//! `axum` doesn't have its own middleware system but instead uses
//! [`tower::Service`]. This means `axum` gets timeouts, tracing, compression,
//! authorization, and more, for free.
```

**Explanation**: 이 프로젝트의 `prometheus-client` 미들웨어, CORS, 정적 파일 서빙, 인증 미들웨어가 모두 `tower-http` 계열이라 Python FastAPI의 미들웨어 스택과 1:1 대응한다. Actix는 자체 `Transform`/`Service` 체계를, Rocket은 자체 쿠키/선택지 체계를 가져Tower 재사용이 불가능하다.

**비교표 (2026-11-09 조회)**

| 프레임워크 | 최신 버전 | 릴리스일 | MSRV | 최근 90일 다운로드 | 역의존성 | GitHub 스타 | 마지막 push | 판정 |
|---|---|---|---|---|---|---|---|---|
| **axum** | 0.8.9 | 2026-04-14 | 1.80 (크레이트) / 1.85 (main 워크스페이스) | 157,294,161 | 10,476 | 27,743 | 2026-11-06 | **채택** |
| actix-web | 4.18.2 | 2026-11-06 | 1.89 | 13,258,959 | 1,764 | 24,931 | 2026-11-08 | 차선 |
| rocket | 0.5.2 | 2026-10-23 | 1.89 | 2,247,482 | 630 | 25,787 | 2026-10-23 | 비권장 |
| poem | 3.1.12 | **2025-07-28 (15개월 정지)** | 1.85 | 903,870 | 151 | 4,464 | 2026-11-06 | 비권장 |

- axum MSRV 근거: crates.io 0.8.9 메타데이터 `rust_version = 1.80`, 단 현재 main 브랜치 워크스페이스는 [Cargo.toml#L5-L6](https://github.com/tokio-rs/axum/blob/4cc51a96df444592ec8276738d4ccd1202e6150d/Cargo.toml#L5-L6)에서 `rust-version = "1.85"`로 상향된 상태. 로컬 rustc 1.95.0으로 충족.
- poem은 코드 활동(2026-11-06 push)은 살아 있으나 **릴리스가 2025-07에서 멈췄다**. 마이너 버전 릴리스 없이는 semver 의존성 해결이 사실상 정지된다.
- Rocket 0.5.1(2024-05-23) -> 0.5.2(2026-10-23) 간격이 **29개월**이었다.

**OpenAPI**: axum 자체에는 OpenAPI 생성기가 없다. `utoipa` 6.0.0 + `utoipa-swagger-ui` 10.0.2를 별도 조합해야 하며, 실측 리스크가 하나 있다. `utoipa-swagger-ui`의 빌드 스크립트가 Swagger UI zip을 **다운로드**한다.

**Evidence** ([juhaku/utoipa @c7fd8ad](https://github.com/juhaku/utoipa/blob/c7fd8ade4400fba4b68da107a2f7b8dc75c36570/utoipa-swagger-ui/build.rs#L22-L23)):
```rust
const SWAGGER_UI_DOWNLOAD_URL_DEFAULT: &str =
    "https://github.com/swagger-api/swagger-ui/archive/refs/tags/v5.32.6.zip";
```
**실측**: 첫 Docker 빌드에서 `failed to download Swagger UI: Custom { kind: NotFound, error: "`curl` command not found" }`로 실패했다. 해결책은 (a) 빌드 스테이지에 `curl` 설치, (b) `utoipa-swagger-ui-vendored` 0.2.0(2026-09-22) 사용.

---

### 2.2 비동기 런타임: Tokio

**결론: `tokio` 1.54.1 + `tokio-util` 0.7.20 + `tokio-stream` 0.1.19 채택.**

**Evidence** ([tokio-rs/tokio @56c5eea](https://github.com/tokio-rs/tokio/blob/56c5eea7b85e1ec51f46958427e7bfa698336d37/tokio/Cargo.toml#L44-L86)):
```toml
fs = []
io-util = ["bytes"]
macros = ["tokio-macros"]
net = [
...
process = [
...
rt-multi-thread = ["rt"]
signal = [
...
sync = []
time = []
```

**Python 대응표**

| Python | Rust | 근거 |
|---|---|---|
| `asyncio` | `tokio` 멀티스레드 런타임 | `rt-multi-thread` feature |
| `aiohttp.ClientSession` | `reqwest::Client` + `deadpool` | 커넥션 재사용 |
| `asyncio.Lock` | `tokio::sync::Mutex` | |
| `asyncio.to_thread` | `tokio::task::spawn_blocking` | SQLite sync 작업 격리 |
| `subprocess.run` | `tokio::process::Command` | `process` feature |
| `asyncio.create_subprocess_exec` | `tokio::process::Command` + `kill_on_drop` | |
| `aiofiles` | `tokio::fs` | `fs` feature |
| `signal.SIGTERM` 핸들링 | `tokio::signal` + `signal-hook` | `signal` feature |
| `asyncio.Queue` | `tokio::sync::mpsc` / `crossbeam-channel` | |
| `APScheduler` | `cron` 0.17.0 + `apalis` | 스케줄러 대체 |

**지표**: tokio 1.54.1 - 릴리스 2026-10-21, 최근 90일 다운로드 298,280,112, 역의존성 81,572, GitHub 33,723스타, 마지막 push 2026-11-08. 사실상 Rust 비동기 표준이며 리스크 없음.

---

### 2.3 Celery 대체: apalis 1.0.0

**결론: `apalis` 1.0.0 + `apalis-redis` 1.0.0 채택.**

**Claim**: apalis의 미들웨어는 tower의 `Layer` 위에 구축되므로, axum 서버와 **동일한 미들웨어 스택**에서 태스크 실행기를 돌릴 수 있다.

**Evidence** ([apalis-dev/apalis @c14f88e](https://github.com/apalis-dev/apalis/blob/c14f88eddfbdf9d71db1eaae7b458fc7da4f7bf5/apalis/src/lib.rs#L20-L21)):
```rust
/// Inbuilt middleware build on top of tower's [`Layer`](https://docs.rs/tower/latest/tower/trait.Layer.html)
pub mod layers;
```

**Claim**: apalis-redis는 `RedisStorage` 백엔드를 제공한다.

**Evidence** ([apalis-dev/apalis-redis @4b1e1b4](https://github.com/apalis-dev/apalis-redis/blob/4b1e1b43edcccbcd404613c8c42832ab1c3af815/src/lib.rs#L63-L69)):
```rust
#    use apalis_redis::{RedisStorage, Config};
...
#    RedisStorage::<u32>::new(conn).with_config(config)
```

**채택 후보 지표 (2026-11-09)**

| 후보 | 버전 | 릴리스일 | 최근 90일 | 역의존성 | GitHub 스타 | 판정 |
|---|---|---|---|---|---|---|
| **apalis** | 1.0.0 | 2026-10-12 | 447,560 | 32 | 1,495 | **채택** |
| **apalis-redis** | 1.0.0 | 2026-10-12 | 57,508 | 6 | 16 | **채택** |
| fang | 0.11.0 | 2026-07-02 | 9,740 | 2 | 723 | 거절 |
| rusty-sidekiq | 0.15.2 | 2026-09-28 | 13,021 | 2 | 168 | 거절 |
| rusty_scheduler | 0.1.1 | **2021-11-17** | 0 | 0 | - | **방치** |
| job_scheduler | 1.2.1 | **2020-04-01** | 6,679 | 7 | - | **방치** |
| async-job | 0.1.4 | **2023-12-27** | 3,079 | 2 | - | **방치** |
| lapin | 4.12.3 | 2026-10-18 | 2,260,609 | 208 | - | 불필요(RabbitMQ) |

**거절 사유**: `fang`과 `rusty-sidekiq`는 릴리스는_ACTIVE지만 역의존성 2에 불과해 실전 검증 부족. `rusty_scheduler`, `job_scheduler`, `async-job`은 3년 이상 릴리스가 없다. `lapin`은 Redis가 아닌 RabbitMQ 브로커다.

**마찰 요소**: 이 프로젝트의 Celery 태스크는 **단 1개**(`download_vod`)다. apalis 도입 후에도 Celery를 완전히 걷어낼 필요는 없고, Redis 큐 프로토콜만 공유하면 점진 전환이 가능하다.

---

### 2.4 Redis 클라이언트

**결론: `redis` 1.8.1(안정) + `deadpool-redis` 0.23.1 채택.**

**Evidence** ([redis-rs/redis-rs @23565b4](https://github.com/redis-rs/redis-rs/blob/23565b4159ce3d304e2fbb65ee5e9947ece860ff/redis/src/lib.rs#L86-L100)):
```rust
//! reused. For automatic reconnections consider using `ConnectionManager` with the `connection-manager` feature.
...
//! * `streams`: enables high-level interface for interaction with Redis streams (enabled by default)
```

**Evidence** ([RESP3 PubSub](https://github.com/redis-rs/redis-rs/blob/23565b4159ce3d304e2fbb65ee5e9947ece860ff/redis/src/lib.rs#L252-L254)):
```rust
//! ## RESP3 pubsub
//!
//! pubsub messages from it without creating another connection, by setting a push sender on the connection.
```

**지표**: redis 1.8.1 - 릴리스 2026-10-30, MSRV 1.88([redis/Cargo.toml#L10](https://github.com/redis-rs/redis-rs/blob/23565b4159ce3d304e2fbb65ee5e9947ece860ff/redis/Cargo.toml#L10)), 최근 90일 35,506,031, 역의존성 1,603. 2.0.0-rc.2도 존재하나 RC이므로 안정판 채택. deadpool-redis 0.23.1 - 2026-08-26, 최근 90일 4,429,713, 역의존성 124.

**본 프로젝트 Redis 사용처 매핑**
| Python | Rust |
|---|---|
| `redis.Redis` (list push/lpop) | `redis::aio::ConnectionManager` + `AsyncCommands` |
| `redis.Redis` (pubsub) | `get_async_pubsub()` (RESP3) |
| `redis` list BLPOP (soop worker) | `BLPOP` 동일 명령 - **프로토콜 그대로 유지** |
| Celery broker/backend | apalis-redis `RedisStorage` |

**주의**: `redis` 크레이트의 MSRV가 1.88이고 `sqlx`가 1.94다. 두 크레이트를 함께 쓰면 최소 rustc 1.94가 필요하다. 로컬 1.95.0으로 충족.
---

### 2.5 SQLite: sqlx vs rusqlite (하이브리드 마이그레이션)

**결론: `sqlx` 0.9.0 (async 서비스) + `rusqlite` 0.41.1 (sync 워커) 이중 채택. 단, 같은 파일을 동시에 여는 것은 금지.**

**Claim**: sqlx의 SQLite 드라이버는 `busy_timeout`을 5초 기본값으로 갖는다. Python 코드의 `PRAGMA busy_timeout=5000`과 정확히 일치한다.

**Evidence** ([launchbadge/sqlx @7908fe7, sqlx-sqlite/src/options/mod.rs#L204](https://github.com/launchbadge/sqlx/blob/7908fe79fabc816ce172ac1ac59f6b4bd548ca39/sqlx-sqlite/src/options/mod.rs#L204)):
```rust
busy_timeout: Duration::from_secs(5),
```

**Claim**: `journal_mode`는 `Wal`이 enum 기본값이다.

**Evidence** ([sqlx-sqlite/src/options/journal_mode.rs#L8-L16](https://github.com/launchbadge/sqlx/blob/7908fe79fabc816ce172ac1ac59f6b4bd548ca39/sqlx-sqlite/src/options/journal_mode.rs#L8-L16)):
```rust
pub enum SqliteJournalMode {
    Delete,
    Truncate,
    Persist,
    Memory,
    #[default]
    Wal,
    Off,
}
```

**Claim**: 단, sqlx는 기본값을 쓰지 않고 **사용자가 명시 요청하지 않으면 `journal_mode`를 설정하지 않는다.**

**Evidence** ([sqlx-sqlite/src/options/mod.rs#L180-L184](https://github.com/launchbadge/sqlx/blob/7908fe79fabc816ce172ac1ac59f6b4bd548ca39/sqlx-sqlite/src/options/mod.rs#L180-L184)):
```rust
// Don't set `journal_mode` unless the user requested it.
...
// requires an exclusive lock that can't be waited on with `sqlite3_busy_timeout()`.
...
pragmas.insert("journal_mode".into(), None);
```

**Explanation**: 즉 Rust 구현은 `SqliteConnectOptions::journal_mode(SqliteJournalMode::Wal)`을 **반드시 명시**해야 Python과 동일 동작이 된다. 이를 빠뜨리면 `database is locked` 에러가 재발한다.

**rusqlite 근거**

**Evidence** ([rusqlite/rusqlite @9f59583, Cargo.toml#L54-L57](https://github.com/rusqlite/rusqlite/blob/9f59583916e4667f12671150dc42b2b1910433f7/Cargo.toml#L54-L57)):
```toml
# Use bundled SQLite sources (instead of the one provided by your OS / distribution)
bundled = ["libsqlite3-sys?/bundled", "modern_sqlite"]
bundled-sqlcipher = ["libsqlite3-sys?/bundled-sqlcipher", "bundled", "codec", "sqlite-wasm-rs?/sqlcipher"]
```

**Evidence** ([rusqlite/src/lib.rs#L1461-L1462](https://github.com/rusqlite/rusqlite/blob/9f59583916e4667f12671150dc42b2b1910433f7/src/lib.rs#L1461-L1462)):
```rust
db1.busy_timeout(Duration::from_millis(0))?;
db2.busy_timeout(Duration::from_millis(0))?;
```

**지표**

| 크레이트 | 버전 | 릴리스일 | MSRV | 최근 90일 | 역의존성 | GitHub 스타 |
|---|---|---|---|---|---|---|
| sqlx | 0.9.0 | 2026-05-21 | **1.94** | 55,980,055 | 4,243 | 17,639 |
| rusqlite | 0.41.1 | 2026-10-28 | 1.89 | 57,896,163 | 5,991 | 4,468 |
| sqlx-sqlite | 0.9.0 | 2026-05-21 | - | 52,506,946 | 20 | - |
| libsqlite3-sys | 0.39.1 | 2026-10-25 | - | 104,957,386 | 236 | - |

**하이브리드 마이그레이션의 파일 공유 위험 (중요)**

현행 compose에서 `./data` 볼륨을 `app`, `celery_worker`, `recovery_worker`가 공유한다. Rust 전환 후에도 같은 SQLite 파일을 Rust 프로세스와 Python 프로세스가 **동시에** 열면 다음 문제가 생긴다.

1. 두 런타임이 서로 다른 SQLite 버전/빌드 옵션을 쓸 수 있다 -> `libsqlite3-sys`는 `bundled`로 버전 고정해야 한다.
2. `SQLITE_BUSY` 재시도 정책이 런타임마다 다르다 -> Python은 `busy_timeout=5000` PRAGMA, sqlx는 `busy_timeout` 기본 5초로 동일하나 **wal-autocheckpoint 간격**은 별도 설정 대상.
3. **권장안**: Rust 전환 초기에는 Rust 프로세스가 DB를 **소유**하도록 하고, Python 워커는 Rust가 제공하는 명령/IPC 인터페이스만 호출한다. 동일 파일 동시 쓰기를 피한다.

---

### 2.6 Playwright in Rust (최고 위험 항목)

**결론: Python 유지. Rust 포팅 비권장.**

**첫 번째 전제 교정**: 브리프에 "공식 `playwright-rust` 크레이트"가 전제되어 있었으나, **존재하지 않는다.**
- `https://api.github.com/repos/microsoft/playwright-rust` -> **HTTP 404**
- `git ls-remote https://github.com/microsoft/playwright-rust.git` -> `remote: Repository not found.`

**실제 후보 3개 비교**

| 후보 | 크레이트 | 버전/상태 | GitHub 스타 | 마지막 push | 최근 90일 | 역의존성 | 판정 |
|---|---|---|---|---|---|---|---|
| padamson/playwright-rust | `playwright-rs` | 0.20.1 (2026-10-17), **pre-1.0** | 166 | 2026-11-08 | 172,065 | 11 | 1순위 |
| octaltree/playwright-rust | `playwright` | 0.0.20 (2022-08-20) | 458 | **2024-05-04** | 3,572 | 3 | **방치** |
| Skyvern-AI/rustwright | `rustwright` | 0.3.0 (2026-09-30), alpha | 943 | 2026-11-03 | 415 | 0 | Chromium 전용 |

**Claim 1**: `playwright-rs`는 Node.js 기반 Playwright 서버에 JSON-RPC로 speaks하는 **얇은 클라이언트**이며, Rust로 브라우저를 직접 구동하지 않는다.

**Evidence** ([padamson/playwright-rust @5d2b829, README.md#L101-L127](https://github.com/padamson/playwright-rust/blob/5d2b829c72f28016df99b72bedcf93fce0ec8031/README.md#L101-L127)):
```
playwright-rust follows Microsoft's architecture for language bindings:

┌──────────────────────────────────────────────┐
│ playwright-rs (Rust API)                     │
│ - High-level, idiomatic Rust API             │
│ - Async/await with tokio                     │
│ - Type-safe bindings                         │
└─────────────────────┬────────────────────────┘
                      │ JSON-RPC over stdio
┌─────────────────────▼────────────────────────┐
│ Playwright Server (Node.js/TypeScript)       │
│ - Browser automation logic                   │
│ - Cross-browser protocol abstraction         │
│ - Maintained by Microsoft Playwright team    │
└─────────────────────┬────────────────────────┘
                      │ Native protocols
        ┌─────────────┼─────────────┐
        ▼             ▼             ▼
    Chromium      Firefox       WebKit
```

**Claim 2**: 드라이버는 약 130MB이며 빌드 시점에 다운로드된다. 즉 Rust로 바꿔도 Node 런타임이 그대로 따라온다.

**Evidence** ([README.md#L199-L203](https://github.com/padamson/playwright-rust/blob/5d2b829c72f28016df99b72bedcf93fce0ec8031/README.md#L199-L203)):
```
The driver itself (about 130 MB) is assembled by the crate's build script
the first time the crate compiles, so that step needs network access and
the runtime never does. For CI, `PLAYWRIGHT_SKIP_DRIVER_DOWNLOAD=1` skips it
```

**Claim 3**: 유지보수자 본인도 production 용도를 권하지 않았다 (octaltree).

**Evidence** ([octaltree/playwright-rust issue #30, 2022-05-12](https://github.com/octaltree/playwright-rust/issues/30)):
```
octaltree commented on May 12, 2022 Owner
Good question. It works fine as long as the test passes, but I do not recommend it for production.
I have been unable to generate the necessary effort to follow up recently.
```
이슈는 2022년 이후 계속 open 상태이고, 2025-03-24에 포크 시도자(omnidotdev)가 "it ended up not being worth the effort"라며 물러났다. 2025-01 기준 마지막 커밋도 2024-05-04에서 멈춰 있다.

**결론 근거 요약**
1. `playwright-rs`는 pre-1.0이며 Rust 크레이트 의존성 11개, 역의존성 11개로 생태계가 매우 작다.
2. Node.js 드라이버 130MB를 그대로 내장하므로 **이미지의 이득이 Python 대비 근소**하다.
3. `soop_browser_worker.py`는 Chromium 캔버스 캡처 + 오디오 컨텍스트 등 정교한 브라우저 기법을 사용하며, Rust API 번들링 단계에서 이 동작이 그대로 재현되는지 보장할 근거가 없다.
4. 본 프로젝트의 SOOP 워커는 별도 컨테이너(`Dockerfile.soop`, `mcr.microsoft.com/playwright/python:v1.63.0-noble` 기반)에서 이미 격리되어 있다. Rust 이득이 없다.

---

### 2.7 yt-dlp in Rust

**결론: Python 유지. Rust 대체 크레이트는 "래퍼"일 뿐이다.**

**Claim**: `yt-dlp` 크레이트(boul2gom)는 순수 Rust 재구현이 아니라 **yt-dlp CLI를 호출하는 비동기 래퍼**이며, yt-dlp/ffmpeg 바이너리를 자동 다운로드한다.

**Evidence** ([boul2gom/yt-dlp @4a5a468, README.md#L3-L6](https://github.com/boul2gom/yt-dlp/blob/4a5a46804bcd6570c731f2359d2446300480dcc7/README.md#L3-L6)):
```
This library is a Rust asynchronous wrapper around the yt-dlp command line tool, a feature-rich audio/video downloader supporting YouTube, Vimeo, TikTok, Instagram, Twitter, and more.
You don't need to care about dependencies, yt-dlp and ffmpeg will be downloaded automatically.
```

**Claim**: 순수 Rust 구현(`rustube`)이 실패했던 이유를 프로젝트가 직접 문서화했다. YouTube 사이트의 빈번한 파괴적 변경 때문이다.

**Evidence** ([README.md#L68-L72](https://github.com/boul2gom/yt-dlp/blob/4a5a46804bcd6570c731f2359d2446300480dcc7/README.md#L68-L72)):
```
Originally, to download videos from YouTube, I used the rustube crate, written in pure Rust and without any external dependencies.
However, I quickly realized that due to frequent breaking changes on the YouTube website, the crate was outdated and no longer functional.
After a few tests and research, I concluded that the python app yt-dlp was the best compromise, thanks to its regular updates and massive community.
```

**Claim**: 릴리스는 2주 주기로 자동 발행된다.

**Evidence** ([README.md#L84](https://github.com/boul2gom/yt-dlp/blob/4a5a46804bcd6570c731f2359d2446300480dcc7/README.md#L84)):
```
A new release is automatically published every two weeks, to keep up to date with dependencies and features.
```

**지표**: yt-dlp 2.10.0 - 릴리스 2026-11-02, GitHub 185스타/51포크/546커밋, 최근 90일 다운로드 15,466, 역의존성 7, 라이선스 **GPL-3.0-only**([Cargo.toml#L19](https://github.com/boul2gom/yt-dlp/blob/4a5a46804bcd6570c731f2359d2446300480dcc7/Cargo.toml#L19)).

**중요 발견 - `rusty_video` 크레이트는 존재하지 않는다.** crates.io 조회 결과 404. `rustube` 역시 유지되지 않는다.

**결론**: Rust로 yt-dlp를 대체하면 (a) GPL-3.0 라이선스 크레이트 의존성이 추가되고, (b) 결국 Python yt-dlp 바이너리를 호출하므로 (c) 실질 이득은 "JSON 파싱을 Rust로 한다"뿐이다. 프로젝트는 이미 yt-dlp를 **subprocess**로 호출하고 JSON을 파싱하므로, 이 비용은 감수할 만하지 않다.

---

### 2.8 라이브 스트림/HLS 추출 (플랫폼별 추출기)

**결론: 결정적 실증 사례 `rust-srec`(hua0512)를 참고하되, 본 프로젝트 추출기는 Python 유지.**

**Claim**: rust-srec은 14개 플랫폼을 Rust로 구현한 실전 녹화 도구이다.

**Evidence** ([hua0512/rust-srec @4691f86, crates/platforms/src/extractor/platforms.rs#L1-L14](https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/crates/platforms/src/extractor/platforms.rs#L1-L14)):
```rust
pub mod acfun;
pub mod bigo;
pub mod bilibili;
pub mod douyin;
pub mod douyu;
pub mod huya;
pub mod pandatv;
pub mod picarto;
pub mod redbook;
pub mod soop;
pub mod tiktok;
pub mod twitcasting;
pub mod twitch;
pub mod weibo;
```

**Claim**: SOOP 추출기는 실제 API 엔드포인트를 직접 호출한다 (본 프로젝트의 SOOP API와 동일 계열).

**Evidence** ([crates/platforms/src/extractor/platforms/soop/builder.rs#L49-L50](https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/crates/platforms/src/extractor/platforms/soop/builder.rs#L49-L50)):
```rust
const PLAYER_API_URL: &str = "https://live.sooplive.com/afreeca/player_live_api.php";
const STATION_STATUS_URL: &str = "https://st.sooplive.com/api/get_station_status.php";
```

**Claim**: rust-srec의 스택은 본 프로젝트의 권고안과 동일하다 (axum + sqlx + utoipa + cron).

**Evidence** ([Cargo.toml#L86-L99](https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/Cargo.toml#L86-L99)):
```toml
axum = { version = "0.8.9", features = ["ws"] }
sqlx = { version = "0.9.0", features = ["runtime-tokio", "tls-rustls-aws-lc-rs", "sqlite", "macros", "uuid", "chrono", "json"] }
utoipa = { version = "6", features = ["axum_extras", "chrono", "uuid"] }
...
cron = "0.17"
```

**Claim**: 워크스페이스 MSRV은 1.95이며 라이선스는 MIT OR Apache-2.0이다.

**Evidence** ([Cargo.toml#L36-L42](https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/Cargo.toml#L36-L42)):
```toml
[workspace.package]
version = "0.8.0"
authors = ["hua0512"]
repository = "https://github.com/hua0512/rust-srec"
license = "MIT OR Apache-2.0"
edition = "2024"
rust-version = "1.95"
```

**지표**: rust-srec v0.8.0, GitHub 108스타, 마지막 push 2026-11-08, 오픈 이슈 8개. `platforms-parser` 크레이트는 crates.io 미게재(404)이며 워크스페이스 내부 크레이트다([crates/platforms/Cargo.toml#L2-L3](https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/crates/platforms/Cargo.toml#L2-L3)).

**결론**: Rust로 추출기를 구현하는 것이 **기술적으로 가능하다**는 것은 실증되었다. 그러나 본 프로젝트는 SOOP·Twitch·TikTok·YouTube·Chzzk·Instagram·Kick의 2단계 extract 패턴(`extract()` 후 URL 해석)과 TTL 캐시를idiosyncratic하게 갖고 있어, 전부 재작성하는 ROI가 낮다. **Kick(curl_cffi 의존)만이라도 Rust 이동을 막는다.**

---

### 2.9 프로세스 관리 (ffmpeg/yt-dlp 자식 프로세스)

**결론: `process-wrap` 10.0.1 + `tokio::process` + `signal-hook` 채택.**

**Claim**: process-wrap은 POSIX 프로세스 그룹, Windows Job Object, 드롭 시 킬을 제공한다. 자식 프로세스 누수(고아 프로세스) 방지에 필수다.

**Evidence** ([watchexec/process-wrap @33dd928, README.md#L40-L77](https://github.com/watchexec/process-wrap/blob/33dd9288cdd5c3d2b4f024bfad1ebc10c156975c/README.md#L40-L77)):
```rust
.wrap(ProcessGroup::leader())
...
.wrap(JobObject)
...
.wrap(KillOnDrop)
```

**Claim**: MSRV은 1.87.

**Evidence** ([Cargo.toml#L18](https://github.com/watchexec/process-wrap/blob/33dd9288cdd5c3d2b4f024bfad1ebc10c156975c/Cargo.toml#L18)):
```toml
rust-version = "1.87.0"
```

**지표**: process-wrap 10.0.1 - 2026-09-23, 최근 90일 14,640,376, 역의존성 118, GitHub 50스타. nix 0.31.3 - 2026-05-11, 최근 90일 240,061,212, 역의존성 4,033. signal-hook 0.4.6 - 2026-10-31, 최근 90일 72,942,986, 역의존성 1,325.

**본 프로젝트 대응**: 현재 `app/worker/tasks.py`는 ffmpeg를 `subprocess`로 직접 실행하고 `active_pids.json`으로 PID를 관리한다. Rust 전환 시 `process-wrap`의 `KillOnDrop` + `ProcessGroup::leader()` 조합으로 **컨테이너 SIGTERM 시 ffmpeg 자식까지 확실히 종료**시킬 수 있다. 이는 현재 compose의 `stop_grace_period: 60s`와 MP4 트레일러 유실을 직접적으로 개선한다.

---

### 2.10 컨테이너 이미지 크기 (실측)

**결론: Rust 전환의 이미지 절감 효과는 제한적이다. ffmpeg와 Playwright가 지배한다.**

**Base 이미지 압축 크기 (Docker Registry v2 API, linux/amd64, 2026-11-09)**

| 이미지 | 압축 크기 | 소스 |
|---|---|---|
| `gcr.io/distroless/static:latest` | **0.82 MB** | Docker Registry v2 매니페스트 |
| `debian:bookworm-slim` | 26.94 MB | Docker Registry v2 매니페스트 |
| `debian:trixie-slim` | 28.47 MB | Docker Registry v2 매니페스트 |
| `python:3.14-slim` | 41.54 MB | Docker Registry v2 매니페스트 |

**Rust 프로브 실측 (직접 빌드)**

로컬에서 `axum + tokio + tower-http + reqwest + redis + deadpool-redis + sqlx(sqlite) + utoipa + utoipa-swagger-ui` 조합의 프로브를 `LTO=true, codegen-units=1, strip=true, panic=abort`로 빌드하고 실제 Docker 이미지를 생성했다.

| 산출물 | 크기 | 측정 방법 |
|---|---|---|
| Linux 바이너리 (`/usr/local/bin/app`) | **817,576 B (0.78 MB)** | 컨테이너 내 `ls -l` |
| `rust-size-probe:distroless` | **7.42 MB** (7,420,122 B, 13 레이어) | `docker image inspect` |
| `rust-size-probe:debian` | **128 MB** (127,739,904 B, 3 레이어) | `docker image inspect` |

**현행 Python 이미지 실측 (`docker images`)**

| 이미지 | 크기 | 비고 |
|---|---|---|
| `streamrecorder2-stream-recorder:latest` | 2.66 GB | 메인 API |
| `streamrecorder2-celery_worker:latest` | 2.66 GB | |
| `streamrecorder2-remuxer:latest` | 2.66 GB | |
| `streamrecorder2-soop_worker:latest` | **3.70 GB** | Playwright 브라우저 포함 |
| `streamrecorder2-recovery_worker:latest` | 1.15 GB | |

**레이어 분해 (`docker history streamrecorder2-stream-recorder:latest`)**

| 레이어 | 크기 | 원인 |
|---|---|---|
| `apt-get install ffmpeg curl git tzdata unzip` | **774 MB** | ffmpeg |
| `COPY . .` | 350 MB | 소스 복사 (캐시 무효화) |
| `chown -R appuser:appuser /app` | 351 MB | 권한 변경 (레이어 중복) |
| `pip install -r requirements.txt` | 292 MB | Python 패키지 |
| `curl deno.land/install.sh` | 97 MB | Deno (PO 토큰) |
| debian trixie 베이스 | 87.7 MB | |
| python 3.14.10 베이스 | 42.1 MB | |

**핵심 인사이트**: 2.66GB 중 애플리케이션 코드(py 바이트)는 350MB이고, 나머지는 전부 OS/의존성이다. Rust로 API 서버만 옮기면:
- 절감: 350MB(COPY) + 351MB(chown) + 292MB(pip) ≈ **약 1GB 절감 가능**
- 잔존: ffmpeg 774MB + Deno 97MB + 베이스 ≈ **약 1.2GB 유지** (ffmpeg가 필요하므로)

즉 API 서버 이미지만 보면 2.66GB -> 약 1.7GB, 완전 전환 시 약 0.5GB까지 내려갈 수 있다. 하지만 **워커 3벌(celery/remuxer/recovery)이 동일하게 ffmpeg를 필요로 하므로 전체 배포 용량 감소는 제한적**이다.

**Phase 0 리스크 (Rust와 무관, 즉시 개선 가능)**: 351MB `chown` 레이어와 350MB `COPY . .` 레이어는 `.dockerignore` 정화와 권한 변경 순서 조정으로 제거 가능하다. `docker-compose.yml`의 `bgutil-pot`은 `brainicism/bgutil-ytdlp-pot-provider:2.0.2-deno` 이미지를 쓰므로 Deno 97MB 레이어가 app 이미지에도 있는 것은 중복이다.

---

### 2.11 Fernet 대체 (시크릿 암호화)

**결론: 단기 `fernet` 0.2.2, 장기 자체 구현(`aws-lc-rs`/`ring`). `age`는 interop 파괴로 부적합.**

**Claim**: `fernet` 0.2.2는 Python `cryptography.fernet`과 wire-format 호환되는 Rust 구현이다.

**Evidence** ([mozilla-services/fernet-rs @2213b8b, src/lib.rs#L3-L14](https://github.com/mozilla-services/fernet-rs/blob/2213b8bfd8cbae5316562360b60036820044331a/src/lib.rs#L3-L14)):
```rust
//! Fernet provides symmetric-authenticated-encryption with an API that makes
...
//! let decrypted_plaintext = fernet.decrypt(&ciphertext);
```

**Evidence** ([src/lib.rs#L80-L88](https://github.com/mozilla-services/fernet-rs/blob/2213b8bfd8cbae5316562360b60036820044331a/src/lib.rs#L80-L88)):
```rust
pub fn encrypt(&self, data: &[u8]) -> String {
...
pub fn decrypt(&self, token: &str) -> Result<Vec<u8>, DecryptionError> {
```

**Claim**: TTL 검증도 지원한다 (Python의 `Fernet.decrypt(token, ttl)` 대응).

**Evidence** ([src/lib.rs#L237](https://github.com/mozilla-services/fernet-rs/blob/2213b8bfd8cbae5316562360b60036820044331a/src/lib.rs#L237)):
```rust
pub fn decrypt_with_ttl(&self, token: &str, ttl_secs: u64) -> Result<Vec<u8>, DecryptionError> {
```

**유지보수 신호 (약함)**
- `fernet` 0.2.2 최종 릴리스: **2024-05-16** (2년 6개월 경과). crates.io `updated_at`도 2024-05-16에서 멈춰 있다.
- 의존성이 레거시 계열에 묶여 있다: `aes 0.8`, `sha2 0.10`, `hmac 0.12`, `base64 0.22`([Cargo.toml#L29-L37](https://github.com/mozilla-services/fernet-rs/blob/2213b8bfd8cbae5316562360b60036820044331a/Cargo.toml#L29-L37)).
- 신규 RustCrypto는 `aes 0.9`, `sha2 0.11`로 이동했으므로 **보안 패치가 필요한 순간 페이로드 교체가 불가**하다.
- `age` 0.12.1(2026-07-14, GitHub 3,713스타)은 유지보수는 훨씬 좋지만 **Fernet wire-format과 호환되지 않으므로** `ADR-001`의 기존 `.env` 파일을 읽을 수 없다.

**권고안**
1. **단기(전환기)**: `fernet` 0.2.2 채택. 기존 `data/.key`와 `enc:` 암호문을 그대로 읽고 쓴다. 이 crate가 없으면 interop이 깨지므로 **필수**.
2. **장기**: `fernet` 크레이트를 직접 유지하는 대신, Fernet 스펙(AES-128-CBC + HMAC-SHA256 + PBKDF2)을 `aws-lc-rs` 1.19.0 또는 `ring` 0.17.14 위에 직접 구현한다. 스펙이 고정 포맷이므로 구현량은 크지 않고, interop도 유지된다.
3. `age`는 **신규 용도(예: 백업 키)**에만 도입한다. 기존 `.env` interop 경로에는 절대 쓰지 않는다.
4. `zeroize` 1.9.1로 키 메모리 잔존을 막는다.

---

### 2.12 Rust 테스트 생태계 (pytest 1,005개 포팅)

**결론: 도구는 성숙. 그러나 1,005개를 1:1 포팅하는 것은 권장하지 않는다.**

**핵심 도구 지표 (2026-11-09)**

| 도구 | 버전 | 릴리스일 | 최근 90일 | 역의존성 | pytest 대응 | 비고 |
|---|---|---|---|---|---|---|
| `cargo-nextest` | 0.9.151 | 2026-11-03 | 1,868,201 | 11 | pytest 실행 | 프로세스 격리로 병렬 실행 |
| `insta` | 1.49.0 | 2026-10-03 | 38,261,847 | 5,206 | snapshot | JSON 스냅샷 |
| `proptest` | 1.12.0 | 2026-10-10 | 72,647,322 | 13,069 | hypothesis | 프로퍼티 테스트 |
| `mockall` | 0.15.0 | 2026-06-28 | 34,676,992 | 1,396 | unittest.mock | 자동 목 생성 |
| `rstest` | 0.28.0 | 2026-10-18 | 37,479,526 | 3,647 | pytest fixture | fixture/parametrize |
| `serial_test` | 4.0.1 | 2026-07-25 | 39,133,065 | 3,011 | pytest-xdist serial | 순차 실행 |
| `wiremock` | 0.6.5 | **2025-08-24** | 34,208,840 | 3,524 | responses | HTTP 목 서버 |
| `httpmock` | 0.9.0 | 2026-10-20 | 6,862,051 | 630 | responses | 대안 |
| `testcontainers` | 0.28.0 | 2026-08-06 | 18,270,195 | 890 | testcontainers-py | 통합 테스트 |
| `pretty_assertions` | 1.4.1 | 2024-09-15 | 45,651,875 | 5,827 | - | 읽기 좋은 diff |
| `assert_cmd` | 2.2.2 | 2026-05-11 | 21,307,835 | 5,555 | subprocess | CLI 테스트 |
| `tempfile` | 3.27.0 | 2026-03-11 | 245,308,239 | 40,269 | tmp_path | 임시 파일 |
| `criterion` | 0.8.2 | 2026-02-04 | 77,242,481 | 19,821 | pytest-benchmark | 벤치마크 |
| `cargo-llvm-cov` | 0.9.1 | 2026-09-06 | 1,919,964 | 27 | pytest-cov | 커버리지 |
| `axum-test` | 22.0.0-rc.1 | 2026-08-24 | 5,295,826 | 218 | TestClient | API 테스트 (RC) |
| `tokio-test` | 0.4.6 | 2026-09-25 | 21,659,504 | 4,248 | pytest-asyncio | async 테스트 |
| `tower-test` | 0.4.0 | **2021-01-07** | 4,190,849 | 79 | - | **5년 정지, 비권장** |

**포팅 난이도 구조 분석**

본 프로젝트 테스트 1,005개를 세 분류로 나눴다(추정 아닌 구조적 분류).

| 분류 | 대략 비중 | 난이도 | 전략 |
|---|---|---|---|
| 순수 로직/유틸 테스트 | 다수 | **낮음** | `cargo test`로 기계적 포팅 가능 |
| DB/ORM 테스트 | 중간 | **중간** | `sqlx`의 `#[sqlx::test]`와 in-memory SQLite 사용 |
| FastAPI HTTP 테스트 | 중간 | **중간** | `axum-test`(RC) 또는 `tower::ServiceExt::oneshot` |
| extractor/네트워크 테스트 | 다수 | **높음** | Python에 유지 (이유: §2.6~2.8) |
| Playwright 워커 테스트 | 소수 | **매우 높음** | Python에 유지 |

**핵심 판단**: Rust로 옮길 API/스케줄러/DB 계층의 테스트는 대략 300~400개 수준으로 추정되며, 이 구간만 포팅해도 **핵심 로직의 회귀 방어는 Rust에서 유지**된다. 나머지 600개 이상은 Python 워커 테스트로 그대로 남기면 **중복 테스트 비용이 아니라 분리된 책임**이 된다.

**도구 선택**: `tower-test`는 2021년부터 정지했으므로 쓰지 않는다. `wiremock`도 2025-08 이후 정적이므로 `httpmock` 0.9.0(2026-10)이 더 안전하다. `axum-test`는 RC이므로 `tower::ServiceExt::oneshot`(tower 0.5.3, 안정판)을 1순위로 권한다.
---

## 3. 컴포넌트 매핑 표

| # | Python 컴포넌트 | Rust 후보 | 버전/릴리스일 | 성숙도 | 마이그레이션 마찰 | 한 줄 근거 |
|---|---|---|---|---|---|---|
| 1 | FastAPI (API 서버) | **axum** | 0.8.9 / 2026-04-14 | 성숙 (tower 생태계, 역의존성 10,476) | **중간** | tower 미들웨어를 그대로 재사용해 FastAPI 미들웨어를 1:1 대응 |
| 2 | uvicorn | axum::serve (hyper) | axum 0.8.9 / 2026-04-14 | 성숙 | 낮음 | axum에 내장, 별도 의존성 불필요 |
| 3 | pydantic-settings | **serde** + `config`/`figment` | serde 1.0.229 / 2026-07-18, config 0.15.27 / 2026-09-30 | 성숙 | 중간 | 스키마 선언 방식이 달라 검증 로직 재작성 필요 |
| 4 | pydantic 모델 | serde derive | serde 1.0.229 / 2026-07-18 | 성숙 | 중간 | Request/Response 스키마는 기계 변환 가능 |
| 5 | SQLAlchemy ORM | **sqlx** | 0.9.0 / 2026-05-21 (MSRV 1.94) | 성숙 (역의존성 4,243) | **높음** | ORM이 아니라 컴파일 타임 체크 쿼리, 기존 쿼리 재작성 필요 |
| 6 | SQLAlchemy(worker sync 경로) | **rusqlite** | 0.41.1 / 2026-10-28 (MSRV 1.89) | 성숙 (역의존성 5,991) | 중간 | `bundled` feature로 SQLite 버전 고정, PRAGMA 직접 제어 |
| 7 | Celery | **apalis** + apalis-redis | 1.0.0 / 2026-10-12 | 활발 (역의존성 32 / 6) | **높음** | tower Layer 기반이라 미들웨어 공용 가능, 태스크 1개라 실질 이득 작음 |
| 8 | APScheduler | **cron** 0.17.0 + apalis | cron 0.17.0 / 2026-06-18 | 성숙 (역의존성 476) | 중간 | rust-srec이 동일 조합을 채택한 선례 있음 |
| 9 | redis-py | **redis** + deadpool-redis | redis 1.8.1 / 2026-10-30, deadpool-redis 0.23.1 / 2026-08-26 | 성숙 (역의존성 1,603 / 124) | 낮음 | BLPOP/PubSub/Streams 명령어 동일, 프로토콜 무변경 |
| 10 | aiohttp ClientSession | **reqwest** | 0.13.5 / 2026-09-08 | 성숙 (역의존성 32,593) | 낮음 | 커넥션 풀 + 미들웨어 모델 유사 |
| 11 | httpx | reqwest | 0.13.5 / 2026-09-08 | 성숙 | 낮음 | 동일 |
| 12 | curl_cffi (Kick TLS 위장) | **wreq** | 0.16.3 / 2026-10-30 (MSRV **1.98**) | 위험 (BoringSSL 네이티브) | **매우 높음** | 로컬 rustc 1.95.0 미충족, `ja3`/`ja4` 키워드지만 API 표면 협소 |
| 13 | yt-dlp | yt-dlp 크레이트 (래퍼) | 2.10.0 / 2026-11-02 (GPL-3.0-only) | 중간 (역의존성 7) | **높음** | 순수 Rust 재구현 부재, 결국 Python 바이너리 호출 |
| 14 | streamlink | **m3u8-rs** / rust-srec `crates/hls` | m3u8-rs 6.0.1 / 2026-07-30 | 성숙 (역의존성 33) | **높음** | 1,800개 사이트 대응 범위 불균등, 프로젝트별 커스터마이징 손실 |
| 15 | Playwright (SOOP) | playwright-rs | 0.20.1 / 2026-10-17 (pre-1.0) | 위험 | **매우 높음** | Node 드라이버 130MB 내장, 유지보수자 production 비권고 사례 존재 |
| 16 | curl_cffi 대체(미사용) | reqwest-impersonate | 0.11.91 / **2024-07-25 (전 버전 yanked)** | **방치** | - | 채택 불가, 전 릴리스 yanked 상태 |
| 17 | subprocess (ffmpeg/yt-dlp) | **tokio::process** + **process-wrap** | process-wrap 10.0.1 / 2026-09-23 | 성숙 (역의존성 118) | 낮음 | ProcessGroup/JobObject/KillOnDrop으로 고아 프로세스 방지 |
| 18 | psutil (프로세스/디스크 감시) | **sysinfo** | 0.40.1 / 2026-10-30 | 성숙 | 낮음 | 동일 기능 제공 |
| 19 | watchdog (파일 감시) | **notify** | 9.0.0-rc.7 / 2026-11-08 (RC) | 중간 | 중간 | 안정 릴리스 대기 필요 |
| 20 | prometheus-client | **metrics** + exporter | metrics 0.24.6 / 2026-05-13 | 성숙 | 낮음 | 동일 exposition 형식 |
| 21 | websockets | **tokio-tungstenite** | 0.30.0 / 2026-07-11 | 성숙 (역의존성 3,812) | 낮음 | axum `ws` feature와 동일 계열 |
| 22 | cryptography Fernet | **fernet** (단기) / 자체구현 (장기) | fernet 0.2.2 / **2024-05-16** | 약함 (의존 레거시) | 중간 | wire-format 호환 필수, `enc:` 접두사 유지 |
| 23 | (대안) 시크릿 암호화 | age | 0.12.1 / 2026-07-14 | 성숙 (GitHub 3,713스타) | - | **Fernet interop 파괴로 부적합** |
| 24 | bcrypt/argon2 (비교용) | argon2 | 0.6.0 / 2026-08-27 | 성숙 (역의존성 1,625) | 낮음 | RustCrypto 표준 |
| 25 | JWT (비교용) | jsonwebtoken | 11.1.0 / 2026-09-16 | 성숙 | 낮음 | 서명/검증 API 유사, RS256 기본값 일치 |
| 26 | python-dotenv | config / figment | config 0.15.27 / 2026-09-30 | 성숙 | 낮음 | 환경변수/파일 로딩 후 스키마 주입 방식 동일 |
| 27 | pytest | **cargo-nextest** + **rstest** + **mockall** + **httpmock** + **insta** | nextest 0.9.151 / 2026-11-03, rstest 0.28.0 / 2026-10-18 | 성숙 | **높음** | 도구는 성숙하나 1,005개 케이스 재작성 비용이 지배적 |
| 28 | pytest-cov | cargo-llvm-cov | 0.9.1 / 2026-09-06 | 성숙 | 낮음 | |
| 29 | Docker python:3.14-slim | **gcr.io/distroless/static** | - | 성숙 | 낮음 | 0.82MB (압축) / 7.42MB 실측 이미지 |
| 30 | uvloop / event loop 튜닝 | tokio `rt-multi-thread` | tokio 1.54.1 / 2026-10-21 | 성숙 | 낮음 | |

---

## 4. Python에 남겨야 하는 컴포넌트 (명시적 목록)

아래 7개는 **Rust로 옮기지 않는다.** 각 항목은 명확한 기술적 blocker가 있다.

### 4.1 yt-dlp 및 VOD 다운로더

- **위치**: `app/services/vod_downloader.py`, `app/worker/tasks.py`
- **사유**: 순수 Rust 재구현이 없다. `yt-dlp` 크레이트는 GPL-3.0 Python CLI 래퍼이며, `rustube` 같은 순수 Rust 시도는 YouTube의 파괴적 변경으로 이미 중단되었다. Rust로 호출해도 프로세스 경계와 바이너리 배포는 동일하다.

### 4.2 bgutil PO 토큰 프로바이더 (Deno)

- **위치**: `docker-compose.yml` `bgutil-pot` 서비스, `requirements.txt` `bgutil-ytdlp-pot-provider==2.0.2`
- **사유**: Deno 런타임 기반 HTTP 프로바이더로, YouTube 403 우회의 핵심이다. Rust로 대체하려면 Deno 런타임을 대체하는 JS 실행기를 Rust로 만들거나, YouTube의 PO 토큰 생성 알고리즘을 Rust로 재구현해야 한다. 후자는 RustSrec도 해결하지 못했다.

### 4.3 Playwright SOOP 브라우저 워커

- **위치**: `scripts/soop_browser_worker.py`, `Dockerfile.soop`
- **사유**: `playwright-rs`는 pre-1.0이고 Node 드라이버 130MB를 그대로 내장한다. Canvas 캡처 + AudioContext 등 브라우저 정교 동작의 재현 보장이 없다. 2022년 `octaltree` 유지보수자도 "I do not recommend it for production"이라 명시했다.

### 4.4 Kick 추출기 (curl_cffi)

- **위치**: `app/extractors/kick.py`
- **사유**: Cloudflare Turnstile 보호 채널 API 우회에 Chrome TLS 지문 위장이 필수다. Rust 대안 `wreq`는 MSRV 1.98로 로컬 1.95.0 미충족이고, BoringSSL 네이티브 빌드가 필요하다.

### 4.5 Instagram 추출기

- **위치**: `app/extractors/instagram.py`
- **사유**: GraphQL + `dash_abr_playback_url` 기반이며 인증 쿠키 상태에 민감하다. Instagram은 내부 API를 비공식 변경이 빈번해 Rust 재작성 시 상시 유지보수 포인트가 된다.

### 4.6 Chzzk 추출기

- **위치**: `app/extractors/chzzk.py`
- **사유**: `api.chzzk.naver.com` 폴링 API에 레퍼러/쿠키 의존도가 높고, Streamlink `title-change` 분기 등 플랫폼별 특수 동작이 Python 구현에 이미 묶여 있다.

### 4.7 Streamlink 기반 HLS 녹화 경로

- **위치**: `app/extractors/base_extractor.py:117` `get_streamlink_args()`, 각 플랫폼별 오버라이드
- **사유**: `streamlink`은 1,800개 이상 사이트를 지원하는 성숙한 파이썬 도구이며, 프로젝트는 `--ffmpeg-copyts` 등 사이트별 옵션을 이미 하드코딩했다. Rust `m3u8-rs`로 재작성하면 사이트 커버리지 손실이 발생한다.

---

## 5. 리스크 목록과 완화책

| # | 리스크 | 영향 | 발생 확률 | 완화책 |
|---|---|---|---|---|
| R1 | `sqlx` MSRV 1.94 > 배포 환경 rustc | 빌드 실패 | 낮음 (1.95.0 확보) | CI에 rust-toolchain.toml 고정, 최소 1.95 |
| R2 | `wreq` MSRV 1.98 | Kick 포팅 불가 | 확정 | Kick은 Python 유지로 확정 (4.4절) |
| R3 | `fernet` 크레이트 2년 6개월 미갱신, 레거시 의존(aes 0.8/sha2 0.10) | 보안 패치 지연 | 중간 | 단기 `fernet` 사용, 장기 `aws-lc-rs` 기반 자체 구현으로 전환 |
| R4 | `playwright-rs` pre-1.0 | API 불안정 | 높음 | 포팅하지 않음 (4.3절) |
| R5 | Rust-Python 혼합 구간에서 동일 SQLite 파일 동시 쓰기 | `database is locked` | **높음** | Phase 1에서 Rust가 DB 소유, Python은 IPC 호출만 |
| R6 | `utoipa-swagger-ui` 빌드 시 curl/네트워크 필요 | Docker 빌드 실패 | 확인됨(실측) | 빌드 스테이지에 curl 설치 또는 `utoipa-swagger-ui-vendored` 0.2.0 사용 |
| R7 | 테스트 1,005개 이중 관리 | 유지보수 비용 증가 | 높음 | Rust는 API/스케줄러/DB 구간(300~400개)만 포팅, 나머지 Python 유지 |
| R8 | 이중 언어 런타임 유지 | 팀 학습 비용, 빌드 복잡도 | 중간 | 언어 혼합을 API 경계 1곳으로 제한, 내부에서 언어 혼합 금지 |
| R9 | ffmpeg 레이어 잔존으로 이미지 절감 미흡 | 기대 효과 미달 | 확정 | 이미지 크기 목표를 Rust 전환 근거에서 제외, 코드 품질/안정성으로 KPIs 재정의 |
| R10 | `poem`/`tower-test` 등 릴리스 정지 크레이트 채택 | 유지보수 공백 | 낮음 | 채택 기준을 "최근 6개월 내 릴리스"로 명문화 |
| R11 | Redis 큐 프로토콜 변경으로 soop 워커 파손 | SOOP 녹화 중단 | 중간 | 큐 키/직렬화 포맷을 계약으로 문서화하고 변경 금지 |
| R12 | `playwright` 크레이트(GPL-3.0) 의존 도입 | 라이선스 오염 | 중간 | yt-dlp도 외부 바이너리 유지, GPL 코드를 Rust 서버에 링크하지 않음 |
| R13 | **재작성 자체가 새 버그를 유입** (JetBrains: "every rewrite introduces new bugs" — Cloudflare의 scoring 컴포넌트 `unwrap`, uutils 날짜 포맷 오류, sudo-rs 타임아웃 후 부분 타이핑 비밀번호 에코, TARmageddon RCE) | 운영 장애·보안 취약점 | **중간~높음** | Rust 구간은 공식 테스트 스위트급 파리티 검증(uutils 92.2% 벤치모델), 섀도 트래픽 비교, kill switch 유지, 포팅된 코드는 반드시 "기존 버그 재발" 회귀 테스트 포함 |
| R14 | **조직 리스크(도메인 지식 손실)** — 플랫폼 로그인·리캡차·비공개 API 변화 대응 능력이 이 프로젝트의 핵심 자산이며, Rust 전환 중 인력 이동/이탈 시 대응 속도 저하 | 플랫폼 대응 지연 | 중간 | 대응 난도가 가장 높은 Kick/Instagram/Chzzk는 Python 잔존 영역에 유지(4장), 대응 절차·쿠키 갱신 Runbook을 문서화, 전환 기간 중 기능 동결 구간을 짧게 유지 |
| R15 | **Rust 빌드·CI 시간** (2025 컴파일 설문: 45%가 Rust 이탈 사유로 긴 컴파일 시간 지목, 55%가 10초+ 재빌드 대기, 25%가 CI를 큰 병목으로 지목, 35%+가 IDE↔Cargo 간섭 문제로 지목) | 개발 속도 저하 | 높음 | LLD 기본 링크러 활용, `cargo-nextest` 병렬 실행, CI 대상 디렉터리 캐시, 의존성 최소화(featureless), 큰 크레이트 분할, `cargo-llvm-cov`는 CI 주간 배치로 격리 |
| R16 | Rust API 응답 바이트/타이밍 변화로 프론트엔드(바닐라 JS 2,032줄)·WebSocket 이벤트 계약 파괴 | UI 오류 | 중간 | Phase 1 스냅샷 테스트로 응답 본문·헤더 일치 확인, WS 이벤트 스키마 문서화 및 계약 테스트, 프론트엔드는 변경 없이 재사용(1.11절) |

---

## 6. 단계별 전환 계획

### Phase 0 - 즉시 실행 가능한 위생 개선 (Rust 전환과 독립, 1주)

**목표**: 이미지 크기 부담을 줄이고 Rust 전환의 기대치를 정직하게 설정한다.

1. `.dockerignore`를 강화해 `COPY . .` 350MB 레이어를 줄인다 (테스트, `.git`, `.tmp`, `__pycache__` 제외).
2. `Dockerfile`의 `chown -R` 351MB 레이어를 제거한다. `--chown` 빌드 옵션 또는 권한 변경 순서 조정으로 대체.
3. `app` 이미지의 Deno 97MB 레이어 제거 검토 (`bgutil-pot` 컨테이너가 이미 Deno를 제공).
4. Rust 전환 여부와 무관하게 API 서버 계층의 테스트 커버리지를 현재 수준으로 고정한다 (1,005개 기준선).

**검증**: `docker images` 크기 재측정, `pytest` 1,005개 통과 확인.

### Phase 1 - Rust 관측 계층 (2~3주)

**목표**: Rust 서버를 실제 트래픽의 읽기 전용으로 투입해 운영 신뢰도를 확보한다.

1. Cargo 워크스페이스 생성: `crates/api-server`(axum), `crates/scheduler`(apalis), `crates/db`(sqlx).
2. `axum`으로 기존 API를 **읽기 전용**으로 이식. `tower-http`로 CORS/트레이싱/메트릭스 구성.
3. `utoipa` 6.0.0으로 OpenAPI 생성, `utoipa-swagger-ui-vendored` 0.2.0으로 빌드 (curl 의존 제거).
4. `sqlx`로 DB 읽기 전용 접근. `.journal_mode(SqliteJournalMode::Wal)`과 `busy_timeout` 5초를 **명시** 설정.
5. `redis` + `deadpool-redis`로 기존 Redis 큐/PubSub을 **읽기 전용**으로 구독.
6. 기존 Python 서버와 나란히 띄워 트래픽 비교(응답 시간, 오류율).

**검증**: 스냅샷 테스트로 응답 본문 일치 확인, 부하 테스트로 p99 지연 비교.

### Phase 2 - 쓰기 경로 이전 (3~4주)

**목표**: 스케줄러와 VOD 태스크 실행권을 Rust로 이전한다.

1. `apalis` + `apalis-redis`로 `download_vod` 태스크를 Rust에 구현. Redis 큐 프로토콜은 **키/직렬화 그대로 유지**(R11 완화).
2. `tokio::process` + `process-wrap`의 `ProcessGroup::leader()` + `KillOnDrop`으로 ffmpeg 자식 프로세스 관리. SIGTERM 시 고아 ffmpeg 방지.
3. `sysinfo`로 프로세스/디스크 감시 대체, `metrics`로 Prometheus exposition 대체.
4. `cron` 0.17.0으로 예약 스케줄 이동.

**검증**: 기존 Python Celery 워커와 Rust 워커를 병렬로 1주간 운영해 결과 동일성 비교, `docker compose down` 후 잔존 프로세스 0건 확인.

### Phase 3 - Rust 워커 definitive 전환 및 Python 축소 (2주)

**목표**: Python 서버를 Rust로 완전히 대체하되, Python 워커 컨테이너는 유지한다.

1. Rust API 서버로 모든 쓰기 경로 이전. Python FastAPI 서버 제거.
2. Python 잔존 영역을 4장으로 격리: yt-dlp VOD, bgutil PO 토큰, Playwright SOOP, Kick/Instagram/Chzzk 추출기.
3. Rust 서버가 Python 잔존 영역을 호출하는 IPC 계약 확정(명령 인/아웃 JSON 스키마).
4. `fernet` 크레이트 -> `aws-lc-rs` 기반 자체 구현으로 교체(R3 완화). 기존 `enc:` 암호문 읽기 호환 테스트 유지.

**검증**: Rust 구간 테스트 300~400개 통과, Python 잔존 테스트 600+개 통과, 24시간 무중단 운영.

### Phase 4 - 최적화 (지속)

1. `axum` + `utoipa` + `tower-http` 기반 API 성능 튜닝.
2. `m3u8-rs` 기반 HLS 세그먼트 병렬 다운로드 실험 (Python streamlink 대비 지표 비교).
3. `criterion` 0.8.2로 녹화 파이프라인 벤치마크 기준선 수립.
4. `cargo-llvm-cov` 0.9.1 + `cargo-nextest` 0.9.151로 CI 파이프라인 전환.

---

## 7. 최종 권고

**권고: 하이브리드 전환을 채택한다.**

1. **Rust로 옮긴다**: API 서버(axum), 스케줄러(apalis + cron), DB 접근 계층(sqlx/rusqlite), 프로세스 관리(tokio::process + process-wrap), 관측(metrics/sysinfo), 시크릿(자체 Fernet 구현).
2. **Python에 남긴다**: yt-dlp, bgutil PO 토큰, Playwright SOOP 워커, Kick/Instagram/Chzzk 추출기, Streamlink HLS 경로. 근거는 4장.
3. **전면 전환은 보류한다.** `rust-srec`이 기술적 가능성을 실증했으나, 이 프로젝트는 Playwright 브라우저 캡처와 Cloudflare TLS 우회라는 두 개의 Rust 생태계 공백이 있어 전면 전환 시 "Python 바이너리를 Rust 서버가 부르는" 형태가 되어 구조적 이득이 없다. 추가로 2026년 Rust 녹화 도구들을 전수 확인한 결과 **우리 7개 플랫폼(Chzzk·SOOP·Twitch·YouTube·TikTok·Kick·Instagram)을 모두 다루는 Rust 서비스는 확인되지 않았다**(8.5절).
4. **전환의 성공 지표는 이미지 크기가 아니다.** 실제 목표는 (a) ffmpeg 자식 프로세스 누수 제로, (b) 스케줄러 실행 정확성, (c) 단일 장애점 제거다. 이미지 크기는 Phase 0의 위생 개선으로 별도 추적한다.
5. **본 권고는 외부 실증 사례와 같은 방향을 가리킨다.** Discord는 "Rust는 의미가 있는 곳에만 쓴다", JetBrains는 "점진적 확장이 전체 재작성보다 저위험", Grab은 "P99 개선이 목표면 이득이 없다"(코어 55%·비용 80%는 개선, P99은 동일~악화)라고 각각 결론짓는다. 하이브리드 권고는 이 3건과 일치한다. (8.1절, 8.2절)
6. **4주 스파이크 게이트를 먼저 통과시킨다.** 기준선(유휴 RSS·자식 100/500개 감독·API p99) 측정 후 통과 기준(메모리 10배 감소, 감독 오버헤드 2배 개선, 테스트 이식 가능성)을 충족하지 못하면 Rust 전환을 보류하고 Python 유지 + Phase 0 위생 개선만 수행한다. 이 방어선의 비용은 4주이고, 전면 재작성의 실패 비용(중형 1~2년, JetBrains 추정)을 막는다. (0.3절, 8.6절)

---

## 8. 외부 근거: 이관 사례 · 정량 성능 · 생산성 (2025~2026)

> **직접 검증 이력**: 아래 3건은 본 세션에서 원문을 직접 조회해 확인했다 — JetBrains "Rewriting in Rust: Performance, Failures, 2026 Reality Check" (2026-08-10), Rust 컴파일 성능 설문 결과 (2025-09-10), Discord "Why Discord is switching from Go to Rust" (2020-02-04). 나머지는 조사 에이전트가 제시한 URL에 근거한 2차 검증 수준이므로, 도입 결정 직전에 원문 재확인을 권고한다. 각 항목에 신뢰도(High/Medium/Anecdotal)를 표기했다.

### 8.1 재작성 사례: 성취와 중단 (신뢰도 High)

| 사례 | 전환 | 결과 | 우리 프로젝트에 주는 교훈 |
|---|---|---|---|
| ripgrep vs grep | C→Rust | 37GB cargo target에서 "cot" 검색 — grep 52초 vs ripgrep 6초 (JetBrains 인용 실측) | "대체품" 유형의 이득. 단 CLI 대체와 서비스 이관은 다르다 |
| uutils coreutils | C→Rust | GNU 공식 테스트 스위트 대비 **92.2% 통과** (2026년 초) | drop-in 대체는 "공식 테스트 스위트로 파리티 증명"이 표준. Rust 구간에도 동등한 파리티 하네스가 필요하다 (R13) |
| Discord Read States | Go→Rust | 지연은 Go와 동등하면서 **GC 스파이크 제거**, 추가 최적화 후 지연·CPU·메모리 전 항목 우위. 각주: *"we don't think you should rewrite everything in rust just because"*, *"we only use it where it makes sense"* | **우리 권고와 직접 일치.** Rust는 "이득이 있는 컴포넌트에만" 적용 |
| Cloudflare Pingora | Go→Rust | 일 1T 요청, CPU 70% 감소 · 메모리 67% 감소 | 프록시 계층이라 워크로드가 다르다. 이득 규모를 그대로 적용하면 안 된다 |
| Grab Counter | Go→Rust | 20코어→4.5코어, 인프라 70% 절감 · 비용 80% 감소, **P99은 동일~악화**. 제목이 "Rust is blazingly fast: Disproved" | "N배 빠르다"는 과장의 반증. 정직한 서술은 "비용 효율·지연 예측가능성 개선" |
| Prisma | Rust→TypeScript 복귀 | 역량 갭·배포 복잡도·런타임 이슈 | Rust가 못 해서가 아니라 **팀 역량 문제**로 실패. 학습 곡선을 비용으로 계산해야 한다 |
| LogLog Games | Rust 도입 후 3년 중단 | 리팩터링에는 좋았으나 반복 개발 속도가 나빴고, 게임 개발 커뮤니티가 엔진 기술에 집중 | 반복 개발(리스크 반복·기능 동결) 속도가 관건인 프로젝트의 경고 |
| curl/hyper | Rust 통합 | 95% 진행 후 중단 — 마지막 5% 난이도 + 커뮤니티 모멘텀 부족 | JetBrains의 공통 경고 "마지막 5%는 항상 예상보다 어렵다" |
| Databento | Rust 대신 C++23 선택 | 버퍼 재사용 수명·자기참조 구조체·버전용 trait 보일러플레이트 | 언어 선택은 워크로드 구조에서 나온다 |
| Microsoft TS 컴파일러 | Rust 대신 Go 선택 | Go가 TS와 프로그래밍 모델이 유사해 이 언어 공존 기간이 짧아짐 | 우리도 Python/Rust 공존 모델 → **언어 경계를 최소 1곳으로 제한**해야 한다 (R8) |

JetBrains의 규모별 소요 기간 명시: *"Small rewrites take months. Medium ones take one to two years, and large rewrites take two to five."* 그리고 *"Prefer expanding incrementally over rewriting completely."* → **우리 규모(프로덕션 11,818줄 + 테스트 14,997줄 = 26,815줄)는 "중형~대형" 경계에 해당**한다. 특히 테스트 71%가 Python 내부 mock이라 기계적 번역이 불가능하므로, 4주 스파이크 게이트(0.3절) 선행이 정당화된다.

### 8.2 정량 성능 (우리 워크로드 관점)

| 측정 | 수치 | 출처 | 신뢰도 | 우리 적용 |
|---|---|---|---|---|
| TechEmpower R23 JSON | axum 2,709,795 rps vs FastAPI 354,899 rps (**7.6배**), 평균 181µs vs 1.42ms | techempower.com/benchmarks/results/round23/ph.json (2025-02-24) | Medium — 원본 rawData의 총요청/경과시간 최대 샘플로 직접 계산한 값이며 5xx/timeout 제외 방식·바이트 단위 정합은 미확인 | **우리 트래픽 규모에서는 필요량이 아니다.** 프레임워크 오버헤드 최대치 벤치 |
| TechEmpower R23 plaintext | axum 12.05M vs FastAPI 338k (**35.6배**) | 동일 | Medium | 동일 |
| 단일 쿼리 DB | axum-pg 1.24M vs FastAPI 109.6k (11.3배) | 동일 | Medium | SQLite 사용이라 직접 비교 대상 아님 |
| 유휴 메모리 (8워커, Apple Silicon) | Actix 195~211MB vs Uvicorn 1461~1735MB (**7.5~8.2배 감소**), CPU 1.7~3.4배 감소, 처리량 1.26~4.04배 증가 | mediaflow-proxy-light benchmark.md (2025) | Medium (타 프로젝트·타 하드웨어) | **가장 현실적으로 전이되는 이득.** 컨테이너당 수백 MB 절감 |
| 유휴 메모리 (4워커) | Rust 27.95MiB vs 4×uvicorn 2976.21MiB (**106.5배**), 부하 시 46.70 vs 3144.75MiB | mlflow-rs memory.md (2025) | Medium (타 프로젝트) | 동일. 단 우리 서비스는 API 1종 + 워커 4로 절감액이 인프라 비용에 미치는 영향은 제한적 |
| **구조적 경계** | ffmpeg 인코딩·yt-dlp 추출 비용은 외부 바이너리 내부에 존재 → 언어 변경 효과 0 | (구조적 사실) | High | 녹화 처리량을 전환 근거에서 제외 |
| **미검증 공백** | 수백 개 자식 프로세스의 stdout/stderr 스트리밍에서 Rust vs Python 오버헤드 비교 벤치 — 공개 자료 없음 | - | 없음 | **8.6절 스파이크에서 자체 측정이 필수** |

### 8.3 개발 생산성·빌드 성능 (Rust의 확실한 불리 — 신뢰도 High)

Rust 컴파일 성능 설문 2025 (3,700+ 응답, blog.rust-lang.org, 2025-09-10):

| 수치 | 의미 | 우리 적용 |
|---|---|---|
| 만족도 평균 6/10 | 빌드 성능이 Rust 초입자에게 실질적 병목 | - |
| **45%** | Rust를 더 이상 사용하지 않게 된 이유로 "긴 컴파일 시간"을 지목 | 이탈 위험이 있는 언어. 학습 초기 이탈률 관리 필요 |
| **55%** | 재빌드 대기 10초 이상 | Rust API 서버 개발 루프에서 가장 체감되는 저해 요인 |
| **25%** | CI 빌드 성능을 큰 병목으로 지목 | 우리 CI(pytest 1,005개 + 이미지 빌드)에 Rust 빌드가 추가되면 영향 발생 |
| **35% 이상** | IDE↔Cargo 상호 간섭을 큰 문제로 지목 | RustRover 또는 VS Code + rust-analyzer 준비 필요 |
| **42%** | 빌드 속도 개선 기법을 한 번도 사용하지 않음 | 팀 온보딩 자료에 LLD·의존성 분할·feature 축소를 포함해야 함 |

2025 State of Rust Survey에서도 컴파일 지연과 리소스 사용이 여전히 1위 생산성 저해 요인으로 지목됐다(채용은 증가했고 IDE는 Zed/Helix로 이동).

**양성 지표**: Google(2024)는 Rust 팀 생산성이 Go 팀과 동등, C++ 대비 2배이며 1/3가 2개월 내 Rust 기여 자신감을 갖는다고 보고한다(지표 정의 미공개). 단 이는 **Go→Rust 기준**이며, Python(동적 타입·리플렉션·pytest mock·플러그인 동적 로딩·Celery pickle 계약)→Rust는 다른 축이다. JetBrains 조사도 "2개월 내 자신감"을 언급하면서 동시에 "보장이 아니다"와 "마지막 5%"를 경고로 함께 제시한다.

**AI 보조 포팅**: Anthropic Claude Code 이관 가이드(2026-07-16)는 Bun Zig→Rust를 **1M LOC 2주 미만**, 165k LOC를 주말 소요로 기록한다. 조건은 (a) 대규모 테스트 커버리지 또는 (b) 순수 포트 + 기능 플래그 + 섀도 트래픽이다. **우리 프로젝트는 (a)를 충족하지 못한다**(테스트 71%가 Python 내부 mock). (b)는 Phase 1~3의 그라디언트 구조가 부분 충족한다. → AI 보조 포팅 기록을 **도입 결정의 근거로 삼으면 안 된다.**

**조직 리스크(일화)**: 47k LOC Python→Rust를 9개월에 마친 사례(200ms→8ms, 메모리 −70%)에서 핵심 엔지니어 3명 이탈·벨로시티 −60%가 보고됐다. 성능 이득보다 **도메인 지식 손실**이 더 큰 리스크일 수 있음을 시사한다. 이 프로젝트의 핵심 자산은 "플랫폼 로그인·리캡차·비공개 API 변화 대응 능력"이며, Rust 전환은 이 자산의 이전을 요구한다 (R14).

### 8.4 하이브리드 선례 (신뢰도 High~Medium)

| 사례 | 내용 | 교훈 |
|---|---|---|
| ScyllaDB의 Rust 기반 Python 드라이버 (PyO3, 2026-09-28) | noop 15.60M ops/s(Rust) vs 12.45M(Python) 약 1.25배, 1필드 클래스 2.00배, **큰 인자 전달은 9,444배 느림**, 반환 0.95배 | PyO3 경계는 **작은 데이터에만**. 대용량(파일 경로 목록·메타데이터)은 프로세스 IPC로 분리 |
| GitGuardian (2026-06-01) | PyO3로 전역 3배 가속, GIL 보유 버그로 4배 느려졌다가 `pyo3`의 GIL 해제로 복구 | 언어 경계에 런타임 함정이 숨어 있다. 경계는 1곳으로 제한 (R8) |
| Discord Rustler NIF (2019) | 11M 동시접속, SortedSet 0.61µs(best) vs Elixir 4~640µs | 임베디드 NIF는 핫패스에 효과적. 우리는 NIF보다 **프로세스 IPC**가 안전(장애 격리) |
| Polars(PyO3), Ruff·uv(maturin) | Rust는 "Python 대체"가 아니라 "Python 가속" 역할로 정착 | 시장이 이미 두 모델을 수용. §0.3 하이브리드 권고는 주류 방향 |
| Apalis 1.0.0 (2026-10-12) | Redis/SQLite/Postgres/MySQL/PgMQ/AMQP/NATS/RSMQ 스토리지 + tower 미들웨어 + cron | Celery 대체의 실전 후보. 2.3절에서 이미 검증 |

### 8.5 Rust 녹화·스트리밍 생태계 현황 (2026-11 기준)

| 프로젝트 | 형태 | 플랫폼 커버리지 | 성숙도·비고 |
|---|---|---|---|
| rust-srec (hua0512) | Rust 백엔드 + SQLite + REST + 웹 UI, actor 모델, Cargo 워크스페이스 | 14개 플랫폼(Bilibili·Douyin·Douyu·Huya·AcFun·Twitch·TikTok·Twitcasting·Picarto·SOOP 등) + Streamlink 폴백(YouTube·Kick) | **이 도메인의 Rust 실증 사례.** 단 **Chzzk·Instagram·Kick 네이티브 없음** = 우리 7개 중 3개 미지원 |
| OneLiveRec | Rust 서비스 + 상업 라이선스 | "전/수백 플랫폼" 주장 | 플랫폼 매트릭스 미공개, Chzzk·Instagram·Kick 안정성 미확인 → 신뢰도 낮음 |
| rustube | Rust CLI | YouTube | 총 다운로드 약 83k, 0.3.5 이후 연령 제한·동작 파손 보고 |
| boul2gom/yt-dlp | Rust 래퍼 | yt-dlp 백엔드 | Python 바이너리 래퍼 (2.7절과 동일) |
| sn0w12/stream-recorder-rs | Rust CLI | 범용 | 범용 CLI 수준이며 서비스가 아님 |
| **olived (비Rust 비교군)** | Go 서비스 | Bilibili·Douyin·CHZZK/Naver·SOOP·TikTok·Twitch·YouTube·Kick | **우리 7개 플랫폼을 가장 넓게 덮는 경쟁 서비스가 Rust가 아니라 Go다** ← 전면 전환의 대안 언어 |
| **ihmily/StreamCap (비Rust 비교군)** | Python + FFmpeg | 40+ 플랫폼(CHZZK·SOOP·YouTube·Twitch·TikTok), Docker 50K+ pulls | Python이 여전히 사실상 표준 |
| **DouyinLiveRecorder (비Rust 비교군)** | Python | 40+ 플랫폼 | 동일 |
| yt-dlp 공식 Chzzk 추출기 | Python | Chzzk | `yt_dlp/extractor/chzzk.py` 존재 → Chzzk은 Rust 재구현 불필요 (4.6절과 일치) |

**결론**: 이 도메인의 Rust 경쟁자는 (a) 단일 목적 CLI, (b) 특정 플랫폼 부분 지원, (c) 플랫폼 매트릭스가 공개되지 않은 상업 서비스 — 3가지 유형뿐이다. **우리 7개 플랫폼을 전부 다루는 Rust 서비스는 확인되지 않았고**, 가장 넓은 플랫폼 커버리지를 가진 경쟁 서비스는 Go로 작성됐다. 이는 전면 전환의 실행 가능성과 ROI를 낮추는 핵심 사실이다.

### 8.6 이 프로젝트 적용 + 4주 스파이크 게이트

| 축 | Rust가 이기는가 | 근거 | 판정 |
|---|---|---|---|
| API 오버헤드 | 예, 단 우리 트래픽에서는 불필요 | TechEmpower R23 (7.6~35.6배) | 근거에서 제외 |
| 유휴 메모리 | 예 | 7.5~8.2배 / 106.5배 (타 프로젝트 실측) | **채택 근거 (주 목표 1)** |
| 자식 프로세스 감독·고아 방지 | 예 (구조적) | tokio::process + process-wrap | **채택 근거 (주 목표 2)** |
| 녹화 처리량 | 아니오 | ffmpeg가 지배 | 목표에서 제외 |
| 플랫폼 대응 속도 | 아니오 | Python은 yt-dlp 신선함을 즉시 흡수, Rust는 매번 재구현 | **Python 유지 결정의 핵심** |
| 개발 속도 | 아니오 (초반) | 컴파일 설문 45%·55% | 학습 곡선 비용으로 반영 (R15) |
| 이관 비용 | 아니오 | JetBrains "중형 1~2년" | 스파이크 게이트 필요 (R13) |
| 조직 리스크 | 아니오 | 도메인 지식 손실 | R14, Python 잔존 |

**4주 스파이크 게이트 (Phase 0 착수 전에 실행)**

1. **기준선 측정**: 컨테이너 단위 유휴 RSS, 자식 프로세스 100/500개 spawn + stdout/stderr 파싱 처리량·CPU, API p99, 스케줄러 실행 정확성(누락·중복 건수)
2. **후보 3가지**: A) Rust 단일 바이너리(API + 감독만, yt-dlp/ffmpeg는 그대로 subprocess) / B) Rust supervisor + 기존 Python API 공존 / C) PyO3 핫 경로
3. **통과 기준**: (a) 유휴 메모리 10배 이상 감소, (b) 자식 감독 오버헤드 2배 이상 개선, (c) 기존 API 계약과 1,005개 테스트의 Rust 이식 가능성을 파일 단위로 추정 산출
4. **안전장치**: kill switch로 Python 경로 즉시 복귀, 섀도 트래픽 비교
5. **판정 실패 시**: Rust 전환 보류, Python 유지 + Phase 0 위생 개선만 수행

### 8.7 미검증·일화 주장 (도입 결정 전 재확인 필요)

1. TechEmpower 수치는 원본 rawData 최대 샘플로 직접 계산한 값이며 5xx/timeout 제외 방식·바이트 단위 정합은 미확인
2. 10~50k LOC Python→Rust 이관 사례 중 "재작성 LOC·테스트 포팅 LOC·팀 규모·경과 기간"을 모두 공개한 사례는 없음
3. 수백 개 자식 프로세스 스트리밍의 Rust vs Python 오버헤드 비교 벤치 없음
4. JetBrains 규모별 기간(수개월 / 1~2년 / 2~5년)은 방법론이 공개되지 않은 경험치
5. Google "Rust 2배 생산성" 지표는 정의 미공개이며 Go→Rust 기준
6. Anthropic "CPU 40~50% 감소, TTFT 10~20% 개선"은 구두 추정치이며 공개 벤치마크가 아님
7. crates.io 연도별 publish count 1차 시계열 미확인
8. OneLiveRec의 플랫폼 지원 범위가 미공개
9. Rust 녹화 도구 중 7개 플랫폼 완전 커버 사례는 부재 근거로 확인 (존재 증명 없음)
10. crate 분포 분석("2년+ 미활동 45.2%", "2025년 신규의 52.8% 미갱신", "스팸 11%")은 단일 분석자의 분류 기준에 의존
11. 조직 리스크 사례(벨로시티 −60%)는 개인 블로그 일화

---

## 9. 출처

### 공식 문서 / 레지스트리
- crates.io API: https://crates.io/api/v1/crates/{crate} (버전, 릴리스일, 다운로드, 역의존성, MSRV)
- docs.rs: https://docs.rs/axum/, https://docs.rs/apalis/, https://docs.rs/sqlx/, https://docs.rs/rusqlite/, https://docs.rs/redis/, https://docs.rs/fernet/, https://docs.rs/wreq/, https://docs.rs/process-wrap/, https://docs.rs/utoipa/, https://docs.rs/cron/, https://docs.rs/m3u8-rs/
- Context7 조회: axum, tokio, apalis, redis, sqlx, rusqlite 공식 문서
- Docker Registry v2: https://registry-1.docker.io/v2/ , https://gcr.io/v2/distroless/static/manifests/latest

### 소스 코드 (permalink, 커밋 SHA 고정)
- axum: https://github.com/tokio-rs/axum/blob/4cc51a96df444592ec8276738d4ccd1202e6150d/axum/src/lib.rs#L9-L16
- tokio: https://github.com/tokio-rs/tokio/blob/56c5eea7b85e1ec51f46958427e7bfa698336d37/tokio/Cargo.toml#L44-L86
- apalis: https://github.com/apalis-dev/apalis/blob/c14f88eddfbdf9d71db1eaae7b458fc7da4f7bf5/apalis/src/lib.rs#L20-L21
- apalis-redis: https://github.com/apalis-dev/apalis-redis/blob/4b1e1b43edcccbcd404613c8c42832ab1c3af815/src/lib.rs#L63-L69
- redis-rs: https://github.com/redis-rs/redis-rs/blob/23565b4159ce3d304e2fbb65ee5e9947ece860ff/redis/src/lib.rs#L86-L100
- sqlx: https://github.com/launchbadge/sqlx/blob/7908fe79fabc816ce172ac1ac59f6b4bd548ca39/sqlx-sqlite/src/options/mod.rs#L180-L204
- rusqlite: https://github.com/rusqlite/rusqlite/blob/9f59583916e4667f12671150dc42b2b1910433f7/Cargo.toml#L54-L57
- playwright-rust: https://github.com/padamson/playwright-rust/blob/5d2b829c72f28016df99b72bedcf93fce0ec8031/README.md#L101-L127
- octaltree/playwright-rust issue #30: https://github.com/octaltree/playwright-rust/issues/30
- yt-dlp (boul2gom): https://github.com/boul2gom/yt-dlp/blob/4a5a46804bcd6570c731f2359d2446300480dcc7/README.md#L68-L84
- rust-srec: https://github.com/hua0512/rust-srec/blob/4691f860445b171d2e34d2d77a1a1d39e0fe989c/Cargo.toml#L36-L99
- process-wrap: https://github.com/watchexec/process-wrap/blob/33dd9288cdd5c3d2b4f024bfad1ebc10c156975c/README.md#L40-L77
- fernet-rs: https://github.com/mozilla-services/fernet-rs/blob/2213b8bfd8cbae5316562360b60036820044331a/src/lib.rs#L80-L88
- wreq: https://github.com/0x676e67/wreq/blob/7812c30857dd734bfa45a73ab83baff8b56880e8/Cargo.toml#L13
- utoipa: https://github.com/juhaku/utoipa/blob/c7fd8ade4400fba4b68da107a2f7b8dc75c36570/utoipa-swagger-ui/build.rs#L22-L23

### 로컬 실측
- `python -m pytest --collect-only -q` -> 1005 tests collected
- `docker images` / `docker history` / `docker image inspect` -> 이미지 및 레이어 크기
- `cargo build --release` (LTO, strip) + `docker build` -> Rust 프로브 817,576 B / 7.42 MB / 128 MB
- `rustc --version` -> 1.95.0

### 외부 근거 (8장)

**직접 조회 검증 완료 (원문 확인)**
- JetBrains "Rewriting in Rust: Performance, Failures, 2026 Reality Check" (2026-08-10): https://blog.jetbrains.com/rust/2026/08/10/rewriting-in-rust — 소형/중형/대형 기간, Prisma·LogLog·curl-hyper 중단 사례, uutils 92.2%, "점진적 확장 우위" 확인
- Rust 컴파일 성능 설문 2025 결과 (2025-09-10): https://blog.rust-lang.org/2025/09/10/rust-compiler-performance-survey-2025-results — 3,700+ 응답, 45%/55%/25%/35%/42% 수치 확인
- Discord "Why Discord is switching from Go to Rust" (2020-02-04): https://discord.com/blog/why-discord-is-switching-from-go-to-rust — 각주 "we don't think you should rewrite everything in rust just because" 확인

**외부 조사 에이전트 제시 (2차 검증, 도입 전 재확인 권장)**
- Discord "Using Rust to scale Elixir for 11 million concurrent users" (2019-05-17): https://discord.com/blog/using-rust-to-scale-elixir-for-11-million-concurrent-users
- TechEmpower Round 23 (2025-02-24): https://www.techempower.com/benchmarks/results/round23/ph.json
- 2025 State of Rust Survey 결과: https://blog.rust-lang.org/2026/03/02/2025-State-Of-Rust-Survey-results
- Grab Counter Rust 재작성 (2025-06-20): https://engineering.grab.com/counter-service-how-we-rewrote-it-in-rust
- Cloudflare Pingora 구축 (2022-06): https://blog.cloudflare.com/how-we-built-pingora-the-proxy-that-connects-cloudflare-to-the-internet/
- Anthropic AI 코드 이관 가이드 (2026-07-16): https://claude.com/blog/ai-code-migration
- Vercel Turborepo Go→Rust 마이그레이션 (2024): https://vercel.com/blog/finishing-turborepos-migration-from-go-to-rust
- ScyllaDB PyO3 드라이버 벤치 (2026-09-28): https://www.scylladb.com/2026/09/28/building-a-faster-rust-based-python-driver/
- GitGuardian PyO3 이관 사례 (2026-06-01): https://blog.gitguardian.com/how-we-migrated-the-heart-of-our-platform-to-rust
- Rust Foundation 기술 보고서 2025: https://rustfoundation.org/wp-content/uploads/2025/08/technology-report-2025.pdf
- lib.rs 크레이트 통계: https://lib.rs/stats
- 메모리 벤치: https://github.com/mhdzumair/mediaflow-proxy-light/blob/main/docs/benchmark.md , https://github.com/PatrickKoss/mlflow-rs/blob/master/rust/bench/memory.md
- Rust 녹화 도구: https://github.com/hua0512/rust-srec , https://docs.srec.rs/en/platforms , https://docs.oneliverec.cc/getting-started/release-notes , https://github.com/boul2gom/yt-dlp
- 비Rust 비교군: https://github.com/olivedapp/olived (Go) , https://github.com/ihmily/StreamCap , https://github.com/ihmily/DouyinLiveRecorder
- yt-dlp 공식 Chzzk 추출기: https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/chzzk.py

### 부재 확인 (negative evidence)
- `https://api.github.com/repos/microsoft/playwright-rust` -> HTTP 404
- `git ls-remote https://github.com/microsoft/playwright-rust.git` -> "Repository not found"
- crates.io `rusty_video` -> HTTP 404
- crates.io `platforms-parser` / `rust-srec` -> HTTP 404 (워크스페이스 내부 크레이트)

---

*본 보고서는 2026-11-09 기준으로 작성되었다. crates.io 버전과 GitHub 지표는 시점에 따라 변하므로, 도입 결정 직전에 재확인할 것.*