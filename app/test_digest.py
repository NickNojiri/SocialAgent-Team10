"""Offline tests for /digest and the weekly digest loop — no gateway, no network."""

import json
from types import SimpleNamespace

import pytest

import bot

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _signing_key(monkeypatch):
    monkeypatch.setenv("SPOTBOT_SIGNING_KEY", "0" * 64)   # a test key, never a real one

EVENTS = [
    {"venue": "Taco Spot", "category": "food", "votes": 5, "schedule": "scheduled"},
    {"venue": "Rooftop Bar", "category": "drinks", "votes": 9, "schedule": None},
]


def _fake_digest(text_by_gid):
    calls = []

    async def fake(gid, *, weekly=False):
        calls.append((gid, weekly))
        value = text_by_gid.get(gid)
        if isinstance(value, Exception):
            raise value
        return value

    return fake, calls


class FakeChannel:
    def __init__(self, channel_id, guild_id):
        self.id = channel_id
        self.guild = SimpleNamespace(id=guild_id)
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, events, nights=2):
        self.events, self.nights = events, nights

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None):
        if url.endswith("/api/events"):
            return FakeResponse({"events": self.events})
        return FakeResponse({"nights": self.nights})


async def test_build_digest_ranks_by_votes(monkeypatch):
    monkeypatch.setattr(bot.httpx, "AsyncClient", lambda **kw: FakeClient(EVENTS))
    text = await bot.build_digest("99", weekly=True)
    lines = text.split("\n")
    assert lines[0].startswith("🗞️ **Weekly digest** — 2 spots")
    assert "Rooftop Bar" in lines[1] and "Taco Spot" in lines[2]   # 9 votes before 5
    assert "1 spot still waiting for a plan" in lines[-1]


async def test_build_digest_empty_catalog_is_none(monkeypatch):
    monkeypatch.setattr(bot.httpx, "AsyncClient", lambda **kw: FakeClient([]))
    assert await bot.build_digest("99") is None


async def test_weekly_posts_only_to_opted_in_channels(monkeypatch):
    a, b = FakeChannel(1, 10), FakeChannel(2, 20)
    channels = {1: a, 2: b}
    monkeypatch.setattr(bot, "WEEKLY_DIGEST_CHANNELS", {1})
    monkeypatch.setattr(bot.bot, "get_channel", lambda cid: channels.get(cid))
    fake, calls = _fake_digest({"10": "digest A", "20": "digest B"})
    monkeypatch.setattr(bot, "build_digest", fake)

    assert await bot.post_weekly_digests() == 1
    assert a.sent == ["digest A"] and b.sent == []
    assert calls == [("10", True)]


async def test_weekly_skips_empty_failed_and_missing(monkeypatch):
    empty, broken = FakeChannel(1, 10), FakeChannel(2, 20)
    channels = {1: empty, 2: broken}   # channel 3 was deleted
    monkeypatch.setattr(bot, "WEEKLY_DIGEST_CHANNELS", {1, 2, 3})
    monkeypatch.setattr(bot.bot, "get_channel", lambda cid: channels.get(cid))
    fake, _ = _fake_digest({"10": None, "20": RuntimeError("catalog down")})
    monkeypatch.setattr(bot, "build_digest", fake)

    assert await bot.post_weekly_digests() == 0
    assert empty.sent == [] and broken.sent == []


async def test_loop_only_posts_on_fridays(monkeypatch):
    posted = []

    async def fake_post():
        posted.append(True)
        return 1

    monkeypatch.setattr(bot, "post_weekly_digests", fake_post)

    class Thursday(bot.datetime):
        @classmethod
        def now(cls, tz=None):
            return bot.datetime(2026, 12, 17, 10, tzinfo=tz)

    class Friday(bot.datetime):
        @classmethod
        def now(cls, tz=None):
            return bot.datetime(2026, 12, 18, 10, tzinfo=tz)

    monkeypatch.setattr(bot, "datetime", Thursday)
    await bot.weekly_digest_loop.coro()
    assert posted == []
    monkeypatch.setattr(bot, "datetime", Friday)
    await bot.weekly_digest_loop.coro()
    assert posted == [True]


async def test_toggle_command_and_config_round_trip(monkeypatch, tmp_path):
    cfg = tmp_path / "channels.json"
    monkeypatch.setattr(bot, "CONFIG_FILE", cfg)
    monkeypatch.setattr(bot, "WEEKLY_DIGEST_CHANNELS", set())
    replies = []
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=99),
        channel_id=7,
        response=SimpleNamespace(send_message=lambda msg, **kw: _record(replies, msg)),
    )

    await bot.weekly_digest_command.callback(interaction, "on")
    assert bot.WEEKLY_DIGEST_CHANNELS == {7}
    assert json.loads(cfg.read_text(encoding="utf-8"))["weekly_digest"] == [7]

    monkeypatch.setattr(bot, "WEEKLY_DIGEST_CHANNELS", set())
    bot.load_config()
    assert bot.WEEKLY_DIGEST_CHANNELS == {7}

    await bot.weekly_digest_command.callback(interaction, "off")
    assert bot.WEEKLY_DIGEST_CHANNELS == set()
    assert "Friday" in replies[0] and "off" in replies[1]


async def _record(replies, msg):
    replies.append(msg)
