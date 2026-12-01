"""The Fragmenty Boga and the Cząstka Boga (owner, 2026-12-01): the drops and ``!zloz``.

altermmo/features/godshards.py, its hooks (the mythic and the legendary boss in features/boss.py, the
Żniwiarz's prize in features/reaper.py) and its command (altermmo/cogs/items.py) - against a real
PostgreSQL and the fake Discord.  The fragments' roll is off in every other test (tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import random

import discord
import pytest
import pytest_asyncio

from altermmo.core import challenge, guards, ui
from altermmo.core.db import DatabaseUnavailable
from altermmo.features import boss, daily, fight_types, godshards, items, reaper

from fakes import FakeChannel
from test_boss import team_answers
from test_daily import make_ctx, run_checks
from test_events import clicks_on, no_live_buttons
from test_items import run, stored
from test_reaper import rules  # noqa: F401 - a fixture
from test_revive import mentions_spy

WRATH, ETERNITY, DEATH, PARTICLE = "god_fragment_wrath", "god_fragment_eternity", "god_fragment_death", "god_particle"
ALL = (WRATH, ETERNITY, DEATH)
#: The real roll (tests/conftest.py replaces it before every test; this module is imported earlier).
REAL_ROLL = godshards.roll


@pytest.fixture
def lucky(monkeypatch):
    """Every roll for a fragment hits."""
    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: True)


@pytest_asyncio.fixture
async def cog(game_db):
    await game_db.bot.load_extension("altermmo.cogs.items")
    for channel in game_db.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
    return game_db.bot.get_cog("Przedmioty")


async def give(game, member, *keys: str, number: int = 1) -> None:
    for key in keys:
        await items.grant(game.bot, member.id, key, number)


async def counts(game, member) -> dict[str, int]:
    return {key: await stored(game.bot.db, member.id, key) or 0 for key in (*ALL, PARTICLE)}


def last(game):
    return game.channel.messages[-1]


def drop_text(member, key: str, *, complete: bool) -> str:
    item = items.BY_KEY[key]
    return (f"✨ <@{member.id}> - wśród łupów lśni coś, czego nie powinno tu być: {item.emoji} **{item.name}**.\n"
            + ("Masz już wszystkie trzy fragmenty - złącz je: **!zloz**." if complete
               else "*Pozostałe fragmenty skrywają inne z najpotężniejszych istot tego uniwersum.*")
            + "\nTwoje przedmioty pokaże **!przedmioty**.")


def rigged(monkeypatch, order=(ETERNITY, WRATH, DEATH), shown=(DEATH, ETERNITY, WRATH)):
    monkeypatch.setattr(godshards, "draw_order", lambda: (tuple(order), tuple(shown)))
    return order, shown


ORDER_FRAGMENT = "Kliknij je **w tej kolejności**"


# -- the items ---------------------------------------------------------------------------------------

def test_the_four_items_and_their_sources():
    assert godshards.FRAGMENT_OF == {"legend": WRATH, "mythic": ETERNITY, "reaper": DEATH}
    assert items.GOD_FRAGMENTS == ALL and items.GOD_PRIZES == (*ALL, PARTICLE)
    assert [(items.BY_KEY[key].loot_id, items.BY_KEY[key].emoji) for key in items.GOD_PRIZES] == [
        (32, "🔥"), (33, "🌌"), (34, "🕯️"), (35, "✴️")]
    assert godshards.CHANCE == 10 and godshards.STEP_TIMEOUT == 8


def test_the_roll_has_its_own_generator(monkeypatch):
    """10 %; the global ``random`` that many tests rig is never touched (by the roll nor by the order)."""
    state = random.getstate()
    monkeypatch.setattr(godshards._rng, "random", lambda: 0.0999)
    assert REAL_ROLL() is True
    monkeypatch.setattr(godshards._rng, "random", lambda: 0.1)
    assert REAL_ROLL() is False and REAL_ROLL(0) is False
    monkeypatch.undo()
    for _ in range(30):
        godshards.draw_order()
        REAL_ROLL()
    assert random.getstate() == state


def test_the_order_to_click_is_never_the_order_of_the_buttons():
    seen = set()
    for _ in range(200):
        order, shown = godshards.draw_order()
        assert sorted(order) == sorted(ALL) == sorted(shown) and order != shown
        seen.add(order)
    assert len(seen) == 6                                       # every order comes up


# -- the drop ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("source, key", [("legend", WRATH), ("mythic", ETERNITY), ("reaper", DEATH)])
async def test_each_source_drops_its_own_fragment(game_db, lucky, source, key):
    ala = game_db.add_member("Ala")
    allowed = mentions_spy(game_db)
    line = await godshards.drop_fragment(game_db.scene(ala), ala, source)
    item = items.BY_KEY[key]
    assert line == f"👉 {item.emoji} {item.name}\n"
    assert await counts(game_db, ala) == {**dict.fromkeys((*ALL, PARTICLE), 0), key: 1}
    assert last(game_db).content == drop_text(ala, key, complete=False)
    assert [mentions.users for mentions in allowed] == [[ala]] and not allowed[0].everyone


async def test_the_last_fragment_says_join_them(game_db, lucky):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, WRATH, DEATH)
    await godshards.drop_fragment(game_db.scene(ala), ala, "mythic")
    assert last(game_db).content == drop_text(ala, ETERNITY, complete=True)
    # A second copy of a fragment while another is still missing: the "others" hint again.
    ola = game_db.add_member("Ola")
    await give(game_db, ola, WRATH)
    await godshards.drop_fragment(game_db.scene(ola), ola, "legend")
    assert last(game_db).content == drop_text(ola, WRATH, complete=False)
    assert await stored(game_db.bot.db, ola.id, WRATH) == 2


async def test_without_luck_nothing_drops_and_nothing_is_asked(game, monkeypatch):
    """The roll first - no database call at all (the ``game`` fixture's database has no address)."""
    ala = game.add_member("Ala")
    assert await godshards.drop_fragment(game.scene(ala), ala, "mythic") == ""
    assert game.channel.sent == []


async def test_an_unknown_source_rolls_nothing(game, lucky):
    ala = game.add_member("Ala")
    assert await godshards.drop_fragment(game.scene(ala), ala, "tower") == ""
    assert game.channel.sent == []


async def test_a_store_that_did_not_answer_pings_the_owner_and_never_raises(game_db, lucky, monkeypatch):
    ala = game_db.add_member("Ala")

    async def broken(*args, **kwargs):
        raise DatabaseUnavailable("down")

    monkeypatch.setattr(items, "grant_in", broken)
    line = await godshards.drop_fragment(game_db.scene(ala), ala, "reaper")
    assert "NIE trafił do sakwy" in line and "Fragment Boga: Śmierć" in line
    assert game_db.channel.sent == []
    assert any("`!DajPrzedmiot @gracz god_fragment_death 1`" in text and "DatabaseUnavailable" in text
               for text in game_db.bot.owner_log)
    monkeypatch.undo()
    assert await stored(game_db.bot.db, ala.id, DEATH) is None


async def test_without_the_item_store_the_owner_gives_it_by_hand(game, lucky, monkeypatch):
    async def table_ready(bot, *, refresh=False):
        return False

    monkeypatch.setattr(items, "table_ready", table_ready)
    ala = game.add_member("Ala")
    assert "NIE trafił" in await godshards.drop_fragment(game.scene(ala), ala, "legend")
    assert game.channel.sent == []
    assert any("PLAYER_ITEMS" in text and "`!DajPrzedmiot @gracz god_fragment_wrath 1`" in text
               for text in game.bot.owner_log)


# -- the hooks ----------------------------------------------------------------------------------------

async def test_the_mythic_boss_drops_the_eternity_after_the_loot(game_db, lucky, monkeypatch):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(hunter)
    assert (await boss.single_fight(game_db.scene(hunter), hunter, 4, False, None)).won
    assert await counts(game_db, hunter) == {WRATH: 0, ETERNITY: 1, DEATH: 0, PARTICLE: 0}
    texts = [message.text for message in game_db.channel.sent]
    loot_at = max(index for index, text in enumerate(texts) if "Boss Drop - Ala" in text)
    [drop_at] = [index for index, text in enumerate(texts) if "wśród łupów lśni" in text]
    assert drop_at > loot_at
    assert any(text.startswith("Ala otrzymał: \n") and text.endswith("👉 🌌 Fragment Boga: Wieczność\n")
               for text in game_db.bot.owner_log)


@pytest.mark.parametrize("rarity", [0, 1, 2])
async def test_other_single_bosses_drop_no_fragment(game_db, lucky, monkeypatch, rarity):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(hunter)
    assert (await boss.single_fight(game_db.scene(hunter), hunter, rarity, False, None)).won
    assert await counts(game_db, hunter) == dict.fromkeys((*ALL, PARTICLE), 0)
    assert not game_db.channel.contains("wśród łupów lśni")


async def test_every_member_of_a_legendary_party_rolls_for_the_wrath(game_db, monkeypatch):
    players = [game_db.add_member(name) for name in ("Ala", "Ola", "Ela", "Ula")]
    rolls = iter([True, False, True, False])
    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: next(rolls))
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    team_answers(game_db, players)
    assert await boss.group_fight(game_db.scene(players[0]), players, False, None) == fight_types.FightResult(
        won=True)
    assert [await stored(game_db.bot.db, player.id, WRATH) for player in players] == [1, None, 1, None]
    assert game_db.channel.count("wśród łupów lśni") == 2
    assert any(text.startswith("Ela otrzymał: ") and text.endswith("👉 🔥 Fragment Boga: Gniew\n")
               for text in game_db.bot.owner_log)


