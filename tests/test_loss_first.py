"""The loss message comes first (owner, 2026-12-04), then the bookkeeping, then an edit completes it.

Owner: "very often someone sends a command, the right command, and only then the message 'nie zdążyłeś'
appears... send that message with the highest priority, and only then do everything else."  Every typed
fight's loss posts its plain text right after the verdict (``features/lossmsg.py``); the dust, the bond's
shared day, the traits, the shrine's loss perks and the bans come after it, and the same message is then
edited to carry the closing lines and "Wróć do Panelu gry" - exactly what it carried before.
"""

from __future__ import annotations

import logging
import re

import discord
import pytest

from altermmo.core import io
from altermmo.features import bond, boss, daily, deity, lossmsg, tower
from altermmo.features.traits import core as traits_core

from test_deity import fighter, has_panel, loot, panel, writes  # noqa: F401 - (loot: a fixture)
from test_panel_link import links, plain_loot, remember  # noqa: F401 - (plain_loot: autouse)
from test_tower import drops, skills  # noqa: F401 - (fixtures)

#: The traits' closing lines the fights get in these tests.
LINES = "\n🎭 **Ala**: towarzysz wzdycha nad porażką."


def is_prompt(message) -> bool:
    return bool(message.content) and re.match(r"^(~~)?\d+\. ", message.content) is not None


@pytest.fixture
def trait_lines(monkeypatch):
    monkeypatch.setattr(traits_core.TraitFight, "closing_text", lambda self, players=None: LINES)


@pytest.fixture
def at_bookkeeping(monkeypatch):
    """What the channel showed when the bookkeeping began (the bond's shared day: ``bond.credit_fighters``)."""
    seen: list[tuple[str, object]] = []
    real = bond.credit_fighters

    async def credit_fighters(scene, fighters):
        last = scene.channel.bot_messages[-1]
        seen.append((last.content, last.view))
        return await real(scene, fighters)

    monkeypatch.setattr(bond, "credit_fighters", credit_fighters)
    return seen


def after_the_last_round(channel) -> list:
    """The bot's messages after its last fight prompt."""
    messages = channel.bot_messages
    last_prompt = max(index for index, message in enumerate(messages) if is_prompt(message))
    return messages[last_prompt + 1:]


def completed_by_an_edit(message, text: str) -> None:
    """``message`` was posted plain and then edited (once) to carry ``text`` and the panel link."""
    assert message.content == text and len(links(message)) == 1
    assert len(message.edits) == 1 and set(message.edits[0]) >= {"content", "view"}


async def test_a_hunt_lost_by_a_timeout_says_so_first(game_db, monkeypatch, trait_lines, at_bookkeeping,
                                                      short_timeouts):
    """The owner's case: "nie zdążyłeś" is the first thing after the round, before any bookkeeping."""
    remember(game_db, True)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, silent_on_round=2)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is False
    after = after_the_last_round(game_db.channel)
    assert after[0].content.startswith(daily.MSG_TOO_SLOW_LOST)
    assert at_bookkeeping == [(daily.MSG_TOO_SLOW_LOST, None)]            # (plain, no link yet)
    completed_by_an_edit(after[0], daily.MSG_TOO_SLOW_LOST + LINES)
    assert after == [after[0]]                                            # (nothing else: the link is last)


async def test_a_lost_single_boss_fight_says_so_first(game_db, monkeypatch, trait_lines, at_bookkeeping):
    remember(game_db, True)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    result = await boss.single_fight(game_db.scene(hunter), hunter, 0, False, None)
    assert not result.won
    after = after_the_last_round(game_db.channel)
    assert at_bookkeeping == [(boss.MSG_MISTAKE_LOST, None)]
    completed_by_an_edit(after[0], boss.MSG_MISTAKE_LOST + LINES)
    assert after == [after[0]]


async def test_a_lost_tower_floor_says_so_first(game, skills, drops, trait_lines, at_bookkeeping):
    remember(game, True)
    hunter = game.add_member("Ala")
    game.auto_answer(hunter, wrong_on_round=2)
    assert await tower.tower_fight(game.scene(hunter), 3) is False
    after = after_the_last_round(game.channel)
    assert at_bookkeeping == [(tower.MSG_MISTAKE_LOST, None)]
    completed_by_an_edit(after[0], tower.MSG_MISTAKE_LOST + LINES)
    assert after == [after[0]]


async def test_a_lost_deity_fight_says_so_first(game_db, loot, trait_lines, at_bookkeeping):
    panel(game_db)
    ala = await fighter(game_db)
    writes(game_db, ala, wrong_on=2)
    assert not (await deity.fight(game_db.scene(ala), ala, None)).won
    after = after_the_last_round(game_db.channel)
    shown, view = at_bookkeeping[0]
    assert shown.startswith("📜 ") and "W księdze zapisano: *„" in shown and view is None
    assert after == [after[0]] and after[0].content == shown + LINES and has_panel(after[0])


