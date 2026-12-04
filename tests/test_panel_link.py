""""Wróć do Panelu gry" under the LAST message of every fight and event (design §8).

Owner, 2026-12-01: "Na koniec walk, eventów dawaj również przycisk wróć do panelu
gry, który automatycznie przescrolluje kanał do góry i ktoś może przejść do
kolejnych akcji."  A bot cannot scroll a channel: the closing message carries a
LINK button to the pinned panel (``shortcuts.with_panel``), and Discord jumps
there when it is clicked.

The check of the whole work: every ending walked here, with a panel remembered
in ``runtime.json`` (``hub.panel_key``) the channel's last bot message carries
exactly one such link and no other message of the ending has one; without a
known panel there is none anywhere (and nothing else changes).
"""

from __future__ import annotations

import asyncio
import json

import discord
import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import timing
from altermmo.core.state import EventType
from altermmo.features import (bond, boss, daily, dungeon, events, godshards, hub, items, lossmsg, merchant, patrons,
                               reaper, shortcuts, story, tower, training, xpsteal)

from test_boss import duel_setup, on_bot_message, team_answers
from test_events import join_on, toast_answers
from test_reaper import accepted_fight, press, quick, rules, start, until, wrong_index  # noqa: F401 - (fixtures)

#: The id of the pinned panel message the tests "remember".
PANEL_MESSAGE = 4242
TEXT_ONLY = [{"id": 1, "descr": "Doświadczenie w walce", "weight": 100}]


# -- helpers ------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def plain_loot(monkeypatch, tmp_path):
    """Boss and monster loot of one text line: no egg, no level, no theft - nothing but the drop embed."""
    folder = tmp_path / "plain-loot"
    folder.mkdir()
    (folder / "lootConfig.json").write_text(json.dumps(
        {f"loot_details_{name}": TEXT_ONLY for name in ("Normal", "Rare", "Epic", "Legend", "Mythic")}),
        encoding="utf-8")
    (folder / "mobLootConfig.json").write_text(json.dumps(
        {f"loot_details_{name}": TEXT_ONLY for name in ("Normal", "Rare", "Epic")}), encoding="utf-8")
    monkeypatch.setattr(boss, "CONFIG_DIR", folder)
    monkeypatch.setattr(daily, "CONFIG_DIR", folder)
    monkeypatch.setattr(daily, "JOIN_TIME", 0.03)               # (nobody joins the hunts here)
    daily._gathering.clear()
    daily._panels.clear()


@pytest.fixture(params=[True, False], ids=["panel", "no-panel"])
def known(request) -> bool:
    """With a panel remembered in ``runtime.json`` - and without one."""
    return request.param


def remember(game, known: bool) -> None:
    if known:
        bot = game.bot
        bot.store.runtime_set(hub.panel_key(bot, bot.ids.boss_channel),
                              {"channel": bot.ids.boss_channel, "message": PANEL_MESSAGE})


def links(message) -> list:
    """The "Wróć do Panelu gry" link buttons under ``message``."""
    view = getattr(message, "view", None)
    return [item for item in (view.children if view is not None else [])
            if getattr(item, "style", None) is discord.ButtonStyle.link and item.label == shortcuts.PANEL_LABEL]


def closing(game, known: bool):
    """Assert the ending's link: one, on the last bot message, or none at all; returns that last message."""
    messages = game.channel.bot_messages
    last = messages[-1]
    assert len(links(last)) == (1 if known else 0), [message.text[:80] for message in messages[-4:]]
    assert sum(len(links(message)) for message in messages) == (1 if known else 0)
    if known:
        (link,) = links(last)
        assert link.url == (f"https://discord.com/channels/{game.channel.guild.id}/{game.bot.ids.boss_channel}/"
                            f"{PANEL_MESSAGE}")
    return last


# -- the boss --------------------------------------------------------------------------------------

