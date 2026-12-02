"""The short Panel gry and its "Przewodnik" (owner, 2026-12-02: "skrócić panel gry, tak żeby nowy gracz
wiedział, jak zacząć [...] jeden przycisk, który ewentualnie później się rozgałęzia")."""

from __future__ import annotations

import asyncio
import time

import discord
import pytest

from altermmo.core import challenge
from altermmo.features import guide, hub, patchnotes
from altermmo.core.state import BossPhase

from test_ui_hub import cog, panel_on, pins  # noqa: F401 - fixtures


@pytest.fixture(autouse=True)
def _no_cooldowns(monkeypatch):
    monkeypatch.setattr(guide, "_next_allowed", {})


def test_the_panel_only_says_how_to_start():
    text = hub.PANEL_TEXT
    for words in ("**Polowanie**", "**Wieża**", "**jajo towarzysza**", "**Zlecenia**", "**Boss**",
                  "na klawiaturze", "**Zaatakuj**", "**Przewodnik**"):
        assert words in text, words
    # The hunt and the tower come first, then the egg of a companion, then the missions.
    order = [text.index(words) for words in ("**Polowanie**", "**Wieża**", "**jajo towarzysza**", "**Zlecenia**")]
    assert order == sorted(order)
    # Everything else went to the guide: no supporters' part, no links, no role mentions, no other button.
    for gone in ("wspierających**", "http", "<@&", "**Rankingi**", "**Album**", "**Osiągnięcia**",
                 "**Klucz do wieży**", "modlitwa", "Powiadomienia"):
        assert gone not in text, gone
    # A few lines, no footer: "jak wracamy do panelu gry, to żeby ludzie od razu też widzieli przyciski".
    assert len(text) <= 500 and len(text.splitlines()) <= 7
    embed = hub.panel_embed()
    assert embed.description == text and not embed.footer.text and not embed.fields


def test_the_guide_keeps_the_panels_old_words_and_nothing_more():
    chapters = {chapter.key: chapter for chapter in guide.CHAPTERS}
    assert list(chapters) == ["buttons", "fights", "support"]
    assert chapters["support"].text == hub.PANEL_SUPPORT_TEXT
    assert "**Klucz do wieży** otworzy ją ponownie" in chapters["buttons"].text
    assert "modlitwa w kapliczce może to odnowić" in chapters["buttons"].text
    assert "co kilkanaście minut do kilkunastu godzin" in chapters["fights"].text
    assert hub.PANEL_FOOTER in chapters["fights"].text and "**!zaatakuj**" in chapters["fights"].text
    for chapter in guide.CHAPTERS:
        embed = guide.chapter_embed(chapter)
        assert len(embed.description) <= 4096 and len(embed) <= 6000 and len(embed.title) <= 256
        assert "%" not in chapter.text and "lobby" not in chapter.text.lower()
        assert chapter.label in guide.CONTENTS_TEXT
    assert patchnotes.spoiler_in_text(guide.BUTTONS_TEXT) is None


def test_the_guides_buttons_are_permanent_and_fit():
    view = guide.GuideView()
    try:
        children = list(view.children)
        assert [item.label for item in children] == ["Przyciski panelu", "Boss i walki", "Dla wspierających",
                                                     "Spis treści"]
        assert [item.custom_id for item in children] == ["altermmo:guide:buttons", "altermmo:guide:fights",
                                                         "altermmo:guide:support", "altermmo:guide:contents"]
        assert view.is_persistent() and all(item.row == 0 for item in children)
        assert children[-1].disabled                                     # (the contents are what is shown)
    finally:
        view.stop()
    button = next(item for item in hub.HubView().children if item.custom_id == hub.GUIDE_ID)
    assert hub.GUIDE_ID == "altermmo:hub:guide" and button.label == "Przewodnik" and str(button.emoji) == "📜"


async def test_the_guide_branches_out_in_its_own_message(game_db, cog):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    panel = await panel_on(game_db)
    click = await game_db.click(panel, ala, "Przewodnik")
    assert click.response.deferred and click.replies == []
    message = game_db.channel.messages[-1]
    assert message.embeds[0].title == guide.TITLE and message.embeds[0].description == guide.CONTENTS_TEXT
    posted = len(game_db.channel.sent)

    # A chapter edits the guide's message: nothing new on the channel; anybody may turn the pages.
    for player, label in ((ola, "Dla wspierających"), (ala, "Przyciski panelu"), (ala, "Boss i walki")):
        await game_db.click(message, player, label)
        chapter = next(chapter for chapter in guide.CHAPTERS if chapter.label == label)
        assert message.embeds[0].description == chapter.text
        shown = next(item for item in message.view.children if item.label == label)
        assert shown.style is discord.ButtonStyle.primary
        assert not next(item for item in message.view.children if item.label == "Spis treści").disabled
    await game_db.click(message, ola, "Spis treści")
    assert message.embeds[0].description == guide.CONTENTS_TEXT
    assert game_db.channel.sent[posted:] == []


async def test_one_guide_per_player_per_few_minutes(game_db, cog):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    panel = await panel_on(game_db)
    await game_db.click(panel, ala, "Przewodnik")
    posted = len(game_db.channel.sent)
    again = await game_db.click(panel, ala, "Przewodnik")
    assert "Poczekaj na odnowienie" in game_db.channel.messages[-1].content or "Poczekaj" in str(again.replies)
    assert sum(1 for sent in game_db.channel.sent[posted:] if getattr(sent, "embeds", None)) == 0
    await game_db.click(panel, ola, "Przewodnik")                         # somebody else: posted
    assert game_db.channel.messages[-1].embeds[0].title == guide.TITLE


async def test_no_guide_during_a_typed_fight(game_db, cog):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    panel = await panel_on(game_db)
    await bot.state.set_boss_phase(BossPhase.FIGHTING)
    fight = asyncio.ensure_future(challenge.ask(bot, game_db.channel, "1. **Ala**: wpisz **miecz**",
                                                players=[ala], timeout=30))
    try:
        deadline = time.monotonic() + 3
        while not challenge.fight_on(game_db.channel):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.005)
        posted = len(game_db.channel.sent)
        silent = await game_db.click(panel, ala, "Przewodnik")
        assert silent.response.deferred and silent.replies == [] and game_db.channel.sent[posted:] == []
    finally:
        fight.cancel()
        await asyncio.gather(fight, return_exceptions=True)
    assert guide._next_allowed == {}                                      # (a refused click costs no cooldown)


def test_the_help_sends_supporters_to_the_guide():
    from altermmo.cogs import help as help_cog

    assert "(przycisk **Przewodnik**)" in help_cog.HELP_TEXT
    assert len(help_cog.help_embed()) <= 6000


async def test_a_double_click_posts_one_guide(game_db, cog, monkeypatch):
    from altermmo.core import ui

    real_ack = ui.ack

    async def slow_ack(interaction):  # Discord answers the defer after a moment: the clicks overlap
        await asyncio.sleep(0.05)
        return await real_ack(interaction)

    monkeypatch.setattr(ui, "ack", slow_ack)
    ala = game_db.add_member("Ala")
    panel = await panel_on(game_db)
    posted = len(game_db.channel.sent)
    await asyncio.gather(game_db.click(panel, ala, "Przewodnik"), game_db.click(panel, ala, "Przewodnik"))
    guides = [m for m in game_db.channel.sent[posted:] if m.embeds and m.embeds[0].title == guide.TITLE]
    assert len(guides) == 1
