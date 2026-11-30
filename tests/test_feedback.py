"""The players' own words on the boss channel go to logs/feedback (features/feedback.py)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import fakes
from altermmo.core import challenge
from altermmo.features import feedback


@pytest.fixture
def kept(tmp_path, monkeypatch):
    """Feedback switched on into a temporary directory; returns a reader of everything written."""
    monkeypatch.setattr(feedback, "_directory", None)
    feedback.configure(tmp_path / "feedback")
    monkeypatch.setattr(challenge, "fight_on", lambda channel: False)

    def read() -> list[str]:
        files = sorted((tmp_path / "feedback").glob("feedback-*.txt"))
        return [row for path in files for row in path.read_text(encoding="utf-8").splitlines()]

    return read


async def _settle() -> None:
    await asyncio.sleep(0)


async def test_a_players_words_on_the_boss_channel_are_kept(game, kept):
    assert game.channel.id == game.bot.ids.boss_channel
    ala = game.add_member("Ala")
    message = game.say(ala, "Fajny ten żniwiarz,\nale za szybki")
    await _settle()
    rows = kept()
    assert len(rows) == 1
    row = rows[0]
    assert f"Ala ({ala.id})" in row
    assert "Fajny ten żniwiarz, ⏎ ale za szybki" in row
    assert row.startswith(message.created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S"))
    assert feedback.MARK_FIGHT not in row


async def test_commands_bots_and_other_channels_are_not_kept(game, kept):
    ala = game.add_member("Ala")
    other = fakes.FakeChannel(fakes.next_id(), game.guild, game.bot.fake_user, name="ogolny")
    game.say(ala, "!pomoc")
    game.say(ala, "$ping")
    game.say(ala, "witam", channel=other)
    game.say(game.bot.fake_user, "Boss się pojawił")
    game.say(ala, "   ")
    await _settle()
    assert kept() == []
    # ("!" as punctuation is chat, not a command.)
    game.say(ala, "!!! lag")
    await _settle()
    assert len(kept()) == 1


async def test_the_word_of_a_round_is_not_kept_but_a_sentence_in_a_fight_is(game, kept, monkeypatch):
    monkeypatch.setattr(challenge, "fight_on", lambda channel: True)
    ala = game.add_member("Ala")
    game.say(ala, "smok")
    await _settle()
    assert kept() == []
    game.say(ala, "znowu lag w walce")
    await _settle()
    rows = kept()
    assert len(rows) == 1 and rows[0].endswith(feedback.MARK_FIGHT)


async def test_attachments_and_replies_are_noted(game, kept):
    ala = game.add_member("Ala")
    message = fakes.FakeMessage(game.channel, ala, "zobacz",
                                attachments=[SimpleNamespace(url="https://cdn.example/a.png")])
    message.reference = SimpleNamespace(message_id=12345)
    assert feedback.heard(game.bot, message) is True
    row = kept()[0]
    assert f"{feedback.ATTACHMENTS}https://cdn.example/a.png" in row
    assert f"{feedback.REPLY_TO}12345" in row
    # A picture alone is kept too.
    assert feedback.heard(game.bot, fakes.FakeMessage(game.channel, ala, "",
                                                      attachments=[fakes.FakeAttachment()])) is True


async def test_switched_off_and_broken_never_raise(game, kept, monkeypatch, tmp_path):
    ala = game.add_member("Ala")
    message = fakes.FakeMessage(game.channel, ala, "hej")
    feedback.configure(None)
    assert feedback.heard(game.bot, message) is False

    def broken(_moment):
        raise OSError("disk full")

    feedback.configure(tmp_path / "elsewhere")
    monkeypatch.setattr(feedback, "file_for", broken)
    assert feedback.heard(game.bot, message) is False
