"""YouTube PO 토큰 자동 발급 인자 조립 (bgutil-ytdlp-pot-provider 2.x).

Task 1 실측 findings 기반 설계:
- pip 설치 플러그인은 yt-dlp 공식 경로(site-packages/yt_dlp_plugins)에 자동
  발견되므로 --plugin-dirs 인자는 불필요하다.
- provider 우선순위: bgutil:http(130) > bgutil:script-deno(20) — HTTP 서버가
  응답하면 서버 모드, 아니면 script 모드로 자동 폴백한다(모드 선택 인자 없음).
  단, pip 플러그인엔 스크립트 코드가 없어(T1 §3.3) 본 배포에서는 사이드카가
  유일한 발급 소스며, 사이드카 부재 시 토큰 없이 녹화가 계속 진행된다.
- 서버 URL이 플러그인 기본값(127.0.0.1:4416)이 아니면 extractor-args로 전달:
  --extractor-args "youtubepot-bgutilhttp:base_url=<URL>"
  (기존 youtube:po_token=... extractor-args와 키가 달라 별도 플래그로 병존)

계약 (Task 2 브리프):
- YOUTUBE_AUTO_POT=false → [] (기존 수동 토큰 경로가 그대로 작동 — 롤백 경로)
- 플러그인 미설치 환경(예: 개발 호스트) → [] (graceful no-op, 녹화 즉사 방지)
- 플러그인 설치됨 → base_url extractor-args + Deno 경로 인자
"""

import importlib.util
import shutil

from app.core.config import settings

# bgutil HTTP provider 플러그인 모듈 — pip 설치 시 yt_dlp_plugins에 배치됨
_PLUGIN_MODULE = "yt_dlp_plugins.extractor.getpot_bgutil_http"


def _plugin_available() -> bool:
    """bgutil 플러그인 모듈이 임포트 가능한 경로에 존재하는지 확인한다.

    모듈을 실제로 임포트하지 않고 spec만 조회해 yt_dlp까지 로드되는
    부작용을 막는다. 테스트가 monkeypatch로 제어하는 seam이다.
    """
    try:
        return importlib.util.find_spec(_PLUGIN_MODULE) is not None
    except (ModuleNotFoundError, ValueError):
        # 부모 패키지 없음(find_spec 제약) 등 — 미설치로 간주
        return False


def _deno_path() -> str | None:
    """PATH에서 Deno 런타임 실행 파일 위치를 찾는다."""
    return shutil.which("deno")


def get_pot_args() -> list[str]:
    """yt-dlp에 전달할 PO 토큰 자동 발급 인자를 조립한다.

    Returns:
        yt-dlp CLI 인자 리스트. 비활성이거나 플러그인이 없으면 빈 리스트
        (수동 YOUTUBE_PO_TOKEN 경로가 그대로 작동한다).
    """
    if not settings.YOUTUBE_AUTO_POT:
        return []
    if not _plugin_available():
        # 플러그인 없는 환경 — 인자 없이 녹화가 계속 진행되게 한다
        return []
    args = [
        "--extractor-args",
        f"youtubepot-bgutilhttp:base_url={settings.YOUTUBE_POT_SERVER_URL}",
    ]
    deno = _deno_path()
    if deno:
        # Deno 런타임 경로 전달(브리프 Ruling 2 계약) — 스크립트 코드가 확보된
        # 환경의 script 모드 폴백용 인자다. 본 앱 이미지엔 스크립트가 없어 실질
        # 발급 소스는 HTTP 사이드카가 유일하다(T1 §3.3).
        args.extend(["--js-runtimes", f"deno:{deno}"])
    return args


def has_pot_provider() -> bool:
    """플러그인과 Deno 런타임이 모두 갖춰져 실제 발급이 가능한지 여부."""
    return _plugin_available() and _deno_path() is not None
