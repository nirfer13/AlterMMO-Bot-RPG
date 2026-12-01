"""The Żniwiarz (altermmo/features/reaper.py): the roll after a sacrifice, the wait for the channel, the
appearance, the fight of buttons with its timing by Discord's clock, the prize, the journal and the lag answer.

Owner, 2026-11-30: "Dorzuciłem do folderu z grą zdjęcie z żniwiarzem, który będzie pojawiał się z niską
szansą ... Walka z żniwiarzem będzie wyglądała nieco w inny sposób ... ktoś ma kliknąć emotkę z czaszką ...
Tylko pytanie, jak szybko dochodzą takie informacje po kliknięciu przycisku".
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from altermmo.cogs import events as events_cog
from altermmo.cogs.ui import UiCog
from altermmo.core import challenge, fightlog, timing, ui
from altermmo.core.fightlog import End, Outcome
from altermmo.core.state import BossPhase, EventType
from altermmo.features import boss_cycle, daily, fightreport, items, pets, reaper

import fakes
from fakes import FakeInteraction, find_component
from test_daily import make_ctx, run_checks
from test_fight_archive import archive, lines, load_report  # noqa: F401 - (a fixture)
from test_pets import add_owner, add_pet, pet_row, sacrifices  # noqa: F401 - (a fixture)

#: The real roll (``tests/conftest.py`` replaces it in every test).
REAL_ROLL = reaper.roll


# -- helpers ------------------------------------------------------------------------------------

async def until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "the expected thing never happened"
        await asyncio.sleep(0.005)


@pytest.fixture
def rules(monkeypatch, tmp_path):
    """``rules(**changes)`` writes a ``reaperConfig.json`` of the test's own (the shipped numbers are the owner's)."""
    path = tmp_path / "reaperConfig.json"
    monkeypatch.setattr(reaper, "CONFIG_FILE", path)

    def write(**changes):
        data = {"chance_percent": {"zwykly": 1, "shiny": 2, "ultra_shiny": 4, "mityczny": 10},
                "accept_seconds": 60, "max_wait_seconds": 900,
                "rounds": [{"buttons": 15, "seconds": 7, "skull_decoys": False},
                           {"buttons": 25, "seconds": 5, "skull_decoys": True}],
                "loot": {"rarity": 2, "boost_min": 20, "boost_max": 55}}
        data.update(changes)
        path.write_text(json.dumps(data), encoding="utf-8")
        return reaper.load_config()[0]

    write()
    return write


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(reaper, "WAIT_POLL", 0.01)
    monkeypatch.setattr(reaper, "AFTERGLOW", 0.01)
    monkeypatch.setattr(reaper, "ORPHAN_SETTLE", 0.0)
    # (A short listening window after the limit, as ``challenge.MIN_GRACE`` in tests/conftest.py; the real
    # one is ``challenge.MAX_GRACE`` - test_a_round_listens_for_the_longest_grace.)
    monkeypatch.setattr(reaper, "LISTEN_GRACE", 0.05)


@pytest.fixture
def prizes(monkeypatch):
    """The prize without a database: what was stored and which drops were drawn."""
    given = SimpleNamespace(ash=[], loot=[])

    async def table_ready(bot, *, refresh=False):
        return True

    async def grant(bot, player_id, key, number=1):
        given.ash.append((int(player_id), key))
        return len(given.ash)

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        given.loot.append((rarity, hunter.id, boost_percent))
        return ""

    monkeypatch.setattr(items, "table_ready", table_ready)
    monkeypatch.setattr(items, "grant", grant)
    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    return given


def the_fight() -> reaper._Fight | None:
    return next(iter(reaper._fights.values()), None)


async def appearance(game):
    return await game.wait_for_buttons(reaper.ACCEPT_KEY)


async def accepted_fight(game, player) -> reaper._Fight:
    """``player`` clicks "Stań do walki"; the first layout is on the fight's message."""
    message = await appearance(game)
    await game.click(message, player, reaper.ACCEPT_KEY)
    await until(lambda: the_fight() is not None and the_fight().layout is not None
                and the_fight().layout.shown_at is not None)
    return the_fight()


def interaction_for(game, fight, member, key: str, *, after: float) -> FakeInteraction:
    """A click Discord stamps ``after`` s after the layout shown now (its clock is moved there first)."""
    target = fight.layout.shown_at + timedelta(seconds=after)
    ahead = (target - fakes.discord_now()).total_seconds()
    if ahead > 0:
        fakes.advance_discord_clock(ahead)
    interaction = FakeInteraction(game.bot, member, fight.message,
                                  data={"custom_id": ui.FLOW_PREFIX + key, "component_type": 2})
    interaction.created_at = fakes.discord_stamp(target)                          # (exactly)
    return interaction


async def press(game, fight, member, index: int | None = None, *, after: float = 1.0) -> FakeInteraction:
    """``member`` clicks button ``index`` (default: the right one) of the layout shown, ``after`` s after it
    appeared by Discord's clock - the way discord.py hands a click to the view."""
    layout = fight.layout
    key = layout.keys[layout.answer if index is None else index]
    return await hand_over(fight, interaction_for(game, fight, member, key, after=after), key)


async def press_at(game, fight, member, index: int, created) -> FakeInteraction:
    """``member`` clicks button ``index`` of the layout shown; Discord stamped the click exactly ``created``."""
    key = fight.layout.keys[index]
    interaction = FakeInteraction(game.bot, member, fight.message,
                                  data={"custom_id": ui.FLOW_PREFIX + key, "component_type": 2})
    interaction.created_at = fakes.discord_stamp(created)
    return await hand_over(fight, interaction, key)


async def hand_over(fight, interaction, key: str) -> FakeInteraction:
    """The click the way discord.py hands it to the view."""
    item = find_component(fight.message.view, key)
    item._refresh_state(interaction, interaction.data)
    if await fight.message.view.interaction_check(interaction):
        await item.callback(interaction)
    return interaction


def wrong_index(layout) -> int:
    return next(index for index in range(len(layout.grid)) if index != layout.answer)


async def next_layout(fight, step: int) -> reaper.Layout:
    await until(lambda: fight.ended or (fight.layout.step > step and fight.layout.shown_at is not None))
    return fight.layout


async def dispatch(game, message, member, custom_id: str) -> FakeInteraction:
    """A click through discord.py's own view store and the two listeners that see every interaction."""
    bot = game.bot
    interaction = FakeInteraction(bot, member, message, channel=game.channel,
                                  data={"custom_id": custom_id, "component_type": 2})
    store = bot._connection._view_store
    before = set(store._ViewStore__tasks)
    store.dispatch_view(2, custom_id, interaction)
    await asyncio.gather(*(set(store._ViewStore__tasks) - before), UiCog(bot).on_interaction(interaction),
                         events_cog.EventsCog(bot).on_interaction(interaction))
    return interaction


def start(game, member, tier: str = "") -> bool:
    return reaper.start(game.scene(member), member, tier)


# -- the config ---------------------------------------------------------------------------------

def test_the_shipped_config_holds_the_architects_defaults():
    config, problem = reaper.load_config()
    assert problem is None and config == reaper.DEFAULTS
    assert [config.chance(tier) for tier in ("", "S", "U", "M")] == [1.0, 2.0, 4.0, 10.0]
    assert [(rule.buttons, rule.seconds, rule.skull_decoys) for rule in config.rounds] == [
        (15, 7.0, False), (20, 6.0, False), (25, 6.0, True), (25, 5.0, True), (25, 5.0, True)]
    assert (config.accept_seconds, config.max_wait_seconds) == (60.0, 900.0)
    assert (config.loot_rarity, config.boost_min, config.boost_max) == (2, 20, 55)


def test_a_wrong_value_falls_back_to_its_default_and_is_named(tmp_path):
    config, problems = reaper.parse({
        "chance_percent": {"zwykly": 3, "shiny": "dużo", "smoczy": 5}, "accept_seconds": 1,
        "rounds": [{"buttons": 40, "seconds": 4, "skull_decoys": "tak"}, {"buttons": 10}],
        "loot": {"rarity": 2, "boost_min": 60, "boost_max": 50}})
    assert config.chance("") == 3.0 and config.chance("S") == 2.0                 # the default for a word
    assert config.accept_seconds == 60.0
    assert config.rounds == (reaper.RoundRule(15, 4.0, False), reaper.RoundRule(10, 6.0, False))
    assert (config.boost_min, config.boost_max) == (20, 55)
    text = "; ".join(problems)
    for fragment in ("chance_percent.shiny", "smoczy", "accept_seconds", "rounds[1].buttons",
                     "rounds[1].skull_decoys", "loot.boost_min"):
        assert fragment in text
    assert reaper.parse([1, 2]) == (reaper.DEFAULTS, ["plik musi zawierać obiekt JSON"])
    assert reaper.parse({"rounds": []})[0].rounds == reaper.DEFAULTS.rounds
    broken = tmp_path / "broken.json"
    broken.write_text("{nie json", encoding="utf-8")
    assert reaper.load_config(broken)[0] == reaper.DEFAULTS and "odczytać" in reaper.load_config(broken)[1]
    assert reaper.load_config(tmp_path / "missing.json") == (reaper.DEFAULTS, "pliku nie ma")


