"""The players' own words on the boss channel go to logs/feedback (features/feedback.py)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

import fakes
from altermmo.core import challenge, guards
from altermmo.core.scene import Scene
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


# -- !log ---------------------------------------------------------------------------------------

def _write(day: date, *rows: str) -> None:
    """Rows of ``day`` in the file of its month (``"HH:MM:SS | Nick (id) | text"``)."""
    path = feedback.file_for(datetime(day.year, day.month, 1))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        for row in rows:
            file.write(f"{day.isoformat()} {row}\n")


def _texts(channel) -> list[str]:
    return [message.content or "" for message in channel.messages]


async def test_log_works_only_on_a_private_channel(game, kept):
    admin = game.add_member("Alter")
    await feedback.show(Scene(bot=game.bot, channel=game.channel, author=admin), "3")
    assert _texts(game.channel)[-1] == feedback.MSG_NOT_PRIVATE
    assert feedback.is_private(game.bot, game.log_channel)
    assert not feedback.is_private(game.bot, game.channel)


async def test_log_of_the_last_days(game, kept):
    admin = game.add_member("Alter")
    today = datetime.now().date()
    _write(today, "10:00:00 | Ala (1) | dzisiaj fajnie", "11:30:05 | Ola (2) | <@1> lag | odpowiedź na: 5")
    _write(today - timedelta(days=1), "22:00:00 | Ela (3) | wczoraj")
    _write(today - timedelta(days=5), "08:00:00 | Iza (4) | dawno")
    scene = Scene(bot=game.bot, channel=game.log_channel, author=admin)
    await feedback.show(scene, "2")
    texts = _texts(game.log_channel)
    assert texts[0].startswith("📝") and "ostatnie 2 dni" in texts[0] and "(3 wiadomości)" in texts[0]
    body = "\n".join(texts[1:])
    assert "`10:00` **Ala**: dzisiaj fajnie" in body and "`22:00` **Ela**: wczoraj" in body
    assert "dawno" not in body
    assert body.index("wczoraj") < body.index("dzisiaj")            # oldest day first
    assert feedback.day_name(today) in body

    game.log_channel.messages.clear()
    await feedback.show(scene, "1")
    texts = _texts(game.log_channel)
    assert "dziś" in texts[0] and "(2 wiadomości)" in texts[0]


async def test_log_of_one_day_and_wrong_input(game, kept):
    admin = game.add_member("Alter")
    today = datetime.now().date()
    day = today - timedelta(days=2)
    _write(day, "12:00:00 | Ala (1) | tamten dzień")
    _write(today, "12:00:00 | Ala (1) | dziś")
    scene = Scene(bot=game.bot, channel=game.log_channel, author=admin)

    await feedback.show(scene, f"{day:%d.%m}")
    texts = _texts(game.log_channel)
    assert "(1 wiadomość)" in texts[0] and "tamten dzień" in texts[1] and "dziś" not in "\n".join(texts[1:])

    game.log_channel.messages.clear()
    await feedback.show(scene, (today - timedelta(days=3)).isoformat())
    assert _texts(game.log_channel) == [feedback.MSG_NOTHING.format(
        when=f"z dnia {feedback.day_name(today - timedelta(days=3))}")]

    game.log_channel.messages.clear()
    await feedback.show(scene, "wczoraj?")
    assert _texts(game.log_channel) == [feedback.MSG_USAGE]


async def test_log_menu_of_days(game, kept):
    admin = game.add_member("Alter")
    today = datetime.now().date()
    _write(today - timedelta(days=1), "09:00:00 | Ala (1) | z wczoraj")
    _write(today, "09:00:00 | Ola (2) | z dziś", "09:01:00 | Ola (2) | jeszcze")
    task = asyncio.ensure_future(feedback.show(Scene(bot=game.bot, channel=game.log_channel, author=admin), None))
    menu = await game.wait_for_buttons("pick", channel=game.log_channel)
    select = menu.button("pick")
    assert [option.label for option in select.options] == [feedback.day_name(today),
                                                           feedback.day_name(today - timedelta(days=1))]
    assert select.options[0].description == "2 wiadomości"
    await game.click(menu, admin, "pick", values=[(today - timedelta(days=1)).isoformat()])
    await task
    texts = _texts(game.log_channel)
    assert any("z wczoraj" in text for text in texts) and not any("z dziś" in text for text in texts)


async def test_log_menu_with_nothing_kept(game, kept):
    admin = game.add_member("Alter")
    await feedback.show(Scene(bot=game.bot, channel=game.log_channel, author=admin), "")
    assert _texts(game.log_channel) == [feedback.MSG_NOTHING_AT_ALL]


async def test_a_long_log_goes_as_a_file(game, kept, tmp_path):
    admin = game.add_member("Alter")
    today = datetime.now().date()
    _write(today, *(f"10:{i // 60:02d}:{i % 60:02d} | Ala (1) | {'bardzo długa wiadomość ' * 5}{i}"
                    for i in range(120)))
    await feedback.show(Scene(bot=game.bot, channel=game.log_channel, author=admin), "1")
    [message] = game.log_channel.messages
    assert "w pliku" in message.content and "(120 wiadomości)" in message.content and message.files
    assert not list((tmp_path / "feedback").glob("wybrane-*"))       # the temporary file is gone


def test_parse_day_and_chunks():
    today = date(2026, 12, 1)
    assert feedback.parse_day("30.11", today) == date(2026, 11, 30)
    assert feedback.parse_day("31.12", today) == date(2025, 12, 31)   # the latest one not after today
    assert feedback.parse_day("1.12", today) == date(2026, 12, 1)
    assert feedback.parse_day("29.02", today) is None                 # neither 2026 nor 2025 has it
    assert feedback.parse_day("2026-11-03", today) == date(2026, 11, 3)
    assert feedback.parse_day("03.11.2025", today) == date(2025, 11, 3)
    assert feedback.parse_day("32.11", today) is None and feedback.parse_day("abc", today) is None
    text = "\n".join(f"linia {i} " + "x" * 50 for i in range(200)) + "\n" + "y" * 4500
    parts = feedback.chunks(text, 1900)
    assert all(len(part) <= 1900 for part in parts)
    assert "".join(part.replace("\n", "") for part in parts) == text.replace("\n", "")


async def test_log_is_an_administrator_command(game, kept, monkeypatch):
    from altermmo.cogs.admin import AdminCog

    cog = AdminCog(game.bot)
    assert "log" in {command.name for command in cog.get_commands()}
    shown = []

    async def show(scene, argument):
        shown.append((scene.channel, argument))

    monkeypatch.setattr(feedback, "show", show)
    admin = game.add_member("Alter")
    ctx = SimpleNamespace(bot=game.bot, channel=game.log_channel, author=admin,
                          message=fakes.FakeMessage(game.log_channel, admin, "!log 3"))
    await cog.feedback_log.callback(cog, ctx, argument="3")
    assert shown == [(game.log_channel, "3")]
    # (Ordinary members are stopped by the cog's check - silently, like every command of the cog.)
    with pytest.raises(guards.SilentCheckFailure):
        await cog.cog_check(SimpleNamespace(author=game.add_member("Ala")))
