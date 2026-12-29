"""The Proch poświęcenia (owner, 2026-11-30): ``!proch`` - five more perks for the boss on the channel or the next one.

altermmo/features/ash.py and its command (altermmo/cogs/items.py) - against a real PostgreSQL and the fake
Discord, modelled on test_dova.py (the ash is used in the order of a Karta Dovy).  The Żniwiarz who drops it is
in its own tests.
"""

from __future__ import annotations

import asyncio
import inspect
import random
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio

from altermmo.core import challenge, guards, ui
from altermmo.core.db import DatabaseUnavailable
from altermmo.core.state import BossInfo, BossPhase
from altermmo.features import ash, boss, boss_cycle, dova, items, modifiers

from fakes import FakeChannel
from test_daily import make_ctx, run_checks
from test_dova import claim, coming, give, last, on_the_channel, rig
from test_items import run, stored
from test_revive import mentions_spy

ASH = "sacrifice_ash"


@pytest_asyncio.fixture
async def cog(game_db):
    await game_db.bot.load_extension("altermmo.cogs.items")
    for channel in game_db.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
    return game_db.bot.get_cog("Przedmioty")


@pytest.fixture
def monsters(monkeypatch):
    """Boss pictures are monsters (no supporter poses as the boss) and the first picture of their rarity."""
    monkeypatch.setattr(boss.patrons, "get_patron", lambda bot: None)
    monkeypatch.setattr(boss.random, "randint", lambda low, high: low)


def five(*names):
    """Five rigged draws (``rig`` from test_dova: values the lowest of their range)."""
    assert len(names) == ash.PERKS == 5
    return names


# -- when it works -------------------------------------------------------------------------------------

@pytest.mark.parametrize("phase, text", [
    (BossPhase.PRE_SPAWN, "Boss właśnie nadciąga, <@{id}> - poczekaj, aż się pokaże."),
    (BossPhase.ENGAGED, "Walka z bossem już trwa, <@{id}> - proch musi poczekać."),
    (BossPhase.FIGHTING, "Walka z bossem już trwa, <@{id}> - proch musi poczekać."),
])
async def test_while_the_boss_arrives_or_is_fought_the_ash_is_refused_and_kept(game_db, phase, text):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    await modifiers.modify_modifiers(bot, "hp_boost_perc", 10)
    await bot.state.set_boss_phase(phase)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == text.format(id=ala.id)
    assert await stored(bot.db, ala.id, ASH) == 1 and not bot.state.busy
    assert modifiers.current_modifiers(bot) == {**modifiers.INIT_MODIFIERS, "hp_boost_perc": 10}


