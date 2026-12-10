import contextlib
import json
import os
import urllib.request

from app.core.config import settings
from app.core.logger import logger

COOKIE_FILE = os.path.join(settings.DATA_DIR, "cookies.json")


def _set_secure_permissions(file_path: str) -> None:
    """
    쿠키 파일에 Unix 시스템에서 0o600 권한을 설정한다.
    Windows에서는 os.chmod가 부분적으로만 적용되어 추가 보안을 제공하지 않을 수 있음.
    """
    with contextlib.suppress(OSError, NotImplementedError):
        os.chmod(file_path, 0o600)


def load_all_cookies() -> dict[str, dict[str, str]]:
    """모든 플랫폼의 쿠키 딕셔너리 리드. 쿠키 파일 권한 검증."""
    if not os.path.exists(COOKIE_FILE):
        return {}
    try:
        _verify_cookie_file_permissions()
        with open(COOKIE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"쿠키 파일 로드 실패: {e}")
        return {}


def _verify_cookie_file_permissions() -> None:
    """쿠키 파일이 0o600 미만이면 경고."""
    if not hasattr(os, "stat"):
        return
    try:
        st = os.stat(COOKIE_FILE)
        mode = st.st_mode & 0o777
        if mode & 0o044:
            logger.warning(f"쿠키 파일 권한이 너무 느슨합니다 (현재={oct(mode)}). chmod 600 권장.")
    except OSError:
        pass


def save_all_cookies(cookie_data: dict[str, dict[str, str]]) -> bool:
    try:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(cookie_data, f, indent=4, ensure_ascii=False)
        _set_secure_permissions(COOKIE_FILE)
        return True
    except Exception as e:
        logger.error(f"쿠키 파일 저장 실패: {e}")
        return False


def get_platform_cookies(platform: str) -> dict[str, str]:
    """특정 플랫폼(chzzk, soop 등)의 쿠키 조회"""
    data = load_all_cookies()
    return data.get(platform, {})


def update_platform_cookies(platform: str, new_cookies: dict[str, str]) -> None:
    data = load_all_cookies()
    data[platform] = new_cookies
    save_all_cookies(data)
    logger.info(f"{platform} 플랫폼 쿠키가 업데이트 되었습니다.")


# ─── Cookie validation ──────────────────────────────────────────────────────


def build_chzzk_cookie_header(cookies: dict | None) -> str:
    """chzzk 쿠키 딕셔너리에서 NID_AUT/NID_SES를 추출해 Cookie 헤더 문자열 생성"""
    if not cookies or not isinstance(cookies, dict):
        return ""
    parts = []
    for key in ("NID_AUT", "NID_SES"):
        val = str(cookies.get(key, "") or "").strip()
        if val:
            parts.append(f"{key}={val}")
    return "; ".join(parts)


def validate_chzzk_cookie(cookies: dict | None = None, timeout: int = 5) -> dict:
    if cookies is None:
        all_cookies = load_all_cookies()
        cookies = all_cookies.get("chzzk", {}) if isinstance(all_cookies, dict) else {}

    nid_aut = str(cookies.get("NID_AUT", "") or "").strip()
    nid_ses = str(cookies.get("NID_SES", "") or "").strip()
    if not nid_aut or not nid_ses:
        return {
            "ok": False,
            "status": "missing",
            "message": "NID_AUT / NID_SES 쿠키값을 모두 입력해야 합니다.",
        }

    headers = _build_chzzk_verify_headers(cookies)
    resp = _call_chzzk_verify_api(headers, timeout)
    if isinstance(resp, dict):
        return resp
    return _parse_chzzk_cookie_response(resp)


def _build_chzzk_verify_headers(cookies: dict) -> dict:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://chzzk.naver.com",
        "Cookie": build_chzzk_cookie_header(cookies),
    }


def _call_chzzk_verify_api(headers: dict, timeout: int = 5):
    chzzk_user_status_api = "https://comm-api.game.naver.com/nng_main/v1/user/getUserStatus"
    try:
        import httpx

        return httpx.get(chzzk_user_status_api, headers=headers, timeout=timeout)
    except ImportError:
        import requests as req

        return req.get(chzzk_user_status_api, headers=headers, timeout=timeout)
    except Exception as e:
        return {
            "ok": False,
            "status": "network_error",
            "message": f"쿠키 확인 중 네트워크 오류: {e}",
        }


def _parse_chzzk_cookie_response(resp) -> dict:
    if resp.status_code in (401, 403):
        return {
            "ok": False,
            "status": "expired",
            "message": "쿠키가 만료되었거나 로그인이 필요합니다.",
            "http_status": resp.status_code,
        }
    if resp.status_code != 200:
        return {
            "ok": False,
            "status": "unknown_response",
            "message": f"API 응답 {resp.status_code}",
            "http_status": resp.status_code,
        }
    try:
        data = resp.json()
    except Exception:
        return {
            "ok": False,
            "status": "invalid_json",
            "message": "API 응답을 JSON으로 해석할 수 없습니다.",
        }
    content = data.get("content") if isinstance(data, dict) else None
    logged_in = content.get("loggedIn") if isinstance(content, dict) else False
    user_id_hash = str(content.get("userIdHash") or "").strip() if isinstance(content, dict) else ""
    if logged_in is True and user_id_hash:
        return {"ok": True, "status": "valid", "message": "치지직 쿠키가 정상으로 확인되었습니다."}
    return {
        "ok": False,
        "status": "not_logged_in",
        "message": "응답은 정상이나 로그인 사용자 정보가 확인되지 않았습니다.",
    }