async def test_the_owner_hears_once_about_a_broken_file(game, monkeypatch, tmp_path):
    path = tmp_path / "reaperConfig.json"
    path.write_text('{"accept_seconds": "minuta"}', encoding="utf-8")
    monkeypatch.setattr(reaper, "CONFIG_FILE", path)
    ala = game.add_member("Ala")
    for _ in range(3):
        assert reaper.after_sacrifice(game.scene(ala), ala, "") is False
    await game.settle()
    told = [line for line in game.bot.owner_log if "reaperConfig.json" in line]
    assert len(told) == 1 and "accept_seconds" in told[0]


# -- the roll -----------------------------------------------------------------------------------

def test_the_roll_never_touches_the_games_random():
    random.seed(7)
    state = random.getstate()
    assert REAL_ROLL(0) is False and REAL_ROLL(100) is True
    hits = sum(REAL_ROLL(10) for _ in range(5000))
    assert 350 < hits < 650                                                       # about 10 %
    assert random.getstate() == state


async def test_the_chance_follows_the_class_of_the_soul(game, rules, monkeypatch):
    asked: list[float] = []
    monkeypatch.setattr(reaper, "roll", lambda chance: asked.append(chance) or False)
    ala = game.add_member("Ala")
    for tier in ("", "S", "U", "M"):
        assert reaper.after_sacrifice(game.scene(ala), ala, tier) is False
    assert asked == [1.0, 2.0, 4.0, 10.0]
    rules(chance_percent={"zwykly": 0.5, "mityczny": 50})
    asked.clear()
    reaper.after_sacrifice(game.scene(ala), ala, "M")
    reaper.after_sacrifice(game.scene(ala), ala, "S")
    assert asked == [50.0, 2.0]                                                   # read live, defaults kept


async def test_the_roll_never_breaks_a_sacrifice(game, monkeypatch, caplog):
    def broken():
        raise RuntimeError("disk")

    monkeypatch.setattr(reaper, "load_config", broken)
    ala = game.add_member("Ala")
    assert reaper.after_sacrifice(game.scene(ala), ala, "M") is False
    assert "the roll after a sacrifice failed" in caplog.text


# -- the class of the soul: the pet that was really deleted ---------------------------------------

@pytest.fixture
def souls(monkeypatch):
    """Record ``reaper.after_sacrifice`` calls (the roll itself is tested above)."""
    calls: list[tuple[int, str]] = []

    def after_sacrifice(scene, player, tier=""):
        calls.append((player.id, tier))
        return False

    monkeypatch.setattr(reaper, "after_sacrifice", after_sacrifice)
    return calls


async def test_porzucam_tells_the_reaper_the_class_of_the_pet_deleted_not_the_one_asked_about(
        game_db, sacrifices, souls, monkeypatch):  # noqa: F811
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, pet_id=5)
    await add_pet(db, 5, shiny=True)
    real_confirm = pets._confirm

    async def confirm(scene, player, prompt, **kwargs):
        # (While the question is asked the pet becomes mythic: the DELETE ... RETURNING sees it.)
        await db.execute("UPDATE PETS SET MYTHIC = TRUE, ULTRA_SHINY = TRUE WHERE PET_ID = 5")
        return ui.Confirmation(True)

    monkeypatch.setattr(pets, "_confirm", confirm)
    assert await pets.discard_pet(game.scene(ala, "!porzucam")) is True
    assert souls == [(ala.id, "M")] and await pet_row(db, 5) is None
    monkeypatch.setattr(pets, "_confirm", real_confirm)


async def test_an_ordinary_pet_and_a_missing_row_count_as_ordinary(game_db, sacrifices, souls,  # noqa: F811
                                                                   monkeypatch):
    game, db = game_db, game_db.bot.db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await add_owner(db, ala.id, pet_id=5)
    await add_pet(db, 5)
    await add_owner(db, ola.id, pet_id=9)                                         # PETOWNER points nowhere

    async def confirm(scene, player, prompt, **kwargs):
        return ui.Confirmation(True)

    monkeypatch.setattr(pets, "_confirm", confirm)
    assert await pets.discard_pet(game.scene(ala, "!porzucam")) is True
    assert await pets.discard_pet(game.scene(ola, "!porzucam")) is True
    assert souls == [(ala.id, ""), (ola.id, "")]
    async with db.transaction() as con:
        assert await pets._sacrifice_in(con, ala.id, 12345, False) == pets.Sacrificed(None, "")


async def test_the_mines_sacrifices_tell_the_class_of_the_egg_or_the_swapped_pet(game_db, sacrifices,  # noqa: F811
                                                                                  souls):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    patron = game.add_member("Patron", roles=[pets.patrons.PATRON_ROLES[0]])
    await add_owner(db, ala.id, pet_id=1, pet_id_alt1=2)
    await add_pet(db, 1)
    await add_pet(db, 2, shiny=True, ultra_shiny=True)
    mythic = {**pets.roll_egg(ala), "MYTHIC": True, "ULTRA_SHINY": True, "SHINY": True}
    placed = await pets.place_egg(game.scene(ala), ala, dict(mythic), pets.EGG_SACRIFICE)
    assert placed.status == pets.EGG_SACRIFICED and placed.tier == "M"          # no PETS row: the egg's class
    swapped = await pets.place_egg(game.scene(ala), ala, pets.roll_egg(ala), pets.EGG_SWAP, place=1,
                                   expected_pet=2)
    assert swapped.status == pets.EGG_SWAPPED and swapped.tier == "U"           # the stabled pet that went
    shiny = {**pets.roll_egg(patron), "MYTHIC": False, "ULTRA_SHINY": False, "SHINY": True}
    kept = await pets.place_egg(game.scene(patron), patron, shiny, pets.EGG_SACRIFICE)
    assert kept.kept is not None and kept.tier == "S"                            # a supporter's: the row deleted
    assert souls == [(ala.id, "M"), (ala.id, "U"), (patron.id, "S")]
    assert pets.EggPlaced(pets.EGG_CHANGED).tier == ""


async def test_the_reaper_comes_even_when_the_modifier_step_fails(game, monkeypatch, souls):
    async def broken(scene, msg=True, sacrefice=False):
        raise RuntimeError("Discord 503")

    monkeypatch.setattr(pets.modifiers, "random_modifiers", broken)
    ala = game.add_member("Ala")
    with pytest.raises(RuntimeError):
        await pets._sacrificed(game.scene(ala), ala, None, tier="U")
    assert souls == [(ala.id, "U")]


async def test_a_hit_never_makes_the_sacrifice_wait(game_db, sacrifices, monkeypatch):  # noqa: F811
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, pet_id=5)
    await add_pet(db, 5, mythic=True)
    monkeypatch.setattr(reaper, "roll", lambda chance: chance == 10.0)
    gate = asyncio.Event()

    async def visit(self):
        await gate.wait()

    monkeypatch.setattr(reaper.Reaper, "run", visit)

    async def confirm(scene, player, prompt, **kwargs):
        return ui.Confirmation(True)

    monkeypatch.setattr(pets, "_confirm", confirm)
    assert await asyncio.wait_for(pets.discard_pet(game.scene(ala, "!porzucam")), 5) is True
    assert reaper.current() is not None and reaper.current().player_id == ala.id
    assert reaper.current().tier == "M"
    assert not pets._awaiting_confirmation                                        # the question slot is free
    gate.set()


# -- when he may show himself ---------------------------------------------------------------------

async def test_where_he_may_show_himself(game):
    bot, channel = game.bot, game.channel
    state = bot.state
    assert reaper.why_not_free(bot, channel) is None
    for phase, free in ((BossPhase.SCHEDULED, True), (BossPhase.WAITING, True), (BossPhase.PRE_SPAWN, False),
                        (BossPhase.VISIBLE, True), (BossPhase.ENGAGED, False), (BossPhase.FIGHTING, False)):
        await state.set_boss_phase(phase)
        assert (reaper.why_not_free(bot, channel) is None) is free, phase
    await state.set_boss_phase(BossPhase.IDLE)
    with state.hold_busy("hunt"):
        assert reaper.why_not_free(bot, channel) == "busy (hunt)"
    with challenge.round_running(channel):
        assert reaper.why_not_free(bot, channel) == "a fight is on"
    for kind in (EventType.CHEST, EventType.SHRINE, EventType.MERCHANT):
        state.open_event(kind)
        assert reaper.why_not_free(bot, channel) is None                         # he closes it
        assert state.try_claim_event(kind) or kind is EventType.MERCHANT
        if kind is not EventType.MERCHANT:
            assert reaper.why_not_free(bot, channel) == f"event {kind.name}"     # being claimed: he waits
        state.close_event()
    for kind in (EventType.DUNGEON, EventType.DUEL, EventType.RITUAL, EventType.STORY):
        state.open_event(kind)
        assert reaper.why_not_free(bot, channel) == f"event {kind.name}"
        state.close_event()