@pytest.mark.parametrize("phase", [BossPhase.IDLE, BossPhase.SCHEDULED, BossPhase.WAITING])
async def test_before_the_boss_shows_itself_the_next_boss_and_the_monsters_get_the_perks(game_db, monkeypatch,
                                                                                         phase):
    """Nothing scheduled yet (IDLE) counts too: the next boss reads the file whenever it comes - and every
    hunt reads it until then (the owner's "następny boss lub potwór, który się pojawi")."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    if phase is not BossPhase.IDLE:
        await coming(game_db, phase=phase)
    pools = rig(monkeypatch, *five("hp_reduced_perc", "drop_boost_perc", "ban_loser", "points_boost",
                                   "commands_changed"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    assert modifiers.current_modifiers(bot) == {**modifiers.INIT_MODIFIERS, "hp_reduced_perc": 5,
                                                "drop_boost_perc": 5, "ban_loser": 1, "points_boost": 1,
                                                "commands_changed": 1}
    assert len(pools) == 5 and all("reset_cd" not in pool for pool in pools)
    embed = last(game_db).embeds[0]
    assert embed.title == "⚱️ Proch poświęcenia!" and embed.colour.value == 0x8B1A1A
    assert embed.description == (
        f"<@{ala.id}> rozsypuje **Proch poświęcenia**... Szary pył rozwiewa wiatr - następny boss i potwory, które "
        "pojawią się przed nim, zyskują pięć nowych perków:\n🔺 Życie jest zmniejszone o 5 %\n🔺 Drop zwiększony o "
        "5 %\n🔻 Przegrany zostanie zbanowany\n🔺 Punkty za wygraną zwiększone o 1 (nie dotyczy potworów)\n🔀 "
        "Komendy w walce są zmienione (nie dotyczy mitycznego bossa)")
    assert await stored(bot.db, ala.id, ASH) == 0 and not bot.state.busy
    assert bot.state.boss_phase is phase


async def test_without_the_ash_nothing_happens(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await coming(game_db)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == (f"Nie masz **Prochu poświęcenia**, <@{ala.id}>. Podobno zostaje po kimś, kto "
                                     "przychodzi po dusze.")
    assert modifiers.current_modifiers(bot) == modifiers.INIT_MODIFIERS and not bot.state.busy
    # Without the item store nobody has one.
    await give(game_db, ala, ASH)
    bot._player_items = (False, items.clock.monotonic())
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content.startswith("Nie masz **Prochu poświęcenia**")
    assert modifiers.current_modifiers(bot) == modifiers.INIT_MODIFIERS


# -- the draw ------------------------------------------------------------------------------------------

async def test_five_different_perks_are_added_to_what_is_on_and_add_up(game_db, monkeypatch):
    """Owner: "po prostu narzucamy 5 dodatkowych perków" - nothing that was on goes; each drawn outcome leaves
    the pool (five different ones); an additive perk already on adds up; a one-off already on is not drawn."""
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await give(game_db, ala, ASH)
    await coming(game_db)
    for name, value in (("hp_boost_perc", 10), ("ban_loser", 1), ("player_id", ola.id), ("points_boost", 3)):
        await modifiers.modify_modifiers(bot, name, value)
    pools = rig(monkeypatch, *five("hp_boost_perc", "points_boost", "time_increased_perc", "rarity_boost",
                                   "drop_boost_perc"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    assert modifiers.current_modifiers(bot) == {**modifiers.INIT_MODIFIERS, "hp_boost_perc": 15, "ban_loser": 1,
                                                "player_id": ola.id, "points_boost": 4, "time_increased_perc": 5,
                                                "rarity_boost": 1, "drop_boost_perc": 5}
    full = [name for name in modifiers.RANDOM_POOL if name not in ("reset_cd", "ban_loser", "player_id")]
    assert pools[0] == full                                  # (the one-offs already on are not offered)
    order = ["hp_boost_perc", "points_boost", "time_increased_perc", "rarity_boost", "drop_boost_perc"]
    for index, pool in enumerate(pools):                     # each drawn outcome leaves the pool
        assert order[index] in pool and not set(order[:index]) & set(pool), index
    # The embed tells the DRAWN values; the sums are what the boss will show - and the embed says they add up.
    assert last(game_db).embeds[0].description == (
        f"<@{ala.id}> rozsypuje **Proch poświęcenia**... Szary pył rozwiewa wiatr - następny boss i potwory, które "
        "pojawią się przed nim, zyskują pięć nowych perków:\n🔻 Życie jest zwiększone o 5 %\n🔺 Punkty za wygraną "
        "zwiększone o 1 (nie dotyczy potworów)\n🔺 Czas na reakcję zwiększony o 5 %\n🔺 Rzadkość zwiększona o 1 "
        "poziom (nie dotyczy potworów)\n🔺 Drop zwiększony o 5 %\n\n*Perki, które już były, sumują się z "
        "nowymi.*")


async def test_a_drawn_player_boss_is_the_one_who_scattered_the_ash(game_db, monkeypatch):
    """As a prayer: the user of the ash becomes the next boss (and the monsters)."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    rig(monkeypatch, *five("player_id", "hp_reduced_perc", "drop_boost_perc", "time_reduced_perc",
                           "points_boost"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    mods = modifiers.current_modifiers(bot)
    assert mods["player_id"] == ala.id and mods["hp_reduced_perc"] == mods["drop_boost_perc"] == 5
    assert f"\n🔺 Bossem będzie gracz <@{ala.id}>\n" in last(game_db).embeds[0].description
    assert "sumuje się" not in last(game_db).embeds[0].description             # (nothing was on before)


