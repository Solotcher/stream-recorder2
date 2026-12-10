"""Discord 웹훅 동시 발송 계약 (quick-wins #6)."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _FakeResponse:
    status = 204

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, **kwargs):
        _FakeSession.calls.append((url, kwargs))
        return _FakeResponse()

    calls = []


@pytest.mark.asyncio
async def test_discord_posts_plain_text_when_configured(monkeypatch):
    from app.utils import telegram_bot as tb

    _FakeSession.calls = []
    monkeypatch.setattr(tb.settings, "TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(tb.settings, "TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(tb.settings, "DISCORD_WEBHOOK_URL", "https://discord/webhook")
    monkeypatch.setattr(tb.aiohttp, "ClientSession", _FakeSession)
    # 텔레그램 HTTP도 같은 FakeSession을 타므로 성공(200)으로 맞춘다
    _FakeResponse.status = 200

    ok = await tb.send_telegram_message("<b>테스트</b> 알림")

    assert ok is True
    discord = [c for c in _FakeSession.calls if "discord/webhook" in c[0]]
    assert len(discord) == 1
    content = discord[0][1]["json"]["content"]
    assert "테스트" in content and "<b>" not in content


@pytest.mark.asyncio
async def test_discord_skipped_when_unset(monkeypatch):
    from app.utils import telegram_bot as tb

    _FakeSession.calls = []
    monkeypatch.setattr(tb.settings, "TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setattr(tb.settings, "TELEGRAM_CHAT_ID", "123")
    monkeypatch.setattr(tb.settings, "DISCORD_WEBHOOK_URL", "")
    monkeypatch.setattr(tb.aiohttp, "ClientSession", _FakeSession)
    _FakeResponse.status = 200

    ok = await tb.send_telegram_message("본문")

    assert ok is True
    assert not [c for c in _FakeSession.calls if "discord/webhook" in c[0]]