async def test_he_waits_for_the_channel_comes_later_and_holds_it(game, rules, quick, prizes, caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    state = game.bot.state
    ala = game.add_member("Ala")
    with state.hold_busy("hunt"):
        assert start(game, ala, "S") is True
        await until(lambda: "waits for the channel (busy (hunt))" in caplog.text)
        await asyncio.sleep(0.05)
        assert not game.channel.ever_sent("Żniwiarz")
        assert "a restart forgets him" in caplog.text
    message = await appearance(game)
    embed = message.embeds[0]
    assert "Przyszedł po duszę towarzysza" in embed.description                    # he came later
    assert reaper.MSG_SOUL["S"] in embed.description
    assert state.busy_owner == "event:REAPER" and state.event_type is EventType.REAPER
    assert state.activity_running and not state.free_for_activity
    assert await state.wait_until_idle(timeout=0.05, poll=0.01) is False         # the boss waits for him
    await reaper.stop()
    assert state.busy_owner is None and state.event_type is EventType.NONE
    assert await state.wait_until_idle(timeout=0.05, poll=0.01) is True


async def test_he_never_comes_when_the_channel_stays_taken(game, rules, quick, caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    rules(max_wait_seconds=0)
    ala = game.add_member("Ala")
    game.bot.state.open_event(EventType.DUEL)                                      # a duel's sign-up: he waits
    assert start(game, ala) is True
    await until(lambda: reaper.current() is None)
    assert "never came: the channel stayed taken (event DUEL)" in caplog.text
    assert not game.channel.ever_sent("Żniwiarz") and game.bot.state.event_type is EventType.DUEL


async def test_the_mine_never_eats_his_wait(game, rules, quick, prizes, caplog):
    """Review 2026-11-30: a mine nobody enters lives until the next event slot - longer than his wait.  The time
    while the open mine is the only thing in his way does not count: he comes when it is over."""
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    rules(max_wait_seconds=0)
    state = game.bot.state
    ala = game.add_member("Ala")
    state.open_event(EventType.DUNGEON)
    assert start(game, ala) is True
    await until(lambda: "waits for the channel (event DUNGEON)" in caplog.text)
    await asyncio.sleep(0.1)                                                       # (many looks; no wait left)
    assert reaper.current() is not None and reaper.current().stage == "waiting"
    assert reaper.why_not_free(game.bot, game.channel, except_mine=True) is None
    state.close_event()                                                            # the mine is over
    message = await appearance(game)
    assert message.content == f"<@{ala.id}>" and "never came" not in caplog.text
    await reaper.stop()
    # Anything else in his way besides the mine counts as before.
    caplog.clear()
    state.open_event(EventType.DUNGEON)
    with state.hold_busy("hunt"):
        assert reaper.why_not_free(game.bot, game.channel, except_mine=True) == "busy (hunt)"
        assert start(game, ala) is True
        await until(lambda: reaper.current() is None)
    assert "never came: the channel stayed taken (busy (hunt))" in caplog.text
    state.close_event()


async def test_one_reaper_at_a_time(game, rules, quick, caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    with game.bot.state.hold_busy("tower"):
        assert start(game, ala) is True
        assert start(game, ola) is False
    assert "another one for Ola" in caplog.text
    await appearance(game)
    assert game.channel.messages[-1].content == f"<@{ala.id}>"


async def test_he_closes_the_chest_and_the_next_event_slot_leaves_him_alone(game, rules, quick, monkeypatch):
    bot = game.bot
    monkeypatch.setattr(bot.supervisor, "start", lambda *args, **kwargs: None)
    cog = events_cog.EventsCog(bot)
    await bot.add_cog(cog)
    assert await cog.run_one_event(forced=EventType.CHEST) is EventType.CHEST
    panel = cog._panel
    assert panel.view is not None and bot.state.event_type is EventType.CHEST
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    message = await appearance(game)
    assert bot.state.event_type is EventType.REAPER and cog._panel is None
    assert panel.view is None                                                     # the chest's button went
    assert not panel.deleted                                                      # nothing was cleared
    # The event loop's next slot (or !SpawnEvent) skips: nothing closes him, nothing clears the channel.
    assert await cog.run_one_event(forced=EventType.PARTY) is None
    assert bot.state.event_type is EventType.REAPER and bot.state.busy_owner == "event:REAPER"
    assert not message.deleted and message.view is not None
    await reaper.stop()


@pytest.mark.parametrize("drawn", [EventType.CHEST, EventType.MERCHANT])
async def test_the_event_slot_is_his_when_he_waits_and_could_take_the_channel(game, rules, quick, prizes,
                                                                              monkeypatch, caplog, drawn):
    """Review 2026-11-30: the slot closes the mine he waits for - it must not open a chest (or bring the
    merchant, who would count as today's visit) only for him to close it seconds later."""
    from altermmo.features import merchant

    caplog.set_level(logging.INFO)
    bot = game.bot
    monkeypatch.setattr(bot.supervisor, "start", lambda *args, **kwargs: None)
    monkeypatch.setattr(reaper, "WAIT_POLL", 0.3)                                  # (his next look comes later)
    cog = events_cog.EventsCog(bot)
    await bot.add_cog(cog)
    bot.state.open_event(EventType.DUNGEON)                                        # the mine: he waits for it
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    await until(lambda: reaper.current().came_late)
    assert await cog.run_one_event(forced=drawn) is None                           # the slot is skipped ...
    assert "Event slot skipped: the Reaper for" in caplog.text
    assert bot.state.event_type is EventType.NONE and cog._panel is None and not merchant.came_today(bot)
    message = await appearance(game)                                               # ... and he takes the channel
    assert reaper.current().closed is None and message.content == f"<@{ala.id}>"
    assert not game.channel.ever_sent("Wędrowny kupiec")
    await reaper.stop()
    # No Reaper waiting: the slot plays as ever.
    assert await cog.run_one_event(forced=EventType.CHEST) is EventType.CHEST


async def test_the_merchant_leaves_without_a_word(game, rules, quick, prizes, monkeypatch):
    from altermmo.features import merchant

    monkeypatch.setattr(merchant, "WATCH_EVERY", 0.01)

    async def nothing_needed(bot):
        return frozenset()

    monkeypatch.setattr(merchant, "available_stores", nothing_needed)
    monkeypatch.setattr(merchant, "draw_stock", lambda config, **kwargs: [
        merchant.Offer(merchant.WARES["rest_kit"], "Zestaw do wypoczynku", 10)])
    bot = game.bot
    task = asyncio.ensure_future(merchant.spawn_merchant(bot.boss_scene()))
    await until(lambda: bot.state.event_type is EventType.MERCHANT)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    await appearance(game)
    stock = await asyncio.wait_for(task, 5)
    assert stock and not game.channel.ever_sent(merchant.MSG_LEAVES)              # sent away: no words
    assert bot.state.event_type is EventType.REAPER


async def test_a_summoned_boss_leaves_only_after_the_reaper(game, monkeypatch):
    bot = game.bot
    cycle = bot.boss_cycle
    monkeypatch.setattr(boss_cycle, "LEAVE_POLL", 0.01)
    await bot.state.set_boss_phase(BossPhase.VISIBLE)
    monkeypatch.setattr(cycle, "summoned_leaves_at", lambda: boss_cycle.clock.utcnow() - timedelta(seconds=1))
    left: list[bool] = []

    async def leaves():
        left.append(True)

    monkeypatch.setattr(cycle, "_summoned_boss_leaves", leaves)
    with bot.state.running_event(EventType.REAPER):
        await cycle._phase_visible()
        assert left == [] and bot.state.boss_phase is BossPhase.VISIBLE           # not while he plays
    await cycle._phase_visible()
    assert left == [True] and bot.state.boss_phase is BossPhase.ENGAGED


# -- the appearance -------------------------------------------------------------------------------

async def test_the_appearance_pings_only_the_player_with_the_picture_and_one_button(game, rules, quick, prizes):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    assert start(game, ala) is True
    message = await appearance(game)
    assert message.content == f"<@{ala.id}>"
    embed = message.embeds[0]
    assert embed.title == "💀 Żniwiarz" and embed.colour.value == 0x8B1A1A
    assert embed.image.url == "attachment://0.png" and message.files == ["0.png"]
    assert embed.description.startswith("Ołtarz jeszcze nie ostygł, gdy z mroku wyłania się **Żniwiarz**.")
    # The rules name all three targets and both ways to lose (review 2026-11-30), one rule a line (2026-12-01).
    assert ("🎯 W każdej rundzie Żniwiarz wskaże **czaszkę 💀, trupią główkę ☠️ albo kość 🦴**.\n"
            "🔍 **Znajdź ją** wśród przycisków i kliknij, zanim minie czas.\n"
            "💀 Jedna pomyłka albo spóźnienie - Żniwiarz **odchodzi z duszą**, a Ty z niczym.") in embed.description
    assert f"w Twoją stronę, <@{ala.id}>." in embed.description and "Kliknij **Stań do walki** - czas mija <t:" \
        in embed.description
    [button] = message.view.children
    assert (button.label, str(button.emoji), button.style) == ("Stań do walki", "⚔️", discord.ButtonStyle.danger)
    other = await game.click(message, ola, reaper.ACCEPT_KEY)
    assert other.answers == [f"Ten przycisk jest dla <@{ala.id}>."]
    mine = await game.click(message, ala, reaper.ACCEPT_KEY)
    await until(lambda: the_fight() is not None)
    assert mine.response.is_done() and not mine.response.deferred              # answered by its own edit
    assert message.view is None and f"⚔️ <@{ala.id}> staje do walki!" in message.embeds[0].description
    assert "czas mija" not in message.embeds[0].description
    sent = [m for m in game.channel.sent if m.content == f"<@{ala.id}>"]
    assert len(sent) == 1


async def test_without_an_answer_he_takes_the_soul_and_goes(game, rules, quick, monkeypatch, tmp_path):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.001)
    monkeypatch.setattr(reaper, "PICTURES_DIR", tmp_path)                           # no picture: words only
    ala = game.add_member("Ala")
    assert start(game, ala, "M") is True
    message = await appearance(game)
    assert not message.embeds[0].image.url and message.files == []
    await until(lambda: reaper.current() is None)
    assert message.view is None
    # The opening stays, the challenge and the rules go (he is gone - owner's screenshots, 2026-11-30).
    assert message.embeds[0].description == "\n\n".join((
        reaper.MSG_APPEAR.format(player_id=ala.id), reaper.MSG_SOUL["M"], reaper.MSG_NOT_ACCEPTED))
    assert "W każdej rundzie" not in message.embeds[0].description and "Kliknij" not in message.embeds[0].description
    assert game.bot.state.busy_owner is None and game.bot.state.event_type is EventType.NONE
    assert not ui.is_live(message.id) and fightlog.last_fight(ala.id) is None


def fall(game, member) -> None:
    """``member`` becomes a fallen hunter: he may not write on the boss channel until the next boss kill."""
    role = game.bot.ids.dead_hunter_role
    game.channel.silenced_roles.add(role)
    member.roles.append(game.guild.add_role(role))


async def test_a_fallen_hunter_is_not_visited_and_nothing_is_closed_for_him(game, rules, quick, caplog):
    """Review 2026-11-30: the player died while the Reaper waited - no ping, no challenge he could not take,
    and the chest that lies on the channel stays."""
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    state = game.bot.state
    ala = game.add_member("Ala")
    with state.hold_busy("boss fight"):
        assert start(game, ala) is True
        await until(lambda: reaper.current().came_late)
        fall(game, ala)
        state.open_event(EventType.CHEST)
    await until(lambda: reaper.current() is None)
    assert "the player cannot play on the channel now (a fallen hunter)" in caplog.text
    assert state.event_type is EventType.CHEST and state.event_alive                # not closed for nothing
    assert game.channel.sent == [] and state.busy_owner is None
    state.close_event()


async def test_a_fallen_hunter_the_cache_did_not_know_is_not_visited_either(game, rules, quick, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    monkeypatch.setattr(reaper.Reaper, "may_play_now", lambda self: True)           # (not in the cache)
    ala = game.add_member("Ala")
    fall(game, ala)
    assert start(game, ala) is True
    await until(lambda: reaper.current() is None)
    assert "is a fallen hunter now" in caplog.text
    assert game.channel.sent == [] and game.bot.state.event_type is EventType.NONE


async def test_the_event_slot_plays_when_his_player_fell_meanwhile(game, rules, quick, monkeypatch):
    """A Reaper who will not come (his player is a fallen hunter) takes no event slot."""
    bot = game.bot
    monkeypatch.setattr(bot.supervisor, "start", lambda *args, **kwargs: None)
    monkeypatch.setattr(reaper, "WAIT_POLL", 0.3)
    cog = events_cog.EventsCog(bot)
    await bot.add_cog(cog)
    bot.state.open_event(EventType.DUNGEON)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    await until(lambda: reaper.current().came_late)
    fall(game, ala)
    assert await cog.run_one_event(forced=EventType.CHEST) is EventType.CHEST
    await until(lambda: reaper.current() is None)                                  # he does not come ...
    assert bot.state.event_type is EventType.CHEST and bot.state.event_alive       # ... and the chest stays
    assert not game.channel.ever_sent("Żniwiarz")


# -- the fight ------------------------------------------------------------------------------------

def test_layouts_are_fair_and_varied():
    rng = random.Random(3)
    previous = None
    seen_targets = set()
    for step in range(300):
        rule = reaper.RoundRule(rng.choice((15, 20, 25)), 5.0, rng.random() < 0.5)
        layout = reaper.draw_layout(rule, number=1, step=step, previous=previous, rng=rng)
        grid = layout.grid
        assert len(grid) == rule.buttons and len(set(grid)) == len(grid)
        assert grid[layout.answer] == layout.target.emoji and grid.count(layout.target.emoji) == 1
        assert layout.target is not previous
        others = {target.emoji for target in reaper.TARGETS if target is not layout.target}
        assert others <= set(grid) if rule.skull_decoys else not (others & set(grid))
        for emoji in grid:
            assert "‍" not in emoji and len(emoji.replace("️", "")) == 1
            assert emoji == layout.target.emoji or layout.target.emoji.replace("️", "") not in emoji
        assert sum(emoji in layout.target.lookalikes for emoji in grid) >= (len(grid) - 1 - len(others)) // 2 - 1
        keys = layout.keys
        assert keys[0] == f"reaper:{step}:0" and len(set(keys)) == len(keys)
        assert all(len(ui.FLOW_PREFIX + key) <= 100 for key in keys)
        assert [choice.row for choice in layout.choices()] == [index // 5 for index in range(len(grid))]
        previous = layout.target
        seen_targets.add(layout.target)
    assert seen_targets == set(reaper.TARGETS)
    for target in reaper.TARGETS:
        assert target.emoji not in target.lookalikes and not set(target.lookalikes) & set(reaper.DARK_POOL)


def test_the_pools_have_no_emoji_that_vanish_on_a_grey_button():
    """Owner's screenshots (2026-11-30): ✴️, 🕷️, 👾 and 🕸️ nearly vanished on Discord's grey buttons; the ☠️
    rounds were too easy - pale faces are among its decoys now (never anything with a skull or a bone)."""
    every = [emoji for target in reaper.TARGETS for emoji in target.lookalikes] + list(reaper.DARK_POOL)
    assert not {"✴️", "🕷️", "👾", "🕸️"} & set(every)
    assert "❇️" in reaper.CROSSBONES.lookalikes and "😵" in reaper.SKULL.lookalikes
    assert {"🌙", "🧪"} <= set(reaper.DARK_POOL)
    assert {"👻", "🗿", "🤖", "👽"} <= set(reaper.CROSSBONES.lookalikes)
    for pool in (*(target.lookalikes for target in reaper.TARGETS), reaper.DARK_POOL):
        assert len(set(pool)) == len(pool)                                         # no emoji twice in a pool
    for emoji in every:                                                             # no skull, no bone inside
        assert not any(part in emoji for part in ("💀", "☠", "🦴", "🏴", "🍖", "🍗")), emoji
    # Enough for the largest layout: 24 different decoys whatever the target.
    rule = reaper.RoundRule(25, 5.0, True)
    targets = set()
    for seed in range(90):
        layout = reaper.draw_layout(rule, number=3, step=seed, rng=random.Random(seed))
        assert len(set(layout.grid)) == 25
        targets.add(layout.target)
    assert targets == set(reaper.TARGETS)


async def test_a_won_fight_round_by_round_through_the_clicks_own_answers(game, rules, quick, prizes, archive):  # noqa: F811
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False},
                  {"buttons": 20, "seconds": 6, "skull_decoys": False},
                  {"buttons": 25, "seconds": 5, "skull_decoys": True}])
    ala = game.add_member("Ala")
    assert start(game, ala, "U") is True
    fight = await accepted_fight(game, ala)
    message = fight.message
    assert message.content == "" and message in game.channel.sent                 # the countdown's message
    assert [edit.get("content") for edit in message.edits[:3]] == ["Walka za 3... 2...", "Walka za 3... 2... 1...", ""]
    first = fight.layout
    assert len(message.view.children) == 15
    assert message.embeds[0].description == (f"**Runda 1/3** - kliknij **{first.target.accusative}** "
                                             f"{first.target.emoji} (masz 7 s)")
    clicks = []
    for number, after in ((1, 1.84), (2, 2.5), (3, 0.91)):
        layout = fight.layout
        assert layout.number == number
        clicks.append(await press(game, fight, ala, after=after))
        await next_layout(fight, layout.step)
    await until(lambda: reaper.current() is None)
    assert all(click.response.is_done() and not click.response.deferred for click in clicks)
    assert all(click.replies == [] for click in clicks)                           # nothing posted between rounds
    description = message.embeds[0].description
    assert "✅ Runda 1: " in description and " w 1,84 s" in description and " w 0,91 s" in description
    assert description.endswith(reaper.MSG_WON) and message.view is None
    ash = items.BY_KEY[items.ASH]
    assert prizes.ash == [(ala.id, items.ASH)]
    assert game.channel.contains(reaper.MSG_PRIZE.format(emoji=ash.emoji, name=ash.name, player_id=ala.id))
    assert "Na ołtarzu zostaje garść szarego prochu: ⚱️ **Proch poświęcenia** trafia do Twojej sakwy" \
        in game.channel.messages[-1].text
    # Posted on the channel: the appearance, the fight (the countdown's message) and the prize - nothing else.
    assert [sent.content.split(" ")[0] for sent in game.channel.sent] == [f"<@{ala.id}>", "", "Żniwiarz"]
    [(rarity, hunter, boost)] = prizes.loot
    assert rarity == 2 and hunter == ala.id and 20 <= boost <= 55
    assert game.bot.state.busy_owner is None and game.bot.state.event_type is EventType.NONE
    assert ui.is_live(message.id) or reaper._fights == {}                         # (still answering late clicks)
    await until(lambda: reaper._fights == {})
    assert not ui.is_live(message.id) and message.view is None                    # the message is left as shown

    [record] = lines(archive)
    assert record["kind"] == "reaper" and record["detail"] == "U" and record["end"] == "won"
    assert [entry["outcome"] for entry in record["rounds"]] == ["correct"] * 3
    first_round = record["rounds"][0]
    assert first_round["elapsed"] == 1.84 and first_round["click"]["shown_by"] == "edit"
    assert record["rounds"][1]["click"]["shown_by"] == "response"
    assert all(entry["click"]["next_after"] is not None and entry["click"]["next_by"] == "response"
               for entry in record["rounds"])
    assert record["rounds"][2]["click"]["buttons"] == 25 and record["v"] == 2
    # The fight's own title (no 💀 right above "kliknij trupią główkę ☠️"); the appearance keeps "💀 Żniwiarz".
    assert message.embeds[0].title == "⚔️ Walka ze Żniwiarzem"
    assert game.channel.sent[0].embeds[0].title == "💀 Żniwiarz"
    # !walka: rounds (never "tury"), decimal commas, no "next layout" after the last click - the end followed it.
    text = fightreport.explain(fightlog.last_fight(ala.id), None, subject_id=ala.id)
    rounds = {line.split(":")[0]: line for line in text.splitlines() if line.startswith("runda ")}
    assert "limit 7,00 s - 1,84 s, dobrze; następna plansza po " in rounds["runda 1"]
    assert rounds["runda 3"].endswith("0,91 s, dobrze")
    assert text.endswith("Ping bota w tej walce: 0-0 ms; zakłócone rundy: 0.") and "tur" not in text


async def test_a_wrong_click_loses_and_shows_red_and_green(game, rules, quick, prizes):
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    wrong = wrong_index(layout)
    click = await press(game, fight, ala, wrong, after=1.2)
    await until(lambda: reaper.current() is None)
    assert click.response.is_done() and not click.response.deferred
    view = fight.message.view
    styles = {child.custom_id: child.style for child in view.children}
    assert all(child.disabled for child in view.children)
    assert styles[ui.FLOW_PREFIX + layout.keys[layout.answer]] is discord.ButtonStyle.success
    assert styles[ui.FLOW_PREFIX + layout.keys[wrong]] is discord.ButtonStyle.danger
    assert sum(style is discord.ButtonStyle.secondary for style in styles.values()) == len(layout.grid) - 2
    description = fight.message.embeds[0].description
    assert f"❌ Runda 1: {layout.grid[wrong]} zamiast {layout.target.emoji}" in description
    assert description.endswith(reaper.MSG_LOST_WRONG)
    assert prizes.ash == [] and prizes.loot == []
    recorded = fightlog.last_fight(ala.id)
    assert recorded.end is End.LOST and recorded.decisive.outcome is Outcome.WRONG_WORD
    assert recorded.decisive.typed == layout.grid[wrong] and recorded.decisive.elapsed == pytest.approx(1.2)


async def test_too_slow_loses_and_only_the_right_one_is_green(game, rules, quick, prizes, monkeypatch):
    rules(rounds=[{"buttons": 15, "seconds": 1, "skull_decoys": False}])
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)                             # 1 s -> 0.05 s (accept: 3 s)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    visit = reaper.current()
    await game.click(await appearance(game), ala, reaper.ACCEPT_KEY)
    await until(lambda: reaper.current() is None)
    fight = visit.fight
    layout = fight.layout
    styles = [child.style for child in fight.message.view.children]
    assert styles.count(discord.ButtonStyle.success) == 1 and discord.ButtonStyle.danger not in styles
    assert styles[layout.answer] is discord.ButtonStyle.success
    description = fight.message.embeds[0].description
    assert "⌛ Runda 1: zabrakło czasu" in description and description.endswith(reaper.MSG_LOST_SLOW)
    recorded = fightlog.last_fight(ala.id)
    assert recorded.decisive.outcome is Outcome.TIMEOUT and recorded.decisive.late is None


