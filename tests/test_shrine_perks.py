"""The shrine's rarer perks (owner, 2026-12-01): the guaranteed egg or level, the lost scrolls, the injured
companion, and 2-3 perks at once.

altermmo/features/modifiers.py (the draws and texts), altermmo/features/shrineperks.py (what the loss perks do,
the injuries' table) and their hooks in features/boss.py (the loot's guarantee, the loss paths) and
features/pets.py (an injured companion is out of play) - against a real PostgreSQL and the fake Discord.  Both
new rolls of the shrine are off in every other test (tests/conftest.py).
"""

from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from altermmo import schema
from altermmo.core.state import BossInfo
from altermmo.core import ui
from altermmo.features import boss, daily, deity, dova, missions, modifiers, pets, shrineperks, training
from altermmo.features.pets import PetType

from fakes import FakeInteraction
from test_boss import team_answers
from test_deity import fighter as deity_fighter, has_panel as deity_has_panel, panel as deity_panel
from test_deity import writes as deity_writes
from test_pets import add_owner, add_pet, confirms, owner_row, pet_row

#: The real rolls (tests/conftest.py replaces them before every test; this module is imported earlier).
REAL_ROLL_RARE = modifiers.roll_rare
REAL_ROLL_COUNT = modifiers.roll_count
REAL_SCROLL_LOSS = shrineperks.scroll_loss

GUARANTEE = modifiers.GUARANTEED_PET_REWARD
SCROLLS = modifiers.LOSS_COSTS_SCROLLS
INJURY = modifiers.LOSS_INJURES_PET
EXP_ROW = {"id": 0, "descr": "250 doświadczenia na Discordzie", "weight": 100}
EGG_ROW = {"id": boss.LOOT_EGG, "descr": "Czekaj... Co to? Jajko? Sprawdź wpisując **!towarzysz**.", "weight": 100}
LEVEL_ROW = {"id": boss.LOOT_PET_LEVEL, "descr": "Twój towarzysz awansował na wyższy poziom! Sprawdź wpisując "
             "**!towarzysz**.", "weight": 100}
MARK = "*(dar kapliczki)*"
LOST = "Pomyliłeś się! <:AlterOMG:1587134856951767160> Boss pojawi się później! <:AlterRIP:1587509896394576004>"