@pytest.mark.parametrize("visible", [False, True])
def test_the_pool_never_runs_dry_and_the_five_are_always_different(game, monkeypatch, visible):
    """The worst case: every one-off already on (ban, changed commands, a player-boss) and every additive perk
    too - five different perks still come, with the real random draws, many times over."""
    bot = game.bot
    ala = game.add_member("Ala")
    scene = game.scene(ala)
    worst = {**{key: 3 for key in modifiers.INIT_MODIFIERS}, "player_id": 123456789012345678}
    allowed = set(modifiers.RANDOM_POOL) - {"reset_cd"} - (set(dova.LEFT_OUT_ON_VISIBLE) if visible else set())
    for seed in range(300):
        monkeypatch.setattr(modifiers, "random", random.Random(seed))        # (the global one stays alone)
        for start in (dict(modifiers.INIT_MODIFIERS), worst):
            modifiers.replace_modifiers(bot, start)
            drawn, _stacked = ash.draw_perks(scene, visible=visible)
            names = [name for name, _value in drawn]
            assert len(names) == len(set(names)) == 5, (seed, start, names)
            assert set(names) <= allowed
            if start is worst:                                   # one-offs already on are never drawn again
                assert not {"ban_loser", "commands_changed", "player_id"} & set(names)
    # The smallest pool there can be: on the boss on the channel with both one-offs on - still more than five.
    smallest = modifiers._eligible(scene, worst, (*ash.LEFT_OUT, *dova.LEFT_OUT_ON_VISIBLE))
    assert len(smallest) == 6 > ash.PERKS


def every_choice(run):
    """Call ``run(choice)`` once for every sequence of picks ``choice(pool)`` could make in it (a depth-first
    walk: the first run picks the first of every pool, the next one changes the last pick that can change)."""
    path: list[int] = []
    while True:
        sizes: list[int] = []

        def choice(pool, sizes=sizes, path=path):
            step = len(sizes)
            sizes.append(len(pool))
            return pool[path[step] if step < len(path) else 0]

        run(choice)
        path = [path[step] if step < len(path) else 0 for step in range(len(sizes))]
        while path and path[-1] + 1 >= sizes[len(path) - 1]:
            path.pop()
        if not path:
            return
        path[-1] += 1


def test_every_draw_gives_five_perks_and_opposites_only_when_nothing_else_is_left(game, monkeypatch):
    """Owner's screenshots (2026-11-30): "+14 % life" and "-9 % life" in one use made five perks feel like three.
    Proven for EVERY way the draws can go, from every set of one-offs already on, on the boss on the channel and
    for the next one: always five different perks, and both of an opposite pair only when the pool held nothing
    else at that draw."""
    ala = game.add_member("Ala")
    scene = game.scene(ala)
    monkeypatch.setattr(modifiers, "replace_modifiers", lambda bot, mods: None)   # (the logic alone, fast)
    picker: list = [None]
    monkeypatch.setattr(modifiers, "random", SimpleNamespace(choice=lambda pool: picker[0](pool),
                                                             randint=lambda low, high: low))
    one_offs = {"ban_loser": 1, "commands_changed": 1, "player_id": 123456789012345678}
    runs = 0
    for visible in (False, True):
        allowed = set(modifiers.RANDOM_POOL) - {"reset_cd"} - (set(dova.LEFT_OUT_ON_VISIBLE) if visible else set())
        for mask in range(8):
            start = {**modifiers.INIT_MODIFIERS, **{name: value for bit, (name, value) in enumerate(one_offs.items())
                                                      if mask >> bit & 1}}
            monkeypatch.setattr(modifiers, "current_modifiers", lambda bot, start=start: dict(start))

            def run(choice, start=start, allowed=allowed, visible=visible):
                nonlocal runs
                offered: list[list[str]] = []

                def pick(pool):
                    offered.append(list(pool))
                    return choice(pool)

                picker[0] = pick
                drawn, _stacked = ash.draw_perks(scene, visible=visible)
                names = [name for name, _value in drawn]
                assert len(names) == len(set(names)) == ash.PERKS, (start, visible, names)
                assert set(names) <= allowed and not {name for name in one_offs if start[name]} & set(names)
                for step, name in enumerate(names):
                    if ash.OPPOSITES.get(name) in names[:step]:                  # a pair: nothing else was left
                        assert set(offered[step]) <= {ash.OPPOSITES.get(earlier) for earlier in names[:step]}, (
                            start, visible, names, offered[step])
                runs += 1

            every_choice(run)
    assert runs > 1000                                                           # (every branch was walked)