async def test_a_click_made_after_the_limit_is_too_slow_one_within_the_tolerance_counts(game, rules, quick,
                                                                                         prizes):
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False},
                  {"buttons": 15, "seconds": 7, "skull_decoys": False}])
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    step = fight.layout.step
    await press(game, fight, ala, after=7.0 + challenge.TOLERANCE - 0.01)       # within the tolerance
    layout = await next_layout(fight, step)
    assert layout.number == 2 and not fight.ended
    late = await press(game, fight, ala, after=7.0 + challenge.TOLERANCE + 0.3)
    await until(lambda: reaper.current() is None)
    assert late.response.is_done()
    description = fight.message.embeds[0].description
    assert f"⌛ Runda 2: {layout.target.emoji} dopiero po 7,55 s" in description
    assert description.endswith(reaper.MSG_LOST_SLOW)
    decisive = fightlog.last_fight(ala.id).decisive
    assert decisive.outcome is Outcome.TIMEOUT and decisive.late.after == pytest.approx(7.55)


async def test_a_late_click_on_a_wrong_button_names_what_was_clicked_and_what_was_asked(game, rules, quick,
                                                                                       prizes):
    """Review 2026-11-30: the list's emoji is the target ("✅ Runda 3: 💀 w 1,84 s") - a late wrong click must
    not read as if its emoji had been the one to click."""
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False}])
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    wrong = wrong_index(layout)
    await press(game, fight, ala, wrong, after=7.6)
    await until(lambda: reaper.current() is None)
    description = fight.message.embeds[0].description
    assert (f"⌛ Runda 1: {layout.grid[wrong]} zamiast {layout.target.emoji}, do tego dopiero po 7,60 s"
            in description)
    assert description.endswith(reaper.MSG_LOST_SLOW)