@pytest.fixture
def loot_table(monkeypatch, tmp_path):
    """``loot_table(rows)``: every boss loot table is ``rows`` (the shipped config is never relied on)."""
    folder = tmp_path / "loot"
    folder.mkdir()
    monkeypatch.setattr(boss, "CONFIG_DIR", folder)

    def write(rows):
        data = {f"loot_details_{name}": rows for name in ("Normal", "Rare", "Epic", "Legend", "Mythic")}
        (folder / "lootConfig.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    write([EXP_ROW])
    return write


@pytest.fixture
def deity_loot(monkeypatch):
    """``boss.rand_loot`` records its calls in the deity fight (as ``test_deity.loot``)."""
    box = SimpleNamespace(calls=[])

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        box.calls.append((rarity, hunter.id, boost_percent, kwargs))
        return ""

    monkeypatch.setattr(boss, "rand_loot", rand_loot)
    return box


@pytest.fixture
def no_random_loss(monkeypatch):
    """Every loser loses 7 scrolls; returns the list of the draws made."""
    draws: list[int] = []

    def loss():
        draws.append(7)
        return 7

    monkeypatch.setattr(shrineperks, "scroll_loss", loss)
    return draws


async def hatched(game, name="Ala", pet_id=5, **columns):
    """A player with a hatched pet (no stats unless given) at his side."""
    member = game.add_member(name)
    owner = {key: columns.pop(key) for key in list(columns) if key.startswith("pet_id_alt") or key in (
        "reroll_scroll", "stable_places")}
    await add_owner(game.bot.db, member.id, pet_id, **owner)
    await add_pet(game.bot.db, pet_id, **{"pet_lvl": 1, "pet_skills": 1, "type": "Dog", **columns})
    return member


async def lose_single(game, member, rarity=1):
    """``member`` loses a single boss fight on the first word."""
    game.auto_answer(member, wrong_on_round=1)
    result = await boss.single_fight(game.scene(member), member, rarity, False, None)
    assert not result.won
    game.channel.send_hooks.clear()
    return game.channel.messages[-1].content


async def injury_rows(db):
    return [(int(row["pet_id"]), int(row["player_id"])) for row in await db.fetch(
        "SELECT PET_ID, PLAYER_ID FROM PET_INJURIES WHERE UNTIL > now() ORDER BY PET_ID")]


def until_of(text: str) -> datetime:
    stamp = int(re.search(r"<t:(\d+):R>", text).group(1))
    return datetime.fromtimestamp(stamp, timezone.utc)


# == the draw ==================================================================================

def test_the_new_perks_are_one_offs_of_the_file_but_not_of_the_ordinary_draw():
    assert modifiers.RARE_PERKS == (GUARANTEE, SCROLLS, INJURY)
    assert list(modifiers.INIT_MODIFIERS)[-3:] == list(modifiers.RARE_PERKS)
    assert all(modifiers.INIT_MODIFIERS[name] == 0 for name in modifiers.RARE_PERKS)
    assert not set(modifiers.RARE_PERKS) & set(modifiers.RANDOM_POOL)
    assert modifiers.RANDOM_POOL[-1] == modifiers.RESET_CD and len(modifiers.RANDOM_POOL) == 11


def test_each_new_perk_is_rarer_than_every_old_one(monkeypatch):
    """11 ordinary outcomes of weight 1, 3 rare ones of a third each: 1/36 a rare perk against 1/12 an ordinary."""
    assert modifiers.RARE_WEIGHT == pytest.approx(1 / 3)
    ordinary, rare = len(modifiers.RANDOM_POOL), list(modifiers.RARE_PERKS)
    total = ordinary + len(rare) * modifiers.RARE_WEIGHT
    each_rare, each_ordinary = modifiers.RARE_WEIGHT / total, (1 - len(rare) * modifiers.RARE_WEIGHT / total) / ordinary
    assert each_rare < each_ordinary and each_rare == pytest.approx(each_ordinary / 3)
    # The threshold of the real roll: below 1/12 of the draw a rare perk, at it an ordinary outcome.
    monkeypatch.setattr(modifiers._rng, "choice", lambda pool: pool[-1])
    monkeypatch.setattr(modifiers._rng, "random", lambda: 1 / 12 - 1e-9)
    assert REAL_ROLL_RARE(ordinary, rare) == INJURY
    monkeypatch.setattr(modifiers._rng, "random", lambda: 1 / 12 + 1e-9)
    assert REAL_ROLL_RARE(ordinary, rare) is None
    assert REAL_ROLL_RARE(ordinary, []) is None                       # nothing rare is possible: no draw at all
    monkeypatch.setattr(modifiers._rng, "random", lambda: 0.99)
    assert REAL_ROLL_RARE(0, rare) == INJURY                          # (only rare ones left: one of them)


def test_how_many_perks_at_once(monkeypatch):
    assert modifiers.MULTI_CHANCES == {3: 1.0, 2: 5.0}
    for draw, count in ((0.0, 3), (0.0099, 3), (0.01, 2), (0.0599, 2), (0.06, 1), (0.99, 1)):
        monkeypatch.setattr(modifiers._rng, "random", lambda draw=draw: draw)
        assert REAL_ROLL_COUNT() == count, draw


def test_the_new_rolls_have_their_own_generator():
    state = random.getstate()
    for _ in range(200):
        REAL_ROLL_RARE(11, modifiers.RARE_PERKS)
        REAL_ROLL_COUNT()
        assert 1 <= REAL_SCROLL_LOSS() <= 20
    assert random.getstate() == state
    assert {REAL_SCROLL_LOSS() for _ in range(2000)} == set(range(1, 21))     # 1 to 20, both included


def test_a_rare_perk_comes_before_the_ordinary_draw_and_never_twice(game, monkeypatch):
    offered: list[tuple[int, list[str]]] = []

    def roll_rare(ordinary, rare):
        offered.append((ordinary, list(rare)))
        return rare[0] if rare else None

    monkeypatch.setattr(modifiers, "roll_rare", roll_rare)
    monkeypatch.setattr(random, "choice", lambda pool: pytest.fail("the ordinary draw was made"))
    scene = game.scene(game.add_member("Ala"))
    current = dict(modifiers.INIT_MODIFIERS)
    assert modifiers.draw_modifier(scene, current) == (GUARANTEE, 1)
    current[GUARANTEE] = 1                                                    # (a one-off: on now)
    assert modifiers.draw_modifier(scene, current, leave_out=[SCROLLS]) == (INJURY, 1)
    assert offered == [(11, [GUARANTEE, SCROLLS, INJURY]), (11, [INJURY])]   # (leave_out: the caller's too)


async def test_the_texts_of_the_new_perks(game):
    prayer = {name: modifiers.prayer_text(name, 1)[1] for name in modifiers.RARE_PERKS}
    assert prayer[GUARANTEE] == ("Modlitwa w kapliczce sprawiła, że **zwycięzca następnego bossa na pewno dostanie "
                                 "jajko albo awans towarzysza!**")
    # (No number - owner, the evening of 2026-12-01: "bez konkretnej liczby".)
    assert prayer[SCROLLS] == ("Modlitwa w kapliczce sprawiła, że **przegrany w walce z następnym bossem straci "
                               "część zwojów odrodzenia!**")
    assert prayer[INJURY] == ("Modlitwa w kapliczce sprawiła, że **przegrany w walce z następnym bossem straci "
                              "towarzysza na jeden dzień** - towarzysz będzie ranny!")
    assert modifiers.prayer_text(SCROLLS, 1, sacrefice=True)[1].startswith("Poświęcenie sprawiło, że **przegrany")
    for name in modifiers.RARE_PERKS:
        await modifiers.modify_modifiers(game.bot, name, 1)
    assert await modifiers.load_desc_modifiers(game.bot) == (
        "\n\nDodatkowe statystyki:"
        "\n🔺 Zwycięzca na pewno dostanie jajko albo awans towarzysza (nie dotyczy potworów)"
        "\n🔻 Przegrany straci część zwojów odrodzenia (nie dotyczy potworów)"
        "\n🔻 Po przegranej towarzysz zostanie ranny na jeden dzień (nie dotyczy potworów)")
    # (The shrine's marks: 🔺 a blessing, 🔻 a curse - owner, 2026-12-01: "wszystkie negatywne powinny mieć po
    # prostu strzałkę w dół".)
    lines = modifiers.describe_modifiers({GUARANTEE: 1, SCROLLS: 1, INJURY: 1, "ban_loser": 1,
                                          "time_reduced_perc": 10, "hp_boost_perc": 10})
    assert [line[1] for line in lines] == ["🔺", "🔻", "🔻", "🔻", "🔻", "🔻"]
    assert dova.modifiers_on(modifiers.current_modifiers(game.bot)) == 3     # (the Karta Dovy redraws them too)


# == several perks at once ========================================================================

def rig_choice(monkeypatch, *names):
    """The ordinary draws come out as ``names`` (values: the highest); returns the pools each draw was offered."""
    pools: list[list[str]] = []
    queue = list(names)

    def choice(pool):
        pools.append(list(pool))
        return queue.pop(0)

    monkeypatch.setattr(random, "choice", choice)
    monkeypatch.setattr(random, "randint", lambda low, high: high)
    return pools


async def test_a_generous_prayer_brings_two_different_perks_in_one_readable_announcement(game, monkeypatch):
    player = game.add_member("Ala")
    monkeypatch.setattr(modifiers, "roll_count", lambda: 2)
    pools = rig_choice(monkeypatch, "hp_reduced_perc", "drop_boost_perc")
    assert await modifiers.random_modifiers(game.scene(player, "!modlitwa"), True) == "hp_reduced_perc"
    assert "hp_reduced_perc" in pools[0] and "hp_reduced_perc" not in pools[1]   # distinct perks only
    assert modifiers.current_modifiers(game.bot) == {**modifiers.INIT_MODIFIERS, "hp_reduced_perc": 15,
                                                     "drop_boost_perc": 25}
    embed = game.channel.messages[-1].embeds[0]
    assert embed.title == "Błogosławieństwo kapliczki!" and embed.footer.text == "Powodzenia!"
    assert embed.description == ("✨ **Kapliczka jest dziś hojna - aż 2 perki!**\n"
                                 "*Modlitwa odmieniła następnego bossa:*\n"
                                 "🔺 Życie jest zmniejszone o 15 %\n"
                                 "🔺 Drop zwiększony o 25 %")
    assert sum(1 for message in game.channel.sent if message.embeds) == 1     # one announcement for both


async def test_a_generous_prayer_never_brings_perks_that_undo_each_other(game, monkeypatch):
    """(Review, 2026-12-01; the owner's word on the Proch, 2026-11-30.)  No "+life" next to "-life"."""
    monkeypatch.setattr(modifiers, "roll_count", lambda: 3)
    pools = rig_choice(monkeypatch, "hp_boost_perc", "time_reduced_perc", "points_boost")
    await modifiers.random_modifiers(game.scene(game.add_member("Ala")), True)
    assert "hp_reduced_perc" in pools[0] and "time_increased_perc" in pools[0]
    assert not {"hp_boost_perc", "hp_reduced_perc"} & set(pools[1])
    assert not {"hp_boost_perc", "hp_reduced_perc", "time_reduced_perc", "time_increased_perc"} & set(pools[2])
    assert "aż 3 perki" in game.channel.messages[-1].embeds[0].description


async def test_three_perks_at_once_with_a_rare_one_and_a_rest(game, monkeypatch, tmp_path):
    player = game.add_member("Ala")
    rested = []

    async def clear_daily_file(bot):
        rested.append(dict(modifiers.current_modifiers(bot)))                # (after every perk is written)

    monkeypatch.setattr(daily, "clear_daily_file", clear_daily_file)
    monkeypatch.setattr(modifiers, "roll_count", lambda: 3)
    rare = iter([None, INJURY, None])
    monkeypatch.setattr(modifiers, "roll_rare", lambda ordinary, pool: next(rare))
    rig_choice(monkeypatch, modifiers.RESET_CD, "ban_loser")
    await modifiers.random_modifiers(game.scene(player), True, True)
    assert modifiers.current_modifiers(game.bot) == {**modifiers.INIT_MODIFIERS, INJURY: 1, "ban_loser": 1}
    assert rested == [{**modifiers.INIT_MODIFIERS, INJURY: 1, "ban_loser": 1}]
    embed = game.channel.messages[-1].embeds[0]
    assert embed.title == "Poświęcono towarzysza!"
    assert embed.description.splitlines() == [
        "✨ **Kapliczka jest dziś hojna - aż 3 perki!**",
        "*Poświęcenie odmieniło następnego bossa:*",
        "✅ Wszyscy bohaterowie są wypoczęci i mogą wyruszyć na polowanie!",          # (a good one: not red)
        "🔻 Po przegranej towarzysz zostanie ranny na jeden dzień (nie dotyczy potworów)",
        "🔻 Przegrany zostanie zbanowany"]


async def test_one_perk_is_announced_as_always_and_silent_prayers_never_bring_more(game, monkeypatch):
    player = game.add_member("Ala")
    monkeypatch.setattr(modifiers, "roll_count", lambda: 1)
    rig_choice(monkeypatch, "points_boost")
    await modifiers.random_modifiers(game.scene(player), True)
    assert game.channel.messages[-1].embeds[0].description == ("Modlitwa w kapliczce sprawiła, że za wygraną z "
                                                              "kolejnym bossem **będzie o 5 więcej punktów!**")
    # A skill gem's silent prayers (msg=False) and an explicit multi=False never ask for more than one.
    monkeypatch.setattr(modifiers, "roll_count", lambda: pytest.fail("a silent prayer asked for several perks"))
    rig_choice(monkeypatch, "hp_boost_perc", "hp_reduced_perc")
    assert await modifiers.random_modifiers(game.scene(player), False) == "hp_boost_perc"
    assert await modifiers.random_modifiers(game.scene(player), True, multi=False) == "hp_reduced_perc"
    assert sum(1 for message in game.channel.sent if message.embeds) == 2    # (the second prayer, announced)


async def test_a_generous_prayer_stops_when_nothing_different_is_left(game, monkeypatch):
    """(Defensive: a pool of one.)  Two perks wanted, only one possible: one perk, announced as always."""
    player = game.add_member("Ala")
    monkeypatch.setattr(modifiers, "RANDOM_POOL", ("points_boost",))
    monkeypatch.setattr(modifiers, "RARE_PERKS", ())
    monkeypatch.setattr(modifiers, "roll_count", lambda: 2)
    rig_choice(monkeypatch, "points_boost")
    await modifiers.random_modifiers(game.scene(player), True)
    assert modifiers.current_modifiers(game.bot)["points_boost"] == 5
    assert "aż" not in game.channel.messages[-1].embeds[0].description


def test_the_karta_dovy_keeps_its_own_count(game, monkeypatch):
    monkeypatch.setattr(modifiers, "roll_count", lambda: pytest.fail("the card asked for several perks"))
    modifiers.replace_modifiers(game.bot, {**modifiers.INIT_MODIFIERS, "ban_loser": 1, GUARANTEE: 1})
    rig_choice(monkeypatch, "points_boost", "hp_boost_perc")
    count, fresh, rest = dova.shuffle_modifiers(game.scene(game.add_member("Ala")), visible=False)
    assert count == 2 and not rest
    assert fresh == {**modifiers.INIT_MODIFIERS, "points_boost": 5, "hp_boost_perc": 15}


# == the lost scrolls =============================================================================

async def test_a_lost_fight_costs_the_drawn_scrolls_once(game_db, no_random_loss):
    bot = game_db.bot
    ala = await hatched(game_db, reroll_scroll=12)
    await modifiers.modify_modifiers(bot, SCROLLS, 1)
    text = await lose_single(game_db, ala)
    assert text == LOST + f"\n📜 Kapliczka zabiera <@{ala.id}> **7 zwojów odrodzenia**."
    assert (await owner_row(bot.db, ala.id))["reroll_scroll"] == 5 and no_random_loss == [7]
    assert game_db.channel.count("Kapliczka zabiera") == 1
    # The perk stays until the boss cycle zeroes it (boss.reset_end), as the ban does.
    assert modifiers.current_modifiers(bot)[SCROLLS] == 1


async def test_the_scrolls_never_go_below_zero(game_db, monkeypatch):
    bot = game_db.bot
    ala = await hatched(game_db, reroll_scroll=3)
    ola = await hatched(game_db, "Ola", pet_id=6)
    monkeypatch.setattr(shrineperks, "scroll_loss", lambda: 20)
    await modifiers.modify_modifiers(bot, SCROLLS, 1)
    assert (await lose_single(game_db, ala)).endswith(f"📜 Kapliczka zabiera <@{ala.id}> **3 zwoje odrodzenia**.")
    assert (await owner_row(bot.db, ala.id))["reroll_scroll"] == 0
    assert (await lose_single(game_db, ola)).endswith(
        f"📜 Kapliczka sięga po zwoje <@{ola.id}>, ale nie znajduje żadnego.")
    assert (await owner_row(bot.db, ola.id))["reroll_scroll"] == 0
    nobody = game_db.add_member("Ela")                                        # (no PETOWNER row at all)
    assert await shrineperks.take_lost_scrolls(bot, nobody.id, 20) == 0
    assert await shrineperks.take_lost_scrolls(bot, ala.id, 5) == 0


def test_the_scroll_words():
    assert [shrineperks._scrolls_text(n) for n in (1, 2, 4, 5, 12, 20)] == [
        "1 zwój odrodzenia", "2 zwoje odrodzenia", "4 zwoje odrodzenia", "5 zwojów odrodzenia",
        "12 zwojów odrodzenia", "20 zwojów odrodzenia"]


async def test_nothing_happens_without_the_perks_and_a_won_fight_costs_nothing(game_db, no_random_loss):
    bot = game_db.bot
    ala = await hatched(game_db, reroll_scroll=12)
    assert await lose_single(game_db, ala) == LOST
    assert (await owner_row(bot.db, ala.id))["reroll_scroll"] == 12 and await injury_rows(bot.db) == []
    for name in (SCROLLS, INJURY):
        await modifiers.modify_modifiers(bot, name, 1)
    game_db.auto_answer(ala)
    assert (await boss.single_fight(game_db.scene(ala), ala, 0, False, None)).won
    assert (await owner_row(bot.db, ala.id))["reroll_scroll"] == 12 and await injury_rows(bot.db) == []
    assert no_random_loss == []


async def test_without_the_perks_a_loss_touches_nothing(game, no_random_loss):
    """(The ``game`` fixture's database has no address: one statement would sit out its retries.)"""
    assert await shrineperks.after_loss(game.bot, [game.add_member("Ala")], modifiers.INIT_MODIFIERS) == ""
    assert await shrineperks.after_loss(game.bot, [], {SCROLLS: 1, INJURY: 1}) == ""
    assert no_random_loss == []


async def test_a_failing_database_costs_the_fight_nothing(game_db, no_random_loss, monkeypatch):
    bot = game_db.bot
    ala = await hatched(game_db, reroll_scroll=12)

    async def broken(*args):
        raise RuntimeError("database went away")

    monkeypatch.setattr(shrineperks, "take_lost_scrolls", broken)
    monkeypatch.setattr(shrineperks, "injure", broken)
    for name in (SCROLLS, INJURY):
        await modifiers.modify_modifiers(bot, name, 1)
    assert await lose_single(game_db, ala) == LOST
    assert [line for line in bot.owner_log if line.startswith("Kapliczka:")] == [
        f"Kapliczka: nie udało się zabrać zwojów odrodzenia graczowi <@{ala.id}> po przegranej z bossem "
        "(`RuntimeError: database went away`). Walka jest przegrana - zrób to ręcznie, jeśli trzeba.",
        f"Kapliczka: nie udało się zranić towarzysza graczowi <@{ala.id}> po przegranej z bossem "
        "(`RuntimeError: database went away`). Walka jest przegrana - zrób to ręcznie, jeśli trzeba."]


# == the injured companion ========================================================================

async def test_a_lost_fight_injures_the_companion_for_a_day(game_db, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, pet_name="Burek", crit_perc=10, def_perc=7, slow_perc=5)
    monkeypatch.setattr(boss, "_roll", lambda chance: False)  # (the pet's 7 % guard must not save the fight)
    await modifiers.modify_modifiers(bot, INJURY, 1)
    before = datetime.now(timezone.utc)
    text = await lose_single(game_db, ala)
    assert text.startswith(LOST + f"\n🤕 Towarzysz <@{ala.id}>, **Burek**, jest ranny - wraca do walki <t:")
    back = until_of(text)
    assert before + timedelta(hours=24) - timedelta(seconds=5) <= back <= datetime.now(timezone.utc) + timedelta(
        hours=24, seconds=5)
    assert await injury_rows(db) == [(5, ala.id)]
    # Out of play: no stats, no power, no mission, no training; it stays at his side.
    assert await pets.get_pet_skills(bot, ala.id) == pets.NO_PET_SKILLS
    assert await pets._present_pet(bot, db, ala.id) is None
    assert (await owner_row(db, ala.id))["pet_id"] == 5 and (await pet_row(db, 5))["pet_lvl"] == 1


@pytest.mark.parametrize("fight", ["single", "group", "deity"])
async def test_the_injured_companion_still_gets_the_shared_day_of_the_lost_fight(game_db, monkeypatch, deity_loot,
                                                                               fight):
    """Review 2026-12-01: the injury came before the fight's bond day - the pet that fought lost the day."""
    from altermmo.features import bond

    bot, db = game_db.bot, game_db.bot.db
    monkeypatch.setattr(boss, "_roll", lambda chance: False)
    await modifiers.modify_modifiers(bot, INJURY, 1)
    if fight == "single":
        party = [await hatched(game_db)]
        await lose_single(game_db, party[0])
    elif fight == "group":
        party = [await hatched(game_db, name, pet_id=index) for index, name in enumerate(("Ala", "Ola"), start=5)]
        monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 9)
        team_answers(game_db, party, wrong_rounds={1, 2})
        assert not (await boss.group_fight(game_db.scene(party[0]), party, False, None)).won
    else:
        party = [await hatched(game_db)]
        deity_writes(game_db, party[0], wrong_on=1)
        assert not (await deity.fight(game_db.scene(party[0]), party[0],
                                      BossInfo(rarity=4, origin="deity", deity="kronikarz"))).won
    assert await injury_rows(db) == [(5 + index, member.id) for index, member in enumerate(party)]
    assert [await bond.days_of(bot, member.id, 5 + index) for index, member in enumerate(party)] == [1] * len(party)