async def test_a_lost_mythic_fight_rolls_nothing(game_db, lucky, monkeypatch):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(hunter, wrong_on_round=2)
    assert not (await boss.single_fight(game_db.scene(hunter), hunter, 4, False, None)).won
    assert await stored(game_db.bot.db, hunter.id, ETERNITY) is None


async def test_the_reaper_drops_the_death_after_the_ash_and_the_loot(game_db, rules, lucky, monkeypatch):  # noqa: F811
    order: list[str] = []

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        order.append(f"loot, closing: {kwargs.get('panel')}")       # (the fragment's message closes the visit)
        return ""

    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    ala = game_db.add_member("Ala")
    visit = reaper.Reaper(game_db.scene(ala), ala, "")
    await visit._prize()
    await visit._prize()                                                       # (paid once)
    assert await counts(game_db, ala) == {WRATH: 0, ETERNITY: 0, DEATH: 1, PARTICLE: 0}
    assert await stored(game_db.bot.db, ala.id, items.ASH) == 1 and order == ["loot, closing: False"]
    texts = [message.content for message in game_db.channel.sent]
    assert texts[0].startswith(reaper.MSG_PRIZE_HEAD) and texts[-1] == drop_text(ala, DEATH, complete=False)


# -- !zloz ----------------------------------------------------------------------------------------------