async def test_clicks_that_do_not_count_are_answered_silently(game, rules, quick, prizes):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    too_fast = await press(game, fight, ala, wrong_index(layout), after=0.05)    # aimed at the layout before
    stranger = await press(game, fight, ola, layout.answer, after=1.0)
    await until(lambda: too_fast.response.deferred)
    assert too_fast.response.deferred and too_fast.replies == []
    assert stranger.response.deferred and stranger.replies == []                  # (silent: the fight is on)
    assert fight.layout is layout and not fight.ended
    await press(game, fight, ala, after=1.5)
    await next_layout(fight, layout.step)
    assert fight.layout.number == 2
    entry = fightlog.open_fight(game.channel).rounds[0]
    assert entry.outcome is Outcome.CORRECT and entry.click.ignored == 2


async def test_a_double_click_and_a_click_on_the_old_layout_never_count(game, rules, quick, prizes):
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    old_wrong = ui.FLOW_PREFIX + layout.keys[wrong_index(layout)]
    await press(game, fight, ala, after=1.0)
    second = layout.keys[layout.answer]                                           # the same button again
    again = interaction_for(game, fight, ala, second, after=1.1)
    await fight.view._clicked(second, again)                                      # still on its way: dispatched
    await next_layout(fight, layout.step)
    await until(lambda: again.response.deferred)
    assert fight.layout.number == 2 and not fight.ended
    # After the edit discord.py no longer knows the old keys: the orphan acknowledger answers.
    late = await dispatch(game, fight.message, ala, old_wrong)
    assert late.response.deferred and late.replies == [] and not fight.ended