async def test_a_pets_name_pings_nobody_in_the_loss(game_db, monkeypatch):
    """Review 2026-12-01: a pet named ``@everyone`` went into the loss text sent with the default mentions."""
    bot = game_db.bot
    ala = await hatched(game_db, pet_name="@everyone")
    monkeypatch.setattr(boss, "_roll", lambda chance: False)
    await modifiers.modify_modifiers(bot, INJURY, 1)
    sent = []
    send = game_db.channel.send

    async def recording(*args, **kwargs):
        sent.append(kwargs.get("allowed_mentions"))
        return await send(*args, **kwargs)

    monkeypatch.setattr(game_db.channel, "send", recording)
    text = await lose_single(game_db, ala)
    assert "**@​everyone**" in text and "@everyone" not in text          # (escaped at the source)
    mentions = sent[-1]
    assert mentions is not None and not mentions.everyone and not mentions.roles and mentions.users is True


async def test_an_injured_companion_brings_no_power_no_aura_and_goes_on_no_mission(game_db):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, pet_lvl=3, shiny=True, ultra_shiny=True, mythic=True, type=PetType.VOID.value,
                        quality="Mythic", aura="SLOW_PERC", aura_perc=3, pet_id_alt1=6)
    await add_pet(db, 6, pet_lvl=2, pet_skills=2, type="Cat", aura="DEF_PERC", aura_perc=2)
    assert await pets.fight_ability(bot, ala.id) != ""
    assert await pets.aura_bonus(bot, ala.id) == {"SLOW_PERC": 3, "DEF_PERC": 2}
    assert [pet.key for pet in (await pets.mission_pets(bot, ala.id))[0]] == ["active:5", "1:6"]
    assert await shrineperks.injure(bot, ala.id) is not None
    assert await pets.fight_ability(bot, ala.id) == ""
    assert await pets.aura_bonus(bot, ala.id) == {"DEF_PERC": 2}             # (the stabled pet's aura still helps)
    assert [pet.key for pet in (await pets.mission_pets(bot, ala.id))[0]] == ["1:6"]
    async with db.transaction() as con:
        await pets._lock_player(con, ala.id)
        assert (await pets.mission_pet_in(con, bot, ala.id, "active:5"))[0] == pets.INJURED
        assert (await pets.mission_pet_in(con, bot, ala.id, "1:6"))[0] == "ok"


