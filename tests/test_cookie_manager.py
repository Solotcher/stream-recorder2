"""
Cookie Manager 단위 테스트 (Mock 기반)

Run: pytest tests/test_cookie_manager.py -v
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import MagicMock, mock_open, patch

from app.utils.cookie_manager import (
    _build_chzzk_verify_headers,
    _call_chzzk_verify_api,
    _parse_chzzk_cookie_response,
    _set_secure_permissions,
    _verify_cookie_file_permissions,
    build_chzzk_cookie_header,
    get_platform_cookies,
    load_all_cookies,
    parse_raw_cookie,
    save_all_cookies,
    update_platform_cookies,
    validate_chzzk_cookie,
)

# ═══════════════════════════════════════════════════════════════════════════
# _set_secure_permissions
# ═══════════════════════════════════════════════════════════════════════════


class TestSetSecurePermissions:
    def test_calls_chmod_600(self):
        with patch("app.utils.cookie_manager.os.chmod") as mock_chmod:
            _set_secure_permissions("/tmp/test.json")
        mock_chmod.assert_called_once_with("/tmp/test.json", 0o600)

    def test_suppresses_os_error(self):
        with patch("app.utils.cookie_manager.os.chmod", side_effect=OSError):
            _set_secure_permissions("/tmp/test.json")  # should not raise

    def test_suppresses_not_implemented_error(self):
        with patch("app.utils.cookie_manager.os.chmod", side_effect=NotImplementedError):
            _set_secure_permissions("/tmp/test.json")  # should not raise


# ═══════════════════════════════════════════════════════════════════════════
# load_all_cookies
# ═══════════════════════════════════════════════════════════════════════════


class TestLoadAllCookies:
    @patch("app.utils.cookie_manager.os.path.exists", return_value=False)
    def test_returns_empty_dict_when_file_missing(self, _):
        assert load_all_cookies() == {}

    @patch("app.utils.cookie_manager.os.path.exists", return_value=True)
    @patch("builtins.open", new_callable=mock_open, read_data='{"chzzk": {"NID_AUT": "abc"}}')
    @patch("app.utils.cookie_manager._verify_cookie_file_permissions")
    def test_loads_cookies_successfully(self, mock_verify, mock_file, _):
        result = load_all_cookies()
        assert result == {"chzzk": {"NID_AUT": "abc"}}
        mock_verify.assert_called_once()

    @patch("app.utils.cookie_manager.os.path.exists", return_value=True)
    @patch("builtins.open", new_callable=mock_open, read_data="invalid json")
    @patch("app.utils.cookie_manager._verify_cookie_file_permissions")
    def test_returns_empty_on_json_error(self, mock_verify, mock_file, _):
        assert load_all_cookies() == {}


# ═══════════════════════════════════════════════════════════════════════════
# _verify_cookie_file_permissions
# ═══════════════════════════════════════════════════════════════════════════


class TestVerifyCookieFilePermissions:
    @patch("app.utils.cookie_manager.os.stat")
    def test_warns_on_loose_permissions(self, mock_stat):
        mock_stat.return_value.st_mode = 0o100644  # rw-r--r--
        with patch("app.utils.cookie_manager.logger.warning") as mock_warn:
            _verify_cookie_file_permissions()
        mock_warn.assert_called_once()

    @patch("app.utils.cookie_manager.os.stat")
    def test_no_warning_on_strict_permissions(self, mock_stat):
        mock_stat.return_value.st_mode = 0o100600  # rw-------
        with patch("app.utils.cookie_manager.logger.warning") as mock_warn:
            _verify_cookie_file_permissions()
        mock_warn.assert_not_called()

    @patch("app.utils.cookie_manager.os.stat", side_effect=OSError)
    def test_suppresses_os_error(self, mock_stat):
        _verify_cookie_file_permissions()  # should not raise


# ═══════════════════════════════════════════════════════════════════════════
# save_all_cookies
# ═══════════════════════════════════════════════════════════════════════════


class TestSaveAllCookies:
    @patch("builtins.open", new_callable=mock_open)
    @patch("app.utils.cookie_manager._set_secure_permissions")
    def test_saves_successfully(self, mock_perm, mock_file):
        data = {"chzzk": {"NID_AUT": "abc"}}
        assert save_all_cookies(data) is True
        mock_perm.assert_called_once()

    @patch("builtins.open", side_effect=PermissionError("denied"))
    def test_returns_false_on_write_error(self, mock_file):
        assert save_all_cookies({"chzzk": {}}) is False


# ═══════════════════════════════════════════════════════════════════════════
# get_platform_cookies
# ═══════════════════════════════════════════════════════════════════════════


class TestGetPlatformCookies:
    @patch("app.utils.cookie_manager.load_all_cookies", return_value={"chzzk": {"key": "val"}})
    def test_returns_platform_cookies(self, _):
        assert get_platform_cookies("chzzk") == {"key": "val"}

    @patch("app.utils.cookie_manager.load_all_cookies", return_value={})
    def test_returns_empty_dict_for_missing_platform(self, _):
        assert get_platform_cookies("soop") == {}


# ═══════════════════════════════════════════════════════════════════════════
# update_platform_cookies
# ═══════════════════════════════════════════════════════════════════════════


class TestUpdatePlatformCookies:
    @patch("app.utils.cookie_manager.load_all_cookies", return_value={})
    @patch("app.utils.cookie_manager.save_all_cookies", return_value=True)
    def test_adds_and_saves(self, mock_save, _):
        update_platform_cookies("chzzk", {"NID_AUT": "abc"})
        mock_save.assert_called_once_with({"chzzk": {"NID_AUT": "abc"}})

    @patch("app.utils.cookie_manager.load_all_cookies", return_value={"soop": {"old": "val"}})
    @patch("app.utils.cookie_manager.save_all_cookies", return_value=True)
    def test_merges_with_existing(self, mock_save, _):
        update_platform_cookies("chzzk", {"NID_AUT": "abc"})
        mock_save.assert_called_once_with({"soop": {"old": "val"}, "chzzk": {"NID_AUT": "abc"}})

    @patch("app.utils.cookie_manager.load_all_cookies", return_value={"chzzk": {"old": "val"}})
    @patch("app.utils.cookie_manager.save_all_cookies", return_value=True)
    def test_overwrites_existing_platform(self, mock_save, _):
        update_platform_cookies("chzzk", {"NID_AUT": "new"})
        mock_save.assert_called_once_with({"chzzk": {"NID_AUT": "new"}})


# ═══════════════════════════════════════════════════════════════════════════
# build_chzzk_cookie_header
# ═══════════════════════════════════════════════════════════════════════════


class TestBuildChzzkCookieHeader:
    def test_returns_empty_for_none(self):
        assert build_chzzk_cookie_header(None) == ""

    def test_returns_empty_for_empty_dict(self):
        assert build_chzzk_cookie_header({}) == ""

    def test_returns_semicolon_separated(self):
        result = build_chzzk_cookie_header({"NID_AUT": "aut_val", "NID_SES": "ses_val"})
        assert "NID_AUT=aut_val" in result
        assert "NID_SES=ses_val" in result
        assert result.count("; ") == 1

    def test_skips_empty_values(self):
        result = build_chzzk_cookie_header({"NID_AUT": "", "NID_SES": "ses_val"})
        assert "NID_AUT=" not in result
        assert "NID_SES=ses_val" in result


# ═══════════════════════════════════════════════════════════════════════════
# _build_chzzk_verify_headers
# ═══════════════════════════════════════════════════════════════════════════


class TestBuildChzzkVerifyHeaders:
    def test_returns_expected_structure(self):
        cookies = {"NID_AUT": "a", "NID_SES": "b"}
        headers = _build_chzzk_verify_headers(cookies)
        assert headers["User-Agent"].startswith("Mozilla")
        assert headers["Accept"] == "application/json, text/plain, */*"
        assert headers["Referer"] == "https://chzzk.naver.com/"
        assert headers["Origin"] == "https://chzzk.naver.com"
        assert "NID_AUT=a; NID_SES=b" in headers["Cookie"]


# ═══════════════════════════════════════════════════════════════════════════
# _call_chzzk_verify_api
# ═══════════════════════════════════════════════════════════════════════════


class TestCallChzzkVerifyApi:
    @patch("httpx.get")
    def test_uses_httpx_when_available(self, mock_get):
        mock_get.return_value = "httpx_response"
        result = _call_chzzk_verify_api({"Cookie": "x"})
        assert result == "httpx_response"

    def test_falls_back_to_requests(self):
        import builtins

        real_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "httpx":
                raise ImportError(f"No module named {name}")
            return real_import(name, *args, **kwargs)

        with (
            patch.object(builtins, "__import__", side_effect=mock_import),
            patch("requests.get") as mock_get,
        ):
            mock_get.return_value = "requests_response"
            result = _call_chzzk_verify_api({"Cookie": "x"})
            assert result == "requests_response"

    @patch("httpx.get")
    def test_returns_error_dict_on_exception(self, mock_get):
        mock_get.side_effect = Exception("Connection refused")
        result = _call_chzzk_verify_api({"Cookie": "x"})
        assert result["ok"] is False
        assert result["status"] == "network_error"


# ═══════════════════════════════════════════════════════════════════════════
# _parse_chzzk_cookie_response
# ═══════════════════════════════════════════════════════════════════════════


class TestParseChzzkCookieResponse:
    def test_401_returns_expired(self):
        resp = MagicMock()
        resp.status_code = 401
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is False
        assert result["status"] == "expired"

    def test_403_returns_expired(self):
        resp = MagicMock()
        resp.status_code = 403
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is False
        assert result["status"] == "expired"

    def test_other_non_200_returns_unknown(self):
        resp = MagicMock()
        resp.status_code = 500
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is False
        assert result["status"] == "unknown_response"

    def test_200_with_valid_login(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"content": {"loggedIn": True, "userIdHash": "hash123"}}
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is True
        assert result["status"] == "valid"

    def test_200_without_login(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"content": {"loggedIn": False, "userIdHash": ""}}
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is False
        assert result["status"] == "not_logged_in"

    def test_200_invalid_json(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.side_effect = ValueError("bad json")
        result = _parse_chzzk_cookie_response(resp)
        assert result["ok"] is False
        assert result["status"] == "invalid_json"


# ═══════════════════════════════════════════════════════════════════════════
# validate_chzzk_cookie
# ═══════════════════════════════════════════════════════════════════════════


class TestValidateChzzkCookie:
    def test_returns_missing_when_no_nid_aut(self):
        result = validate_chzzk_cookie({"NID_SES": "ses"})
        assert result["ok"] is False
        assert result["status"] == "missing"

    def test_returns_missing_when_no_nid_ses(self):
        result = validate_chzzk_cookie({"NID_AUT": "aut"})
        assert result["ok"] is False
        assert result["status"] == "missing"

    @patch("app.utils.cookie_manager._call_chzzk_verify_api")
    @patch("app.utils.cookie_manager._parse_chzzk_cookie_response")
    def test_happy_path(self, mock_parse, mock_call):
        mock_call.return_value = "raw_response"
        mock_parse.return_value = {"ok": True, "status": "valid"}
        result = validate_chzzk_cookie({"NID_AUT": "aut", "NID_SES": "ses"})
        assert result["ok"] is True
        mock_call.assert_called_once()
        mock_parse.assert_called_once_with("raw_response")

    @patch("app.utils.cookie_manager._call_chzzk_verify_api")
    def test_direct_dict_response(self, mock_call):
        mock_call.return_value = {"ok": False, "status": "network_error"}
        result = validate_chzzk_cookie({"NID_AUT": "aut", "NID_SES": "ses"})
        assert result["status"] == "network_error"

    @patch(
        "app.utils.cookie_manager.load_all_cookies",
        return_value={"chzzk": {"NID_AUT": "a", "NID_SES": "b"}},
    )
    @patch("app.utils.cookie_manager._call_chzzk_verify_api")
    @patch(
        "app.utils.cookie_manager._parse_chzzk_cookie_response",
        return_value={"ok": True, "status": "valid"},
    )
    def test_loads_from_stored_cookies_when_none_passed(self, mock_parse, mock_call, _):
        result = validate_chzzk_cookie()
        assert result["ok"] is True


# ═══════════════════════════════════════════════════════════════════════════
# parse_raw_cookie
# ═══════════════════════════════════════════════════════════════════════════


class TestParseRawCookie:
    def test_returns_empty_for_empty_string(self):
        assert parse_raw_cookie("") == {}

    def test_returns_empty_for_whitespace(self):
        assert parse_raw_cookie("   ") == {}

    def test_parses_json_array_format(self):
        raw = '[{"name": "NID_AUT", "value": "abc"}, {"name": "NID_SES", "value": "def"}]'
        result = parse_raw_cookie(raw)
        assert result == {"NID_AUT": "abc", "NID_SES": "def"}

    def test_parses_semicolon_format(self):
        raw = "NID_AUT=abc; NID_SES=def"
        result = parse_raw_cookie(raw)
        assert result == {"NID_AUT": "abc", "NID_SES": "def"}

    def test_parses_netscape_format(self):
        raw = ".domain.com\tTRUE\t/\tFALSE\t0\tNID_AUT\tabc"
        result = parse_raw_cookie(raw)
        assert result == {"NID_AUT": "abc"}

    def test_json_decode_error_falls_back_to_text(self):
        # JSON이 아니더라도 "["로 시작하면 일단 JSON 시도, 실패 후 key=value fallback
        raw = "[not really json]\nNID_AUT=abc"
        result = parse_raw_cookie(raw)
        assert result == {"NID_AUT": "abc"}

    def test_skips_comments_in_netscape(self):
        raw = "# Netscape HTTP Cookie File\n.domain.com\tTRUE\t/\tFALSE\t0\tNID_AUT\tabc"
        result = parse_raw_cookie(raw)
        assert result == {"NID_AUT": "abc"}

    def test_ignores_dot_prefixed_lines_in_key_value_parsing(self):
        raw = ".example.com"
        result = parse_raw_cookie(raw)
        assert result == {}


# ─── SOOP 쿠키 검증 (2026-11-17 — 19+ 성인 인증 방송 지원) ──────────────────


@pytest.fixture(autouse=True)
def _probe_channel_configured(monkeypatch):
    """프로브 채널은 설정 주입값 — 이 파일의 검증 테스트는 설정된 상태를 전제한다."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "SOOP_PROBE_CHANNEL", "probe_bj")