async def test_the_right_order_joins_the_fragments_once(game_db, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL, number=2)
    order, shown = rigged(monkeypatch)
    # A double click on the first fragment: the button is off at once, the second click counts for nothing.
    clicks_on(game_db, ORDER_FRAGMENT, (ala, order[0]), (ala, order[0]), (ala, order[1]), (ala, order[2]))
    allowed = mentions_spy(game_db)
    assert await godshards.combine(game_db.scene(ala)) is True
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 1}
    asked = next(message for message in game_db.channel.sent if ORDER_FRAGMENT in message.content)
    assert asked.content == (f"<@{ala.id}>, fragmenty drżą w Twoich dłoniach...\n"   # (one rule a line, 2026-12-01)
                             "🧩 Kliknij je **w tej kolejności**: 🌌 ➜ 🔥 ➜ 🕯️\n"
                             "⏳ Na każde kliknięcie masz **8 s**.\n"
                             "🔁 Pomyłka niczego nie zabiera - możesz spróbować **ponownie**.")
    buttons = asked.view.children
    assert [button.custom_id for button in buttons] == [ui.FLOW_PREFIX + key for key in shown]
    assert [str(button.emoji) for button in buttons] == ["🕯️", "🌌", "🔥"] and not any(b.label for b in buttons)
    assert all(button.disabled and button.style is discord.ButtonStyle.success for button in buttons)
    assert last(game_db).content == (f"✴️ Fragmenty stapiają się w jedno. <@{ala.id}> trzyma w dłoniach **Cząstkę "
                                     "Boga**. Czuć, że coś po drugiej stronie właśnie otworzyło oczy. Użyj jej: "
                                     "**!czastka**.")
    assert game_db.channel.count("Cząstkę Boga") == 1 and no_live_buttons(game_db)
    assert all(mentions.users == [ala] for mentions in allowed)
    # The second set: joined again, exactly one more; then nothing is left to join.
    game_db.channel.send_hooks.clear()
    clicks_on(game_db, ORDER_FRAGMENT, *[(ala, key) for key in order])
    assert await godshards.combine(game_db.scene(ala)) is True
    assert await counts(game_db, ala) == {WRATH: 0, ETERNITY: 0, DEATH: 0, PARTICLE: 2}
    assert await godshards.combine(game_db.scene(ala)) is False
    assert last(game_db).content == f"Nie masz czego złożyć, <@{ala.id}>."
    assert await stored(bot.db, ala.id, PARTICLE) == 2