async def test_another_companion_from_the_stable_fights_normally(game_db):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, crit_perc=10, pet_id_alt1=6)
    await add_pet(db, 6, pet_lvl=1, pet_skills=1, type="Cat", def_perc=9)
    await shrineperks.injure(bot, ala.id)
    assert await pets.unstore_pet(game_db.scene(ala), 1)
    assert (await owner_row(db, ala.id))["pet_id"] == 6
    skills = await pets.get_pet_skills(bot, ala.id)
    assert skills["DEF_PERC"] == 9 and skills["CRIT_PERC"] == 0
    assert await shrineperks.injured_until(bot, 5) is not None and await shrineperks.injured_until(bot, 6) is None


async def test_the_injury_survives_a_restart_and_ends_by_the_clock(game_db):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, crit_perc=10)
    _name, until = await shrineperks.injure(bot, ala.id)
    # A restart: a new process knows nothing; the start-up makes the new tables again (never wiping them).
    del bot._pet_injuries
    await schema.create_new_tables(db)
    assert await shrineperks.injured_until(bot, 5) == until
    assert (await pets.get_pet_skills(bot, ala.id))["CRIT_PERC"] == 0
    # The day is over (the database's clock): back in play, nobody has to do anything.
    await db.execute("UPDATE PET_INJURIES SET UNTIL = now() - interval '1 second'")
    assert await shrineperks.injured_until(bot, 5) is None
    assert (await pets.get_pet_skills(bot, ala.id))["CRIT_PERC"] == 10