async def test_a_click_on_the_new_layout_discord_py_does_not_know_yet_is_handed_to_the_fight(game, rules, quick,
                                                                                            prizes):
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    # (The layout is on Discord, but its keys are not in discord.py's store yet.)
    key = layout.keys[layout.answer]
    store = game.bot._connection._view_store
    store._views.get(fight.message.id, {}).pop((2, ui.FLOW_PREFIX + key), None)
    interaction = interaction_for(game, fight, ala, key, after=0.8)
    store.dispatch_view(2, ui.FLOW_PREFIX + key, interaction)                     # nobody takes it ...
    await reaper.answer_orphan(interaction)                                       # ... but the acknowledger does
    await next_layout(fight, layout.step)
    assert fight.layout.number == 2
    assert interaction.response.is_done() and not interaction.response.deferred   # the next layout was its answer
    entry = fightlog.open_fight(game.channel).rounds[0]
    assert entry.outcome is Outcome.CORRECT and entry.elapsed == pytest.approx(0.8)
    # A click the view did take is never answered twice.
    seen = await press(game, fight, ala, wrong_index(fight.layout), after=0.1)
    await reaper.answer_orphan(seen)
    await until(lambda: seen.response.deferred)                                    # (once, by the fight: too fast)
    assert not fight.ended


async def test_the_dust_forgives_the_first_mistake_and_the_round_is_played_again(game_db, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    assert await items.table_ready(game.bot)
    await items.grant(game.bot, ala.id, items.DUST, 2)
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    mistake = await press(game, fight, ala, wrong_index(first), after=1.0)
    again = await next_layout(fight, first.step)
    assert again.number == 1 and again.step == first.step + 1 and not fight.ended
    assert again.target is not first.target                                       # a fresh layout
    assert mistake.response.is_done() and not mistake.response.deferred          # shown through its answer
    assert "✨ Runda 1: pomyłka, ale **Nieuchwytny pył**" in fight.message.embeds[0].description
    await press(game, fight, ala, after=1.0)
    second = await next_layout(fight, again.step)
    await press(game, fight, ala, wrong_index(second), after=1.0)                 # the dust worked once already
    await until(lambda: reaper.current() is None)
    assert fight.message.embeds[0].description.endswith(reaper.MSG_LOST_WRONG)
    assert await items.count(game.bot, ala.id, items.DUST) == 1                   # one used up
    assert await items.count(game.bot, ala.id, items.ASH) == 0
    recorded = fightlog.last_fight(ala.id)
    assert [entry.saved for entry in recorded.rounds] == [fightlog.SAVED_BY_DUST, None, None]


async def test_disrupted_rounds_are_repeated_and_three_in_a_row_end_it_with_no_loser(game, rules, quick, prizes,
                                                                                    caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    message = await appearance(game)
    edits: list[dict] = []

    def refuse(sent):
        if sent.content == "Walka za 3...":
            real = sent.edit

            async def edit(**kwargs):
                edits.append(kwargs)
                if "view" in kwargs:                                              # Discord refuses every layout
                    raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
                return await real(**kwargs)

            sent.edit = edit

    game.channel.send_hooks.append(refuse)
    await game.click(message, ala, reaper.ACCEPT_KEY)
    await until(lambda: reaper.current() is None)
    assert game.channel.ever_sent(reaper.MSG_INTERRUPTED)                         # the words alone
    recorded = fightlog.last_fight(ala.id)
    assert recorded.end is End.INTERRUPTED and recorded.losers == ()
    assert [entry.outcome for entry in recorded.rounds] == [Outcome.DISRUPTED] * 3
    assert any("przerwana - 3 rundy z rzędu" in line for line in game.bot.owner_log)
    assert prizes.ash == [] and game.bot.state.busy_owner is None
    # "lag" after it: one short line - in rounds.
    assert fightreport.on_message(game.bot, game.say(ala, "lagi")) is True
    await until(lambda: game.channel.contains("kilka rund z rzędu było zakłóconych"))
    assert game.channel.messages[-1].content == (
        f"<@{ala.id}> Ta walka (**walka ze Żniwiarzem**) została przerwana przez problemy z połączeniem: kilka "
        "rund z rzędu było zakłóconych i nie dało się ich uczciwie ocenić. Nikt jej nie przegrał.")
    assert "przerwana przez problemy z połączeniem" in fightreport.explain(recorded, None, subject_id=ala.id)


async def test_a_fight_interrupted_by_an_error_is_not_explained_as_connection_trouble(game):
    """Review 2026-11-30: an error (or a countdown that could not be posted) is no disrupted round - "lag" gets
    no answer (as after any fight that raised) and !walka does not blame the connection."""
    ala = game.add_member("Ala")
    fightlog.begin(game.channel, fightlog.KIND_REAPER, [ala], detail="M")
    fightlog.interrupted(game.channel, "error")
    recorded = fightlog.last_fight(ala.id)
    assert recorded.end is End.INTERRUPTED and recorded.disrupted_rounds() == []
    assert fightreport.on_message(game.bot, game.say(ala, "lag")) is False
    text = fightreport.explain(recorded, None, subject_id=ala.id)
    assert fightreport.RESULT_UNKNOWN in text and "połączeniem" not in text


async def test_a_dropped_connection_repeats_the_round(game, rules, quick, prizes, monkeypatch):
    rules(rounds=[{"buttons": 15, "seconds": 1, "skull_decoys": False}])
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)
    net = game.bot.net
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    net.mark_disconnected()
    await asyncio.sleep(0.2)
    net.mark_connected()
    again = await next_layout(fight, first.step)
    assert again.number == 1 and not fight.ended
    assert ("⚡ Runda 1: połączenie się zacięło - ta próba się nie liczy. Jeszcze raz."
            in fight.message.embeds[0].description)
    await press(game, fight, ala, after=0.25)
    await until(lambda: reaper.current() is None)
    recorded = fightlog.last_fight(ala.id)
    assert [entry.outcome for entry in recorded.rounds] == [Outcome.DISRUPTED, Outcome.CORRECT]
    assert recorded.end is End.WON and recorded.rounds[0].disturbed
    # In "rounds", as the fight's own message says (review 2026-11-30).
    assert fightreport.troubles(recorded) == [
        "runda 1 została zakłócona przez połączenie i powtórzona (nie liczyła się)"]
    assert "zakłócone rundy: 1" in fightreport.explain(recorded, None, subject_id=ala.id)


async def test_the_prize_is_paid_once_and_a_failed_store_pings_the_owner(game, rules, quick, monkeypatch):
    given: list = []

    async def table_ready(bot, *, refresh=False):
        return True

    async def grant(bot, player_id, key, number=1):
        given.append(key)
        raise ConnectionError("database")

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        given.append("loot")
        return ""

    monkeypatch.setattr(items, "table_ready", table_ready)
    monkeypatch.setattr(items, "grant", grant)
    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    ala = game.add_member("Ala")
    visit = reaper.Reaper(game.scene(ala), ala, "")
    await visit._prize()
    await visit._prize()
    assert given == [items.ASH, "loot"]                                           # never retried, never twice
    assert game.channel.messages[-1].content == reaper.MSG_PRIZE_HEAD
    assert any("!DajPrzedmiot @gracz proch poświęcenia 1" in line for line in game.bot.owner_log)


async def test_the_prize_is_stored_for_real(game_db, rules):
    game = game_db
    ala = game.add_member("Ala")
    visit = reaper.Reaper(game.scene(ala), ala, "")
    assert await visit._store_ash() is True and await visit._store_ash() is True
    assert await items.count(game.bot, ala.id, items.ASH) == 2


# -- the journal, the lag answer, the report ------------------------------------------------------

async def test_a_lag_complaint_after_a_lost_fight_gets_an_answer_about_clicks(game, rules, quick, prizes):
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    await press(game, fight, ala, after=1.4)
    layout = await next_layout(fight, fight.layout.step)
    await press(game, fight, ala, wrong_index(layout), after=2.06)
    await until(lambda: reaper.current() is None)
    recorded = fightlog.last_fight(ala.id)
    text = fightreport.explain(recorded, ala.id)
    assert text.startswith(f"<@{ala.id}> Sprawdziłem zapis tej walki: **walka ze Żniwiarzem**, przegrana w rundzie 2.")
    assert f"trzeba było kliknąć {layout.target.emoji}, a kliknięty został {layout.grid[wrong_index(layout)]}" in text
    # Rounds, never "tury"; the decimal comma in every number, as in the fight's message (review 2026-11-30).
    assert "(po **2,06 s**)" in text and "limit 7,00 s - 1,40 s, dobrze; następna plansza po " in text
    [second] = [line for line in text.splitlines() if line.startswith("runda 2: ")]
    assert second == (f"runda 2: {layout.target.emoji}, limit 5,00 s - 2,06 s, kliknięte "
                      f"{layout.grid[wrong_index(layout)]}")
    assert "następna plansza po" not in second                                     # (what followed was the end)
    assert " Od kliknięcia do następnej planszy minęło w tej walce " in text       # (round 1's only)
    assert " W tej rundzie mój ping wynosił **0 ms**" in text
    assert "tur" not in text and re.search(r"\d\.\d", text) is None
    assert "od chwili, gdy Discord pokazał planszę rundy" in text and "Słowo" not in text
    assert len(text) <= fightreport.MESSAGE_LIMIT
    message = game.say(ala, "lag")
    assert fightreport.on_message(game.bot, message) is True


def test_the_lag_report_reads_a_reapers_fight(tmp_path):
    report = load_report()
    record = {"v": 2, "kind": "reaper", "detail": None, "started_at": "2026-11-30T10:00:00.000+00:00",
              "end": "lost", "fighters": [{"id": 1, "name": "Ala"}], "decisive_round": 2,
              "rounds": [{"number": 1, "outcome": "correct", "elapsed": 1.2, "arrival": None, "late": None,
                          "click": {"target": "💀", "next_after": 0.41, "shown_by": "edit"}},
                         {"number": 2, "outcome": "wrong word", "elapsed": 0.9, "arrival": None, "late": None,
                          "click": {"target": "🦴", "next_after": 0.38, "shown_by": "response"}}]}
    text = report.report([record], None)
    assert text.startswith("Walki: 0\n")                                         # (no typed fight at all)
    assert "Żniwiarz (przyciski): walk 1, rund 2" in text and "Kliknięcie -> następna plansza" in text
    assert "maks. 0.41 s" in text and "response 1" in text and "Wyniki walk: lost 1" in text


def test_the_lag_report_keeps_the_reaper_out_of_the_typed_numbers():
    """Review 2026-11-30: a round of his with no click is no typed round "without an answer in 20 s", and his
    fights are not in the typed fights and results."""
    report = load_report()
    typed = {"v": 2, "kind": "boss", "detail": 4, "started_at": "2026-11-29T09:00:00.000+00:00", "end": "won",
             "fighters": [{"id": 2, "name": "Ola"}], "decisive_round": None,
             "rounds": [{"number": 1, "word": "atak", "limit": 5.0, "outcome": "correct", "elapsed": 1.0,
                         "arrival": None, "late": None, "click": None}]}
    silent = {"v": 2, "kind": "reaper", "detail": "M", "started_at": "2026-11-30T10:00:00.000+00:00", "end": "lost",
              "fighters": [{"id": 1, "name": "Ala"}], "decisive_round": 1,
              "rounds": [{"number": 1, "outcome": "timeout", "elapsed": None, "arrival": None, "late": None,
                          "click": {"target": "💀", "next_after": None, "shown_by": "edit"}}]}
    won = {**silent, "end": "won", "decisive_round": None,
           "rounds": [{"number": 1, "outcome": "correct", "elapsed": 1.1, "arrival": None, "late": None,
                       "click": {"target": "🦴", "next_after": 0.3, "shown_by": "edit", "delivered_late": False}}]}
    alone = report.report([typed], None)
    mixed = report.report([typed, silent, won], None)
    assert mixed.split("\n\nŻniwiarz")[0] == alone                               # the typed part as without him
    assert "Walki: 1 (2026-11-29 - 2026-11-29)" in mixed and "Wyniki: won 1" in mixed
    assert "bez żadnej odpowiedzi" not in mixed
    assert "Żniwiarz (przyciski): walk 2, rund 2" in mixed and "Wyniki walk: lost 1, won 1" in mixed
    assert "Wyniki rund: correct 1, timeout 1" in mixed
    late = {**silent, "rounds": [{**silent["rounds"][0], "late": {"after": 4.9, "in_grace": False},
                                  "click": {"target": "💀", "delivered_late": True}}]}
    assert "Kliknięcia na czas, które dotarły do bota po końcu rundy: 1" in report.report([late], None)


def test_the_archives_line_takes_the_true_median_of_the_turnarounds(game):
    """Review 2026-11-30: of two values the "median" was the larger one."""
    ala = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_REAPER, [ala])
    for number, turnaround in ((1, 0.30), (2, 0.40)):
        record = fightlog.open_click_round(game.channel, turn=number, asked=ala, word="czaszka", target="💀",
                                           limit=7.0, buttons=15)
        shown = fakes.discord_now()
        record.shown(1, shown, how="edit")
        record.clicked(ala, "💀", correct=True, clicked_at=shown + timedelta(seconds=1), reaction=1.0)
        record.next_shown(shown + timedelta(seconds=1 + turnaround), how="response")
    fightlog.won(game.channel)
    assert "click->next layout (Discord's clock) median 0.35 s, at most 0.40 s" in fightlog.summary_line(fight)