def test_validate_soop_cookie_valid():
    """RESULT=1(성인 인증 통과) → ok True."""
    with patch(
        "app.utils.cookie_manager._probe_live_api",
        return_value={"CHANNEL": {"RESULT": 1, "TITLE": "t"}},
    ):
        from app.utils.cookie_manager import validate_soop_cookie

        r = validate_soop_cookie(cookies={"AuthTicket": "v"})
    assert r["ok"] is True
    assert r["status"] == "valid"


def test_validate_soop_cookie_expired_returns_minus6():
    """RESULT=-6(성인 게이트) → 만료/미인증 안내."""
    with patch(
        "app.utils.cookie_manager._probe_live_api",
        return_value={"CHANNEL": {"RESULT": -6}},
    ):
        from app.utils.cookie_manager import validate_soop_cookie

        r = validate_soop_cookie(cookies={"AuthTicket": "v"})
    assert r["ok"] is False
    assert r["status"] == "expired_or_insufficient"


def test_validate_soop_cookie_unverifiable_when_offline(tmp_path):
    """프로브 채널 RESULT=0(방송 종료) → 판정 불가(중립)."""
    with patch(
        "app.utils.cookie_manager._probe_live_api",
        return_value={"CHANNEL": {"RESULT": 0}},
    ):
        from app.utils.cookie_manager import validate_soop_cookie

        r = validate_soop_cookie(cookies={"AuthTicket": "v"})
    assert r["ok"] is False
    assert r["status"] == "unverifiable"


def test_validate_soop_cookie_missing_auth_ticket():
    from app.utils.cookie_manager import validate_soop_cookie

    r = validate_soop_cookie(cookies={"_ga": "x"})
    assert r["ok"] is False
    assert r["status"] == "missing"


def test_validate_soop_cookie_network_error_absorbed():
    with patch(
        "app.utils.cookie_manager._probe_live_api",
        side_effect=OSError("dns fail"),
    ):
        from app.utils.cookie_manager import validate_soop_cookie

        r = validate_soop_cookie(cookies={"AuthTicket": "v"})
    assert r["ok"] is False
    assert r["status"] == "network_error"