async def test_a_second_injury_never_shortens_the_first(game_db):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db)
    await db.execute("INSERT INTO PET_INJURIES (PET_ID, PLAYER_ID, UNTIL) VALUES (5, $1, now() + interval '30 hours')",
                     ala.id)
    _name, until = await shrineperks.injure(bot, ala.id)
    assert until - datetime.now(timezone.utc) > timedelta(hours=29)
    # An old injury of another pet is cleaned up when a new one is written.
    await db.execute("INSERT INTO PET_INJURIES (PET_ID, PLAYER_ID, UNTIL) VALUES (99, 1, now() - interval '8 days')")
    await shrineperks.injure(bot, ala.id)
    assert [int(row["pet_id"]) for row in await db.fetch("SELECT PET_ID FROM PET_INJURIES")] == [5]


async def test_nobody_is_injured_without_a_hatched_companion_at_the_side(game_db):
    bot, db = game_db.bot, game_db.bot.db
    egg = game_db.add_member("Ala")
    await add_owner(db, egg.id, 5)
    await add_pet(db, 5, pet_lvl=0)
    alone = game_db.add_member("Ola")
    await add_owner(db, alone.id, 0)
    await modifiers.modify_modifiers(bot, INJURY, 1)
    assert await lose_single(game_db, egg) == LOST
    assert await lose_single(game_db, alone) == LOST
    assert await injury_rows(db) == []