async def test_a_won_single_boss_fight_ends_with_the_link_under_the_drop(game_db, known, monkeypatch):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(hunter)
    assert (await boss.single_fight(game_db.scene(hunter), hunter, 0, False, None)).won
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ala"


async def test_a_lost_single_boss_fight_ends_with_the_link_under_the_loss(game_db, known, monkeypatch):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert not (await boss.single_fight(game_db.scene(hunter), hunter, 1, False, None)).won
    assert closing(game_db, known).content == boss.MSG_MISTAKE_LOST


@pytest.mark.parametrize("supporter", [False, True], ids=["hunter", "supporter"])
@pytest.mark.parametrize("lucky", [False, True], ids=["no-fragment", "fragment"])
async def test_a_mythic_kill_ends_with_the_link_under_its_truly_last_message(game_db, monkeypatch, supporter, lucky):
    """The drop, then the Fragment Boga (design §5: after the loot), then a supporter's slayer announcement."""
    remember(game_db, True)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2)
    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: lucky)
    monkeypatch.setattr(boss.patrons, "check_if_patron", lambda member: supporter)
    game_db.auto_answer(hunter)
    assert (await boss.single_fight(game_db.scene(hunter), hunter, 4, False, None)).won
    texts = [message.text for message in game_db.channel.bot_messages]
    drop = next(index for index, text in enumerate(texts) if "Boss Drop - Ala" in text)
    last = closing(game_db, True)
    if supporter:
        assert "zabił mitycznego bossa" in last.content
    elif lucky:
        assert last.content.startswith("✨ <@") and "wśród łupów lśni" in last.content
    else:
        assert last.embeds[0].title == "Boss Drop - Ala"
    if lucky:
        fragment = next(index for index, text in enumerate(texts) if "wśród łupów lśni" in text)
        assert drop < fragment
        assert any(line.startswith("Ala otrzymał: \n") and line.endswith("👉 🦶 Fragment Boga: Stopa\n")
                   for line in game_db.bot.owner_log)                      # (the owner's log line as before)


async def test_a_legendary_fragment_of_the_last_member_closes_the_fight(game_db, monkeypatch):
    remember(game_db, True)
    players = [game_db.add_member(name) for name in ("Ala", "Ola")]
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: True)
    team_answers(game_db, players)
    assert (await boss.group_fight(game_db.scene(players[0]), players, False, None)).won
    last = closing(game_db, True)
    assert last.content.startswith(f"✨ <@{players[1].id}>") and "Dłoń o czterech palcach" in last.content
    drops = [message for message in game_db.channel.bot_messages
             if message.embeds and message.embeds[0].title.startswith("Boss Drop")]
    assert [message.embeds[0].title for message in drops] == ["Boss Drop - Ala", "Boss Drop - Ola"]


async def test_a_won_group_fight_ends_with_the_link_under_the_last_members_drop(game_db, known, monkeypatch):
    remember(game_db, known)
    players = [game_db.add_member(name) for name in ("Ala", "Ola")]
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    team_answers(game_db, players)
    assert (await boss.group_fight(game_db.scene(players[0]), players, False, None)).won
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ola"


async def test_a_lost_group_fight_ends_with_the_link_under_the_loss(game_db, known, monkeypatch):
    remember(game_db, known)
    players = [game_db.add_member(name) for name in ("Ala", "Ola")]
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    team_answers(game_db, players, wrong_rounds=set(range(1, 30)))
    assert not (await boss.group_fight(game_db.scene(players[0]), players, False, None)).won
    assert closing(game_db, known).content == boss.MSG_MISTAKE_LOST


async def test_a_boss_nobody_was_worthy_of_leaves_with_the_link(game_db, known, monkeypatch):
    """The lobby's spell nobody typed: the boss leaves - the encounter's end."""
    remember(game_db, known)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)       # (as test_boss: above Windows' timer resolution)
    on_bot_message(game_db, "Jesteś sam?", lambda: game_db.say_later(ola, "!zaatakuj", 0))
    on_bot_message(game_db, "Zaklęcie to", lambda: game_db.say_later(ola, "nie wiem", 0))
    assert await boss.single_init(game_db.scene(ala), 0) is None
    assert closing(game_db, known).content == boss.MSG_NOBODY_WORTHY