def test_the_opposite_of_a_drawn_perk_leaves_the_pool(game, monkeypatch):
    ala = game.add_member("Ala")
    pools = rig(monkeypatch, *five("hp_boost_perc", "time_reduced_perc", "drop_boost_perc", "ban_loser",
                                   "points_boost"))
    drawn, _stacked = ash.draw_perks(game.scene(ala), visible=False)
    assert [name for name, _value in drawn] == ["hp_boost_perc", "time_reduced_perc", "drop_boost_perc",
                                                "ban_loser", "points_boost"]
    assert "hp_reduced_perc" in pools[0] and "hp_reduced_perc" not in pools[1]
    assert all("time_increased_perc" not in pool for pool in pools[2:]) and "time_increased_perc" in pools[1]


def test_the_draw_and_the_write_are_one_synchronous_step(game, monkeypatch):
    bot = game.bot
    ala = game.add_member("Ala")
    saved = []
    real_save = bot.store.modifiers.save
    monkeypatch.setattr(bot.store.modifiers, "save", lambda data: (saved.append(dict(data)), real_save(data))[1])
    rig(monkeypatch, *five("hp_reduced_perc", "drop_boost_perc", "ban_loser", "points_boost", "commands_changed"))
    drawn, stacked = ash.draw_perks(game.scene(ala), visible=False)
    assert len(saved) == 1 and saved[0] == modifiers.current_modifiers(bot)      # one write of the whole set
    assert drawn == [("hp_reduced_perc", 5), ("drop_boost_perc", 5), ("ban_loser", 1), ("points_boost", 1),
                     ("commands_changed", 1)] and stacked is False


# -- the boss on the channel ------------------------------------------------------------------------------