async def test_the_pet_window_says_when_it_is_back(game_db):
    bot = game_db.bot
    ala = await hatched(game_db, pet_name="Burek")
    await pets.show_pet(game_db.scene(ala), ala, buttons=False)
    assert "Ranny" not in game_db.channel.messages[-1].embeds[0].description
    _name, until = await shrineperks.injure(bot, ala.id)
    await pets.show_pet(game_db.scene(ala), ala, buttons=False)
    description = game_db.channel.messages[-1].embeds[0].description
    # (screenshots 2026-12-01: a paragraph of its own, not inside "📜 ZWOJE"; the stats do not count meanwhile)
    assert description.endswith(f"\n\n🤕 **Ranny** - wraca do walki <t:{int(until.timestamp())}:R> (do tego czasu "
                                "nie pomaga w walkach).")
    assert "Fragmenty zwojów: 0\n\n🤕" in description


async def test_an_injured_companion_is_refused_at_the_training_sign_up(game_db):
    """(Review, 2026-12-01.)  Told at the click why - not dropped later as if it were "no hatched companion"."""
    bot = game_db.bot
    ala = await hatched(game_db)
    sign_up = type("SignUp", (), {"_clicked": set(), "scene": game_db.scene()})()
    allow = training._TrainingSignUp._allow
    assert await allow(sign_up, FakeInteraction(bot, ala), "join") is None
    _name, until = await shrineperks.injure(bot, ala.id)
    sign_up._clicked = set()                                                   # (a new sign-up)
    assert await allow(sign_up, FakeInteraction(bot, ala), "join") == training.MSG_TRAINING_INJURED.format(
        when=ui.when(until))


