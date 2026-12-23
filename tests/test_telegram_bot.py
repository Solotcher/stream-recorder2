"""
Telegram Bot 단위 테스트 (Mock 기반)

Run: pytest tests/test_telegram_bot.py -v
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.utils.telegram_bot import (
    escape_html,
    send_error_alert,
    send_telegram_message,
)

# ═══════════════════════════════════════════════════════════════════════════
# escape_html
# ═══════════════════════════════════════════════════════════════════════════


class TestEscapeHtml:
    def test_escapes_ampersand_first(self):
        """&가 가장 먼저 &amp;로 이스케이프되어야 함 (< > 중복 치환 방지)"""
        assert escape_html("a&b") == "a&amp;b"

    def test_escapes_less_than(self):
        assert escape_html("<tag>") == "&lt;tag&gt;"

    def test_escapes_all_special_chars(self):
        assert escape_html("<a&b>") == "&lt;a&amp;b&gt;"

    def test_returns_same_for_normal_text(self):
        assert escape_html("hello world") == "hello world"

    def test_returns_empty_string_for_empty(self):
        assert escape_html("") == ""

    def test_handles_non_string_input(self):
        assert escape_html(42) == "42"
        assert escape_html(None) == "None"

    def test_does_not_double_escape_preexisting(self):
        """이미 &amp;가 포함된 텍스트에서 &는 다시 이스케이프됨 (단순 replace)"""
        assert escape_html("&amp;") == "&amp;amp;"
        assert escape_html("&lt;") == "&amp;lt;"

    def test_escapes_angle_brackets_separately(self):
        assert escape_html("<br clear=all>") == "&lt;br clear=all&gt;"


# ═══════════════════════════════════════════════════════════════════════════
# send_telegram_message
# ═══════════════════════════════════════════════════════════════════════════


class TestSendTelegramMessage:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("token,chat", [("", "123"), ("  ", "123"), ("test", "  ")])
    async def test_blank_credentials_never_connect(self, token, chat, monkeypatch):
        monkeypatch.setattr("app.utils.telegram_bot.settings.TELEGRAM_BOT_TOKEN", token)
        monkeypatch.setattr("app.utils.telegram_bot.settings.TELEGRAM_CHAT_ID", chat)
        monkeypatch.setattr("app.utils.telegram_bot.settings.DISCORD_WEBHOOK_URL", "")
        with patch("app.utils.telegram_bot.aiohttp.ClientSession") as client:
            assert await send_telegram_message("test") is False
            client.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_false_when_no_token(self):
        """토큰 미설정 시 False 반환"""
        with patch("app.utils.telegram_bot.settings") as mock_settings:
            mock_settings.TELEGRAM_BOT_TOKEN = ""
            mock_settings.TELEGRAM_CHAT_ID = "12345"
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("test")
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_no_chat_id(self):
        """Chat ID 미설정 시 False 반환"""
        with patch("app.utils.telegram_bot.settings") as mock_settings:
            mock_settings.TELEGRAM_BOT_TOKEN = "token"
            mock_settings.TELEGRAM_CHAT_ID = ""
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("test")
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_both_missing(self):
        with patch("app.utils.telegram_bot.settings") as mock_settings:
            mock_settings.TELEGRAM_BOT_TOKEN = ""
            mock_settings.TELEGRAM_CHAT_ID = ""
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("test")
        assert result is False

    @pytest.mark.asyncio
    async def test_sends_message_successfully(self):
        """200 응답 시 True 반환"""
        mock_response = AsyncMock()
        mock_response.status = 200

        # session.post(url, ...) → post_cm (async context manager)
        post_cm = AsyncMock()
        post_cm.__aenter__.return_value = mock_response

        mock_session = MagicMock()
        mock_session.post.return_value = post_cm

        # aiohttp.ClientSession() → session_cm (async context manager → mock_session)
        session_cm = AsyncMock()
        session_cm.__aenter__.return_value = mock_session

        with (
            patch("aiohttp.ClientSession", return_value=session_cm),
            patch("app.utils.telegram_bot.settings") as mock_settings,
        ):
            mock_settings.TELEGRAM_BOT_TOKEN = "test_token"
            mock_settings.TELEGRAM_CHAT_ID = "test_chat"
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("Hello")
        assert result is True
        mock_session.post.assert_called_once()
        call_url = mock_session.post.call_args[0][0]
        assert "test_token" in call_url

    @pytest.mark.asyncio
    async def test_returns_false_on_non_200(self):
        """비-200 응답 시 False 반환"""
        mock_response = AsyncMock()
        mock_response.status = 400
        mock_response.text = AsyncMock(return_value='{"ok":false}')

        post_cm = AsyncMock()
        post_cm.__aenter__.return_value = mock_response

        mock_session = MagicMock()
        mock_session.post.return_value = post_cm

        session_cm = AsyncMock()
        session_cm.__aenter__.return_value = mock_session

        with (
            patch("aiohttp.ClientSession", return_value=session_cm),
            patch("app.utils.telegram_bot.settings") as mock_settings,
        ):
            mock_settings.TELEGRAM_BOT_TOKEN = "test_token"
            mock_settings.TELEGRAM_CHAT_ID = "test_chat"
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("Hello")
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self):
        """네트워크 예외 발생 시 False 반환"""
        post_cm = AsyncMock()
        post_cm.__aenter__.side_effect = Exception("Connection error")

        mock_session = MagicMock()
        mock_session.post.return_value = post_cm

        session_cm = AsyncMock()
        session_cm.__aenter__.return_value = mock_session

        with (
            patch("aiohttp.ClientSession", return_value=session_cm),
            patch("app.utils.telegram_bot.settings") as mock_settings,
        ):
            mock_settings.TELEGRAM_BOT_TOKEN = "test_token"
            mock_settings.TELEGRAM_CHAT_ID = "test_chat"
            mock_settings.DISCORD_WEBHOOK_URL = ""
            result = await send_telegram_message("Hello")
        assert result is False


# ═══════════════════════════════════════════════════════════════════════════
# send_error_alert
# ═══════════════════════════════════════════════════════════════════════════


class TestSendErrorAlert:
    @pytest.mark.asyncio
    async def test_sends_formatted_message(self):
        """에러 알림 메시지 포맷이 올바르게 생성되는지 검증"""
        with patch("app.utils.telegram_bot.send_telegram_message", new=AsyncMock()) as mock_send:
            await send_error_alert("test_ch", "recorder.py:42", "Something broke")
        mock_send.assert_called_once()
        msg = mock_send.call_args[0][0]
        assert "test_ch" in msg
        assert "recorder.py:42" in msg
        assert "Something broke" in msg
        assert "시스템 에러 알림" in msg

    @pytest.mark.asyncio
    async def test_escapes_error_message(self):
        """error_msg 내 특수문자가 이스케이프되어야 함"""
        with patch("app.utils.telegram_bot.send_telegram_message", new=AsyncMock()) as mock_send:
            await send_error_alert("ch", "ctx", "<bad>&error</bad>")
        msg = mock_send.call_args[0][0]
        assert "&lt;bad&gt;&amp;error&lt;/bad&gt;" in msg