async def test_a_wrong_click_takes_nothing_and_shows_which(game_db, monkeypatch):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await give(game_db, ala, *ALL)
    order, _shown = rigged(monkeypatch)
    answers = clicks_on(game_db, ORDER_FRAGMENT, (ola, order[0]), (ala, order[0]), (ala, order[2]))
    assert await godshards.combine(game_db.scene(ala)) is False
    refused = (await answers[0])[0]
    assert refused.answers == [ui.MSG_NOT_YOURS_NAMED.format(player_id=ala.id)]    # only the holder clicks
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 0}
    assert last(game_db).content == (f"Fragmenty rozsypują się w Twoich dłoniach, <@{ala.id}>, i wracają do sakwy. "
                                     "Nic nie przepadło - spróbuj jeszcze raz (**!zloz**).")
    asked = next(message for message in game_db.channel.sent if ORDER_FRAGMENT in message.content)
    styles = {button.custom_id.removeprefix(ui.FLOW_PREFIX): button.style for button in asked.view.children}
    assert styles == {order[0]: discord.ButtonStyle.success, order[1]: discord.ButtonStyle.secondary,
                      order[2]: discord.ButtonStyle.danger}
    assert all(button.disabled for button in asked.view.children) and no_live_buttons(game_db)
    # Nothing lost: the next try works.
    game_db.channel.send_hooks.clear()
    clicks_on(game_db, ORDER_FRAGMENT, *[(ala, key) for key in order])
    assert await godshards.combine(game_db.scene(ala)) is True
    assert await counts(game_db, ala) == {WRATH: 0, ETERNITY: 0, DEATH: 0, PARTICLE: 1}


async def test_too_slow_takes_nothing(game_db, monkeypatch, short_timeouts):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)
    rigged(monkeypatch)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 0}
    assert last(game_db).content.startswith("Fragmenty rozsypują się w Twoich dłoniach")
    assert no_live_buttons(game_db)


@pytest.mark.parametrize("held, text", [
    ((), "Nie masz czego złożyć, <@{id}>."),
    ((WRATH,), "Brakuje Ci jeszcze dwóch z trzech fragmentów, <@{id}>. *Pozostałe skrywają inne z "
               "najpotężniejszych istot tego uniwersum.*"),
    ((WRATH, DEATH), "Brakuje Ci jeszcze jednego z trzech fragmentów, <@{id}>. *Brakujący fragment skrywa któraś "
                     "z najpotężniejszych istot tego uniwersum.*"),
])
async def test_without_all_three_there_is_no_minigame(game_db, held, text):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *held, number=3)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert [message.content for message in game_db.channel.sent] == [text.format(id=ala.id)]
    assert await stored(game_db.bot.db, ala.id, PARTICLE) is None


async def test_a_fragment_gone_during_the_minigame_leaves_everything_as_it_was(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)

    async def play(scene, member, order, shown):
        await items.adjust(game_db.bot, ala, DEATH, -1)              # (the owner's !DajPrzedmiot meanwhile)
        return True

    monkeypatch.setattr(godshards, "_play", play)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 0, PARTICLE: 0}
    assert last(game_db).content == (f"Jednego z fragmentów nie ma już w Twojej sakwie, <@{ala.id}> - nic nie "
                                     "zostało złączone ani zabrane.")


async def test_joins_at_once_give_one_particle_for_one_set(game_db):
    """The transaction locks and counts first: of three joins at the same moment exactly one takes the set."""
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)
    results = await asyncio.gather(*(godshards.join(game_db.bot, ala.id) for _ in range(3)))
    assert sorted(results) == [False, False, True]
    assert await counts(game_db, ala) == {WRATH: 0, ETERNITY: 0, DEATH: 0, PARTICLE: 1}


async def test_a_join_is_all_or_nothing(game_db, monkeypatch):
    """A failure inside the transaction (after the takes) rolls the takes back."""
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)

    async def broken(con, player_id, key, number=1):
        raise DatabaseUnavailable("down")

    monkeypatch.setattr(items, "grant_in", broken)
    with pytest.raises(DatabaseUnavailable):
        await godshards.join(game_db.bot, ala.id)
    monkeypatch.undo()
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 0}


async def test_a_join_that_did_not_answer_is_for_the_owner(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)

    async def play(scene, member, order, shown):
        return True

    async def join(bot, player_id):
        raise DatabaseUnavailable("down")

    monkeypatch.setattr(godshards, "_play", play)
    monkeypatch.setattr(godshards, "join", join)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert last(game_db).content == ui.MSG_FAILED
    assert any(f"<@{ala.id}>" in text and "Cząstka Boga" in text and "DatabaseUnavailable" in text
               for text in game_db.bot.owner_log)