async def test_missions_say_the_companion_is_injured_rather_than_an_egg(game_db):
    """(Review, 2026-12-01.)  The only hatched companion is injured: the refusal says so, not "hatch an egg"."""
    bot = game_db.bot
    ala = await hatched(game_db)
    _name, until = await shrineperks.injure(bot, ala.id)
    assert await missions.show_board(game_db.scene(ala)) is False
    assert game_db.channel.messages[-1].content == (
        f"Twój towarzysz jest ranny, <@{ala.id}> - wraca do sił {ui.when(until)} i dopiero wtedy wyruszy na "
        "zlecenie <:AlterSad:1587514085233402047>")
    assert await shrineperks.injured_of(bot, ala.id) == until
    await bot.db.execute("UPDATE PET_INJURIES SET UNTIL = now() - interval '1 second'")
    assert await shrineperks.injured_of(bot, ala.id) is None
    assert await missions.show_board(game_db.scene(ala)) is True                # (back in play: the board)


async def test_a_sacrificed_injured_pet_leaves_no_injury_for_the_next_egg(game_db, monkeypatch):
    """(Review, 2026-12-01.)  A new pet takes MAX(PET_ID) + 1: the next egg must not be born "injured"."""
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, pet_id=5)
    await shrineperks.injure(bot, ala.id)

    async def no_modifier(scene, msg=True, sacrefice=False):
        return "points_boost"

    monkeypatch.setattr(pets.modifiers, "random_modifiers", no_modifier)
    confirms(game_db, ala)
    assert await pets.discard_pet(game_db.scene(ala)) is True
    assert await pet_row(db, 5) is None
    assert await db.fetch("SELECT * FROM PET_INJURIES") == []
    await add_pet(db, 5, pet_lvl=1)                                             # (the id comes back)
    assert await shrineperks.injured_until(bot, 5) is None
    # Without the table a sacrifice still works (no statement against a missing table).
    await db.execute("DROP TABLE PET_INJURIES")
    async with db.transaction() as con:
        await shrineperks.forget_in(con, 5)


async def test_a_lost_legendary_fight_hits_every_member_of_the_party(game_db, monkeypatch, no_random_loss):
    bot, db = game_db.bot, game_db.bot.db
    party = [await hatched(game_db, name, pet_id=index, reroll_scroll=10, pet_name=name + "ek")
             for index, name in enumerate(("Ala", "Ola", "Ela", "Ula"), start=5)]
    for name in (SCROLLS, INJURY):
        await modifiers.modify_modifiers(bot, name, 1)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 9)
    team_answers(game_db, party, wrong_rounds={1, 2})
    result = await boss.group_fight(game_db.scene(party[0]), party, False, None)
    assert not result.won and result.losers_to_ban == []                     # (the ban is a perk of its own)
    lines = game_db.channel.messages[-1].content.splitlines()
    assert lines[0] == LOST
    assert lines[1::2] == [f"📜 Kapliczka zabiera <@{member.id}> **7 zwojów odrodzenia**." for member in party]
    assert [line.split(" - ")[0] for line in lines[2::2]] == [
        f"🤕 Towarzysz <@{member.id}>, **{member.name}ek**, jest ranny" for member in party]
    assert [(await owner_row(db, member.id))["reroll_scroll"] for member in party] == [3, 3, 3, 3]
    assert await injury_rows(db) == [(5 + index, member.id) for index, member in enumerate(party)]
    assert no_random_loss == [7, 7, 7, 7]


# == the guaranteed egg or level ===================================================================

async def test_the_guarantee_gives_a_level_when_the_drop_brought_none(game_db, loot_table):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db)
    drop = await boss.rand_loot(game_db.scene(ala), 1, ala, 0, guaranteed_pet=True)
    assert drop == ("👉 250 doświadczenia na Discordzie\n"
                    f"👉 {LEVEL_ROW['descr']} {MARK}\n")
    assert (await pet_row(db, 5))["pet_lvl"] == 2
    embed = game_db.channel.messages[-1].embeds[0]
    assert embed.title == "Boss Drop - Ala" and MARK in embed.description
    assert game_db.channel.messages[-1].view is not None                    # ("Pokaż towarzysza": the pet changed)


async def test_the_guarantee_is_never_cut_by_the_class_of_the_pet(game_db, loot_table, monkeypatch):
    """The mythic table's level (weight 100) is a chance - cut here every time; the promise is not."""
    db = game_db.bot.db
    ala = await hatched(game_db, shiny=True, ultra_shiny=True, mythic=True, type=PetType.VOID.value, quality="Mythic")
    cuts = []
    monkeypatch.setattr(pets, "level_roll", lambda factor: cuts.append(factor) or False)
    loot_table([LEVEL_ROW])
    drop = await boss.rand_loot(game_db.scene(ala), 4, ala, 0, guaranteed_pet=True)
    assert cuts == [pets.LEVEL_CHANCE_FACTOR["M"]]                          # the drop's own level: cut
    assert drop == f"👉 {LEVEL_ROW['descr']} {MARK}\n"                       # the promise: kept, once
    assert (await pet_row(db, 5))["pet_lvl"] == 2