# -- the hunt, the tower, the duel -------------------------------------------------------------------

async def test_a_won_hunt_ends_with_the_link_under_the_drop(game_db, known, monkeypatch):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(hunter)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is True
    assert closing(game_db, known).embeds[0].title == "Drop - Ala"


async def test_a_lost_hunt_ends_with_the_link_under_the_loss(game_db, known, monkeypatch):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is False
    assert closing(game_db, known).content == daily.MSG_MISTAKE_LOST


async def test_a_tower_run_ends_with_the_link_under_the_lost_floor_only(game_db, known):
    """Floor 1 cleared (its drop: no link - the run goes on), floor 2 lost: the end."""
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    game_db.auto_answer(hunter, wrong_on_round=4)                     # floor 1 has 2 words, floor 2 has 4
    assert await tower.explore_tower(game_db.scene(hunter)) == 1
    assert closing(game_db, known).content == tower.MSG_MISTAKE_LOST
    assert any(message.embeds and message.embeds[0].title == "Boss Drop - Ala"
               for message in game_db.channel.bot_messages)


async def test_the_top_floor_ends_the_run_with_the_link_under_its_drop(game_db, known, monkeypatch):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(tower, "random_tower_hp", lambda level: 2)
    game_db.auto_answer(hunter)
    assert await tower.tower_fight(game_db.scene(hunter), tower.TOWER_FLOORS, hunter) is True
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ala"


async def test_a_duel_ends_with_the_link_under_the_winners_drop(game_db, known):
    remember(game_db, known)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    duel_setup(game_db, ala, ola, starter=ala, wrong_rounds=set(range(2, 200, 2)))     # Ola never hits
    assert await boss.duel_fight(game_db.scene(), [ala, ola]) == (True, ala)
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ala"


async def test_a_tournaments_duel_is_not_its_end(game_db):
    remember(game_db, True)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    duel_setup(game_db, ala, ola, starter=ala, wrong_rounds=set(range(2, 200, 2)))
    assert await boss.duel_fight(game_db.scene(), [ala, ola], False, panel=False) == (True, ala)
    assert not any(links(message) for message in game_db.channel.bot_messages)


# -- the chest, the shrine -----------------------------------------------------------------------------

async def test_an_opened_chest_ends_with_the_link_under_the_drop(game_db, known):
    remember(game_db, known)
    cog = events_cog.EventsCog(game_db.bot)
    cog.register_views()
    ala = game_db.add_member("Ala")
    await cog.run_one_event(forced=EventType.CHEST)
    chest = game_db.channel.messages[-1]
    await game_db.click(chest, ala, events_cog.CHEST_BUTTON_ID)
    assert closing(game_db, known).embeds[0].title == "Drop - Ala"
    assert chest.view is None                                          # (the chest's own button is gone)


async def test_a_prayer_at_the_shrine_ends_with_the_link_under_the_blessing(game_db, known):
    remember(game_db, known)
    cog = events_cog.EventsCog(game_db.bot)
    cog.register_views()
    believer = game_db.add_member("Wierny", roles=[patrons.CRAFTER_ROLE])
    await cog.run_one_event(forced=EventType.SHRINE)
    shrine = game_db.channel.messages[-1]
    await game_db.click(shrine, believer, events_cog.SHRINE_BUTTON_ID)
    assert closing(game_db, known).embeds[0].footer.text == "Powodzenia!"
    assert shrine.view is None


# -- the Żniwiarz ----------------------------------------------------------------------------------------

async def test_a_won_reaper_fight_ends_with_the_link_under_the_drop(game_db, known, rules, quick):  # noqa: F811
    remember(game_db, known)
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False}])
    ala = game_db.add_member("Ala")
    assert start(game_db, ala) is True
    fight = await accepted_fight(game_db, ala)
    await press(game_db, fight, ala, after=1.0)
    await until(lambda: reaper.current() is None)
    assert closing(game_db, known).embeds[0].title == "Drop - Ala"
    assert fight.message.view is None
    assert await items.count(game_db.bot, ala.id, items.ASH) == 1