async def test_one_minigame_per_player_and_none_during_a_fight(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)
    godshards._combining.add(ala.id)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert last(game_db).content == f"Fragmenty już drżą w Twoich dłoniach, <@{ala.id}> - dokończ to, co zacząłeś."
    godshards._combining.clear()
    before = len(game_db.channel.sent)
    with challenge.round_running(game_db.channel):
        assert await godshards.combine(game_db.scene(ala)) is False
    assert len(game_db.channel.sent) == before
    # A fight that starts during the minigame: nothing taken, nothing said into it.

    async def play(scene, member, order, shown):
        challenge._mark_fight(scene.channel)
        return True

    monkeypatch.setattr(challenge, "FIGHT_LINGER", 60.0)        # (tests/conftest.py: 0 - on only during a round)

    monkeypatch.setattr(godshards, "_play", play)
    assert await godshards.combine(game_db.scene(ala)) is False
    assert len(game_db.channel.sent) == before
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 0}
    assert ala.id not in godshards._combining


async def test_a_fight_that_starts_while_the_fragments_are_counted_hears_nothing(game_db, monkeypatch):
    """The owner's rule (nothing between a fight's prompts) also for the moment the database is asked:
    neither the refusal nor the minigame is posted into a fight that started meanwhile."""
    ala = game_db.add_member("Ala")
    real_held = godshards.held
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 60.0)        # (tests/conftest.py: 0 - on only during a round)

    async def held(bot, player_id):
        challenge._mark_fight(game_db.channel)
        return await real_held(bot, player_id)

    monkeypatch.setattr(godshards, "held", held)
    assert await godshards.combine(game_db.scene(ala)) is False             # (no fragment: the refusal)
    await give(game_db, ala, WRATH)
    assert await godshards.combine(game_db.scene(ala)) is False             # (one: the "missing" line)
    await give(game_db, ala, ETERNITY, DEATH)
    assert await godshards.combine(game_db.scene(ala)) is False             # (all three: the minigame)
    assert game_db.channel.sent == [] and no_live_buttons(game_db)
    assert await counts(game_db, ala) == {WRATH: 1, ETERNITY: 1, DEATH: 1, PARTICLE: 0}
    assert ala.id not in godshards._combining


# -- the command ------------------------------------------------------------------------------------------

async def test_the_command_is_a_gameplay_command(game_db, cog, monkeypatch):
    bot = game_db.bot
    command = bot.get_command("zloz")
    assert command.cog_name == "Przedmioty" and len(command.checks) == 1
    assert {"złóż", "polacz", "połącz"} <= set(command.aliases)
    ala = game_db.add_member("Ala")
    await give(game_db, ala, *ALL)
    elsewhere = FakeChannel(555, game_db.guild, bot.fake_user, name="inny")
    with bot.state.hold_busy("hunt"):
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!zloz", channel=elsewhere))
    assert elsewhere.sent == []
    with challenge.round_running(game_db.channel):
        before = len(game_db.channel.sent)
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!zloz"))
        assert len(game_db.channel.sent) == before
    with bot.state.hold_busy("event:PARTY"):
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!zloz"))
    assert last(game_db).content == guards.BUSY_NOTICE
    # Typed for real (with Polish letters): it works.
    order, _shown = rigged(monkeypatch)
    clicks_on(game_db, ORDER_FRAGMENT, *[(ala, key) for key in order])
    await run(game_db, ala, "!złóż")
    assert await counts(game_db, ala) == {WRATH: 0, ETERNITY: 0, DEATH: 0, PARTICLE: 1}


async def test_their_lines_in_the_items_view_explain_them_and_the_help_keeps_the_secret(game_db):
    from altermmo.cogs import help as help_cog

    ala = game_db.add_member("Ala")
    await give(game_db, ala, WRATH, PARTICLE)
    lines = await items.view_lines(game_db.bot, ala.id)
    assert "🔥 **Fragmenty Boga: Gniew**: 1 - zbierz wszystkie trzy i złącz je: **!zloz**" in lines
    assert "✴️ **Cząstki Boga**: 1 - **!czastka** - przywołuje jedno z bóstw" in lines
    assert not any("Wieczność" in line or "Śmierć" in line for line in lines)        # (only what he has)
    for secret in ("!zloz", "Fragment", "Boga", "Cząstk", "!czastka"):
        assert secret not in help_cog.HELP_TEXT, secret