async def test_the_boss_on_the_channel_is_shown_again_with_the_sums(game_db, monsters, monkeypatch):
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await give(game_db, ala, ASH)
    await modifiers.modify_modifiers(bot, "hp_reduced_perc", 10)
    old_picture, old_embed = await on_the_channel(game_db, 1)
    await modifiers.modify_modifiers(bot, "player_id", ola.id)                 # (too late to make her the boss)
    pools = rig(monkeypatch, *five("hp_reduced_perc", "time_increased_perc", "drop_boost_perc", "ban_loser",
                                   "points_boost"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    # Neither the rarity boost nor the player-boss could change a boss already here; nor is a rest a perk.
    assert all(not {"rarity_boost", "player_id", "reset_cd"} & set(pool) for pool in pools) and len(pools) == 5
    line, picture, embed = game_db.channel.messages[-3:]
    assert line.embeds[0].description.startswith(
        f"<@{ala.id}> rozsypuje **Proch poświęcenia**... Szary pył osiada na bossie, który zyskuje pięć nowych "
        "perków:\n🔺 Życie jest zmniejszone o 5 %")
    assert line.embeds[0].description.endswith("\n\n*Perki, które już były, sumują się z nowymi.*")
    # The very same monster, shown anew; its "Dodatkowe statystyki" are the sums the fight will read.
    assert old_picture.deleted and old_embed.deleted and picture.files == old_picture.files
    assert embed.embeds[0].description.endswith(
        "Dodatkowe statystyki:\n🔺 Życie jest zmniejszone o 15 %\n🔺 Drop zwiększony o 5 %\n🔺 Czas na reakcję "
        "zwiększony o 5 %\n🔻 Przegrany zostanie zbanowany\n🔺 Punkty za wygraną zwiększone o 1 (nie dotyczy "
        f"potworów)\n🔺 Bossem będzie gracz <@{ola.id}>")
    assert bot.state.boss == BossInfo(rarity=1) and embed.button("Zaatakuj") is not None
    assert bot.state.boss_phase is BossPhase.VISIBLE and await stored(bot.db, ala.id, ASH) == 0
    assert bot.boss_cycle._attack_buttons == [embed] and bot.boss_cycle._boss_pictures == [picture]


async def test_a_special_boss_keeps_its_very_same_picture(game_db, monsters, special_bosses, monkeypatch):
    special_bosses()
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    old_picture, old_embed = await on_the_channel(game_db, 2, special=True)
    rig(monkeypatch, *five("hp_reduced_perc", "time_increased_perc", "drop_boost_perc", "ban_loser",
                           "points_boost"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    picture, embed = game_db.channel.messages[-2:]
    assert old_picture.deleted and old_embed.deleted and picture.files == old_picture.files == ["100.gif"]
    assert bot.state.boss == BossInfo(rarity=2, variant="mgla")
    assert bot.boss_cycle.shown_picture == boss.bossvariants.special_picture(100)
    assert "🌫️ Tego bossa spowija **Mgła**." in embed.embeds[0].description


async def test_a_player_posing_as_the_boss_stays_the_boss(game_db, monsters, monkeypatch):
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await give(game_db, ala, ASH)
    await modifiers.modify_modifiers(bot, "player_id", ola.id)                 # the shrine chose Ola
    old_avatar, _embed = await on_the_channel(game_db, 1)
    rig(monkeypatch, *five("hp_reduced_perc", "time_increased_perc", "drop_boost_perc", "ban_loser",
                           "points_boost"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    assert bot.state.boss == BossInfo(rarity=1, is_player_boss=True, player_boss=ola)
    avatar, embed = game_db.channel.messages[-2:]
    assert avatar.content == old_avatar.content and old_avatar.deleted
    assert embed.embeds[0].title == f"💀 🟦 Rzadki {ola.name}! 🟦 💀"


# -- once only: the take, the race, the refund -----------------------------------------------------------

async def test_ash_taken_while_the_boss_starts_arriving_goes_back(game_db, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    await coming(game_db)
    await modifiers.modify_modifiers(bot, "hp_boost_perc", 10)
    real_take = items.take

    async def take_and_wind(*args, **kwargs):
        left = await real_take(*args, **kwargs)
        await bot.state.set_boss_phase(BossPhase.PRE_SPAWN)                    # the boss reads the file now
        return left

    monkeypatch.setattr(items, "take", take_and_wind)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == (f"Na kanale bossa coś się właśnie zmieniło, <@{ala.id}> - Proch poświęcenia "
                                     "wraca do Twojej sakwy.")
    assert await stored(bot.db, ala.id, ASH) == 1 and not bot.state.busy
    assert modifiers.current_modifiers(bot) == {**modifiers.INIT_MODIFIERS, "hp_boost_perc": 10}


async def test_somebody_claiming_during_the_take_gives_the_ash_back(game_db, monsters, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    _picture, old_embed = await on_the_channel(game_db, 1)
    real_take = items.take

    async def take_and_claim(*args, **kwargs):
        left = await real_take(*args, **kwargs)
        claim(bot)
        return left

    monkeypatch.setattr(items, "take", take_and_claim)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == (f"Ktoś był szybszy i już stanął do walki, <@{ala.id}> - Proch poświęcenia "
                                     "wraca do Twojej sakwy.")
    assert await stored(bot.db, ala.id, ASH) == 1 and not old_embed.deleted
    assert modifiers.current_modifiers(bot) == modifiers.INIT_MODIFIERS


async def test_a_refund_that_fails_is_for_the_owner(game_db, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    await coming(game_db)
    real_take = items.take

    async def take_and_wind(*args, **kwargs):
        left = await real_take(*args, **kwargs)
        await bot.state.set_boss_phase(BossPhase.PRE_SPAWN)
        return left

    async def no_grant(*args, **kwargs):
        raise DatabaseUnavailable("down")

    monkeypatch.setattr(items, "take", take_and_wind)
    monkeypatch.setattr(items, "grant", no_grant)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert bot.owner_log == [
        f"Proch poświęcenia gracza <@{ala.id}> NIE wrócił do niego (`DatabaseUnavailable`), choć nie zadziałał - "
        "oddaj go: `!DajPrzedmiot @gracz sacrifice_ash 1`"]


async def test_a_take_the_database_may_or_may_not_have_done_changes_nothing(game_db, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    await coming(game_db)

    async def lost_reply(*args, **kwargs):
        raise DatabaseUnavailable("the reply was lost")

    monkeypatch.setattr(items, "take", lost_reply)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == ui.MSG_FAILED and modifiers.current_modifiers(bot) == modifiers.INIT_MODIFIERS
    assert bot.owner_log == [
        f"Nie wiadomo, czy Proch poświęcenia gracza <@{ala.id}> został zabrany - baza danych nie odpowiedziała "
        "(`DatabaseUnavailable`), nic się nie zmieniło. Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj go: "
        "`!DajPrzedmiot @gracz sacrifice_ash 1`"]



@pytest.mark.parametrize("visible", [False, True])
async def test_perks_that_cannot_be_written_give_the_ash_back(game_db, monsters, monkeypatch, visible):
    """The modifiers file is written atomically: a write that failed changed nothing - so the ash goes back."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    if visible:
        _picture, old_embed = await on_the_channel(game_db, 1)

    def broken(bot_, mods):
        raise OSError("disk full")

    monkeypatch.setattr(modifiers, "replace_modifiers", broken)
    assert await ash.use_ash(game_db.scene(ala)) is False
    assert last(game_db).content == (f"Coś poszło nie tak, <@{ala.id}> <:AlterOMG:1587134856951767160> Proch "
                                     "poświęcenia wraca do Twojej sakwy.")
    assert await stored(bot.db, ala.id, ASH) == 1 and not bot.state.busy
    assert bot.owner_log == [ash.LOG_NOT_WRITTEN.format(player_id=ala.id)]
    assert modifiers.current_modifiers(bot) == modifiers.INIT_MODIFIERS
    if visible:
        assert not old_embed.deleted and bot.state.boss_phase is BossPhase.VISIBLE

async def test_two_uses_at_once_never_interleave_and_an_attack_waits(game_db, monsters, monkeypatch):
    """The channel is held as the Karta Dovy holds it: a second use gets the busy notice and keeps its ash; an
    attack on the boss on the channel meanwhile gets the busy notice too (it is about to be shown anew)."""
    bot = game_db.bot
    cycle = bot.boss_cycle
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    for member in (ala, ola):
        await give(game_db, member, ASH)
    await on_the_channel(game_db, 1)
    gate = asyncio.Event()
    real_take = items.take

    async def slow_take(*args, **kwargs):
        await gate.wait()
        return await real_take(*args, **kwargs)

    monkeypatch.setattr(items, "take", slow_take)
    first = asyncio.ensure_future(ash.use_ash(game_db.scene(ala)))
    await asyncio.sleep(0.01)
    assert bot.state.busy_owner == ash.BUSY_OWNER == boss_cycle.BOSS_CHANGING
    assert await ash.use_ash(game_db.scene(ola)) is False
    assert last(game_db).content == guards.BUSY_NOTICE
    await cycle.attack(game_db.scene(ola))
    assert bot.state.boss_phase is BossPhase.VISIBLE
    gate.set()
    assert await first is True
    assert await stored(bot.db, ala.id, ASH) == 0 and await stored(bot.db, ola.id, ASH) == 1
    assert game_db.channel.sent_count("⚱️ Proch poświęcenia!") == 1 and not bot.state.busy


async def test_only_the_user_is_pinged_and_nothing_is_said_during_a_typed_fight(game_db, monkeypatch):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    seen = mentions_spy(game_db)
    rig(monkeypatch, *five("hp_reduced_perc", "time_increased_perc", "drop_boost_perc", "ban_loser",
                           "points_boost"))
    assert await ash.use_ash(game_db.scene(ala)) is True
    assert [[user.id for user in mention.users] for mention in seen] == [[ala.id]]
    assert seen[0].roles is False and seen[0].everyone is False
    # (A refusal during a typed fight on the channel stays silent.)
    await bot.state.set_boss_phase(BossPhase.FIGHTING)
    before = len(game_db.channel.sent)
    with challenge.round_running(game_db.channel):
        assert await ash.use_ash(game_db.scene(ala)) is False
    assert len(game_db.channel.sent) == before


def test_nothing_is_awaited_between_the_window_check_and_the_write():
    """The invariant in the code itself (as for the Karta Dovy): the window is checked again after the take, then
    drawn and written without an await (awaiting a coroutine runs it up to its own first await)."""
    for function in (dova.window, ash.draw_perks, modifiers.draw_modifier, modifiers.add_modifier,
                     modifiers.replace_modifiers, modifiers.current_modifiers, boss.picture_like,
                     boss_cycle.BossCycle.change_visible_boss, boss_cycle.BossCycle.boss_token):
        assert not inspect.iscoroutinefunction(function), function

    def code(segment: str) -> list[str]:
        return [line.split("#")[0] for line in segment.splitlines()]

    use = inspect.getsource(ash.use_ash)
    check = use.index("now = dova.window(bot, card=True)")
    effect = use[check:use.index("await _scatter(", check)]
    refund = effect[effect.index("if now != where"):effect.index("return False") + len("return False")]
    assert "await dova.give_back" in refund                                    # (only a use that did not happen)
    assert not any("await" in line for line in code(effect.replace(refund, "")))
    source = inspect.getsource(ash._scatter)
    start = source.index("draw_perks(")
    end = source.index("# -- the write is done", start)
    assert not any("await" in line for line in code(source[start:end]))
    body = source[source.index('"""', source.index('"""') + 3) + 3:end]       # (after the docstring)
    assert not any("await" in line for line in code(body))                     # (the first await comes after it)


# -- the command ------------------------------------------------------------------------------------------

async def test_the_command_is_a_gameplay_command(game_db, cog, monkeypatch):
    bot = game_db.bot
    command = bot.get_command("proch")
    assert command.cog_name == "Przedmioty" and len(command.checks) == 1
    ala = game_db.add_member("Ala")
    await give(game_db, ala, ASH)
    await coming(game_db)
    # Only on the boss channel (no busy notice elsewhere either); silent during a typed fight; the busy notice.
    elsewhere = FakeChannel(555, game_db.guild, bot.fake_user, name="inny")
    with bot.state.hold_busy("hunt"):
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!proch", channel=elsewhere))
    assert elsewhere.sent == []
    with challenge.round_running(game_db.channel):
        before = len(game_db.channel.sent)
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!proch"))
        assert len(game_db.channel.sent) == before
    with bot.state.hold_busy("event:PARTY"):
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!proch"))
    assert last(game_db).content == guards.BUSY_NOTICE
    # Typed for real (twice): it works, once.
    rig(monkeypatch, *five("hp_reduced_perc", "time_increased_perc", "drop_boost_perc", "ban_loser",
                           "points_boost"))
    await run(game_db, ala, "!proch")
    await run(game_db, ala, "!proch")
    assert await stored(bot.db, ala.id, ASH) == 0
    assert game_db.channel.sent_count("⚱️ Proch poświęcenia!") == 1
    assert last(game_db).content.startswith("Nie masz **Prochu poświęcenia**")


async def test_its_line_in_the_items_view_explains_it_and_the_help_keeps_the_secret(game_db):
    from altermmo.cogs import help as help_cog

    bot = game_db.bot
    ala = game_db.add_member("Ala")
    assert not any("Proch" in line for line in await items.view_lines(bot, ala.id))    # (none: not listed)
    await give(game_db, ala, ASH)
    lines = await items.view_lines(bot, ala.id)
    [line] = [line for line in lines if "Proch poświęcenia" in line]
    assert line.startswith("⚱️ **Proch poświęcenia**: 1 - **!proch**") and "pięć nowych perków" in line
    assert "!proch" not in help_cog.HELP_TEXT and "Proch" not in help_cog.HELP_TEXT


def test_the_patch_note_tells_no_secrets():
    """Owner: the notes of an item never say what it does - no name, no command, no numbers, no percentages."""
    from altermmo.features import patchnotes

    notes = patchnotes.load_notes()
    [entry] = [note for note in notes if note.title == "Cień przy ołtarzu"]
    assert entry.id == 23 and entry.date == "2026-11-30" and patchnotes.spoiler_in(entry) is None
    text = " ".join(entry.changes)
    assert not any(char.isdigit() for char in text) and "%" not in text and "$" not in text
    for secret in ("Proch", "proch", "Żniwiarz", "żniwiarz", "perk"):
        assert secret not in text, secret
    assert "**!kolor czerwony**" in text and "poświęcenie" in text.lower()