async def test_a_drop_with_a_level_or_an_egg_already_keeps_the_promise(game_db, loot_table):
    bot, db = game_db.bot, game_db.bot.db
    loot_table([EGG_ROW, LEVEL_ROW])
    ala = await hatched(game_db)
    drop = await boss.rand_loot(game_db.scene(ala), 1, ala, 0, guaranteed_pet=True)
    assert drop == f"👉 {LEVEL_ROW['descr']}\n" and MARK not in drop       # (no room for an egg: the level only)
    assert (await pet_row(db, 5))["pet_lvl"] == 2
    # A player without a pet: the drop's egg - and never a level with it, nor a second gift.
    ola = game_db.add_member("Ola")
    await add_owner(db, ola.id, 0)
    drop = await boss.rand_loot(game_db.scene(ola), 1, ola, 0, guaranteed_pet=True)
    assert drop == f"👉 {EGG_ROW['descr']}\n"
    pet_id = (await owner_row(db, ola.id))["pet_id"]
    assert pet_id > 0 and (await pet_row(db, pet_id))["pet_lvl"] == 0


async def test_a_pet_at_the_top_gets_an_egg_instead(game_db, loot_table):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db, pet_lvl=pets.MAX_LEVEL)
    assert await pets.give_egg_pouch(bot, ala.id)
    drop = await boss.rand_loot(game_db.scene(ala), 1, ala, 0, guaranteed_pet=True)
    assert drop == f"👉 250 doświadczenia na Discordzie\n👉 {boss.GUARANTEE_EGG_TEXT} {MARK}\n"
    owner = await owner_row(db, ala.id)
    assert owner["pet_id"] == 5 and owner["pouch_pet_id"] > 0                # (into the pouch: the pet stays)
    assert (await pet_row(db, 5))["pet_lvl"] == pets.MAX_LEVEL
    # Neither is possible any more (the pouch is full, the pet at the top): nothing, and no error.
    drop = await boss.rand_loot(game_db.scene(ala), 1, ala, 0, guaranteed_pet=True)
    assert drop == "👉 250 doświadczenia na Discordzie\n" and bot.owner_log == []


async def test_a_won_boss_fight_under_the_perk_pays_the_promise(game_db, loot_table, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    ala = await hatched(game_db)
    await modifiers.modify_modifiers(bot, GUARANTEE, 1)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 2)
    game_db.auto_answer(ala)
    assert (await boss.single_fight(game_db.scene(ala), ala, 1, False, None)).won
    assert (await pet_row(db, 5))["pet_lvl"] == 2
    assert any(MARK in line for line in bot.owner_log)


async def test_every_rewarded_member_of_a_won_party_gets_the_promise(game_db, loot_table, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    party = [await hatched(game_db, name, pet_id=index) for index, name in enumerate(("Ala", "Ola", "Ela", "Ula"),
                                                                                       start=5)]
    await modifiers.modify_modifiers(bot, GUARANTEE, 1)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    team_answers(game_db, party)
    assert (await boss.group_fight(game_db.scene(party[0]), party, False, None)).won
    assert [(await pet_row(db, 5 + index))["pet_lvl"] for index in range(4)] == [2, 2, 2, 2]


def test_the_promise_is_passed_only_while_the_perk_is_on():
    assert boss.shrine_loot(modifiers.INIT_MODIFIERS) == {}
    assert boss.shrine_loot({**modifiers.INIT_MODIFIERS, GUARANTEE: 1}) == {"guaranteed_pet": True}


# == the deity is the next boss too ================================================================

async def test_a_lost_deity_fight_pays_the_loss_perks(game_db, deity_loot, no_random_loss):
    bot, db = game_db.bot, game_db.bot.db
    deity_panel(game_db)
    ala = await hatched(game_db, reroll_scroll=9, pet_name="Burek")
    for name in (SCROLLS, INJURY):
        await modifiers.modify_modifiers(bot, name, 1)
    deity_writes(game_db, ala, wrong_on=1)
    result = await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    assert not result.won and result.losers_to_ban == [ala]
    last = game_db.channel.sent[-1]
    lines = last.content.splitlines()
    assert lines[0].startswith(f"📜 Kronikarz Wszechświata zapisuje imię <@{ala.id}>") and len(lines) == 4
    assert lines[2] == f"📜 Kapliczka zabiera <@{ala.id}> **7 zwojów odrodzenia**."
    assert lines[3].startswith(f"🤕 Towarzysz <@{ala.id}>, **Burek**, jest ranny - wraca do walki <t:")
    assert deity_has_panel(last)                                              # (still under the last message)
    assert (await owner_row(db, ala.id))["reroll_scroll"] == 2 and await injury_rows(db) == [(5, ala.id)]


async def test_the_owners_test_fight_pays_no_perk(game_db, deity_loot, no_random_loss, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    monkeypatch.setattr(boss, "_decided", lambda bot, result: pytest.fail("a test fight decided a boss"))
    monkeypatch.setattr(boss, "_decide", lambda *args: pytest.fail("a test fight decided a boss"))
    ala = await hatched(game_db, reroll_scroll=9)
    for name in modifiers.RARE_PERKS:
        await modifiers.modify_modifiers(bot, name, 1)
    deity_writes(game_db, ala, wrong_on=1)
    await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"), test=True)
    assert "Kapliczka" not in game_db.channel.sent[-1].content and no_random_loss == []
    assert (await owner_row(db, ala.id))["reroll_scroll"] == 9 and await injury_rows(db) == []


async def test_a_won_deity_fight_pays_the_promise(game_db, deity_loot):
    bot = game_db.bot
    deity_panel(game_db)
    ala = await deity_fighter(game_db)
    await modifiers.modify_modifiers(bot, GUARANTEE, 1)
    deity_writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))).won
    assert deity_loot.calls == [(4, ala.id, 0.0, {"guaranteed_pet": True})]