# ─── SOOP 쿠키 검증 (2026-11-17 — 19+ 성인 인증 방송 지원) ──────────────────

_SOOP_LIVE_API = "https://live.sooplive.co.kr/afreeca/player_live_api.php"
# 19+ 방송 검증 프로브 채널 — RESULT 판정으로 쿠키 유효성 확인
# (2026-11-17 실측: 유효 쿠키=1, 만료/미인증=-6). 채널 ID는 운영자별 설정
# (data/.env의 SOOP_PROBE_CHANNEL)으로 주입 — 코드에 특정 방송인을 고정하지 않는다.


def _probe_live_api(bid: str, cookie_header: str) -> dict:
    """SOOP player_live_api 호출 (테스트 주입용 분리)."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Origin": "https://play.sooplive.co.kr",
        "Referer": "https://play.sooplive.co.kr/",
        "Content-Type": "application/x-www-form-urlencoded",
        "Cookie": cookie_header,
    }
    req = urllib.request.Request(
        _SOOP_LIVE_API,
        data=f"bid={bid}&bno=&type=live&player_type=html5".encode(),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def validate_soop_cookie(
    cookies: dict | None = None,
    timeout: int = 10,
    probe_channel: str | None = None,
) -> dict:
    """SOOP 쿠키(성인 인증) 유효성을 검사한다 — 19+ 라이브 채널 프로브 방식.

    쿠키가 유효하면 19+ 방송의 player_live_api가 RESULT=1을 반환하고,
    만료/미인증이면 RESULT=-6(오프라인 위장)을 반환한다(2026-11-17 실측).
    프로브 채널은 SOOP_PROBE_CHANNEL 설정으로 주입하며, 미설정이면 판정
    불가(unverifiable)로 생략한다. 프로브 채널이 오프라인이면 판정
    불가(unverifiable) — 중립 결과로 사용자에게 재검사를 안내한다.
    """
    if cookies is None:
        all_cookies = load_all_cookies()
        cookies = all_cookies.get("soop", {}) if isinstance(all_cookies, dict) else {}

    if not str(cookies.get("AuthTicket", "") or "").strip():
        return {
            "ok": False,
            "status": "missing",
            "message": "SOOP 로그인 쿠키(AuthTicket)가 없습니다. 보안 탭에서 쿠키를 입력하세요.",
        }

    probe = (probe_channel or settings.SOOP_PROBE_CHANNEL).strip()
    if not probe:
        return {
            "ok": False,
            "status": "unverifiable",
            "message": "SOOP_PROBE_CHANNEL 미설정 — 19+ 검증을 생략합니다(설정 후 재검사).",
        }

    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
    try:
        data = _probe_live_api(probe, cookie_header)
    except TimeoutError:
        return {
            "ok": False,
            "status": "timeout",
            "message": "쿠키 확인 요청이 시간 초과되었습니다.",
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": "network_error",
            "message": f"쿠키 확인 중 네트워크 오류: {exc}",
        }

    channel = (data or {}).get("CHANNEL") or {}
    result = channel.get("RESULT")
    if result == 1:
        return {
            "ok": True,
            "status": "valid",
            "message": "SOOP 쿠키가 유효합니다 (성인 인증 통과).",
        }
    if result == -6:
        return {
            "ok": False,
            "status": "expired_or_insufficient",
            "message": (
                "쿠키가 만료되었거나 성인 인증이 안 된 계정입니다 — "
                "SOOP에서 성인 인증 후 쿠키를 다시 입력하세요."
            ),
        }
    return {
        "ok": False,
        "status": "unverifiable",
        "message": "프로브 채널이 오프라인이어서 쿠키 유효성을 판정할 수 없습니다 (나중에 다시 검사).",
    }


def parse_raw_cookie(raw_text: str) -> dict[str, str]:
    """Netscape, JSON(EditThisCookie), 일반 헤더 문자열 형태 클립보드 쿠키 자동 파싱 유틸리티"""
    cookies = {}
    raw_text = raw_text.strip()

    if not raw_text:
        return cookies

    # 1. JSON Array (EditThisCookie format)
    if raw_text.startswith("[") and raw_text.endswith("]"):
        try:
            json_cookies = json.loads(raw_text)
            for c in json_cookies:
                if "name" in c and "value" in c:
                    cookies[c["name"]] = c["value"]
            return cookies
        except json.JSONDecodeError:
            pass  # JSON 포맷이 아니면 아래 로직 진행

    # 2. Netscape / Semicolon Format
    import re

    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # 탭이나 두 번 이상의 연속된 공백으로 구분된 Netscape 포맷 매칭
        parts = re.split(r"\t+|\s{2,}", line)
        if len(parts) >= 7:
            # Netscape format: domain, flag, path, secure, expiration, name, value
            cookies[parts[5]] = parts[6]
        elif "=" in line and not line.startswith("."):
            # 헤더에 들어가는 "name=value; name2=value2" 형태
            for pair in line.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    cookies[k.strip()] = v.strip()
    return cookies