async def test_a_failed_edit_posts_what_is_missing_and_keeps_the_link(game_db, monkeypatch, trait_lines, caplog):
    remember(game_db, True)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)

    async def broken_edit(**kwargs):
        raise RuntimeError("discord broke")

    def break_the_loss_edit(message):
        if message.content == daily.MSG_MISTAKE_LOST:
            message.edit = broken_edit

    game_db.channel.send_hooks.append(break_the_loss_edit)
    game_db.auto_answer(hunter, wrong_on_round=2)
    with caplog.at_level(logging.WARNING, logger="altermmo.features.daily"):
        assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is False
    loss, rest = after_the_last_round(game_db.channel)[0], after_the_last_round(game_db.channel)[1:]
    assert loss.content == daily.MSG_MISTAKE_LOST and links(loss) == []
    assert [message.content for message in rest] == [LINES.lstrip("\n")] and len(links(rest[0])) == 1
    assert "Could not complete the loss message by an edit" in caplog.text


async def test_the_completed_loss_message_still_fits_discords_limit(game_db, monkeypatch):
    remember(game_db, True)
    many = "".join(f"\n🐘 **Słoń {number}** zapamięta tę porażkę." for number in range(200))
    monkeypatch.setattr(traits_core.TraitFight, "closing_text", lambda self, players=None: many)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is False
    [loss] = after_the_last_round(game_db.channel)
    assert len(loss.content) <= 2000 and loss.content.startswith(daily.MSG_MISTAKE_LOST + "\n🐘 **Słoń 0**")
    assert (daily.MSG_MISTAKE_LOST + many).startswith(loss.content) and len(links(loss)) == 1


# -- lossmsg itself ---------------------------------------------------------------------------------

async def test_a_notice_after_the_loss_puts_the_link_under_a_message_of_its_own(game):
    before = len(game.channel.sent)
    loss = await lossmsg.announce(game.scene(), "Przegrana!")
    await io.send(game.channel, "🪙 obwieszczenie po walce")                   # (an Obol's notice, say)
    view = discord.ui.View(timeout=None)
    await loss.close("\n🎭 linia", view=view)
    sent = game.channel.sent[before:]
    assert [message.content for message in sent] == ["Przegrana!\n🎭 linia", "🪙 obwieszczenie po walce",
                                                     lossmsg.MSG_CLOSING]
    assert sent[0].view is None and sent[-1].view is view


async def test_a_loss_that_could_not_be_posted_is_posted_whole_at_the_end(game, caplog):
    before = len(game.channel.sent)
    game.channel.fail_with, game.channel.fail_sends = RuntimeError("discord broke"), 1   # (not retried)
    with caplog.at_level(logging.ERROR):
        loss = await lossmsg.announce(game.scene(), "Przegrana!")
    assert loss.message is None and len(game.channel.sent) == before
    await loss.close("\n🎭 linia")
    await loss.close("\n🎭 linia")                                             # (once only)
    assert [message.content for message in game.channel.sent[before:]] == ["Przegrana!\n🎭 linia"]
    assert "Could not announce the lost fight." in caplog.text


async def test_nothing_to_add_means_no_edit(game):
    before = len(game.channel.sent)
    loss = await lossmsg.announce(game.scene(), "Przegrana!")
    await loss.close("", view=None)
    [message] = game.channel.sent[before:]
    assert message.content == "Przegrana!" and message.edits == []


async def test_many_other_channels_do_not_wipe_the_fights_newest_message(game, monkeypatch):
    """Review of 2026-12-04: the memory of the newest message per channel forgets the channel sent to longest ago
    - never all of it (a wipe between the Obol's notice and close() put the link above that notice)."""
    from types import SimpleNamespace

    def private_message(number: int) -> None:
        io._note_sent(SimpleNamespace(id=10 ** 12 + number, channel=SimpleNamespace(id=10 ** 9 + number)))

    monkeypatch.setattr(io, "_last_sent", {})
    for number in range(io._LAST_SENT_KEPT):                                 # (private conversations add up)
        private_message(number)
    before = len(game.channel.sent)
    loss = await lossmsg.announce(game.scene(), "Przegrana!")
    notice = await io.send(game.channel, "🪙 obwieszczenie po walce")
    private_message(io._LAST_SENT_KEPT + 1)                                    # (one more: it used to wipe it all)
    assert io.last_sent_id(game.channel) == notice.id and len(io._last_sent) == io._LAST_SENT_KEPT
    view = discord.ui.View(timeout=None)
    await loss.close("\n🎭 linia", view=view)
    sent = game.channel.sent[before:]
    assert [message.content for message in sent][-1] == lossmsg.MSG_CLOSING and sent[-1].view is view
    assert io.last_sent_id(SimpleNamespace(id=10 ** 9)) is None                 # (the oldest one is forgotten)