@pytest.mark.parametrize("buttons", [15, 25])
async def test_a_lost_reaper_fight_ends_with_the_link(game, known, rules, quick, buttons):  # noqa: F811
    """Under the last grid while it has room; a full grid (25 buttons, Discord's limit) gets it right after."""
    remember(game, known)
    rules(rounds=[{"buttons": buttons, "seconds": 7, "skull_decoys": False}])
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    await press(game, fight, ala, wrong_index(fight.layout), after=1.0)
    await until(lambda: reaper.current() is None)
    last = closing(game, known)
    grid = [item for item in fight.message.view.children if item.style is not discord.ButtonStyle.link]
    assert len(grid) == buttons and all(button.disabled for button in grid)
    if buttons < 25:
        assert last is fight.message
    elif known:
        assert last.content == "" and not last.embeds                  # (the link alone, right after the grid)
    else:
        assert last is fight.message


async def test_a_reaper_nobody_answered_leaves_with_the_link(game, known, rules, quick, monkeypatch, tmp_path):  # noqa: F811
    remember(game, known)
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.001)
    monkeypatch.setattr(reaper, "PICTURES_DIR", tmp_path)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    message = await game.wait_for_buttons(reaper.ACCEPT_KEY)
    await until(lambda: reaper.current() is None)
    assert closing(game, known) is message
    assert message.embeds[0].description.endswith(reaper.MSG_NOT_ACCEPTED)


async def test_a_reapers_fragment_closes_the_visit(game_db, rules, quick, monkeypatch):  # noqa: F811
    """His Fragment Boga comes after the ash and the drop: its message carries the link."""
    remember(game_db, True)
    ala = game_db.add_member("Ala")
    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: True)
    await reaper.Reaper(game_db.scene(ala), ala, "")._prize()
    last = closing(game_db, True)
    assert "Fragment Boga: Śmierć" in last.content
    assert any(message.embeds and message.embeds[0].title == "Drop - Ala" for message in game_db.channel.bot_messages)


# -- the mine -------------------------------------------------------------------------------------------

@pytest.fixture
def mine_quick(monkeypatch):
    monkeypatch.setattr(dungeon, "CLICK_GUARD", 0.0)
    monkeypatch.setattr(dungeon, "SUMMARY_DELAY", 0.0)
    monkeypatch.setattr(dungeon, "ORPHAN_WAIT", 0.01)
    monkeypatch.setattr(dungeon, "RETRY_EVERY", 0.0)
    monkeypatch.setattr(dungeon, "SAVE_RETRY", 0.0)


async def test_a_mine_left_with_the_loot_ends_with_the_link_on_the_expeditions_page(game_db, known, mine_quick):
    remember(game_db, known)
    ala = game_db.add_member("Ala")
    mine = await dungeon.spawn_dungeon(game_db.scene())
    await game_db.click(mine.announcement, ala, "enter")
    page = mine.expeditions[ala.id].message
    await game_db.click(page, ala, "leave")
    assert mine.closed
    assert closing(game_db, known) is page


async def test_a_mine_closed_on_a_player_ends_with_the_link_under_the_summary(game_db, known, mine_quick):
    remember(game_db, known)
    ala = game_db.add_member("Ala")
    mine = await dungeon.spawn_dungeon(game_db.scene())
    await game_db.click(mine.announcement, ala, "enter")
    await dungeon.close(game_db.bot, at_once=True)                     # (the next event comes)
    assert closing(game_db, known).embeds[0].title == dungeon.SUMMARY_TITLE


# -- the other events -------------------------------------------------------------------------------------