# -- !SpawnReaper ---------------------------------------------------------------------------------

async def test_spawn_reaper_is_for_administrators_and_brings_him(game, rules, quick, prizes):
    cog = events_cog.EventsCog(game.bot)
    admin = game.add_member("Admin")
    ala = game.add_member("Ala")
    ctx = make_ctx(game, admin, "!SpawnReaper", admin=True)
    await run_checks(cog.spawn_reaper, ctx)
    with pytest.raises(Exception):
        await run_checks(cog.spawn_reaper, make_ctx(game, ala, "!SpawnReaper"))
    await cog.spawn_reaper.callback(cog, ctx, ala)
    assert game.channel.contains(f"Żniwiarz przyjdzie po <@{ala.id}>, gdy tylko kanał bossa będzie wolny "
                                 "(czeka najwyżej 15 min).")
    await cog.spawn_reaper.callback(cog, ctx, None)
    assert game.channel.contains(reaper.MSG_SPAWN_ALREADY)
    message = await appearance(game)
    assert message.content == f"<@{ala.id}>" and reaper.current().forced
    assert "SpawnReaper" in {command.name for command in cog.get_commands()}


# -- the stamps when Discord's answer does not carry one -------------------------------------------

async def test_an_answer_without_a_stamp_is_timed_by_the_estimate(game, rules, quick, prizes, monkeypatch, archive):  # noqa: F811
    async def no_resource(self, **kwargs):
        self._answer()
        await self._interaction.message.edit(**kwargs)
        return None                                                               # (no "resource" in the answer)

    monkeypatch.setattr(fakes.FakeResponse, "edit_message", no_resource)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    click = await press(game, fight, ala, after=1.0)
    second = await next_layout(fight, first.step)
    assert second.number == 2 and click.response.is_done()
    # The estimate: the click's stamp plus the time since the bot took it - never before the click.
    assert second.shown_at >= click.created_at
    assert (second.shown_at - click.created_at).total_seconds() < 0.5
    await press(game, fight, ala, after=1.2)
    await until(lambda: reaper.current() is None)
    [record] = lines(archive)
    assert record["end"] == "won" and record["rounds"][1]["click"]["shown_by"] == "estimate"
    assert record["rounds"][0]["click"]["next_by"] == "estimate"


async def test_a_failed_answer_falls_back_to_editing_the_message(game, rules, quick, prizes, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="altermmo.features.reaper")

    async def refused(self, **kwargs):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10062,
                                                                                 "message": "Unknown interaction"})

    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    edits = len(fight.message.edits)
    monkeypatch.setattr(fakes.FakeResponse, "edit_message", refused)
    await press(game, fight, ala, after=1.0)
    second = await next_layout(fight, first.step)
    assert second.number == 2 and len(fight.message.edits) == edits + 1          # shown by an edit instead
    assert "the click's answer failed (NotFound" in caplog.text
    entry = fightlog.open_fight(game.channel).rounds[-1]
    assert entry.click.shown_by == "edit"
    assert second.earliest is not None and second.earliest < second.shown_at      # (the answer may have shown it)


