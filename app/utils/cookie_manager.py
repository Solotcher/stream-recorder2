import contextlib
import json
import os
from tempfile import NamedTemporaryFile

from app.core.config import settings
from app.core.logger import logger

COOKIE_FILE = os.path.join(settings.DATA_DIR, "cookies.json")
_last_permission_state: tuple[str, int] | None = None


def _set_secure_permissions(file_path: str) -> None:
    """
    쿠키 파일에 Unix 시스템에서 0o600 권한을 설정한다.
    Windows에서는 os.chmod가 부분적으로만 적용되어 추가 보안을 제공하지 않을 수 있음.
    """
    with contextlib.suppress(OSError, NotImplementedError):
        os.chmod(file_path, 0o600)


def load_all_cookies(*, strict: bool = False) -> dict[str, dict[str, str]]:
    """모든 플랫폼의 쿠키 딕셔너리 리드. 쿠키 파일 권한 검증."""
    try:
        with open(COOKIE_FILE, encoding="utf-8") as f:
            _verify_cookie_file_permissions()
            data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("쿠키 형식 오류")
            return data
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.error("쿠키 파일 로드 실패: %s", type(e).__name__)
        if strict:
            raise OSError("기존 쿠키를 읽을 수 없습니다.") from e
        return {}


def _verify_cookie_file_permissions() -> None:
    """파일 접근 권한이 바뀔 때만 경고한다."""
    global _last_permission_state
    try:
        mode = os.stat(COOKIE_FILE).st_mode & 0o777
    except OSError:
        return
    if _last_permission_state == (COOKIE_FILE, mode):
        return
    _last_permission_state = (COOKIE_FILE, mode)
    if mode & 0o066:
        logger.warning(
            "쿠키 파일 권한 확인 필요 (%s). 호스트의 데이터 폴더 및 파일 접근 권한을 확인하세요.",
            oct(mode),
        )


def save_all_cookies(cookie_data: dict[str, dict[str, str]]) -> bool:
    """같은 폴더에서 저장을 마친 후에만 기존 쿠키를 교체한다."""
    temp = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=os.path.dirname(COOKIE_FILE),
            prefix="runtime_cookies_",
            delete=False,
        ) as f:
            temp = f.name
            _set_secure_permissions(temp)
            json.dump(cookie_data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, COOKIE_FILE)
        return True
    except (OSError, TypeError, ValueError) as e:
        if temp:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp)
        logger.error("쿠키 파일 저장 실패: %s", type(e).__name__)
        return False


def get_platform_cookies(platform: str) -> dict[str, str]:
    """특정 플랫폼(chzzk 등)의 쿠키 조회"""
    data = load_all_cookies()
    return data.get(platform, {})


def update_platform_cookies(platform: str, new_cookies: dict[str, str]) -> None:
    data = load_all_cookies(strict=True)
    data[platform] = new_cookies
    if not save_all_cookies(data):
        raise OSError("쿠키 저장 실패")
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