@pytest.fixture
def nobody_comes(monkeypatch):
    """Every sign-up and volunteer wait of the events is over at once."""
    monkeypatch.setattr(events, "_wait", lambda bot, seconds: 0.05)
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.001)
    monkeypatch.setattr(timing, "pause", lambda seconds: asyncio.sleep(0))


@pytest.mark.parametrize("event", ["memory", "hazard", "hunting", "duel", "invasion", "ritual", "tournament"])
async def test_an_event_nobody_came_to_ends_with_the_link(game_db, known, nobody_comes, event):
    remember(game_db, known)
    spawn = {"memory": events.spawn_memory, "hazard": events.spawn_hazard, "hunting": events.spawn_hunting,
             "duel": events.spawn_duel, "invasion": events.spawn_invasion, "ritual": events.spawn_ritual,
             "tournament": events.spawn_pvp_tournament}[event]
    await spawn(game_db.scene())
    closing(game_db, known)


async def test_a_party_without_guests_ends_with_the_link(game_db, known, nobody_comes, monkeypatch):
    remember(game_db, known)
    honoured = game_db.add_member("Mecenas")
    monkeypatch.setattr(events.patrons, "get_patron", lambda bot: honoured)
    await events.spawn_party(game_db.scene())
    assert closing(game_db, known).content == events.MSG_PARTY_ALONE.format(name="Mecenas")


async def test_a_story_nobody_entered_ends_with_the_link(game_db, known, nobody_comes):
    remember(game_db, known)
    assert await story.spawn_story(game_db.scene()) is False
    closing(game_db, known)


async def test_a_training_nobody_came_to_ends_with_the_link(game_db, known, nobody_comes):
    remember(game_db, known)
    if not training.has_picture():
        pytest.skip("no picture of the companion training")
    assert await training.spawn_training(game_db.scene()) is None
    assert closing(game_db, known).content == training.MSG_TRAINING_NOBODY


async def test_the_merchants_departure_carries_the_link(game_db, known, monkeypatch):
    remember(game_db, known)
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.01)               # (he stays 15 s in debug mode: 0.15 s)
    assert await merchant.spawn_merchant(game_db.scene())             # (nobody buys: he leaves when his time is up)
    closing(game_db, known)


# -- the god fragments' joining -------------------------------------------------------------------------

async def test_the_joinings_result_carries_the_link(game_db, known, monkeypatch):
    remember(game_db, known)
    ala = game_db.add_member("Ala")
    for key in items.GOD_FRAGMENTS:
        await items.grant(game_db.bot, ala.id, key)

    async def solved(scene, member, order, shown):
        return True

    monkeypatch.setattr(godshards, "_play", solved)
    assert await godshards.combine(game_db.scene(ala)) is True
    assert closing(game_db, known).content == godshards.MSG_JOINED.format(player_id=ala.id)
    # A refusal is no ending of anything: no link.
    assert await godshards.combine(game_db.scene(ala)) is False
    assert not links(game_db.channel.bot_messages[-1])


# -- a drop's own last message ---------------------------------------------------------------------------

async def test_a_closing_drop_with_an_xp_theft_puts_the_link_under_the_thefts_hint(game_db, tmp_path):
    remember(game_db, True)
    folder = tmp_path / "plain-loot"
    theft = [{"id": xpsteal.LOOT_ID, "descr": "Ukradnij 10000 doświadczenia innemu graczowi.", "weight": 100}]
    (folder / "lootConfig.json").write_text(json.dumps(
        {f"loot_details_{name}": theft for name in ("Normal", "Rare", "Epic", "Legend", "Mythic")}),
        encoding="utf-8")
    ala = game_db.add_member("Ala")
    await boss.rand_loot(game_db.scene(ala), 0, ala, 0, panel=True)
    drop, hint = game_db.channel.bot_messages[-2:]
    assert drop.embeds[0].title == "Boss Drop - Ala" and not links(drop)
    assert hint.content == xpsteal.MSG_HOW_TO.format(thief=ala.id, amount=xpsteal.number(10000))
    closing(game_db, True)