async def test_a_click_on_a_layout_shown_again_counts_from_its_earliest_moment(game, rules, quick, prizes,
                                                                              monkeypatch):
    """Review 2026-11-30: Discord applied the click's answer - the player sees round 2 from S1 - but the answer
    failed (40060 after discord.py's retry) and the bot edited the message again: its stamp S2 is 1.2 s late.
    A click made on round 2 at S1 + 0.9 s counts (it carries round 2's keys); a blind double click at
    S1 + 0.05 s is still ignored."""
    applied: list = []

    async def applied_then_failed(self, **kwargs):
        self._answer()
        await self._interaction.message.edit(**kwargs)
        applied.append(self._interaction.message.edited_at)                       # S1: the player sees it
        fakes.advance_discord_clock(1.2)
        raise discord.HTTPException(SimpleNamespace(status=400, reason="Bad Request"),
                                    {"code": 40060, "message": "Interaction has already been acknowledged."})

    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    assert first.earliest is None                                                  # (an ordinary first edit)
    monkeypatch.setattr(fakes.FakeResponse, "edit_message", applied_then_failed)
    await press(game, fight, ala, after=1.0)
    second = await next_layout(fight, first.step)
    s1 = applied[0]
    assert second.number == 2 and (second.shown_at - s1).total_seconds() > 1.19  # the stamp is late ...
    assert second.earliest is not None                                             # ... the bound is not
    assert second.earliest <= s1 + timedelta(seconds=0.05)                         # (Windows' clock steps)
    blind = await press_at(game, fight, ala, wrong_index(second), s1 + timedelta(seconds=0.05))
    await until(lambda: blind.response.deferred)
    assert not fight.ended and fight.layout is second
    await press_at(game, fight, ala, second.answer, s1 + timedelta(seconds=0.9))
    await until(lambda: reaper.current() is None)
    recorded = fightlog.last_fight(ala.id)
    assert recorded.end is End.WON and recorded.rounds[1].outcome is Outcome.CORRECT
    assert 0.85 <= recorded.rounds[1].elapsed < 1.2                               # never negative
    assert recorded.rounds[1].click.ignored == 1                                  # (the blind one)


async def test_an_edit_sent_twice_marks_its_layout_as_maybe_seen_earlier(game, rules, quick, prizes):
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    message = await appearance(game)

    def flaky(sent):
        if sent.content == "Walka za 3...":
            real, failed = sent.edit, []

            async def edit(**kwargs):
                if "view" in kwargs and not failed:                               # the first layout: once a 503
                    failed.append(True)
                    raise discord.HTTPException(SimpleNamespace(status=503, reason="Service Unavailable"), "busy")
                return await real(**kwargs)

            sent.edit = edit

    game.channel.send_hooks.append(flaky)
    await game.click(message, ala, reaper.ACCEPT_KEY)
    await until(lambda: the_fight() is not None and the_fight().layout is not None
                and the_fight().layout.shown_at is not None, timeout=5)
    layout = the_fight().layout
    assert layout.earliest is not None and layout.earliest < layout.shown_at
    await reaper.stop()


def test_a_round_listens_for_the_longest_grace():
    """Review 2026-11-30: a click cannot be found in the history like a late typed answer - the round listens
    as long as ``challenge`` ever lets a typed round listen."""
    assert reaper.LISTEN_GRACE == challenge.MAX_GRACE == 3.0


async def test_a_click_made_in_time_still_counts_when_it_reaches_the_bot_late(game, rules, quick, prizes,
                                                                             monkeypatch):
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False}])
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)                             # 7 s -> 0.35 s (accept: 3 s)
    monkeypatch.setattr(reaper, "LISTEN_GRACE", 0.6)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    await asyncio.sleep(0.5)                                                       # (past the limit + 0.05 s)
    await press(game, fight, ala, after=0.3)                                       # made in time
    await until(lambda: reaper.current() is None)
    recorded = fightlog.last_fight(ala.id)
    assert recorded.end is End.WON and recorded.rounds[0].grace == 0.6


@pytest.mark.parametrize("after, in_time", [(0.3, True), (0.9, False)])
async def test_a_click_that_comes_after_the_round_ended_is_in_the_journal_and_the_answer(
        game, rules, quick, prizes, monkeypatch, after, in_time):
    """Review 2026-11-30: a click made in time but delivered after the bot stopped listening used to vanish -
    the journal said no click came and the lag answer blamed the way between the player and Discord."""
    rules(rounds=[{"buttons": 15, "seconds": 7, "skull_decoys": False}])
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)                             # the limit: 0.35 s
    monkeypatch.setattr(reaper, "AFTERGLOW", 5.0)                                  # (its message still answers)
    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    layout = fight.layout
    await until(lambda: reaper.current() is None)                                  # lost on time
    click = await press(game, fight, ala, after=after)                             # the right one - too late
    assert click.response.deferred and not click.replies
    recorded = fightlog.last_fight(ala.id)
    decisive = recorded.decisive
    assert recorded.end is End.LOST and decisive.outcome is Outcome.TIMEOUT
    assert decisive.late.after == pytest.approx(after) and decisive.late.in_grace is False
    assert decisive.late.text == layout.target.emoji and decisive.click.delivered_late is in_time
    text = fightreport.explain(recorded, ala.id)
    assert "nie dotarło do mnie żadne kliknięcie" not in text and "Discord go nie dostał" not in text
    if in_time:
        assert fightreport.troubles(recorded) == [
            "kliknięcie z rundy 1 było na czas, ale dotarło do bota dopiero po jej końcu"]
        assert (f"**Dlaczego:** kliknięcie ({layout.target.emoji}) było na czas - Discord przyjął je **0,30 s** po "
                "pokazaniu planszy, przy limicie **0,35 s** - ale dotarło do mnie dopiero po końcu rundy (po "
                "limicie czekam na kliknięcia jeszcze 0,05 s).") in text
        assert ", na czas, ale dotarło po końcu rundy" in text and "zgłoszenie jest zasadne" in text
        assert fightreport.on_message(game.bot, game.say(ala, "lag")) is True
        await until(lambda: any("Zgłoszenie laga może być zasadne" in line for line in game.bot.owner_log))
    else:
        assert fightreport.troubles(recorded) == [] and "przyszło po czasie" in text
        assert "limit 0,35 s - 0,90 s, po czasie" in text
    # Only the first click after the time is kept; the next one is one more acknowledged click.
    ignored = decisive.click.ignored
    await press(game, fight, ala, wrong_index(layout), after=after + 0.1)
    assert decisive.late.after == pytest.approx(after) and decisive.click.ignored == ignored + 1


# -- a whole visit after a real sacrifice -----------------------------------------------------------

async def test_porzucam_with_a_hit_brings_him_after_the_sacrifices_own_words(game_db, rules, quick, prizes,
                                                                            monkeypatch):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, pet_id=5)
    await add_pet(db, 5, shiny=True)
    chances: list[float] = []
    monkeypatch.setattr(reaper, "roll", lambda chance: chances.append(chance) or True)

    async def random_modifiers(scene, msg=True, sacrefice=False):
        await scene.send("Poświęcono towarzysza!")
        return "points_boost"

    async def confirm(scene, player, prompt, **kwargs):
        return ui.Confirmation(True)

    monkeypatch.setattr(pets.modifiers, "random_modifiers", random_modifiers)
    monkeypatch.setattr(pets, "_confirm", confirm)
    assert await pets.discard_pet(game.scene(ala, "!porzucam")) is True
    message = await appearance(game)
    assert chances == [2.0] and reaper.current().tier == "S"
    texts = [sent.text for sent in game.channel.sent]
    assert texts.index("Poświęcono towarzysza!") < texts.index(message.text)
    assert "Ołtarz jeszcze nie ostygł" in message.text and reaper.MSG_SOUL["S"] in message.text
    fight = await accepted_fight(game, ala)
    for _ in range(len(reaper.load_config()[0].rounds)):
        step = fight.layout.step
        await press(game, fight, ala, after=1.5)
        await next_layout(fight, step)
    await until(lambda: reaper.current() is None)
    assert prizes.ash == [(ala.id, items.ASH)] and len(prizes.loot) == 1
    assert fightlog.last_fight(ala.id).kind == fightlog.KIND_REAPER
    assert fightlog.kind_text(fightlog.last_fight(ala.id)) == "reaper (pet class S)"
    assert fightreport.label(fightlog.last_fight(ala.id)) == "walka ze Żniwiarzem"


async def test_a_layout_shown_slowly_gets_more_time(game, rules, quick, prizes, monkeypatch):
    """The owner's rule for typed rounds (2026-11-30, "Wydłuż limit rundy"): when Discord took long to apply a
    layout, it probably reached the player late - the round's limit grows by the excess of the show."""
    from altermmo.core import challenge, timing

    monkeypatch.setattr(challenge, "NORMAL_SEND", 0.1)
    real_edit = fakes.FakeResponse.edit_message

    async def slow(self, **kwargs):
        await asyncio.sleep(0.4)
        return await real_edit(self, **kwargs)

    ala = game.add_member("Ala")
    assert start(game, ala) is True
    fight = await accepted_fight(game, ala)
    first = fight.layout
    assert first.limit == timing.timeout(first.seconds)                         # (shown at the usual speed)
    monkeypatch.setattr(fakes.FakeResponse, "edit_message", slow)
    await press(game, fight, ala, after=1.0)
    second = await next_layout(fight, first.step)
    entry = fightlog.open_fight(game.channel).rounds[-1]
    assert 0.25 < entry.stretch <= 0.45 and second.limit == pytest.approx(timing.timeout(second.seconds) + entry.stretch)
    assert entry.limit == pytest.approx(second.limit)