def test_which_message_of_a_drop_closes_it(game):
    ala = game.add_member("Ala")
    scene = game.scene(ala)
    assert boss._closing_drop(scene, ala, False, reminder=True) == (False, False, False)
    assert boss._closing_drop(scene, ala, True) == (True, False, False)
    assert boss._closing_drop(scene, ala, True, reminder=True) == (False, True, False)
    first = bond.STAGES[0]
    bond._pending(game.bot)[ala.id] = [(ala, {"pet_id": 1}, bond.level_for(first.days))]
    assert bond.has_news(game.bot, ala)
    assert boss._closing_drop(scene, ala, True, reminder=True) == (False, False, True)
    bond._pending(game.bot).clear()


async def test_the_link_goes_under_the_last_bond_news_only(game, monkeypatch):
    ala = game.add_member("Ala")
    shown: list = []

    async def announce(scene, player, pet, level, **kwargs):
        shown.append((level, kwargs.get("view")))
        return True

    monkeypatch.setattr(bond, "announce", announce)
    levels = [stage_level for stage_level in range(1, 4) if bond.stage(stage_level) is not None][:2]
    bond._pending(game.bot)[ala.id] = [(ala, {"pet_id": 1}, level) for level in levels]
    view = discord.ui.View()
    await bond.flush(game.scene(ala), ala, view=view)
    assert shown == [(levels[0], None), (levels[1], view)]


# -- a bond's news after the closing message ---------------------------------------------------------------

@pytest.fixture
def bond_news(monkeypatch):
    """``bond_news(*members)``: their shared day of this fight reaches a new stage (a plain stand-in embed)."""
    grown: set[int] = set()

    async def credit(bot, player_id, **kwargs):
        return ({"pet_id": 1}, bond.STAGES[0].level) if int(player_id) in grown else None

    async def announce(scene, player, pet, level, *, view=None):
        await scene.send(f"WIĘŹ {player.name}", **({"view": view} if view is not None else {}))
        return True

    monkeypatch.setattr(bond, "credit", credit)
    monkeypatch.setattr(bond, "announce", announce)
    return lambda *members: grown.update(member.id for member in members)


async def test_a_lost_fights_bond_news_comes_last_with_the_link(game_db, known, monkeypatch, bond_news):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    bond_news(hunter)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert not (await boss.single_fight(game_db.scene(hunter), hunter, 1, False, None)).won
    assert closing(game_db, known).content == "WIĘŹ Ala"
    assert game_db.channel.bot_messages[-2].content == boss.MSG_MISTAKE_LOST


async def test_a_won_hunts_bond_news_comes_after_the_drop_with_the_link(game_db, known, monkeypatch, bond_news):
    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    bond_news(hunter)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(hunter)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is True
    assert closing(game_db, known).content == "WIĘŹ Ala"
    assert game_db.channel.bot_messages[-2].embeds[0].title == "Drop - Ala"


async def test_the_first_members_bond_news_leaves_the_link_to_the_last_drop(game_db, known, monkeypatch, bond_news):
    remember(game_db, known)
    players = [game_db.add_member(name) for name in ("Ala", "Ola")]
    bond_news(players[0])
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    team_answers(game_db, players)
    assert (await boss.group_fight(game_db.scene(players[0]), players, False, None)).won
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ola"
    assert game_db.channel.contains("WIĘŹ Ala")


async def test_a_duel_losers_bond_news_comes_last_with_the_link(game_db, known, bond_news):
    remember(game_db, known)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    bond_news(ola)
    duel_setup(game_db, ala, ola, starter=ala, wrong_rounds=set(range(2, 200, 2)))     # Ola never hits
    assert await boss.duel_fight(game_db.scene(), [ala, ola]) == (True, ala)
    assert closing(game_db, known).content == "WIĘŹ Ola"


@pytest.mark.parametrize("won", [False, True], ids=["lost", "won"])
async def test_a_bond_day_is_credited_once_per_fight(game_db, monkeypatch, won):
    """The early credit (``bond.credit_fighters``) and ``after_fight(credited=True)``: one day, not two."""
    hunter = game_db.add_member("Ala")
    credited: list[int] = []

    async def credit(bot, player_id, **kwargs):
        credited.append(int(player_id))
        return None

    monkeypatch.setattr(bond, "credit", credit)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2 if won else 3)
    if won:
        game_db.auto_answer(hunter)
    else:
        game_db.auto_answer(hunter, wrong_on_round=2)
    assert (await boss.single_fight(game_db.scene(hunter), hunter, 1, False, None)).won is won
    assert credited == [hunter.id]


async def test_a_tournaments_drawn_duel_still_credits_the_bond_day(game_db, monkeypatch, short_timeouts):
    """Review 2026-12-01: a draw without the panel (the tournament) skipped ``_closing`` - and the day with it."""
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    credited: list[int] = []

    async def credit(bot, player_id, **kwargs):
        credited.append(int(player_id))
        return None

    monkeypatch.setattr(bond, "credit", credit)
    monkeypatch.setattr(boss, "DUEL_MAX_TURNS", 3)                     # (nobody types: three turns, a draw)
    assert await boss.duel_fight(game_db.scene(), [ala, ola], False, panel=False) == (False, None)
    assert sorted(credited) == sorted([ala.id, ola.id])


async def test_an_obols_notice_after_a_lost_duel_comes_before_the_link(game_db, known):
    """Review 2026-12-01: the loser's Obol spoke after the winner's drop - the link was not on the last message."""
    remember(game_db, known)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await items.grant(game_db.bot, ola.id, items.OBOL)
    duel_setup(game_db, ala, ola, starter=ala, wrong_rounds=set(range(2, 200, 2)))     # Ola never hits
    assert await boss.duel_fight(game_db.scene(), [ala, ola]) == (True, ala)
    assert closing(game_db, known).embeds[0].title == "Boss Drop - Ala"
    assert game_db.channel.contains("dostrzega **Obol ostatniego kursu**")
    assert await items.count(game_db.bot, ola.id, items.OBOL) == 0


async def test_an_obols_notice_after_a_lost_hunt_comes_before_the_link(game_db, known, monkeypatch):
    from altermmo.features import modifiers

    remember(game_db, known)
    hunter = game_db.add_member("Ala")
    await items.grant(game_db.bot, hunter.id, items.OBOL)
    await modifiers.modify_modifiers(game_db.bot, "ban_loser", 1)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert await daily.hunt_mobs(game_db.scene(hunter), 0, False, None) is False
    # The loss comes first (owner, 2026-12-04: before any bookkeeping), the Obol's notice after it - so the
    # link goes under a short message of its own after the notice (lossmsg), not under the loss above it.
    texts = [message.content for message in game_db.channel.bot_messages]
    loss = texts.index(daily.MSG_MISTAKE_LOST)
    notice = next(index for index, text in enumerate(texts) if "dostrzega **Obol ostatniego kursu**" in text)
    assert loss < notice
    if known:
        assert closing(game_db, known).content == lossmsg.MSG_CLOSING and texts[-1] == lossmsg.MSG_CLOSING
    else:
        assert closing(game_db, known) is game_db.channel.bot_messages[notice]   # (no link: nothing more posted)
        assert lossmsg.MSG_CLOSING not in texts


# -- the endings a fight or an event reaches less often (review) ------------------------------------------

async def test_a_drawn_duel_ends_with_the_link_under_the_draw(game_db, known, monkeypatch, short_timeouts):
    remember(game_db, known)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    monkeypatch.setattr(boss, "DUEL_MAX_TURNS", 3)                     # (nobody types: three turns, a draw)
    assert await boss.duel_fight(game_db.scene(), [ala, ola]) == (False, None)
    assert closing(game_db, known).content == boss.MSG_DUEL_DRAW


async def test_a_repelled_invasion_ends_with_the_link_under_the_last_defenders_drop(game_db, known, monkeypatch):
    remember(game_db, known)
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.01)
    monkeypatch.setattr(events.random, "randint", lambda low, high: low)  # (chance 0: repelled)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    join_on(game_db, "Inwazja na wioskę!", ala, ola)
    await events.spawn_invasion(game_db.scene())
    assert closing(game_db, known).embeds[0].title == "Drop - Ola"


def party_guests(game, monkeypatch, *, toasts: bool = True):
    """A party of Ala and Ola for the Mecenas; Ala drinks every toast (``toasts``) - nobody drinks without."""
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.01)
    monkeypatch.setattr(events.random, "choice", lambda pool: list(pool)[0])
    game.add_member("Mecenas", roles=[patrons.CRAFTER_ROLE])
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    join_on(game, "Zdrowie Mecenas!", ala, ola)
    if toasts:
        toast_answers(game, (ala, events.TOASTS[0], 0))
    return ala


@pytest.mark.parametrize("bottle", [False, True], ids=["drop", "bottle"])
async def test_a_won_party_ends_with_the_link_under_its_last_message(game_db, known, monkeypatch, bottle):
    """The winner's drop - or Stasiek's bottle told after it (decided before it)."""
    remember(game_db, known)
    party_guests(game_db, monkeypatch)

    async def party_prize(bot, winner):
        return "BUTELKA" if bottle else ""

    monkeypatch.setattr(events.wine, "party_prize", party_prize)
    await events.spawn_party(game_db.scene())
    last = closing(game_db, known)
    if bottle:
        assert last.content == "BUTELKA"
        assert game_db.channel.bot_messages[-2].embeds[0].title == "Drop - Ala"
    else:
        assert last.embeds[0].title == "Drop - Ala"


async def test_a_party_nobody_drank_at_ends_with_the_link_under_the_last_round(game_db, known, monkeypatch):
    remember(game_db, known)
    party_guests(game_db, monkeypatch, toasts=False)
    await events.spawn_party(game_db.scene())
    assert closing(game_db, known).content == events.MSG_PARTY_NOBODY
    assert game_db.channel.count(events.MSG_PARTY_NOBODY) == events.PARTY_ROUNDS


async def test_a_party_whose_winner_left_ends_with_the_link_under_the_ranking(game_db, known, monkeypatch):
    remember(game_db, known)
    ala = party_guests(game_db, monkeypatch)

    def leave(message) -> None:  # (before the ranking: the winner is looked up first)
        if "1.png" in message.files and ala in game_db.guild.members:
            game_db.guild.members.remove(ala)

    game_db.channel.send_hooks.append(leave)
    await events.spawn_party(game_db.scene())
    assert closing(game_db, known).embeds[0].title == events.PARTY_RANKING_TITLE
    assert not game_db.channel.contains("Drop - Ala")


async def test_a_partys_bottle_is_told_even_when_the_drop_fails(game, monkeypatch):
    """The bottle is stored before the drop now: a failing drop must not swallow its line (raised after it)."""
    remember(game, True)
    party_guests(game, monkeypatch)

    async def party_prize(bot, winner):
        return "BUTELKA"

    async def rand_loot(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(events.wine, "party_prize", party_prize)
    monkeypatch.setattr(events.daily, "rand_loot", rand_loot)
    with pytest.raises(RuntimeError, match="boom"):
        await events.spawn_party(game.scene())
    assert closing(game, True).content == "BUTELKA"


async def test_scattered_fragments_carry_the_link(game_db, known, monkeypatch):
    """A failed joining (wrong order or too slow) ends the attempt: its line carries the link."""
    remember(game_db, known)
    ala = game_db.add_member("Ala")
    for key in items.GOD_FRAGMENTS:
        await items.grant(game_db.bot, ala.id, key)

    async def failed(scene, member, order, shown):
        return False

    monkeypatch.setattr(godshards, "_play", failed)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert closing(game_db, known).content == godshards.MSG_SCATTERED.format(player_id=ala.id)
