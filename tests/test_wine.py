"""The 100-letnie wino (features/wine.py): the party's prize, ``!wino``, a slower next opponent."""

from __future__ import annotations

import json

import pytest

from altermmo.core import challenge, timing
from altermmo.features import boss, daily, items, merchant, patchnotes, tower, wine
from altermmo.settings import CONFIG_DIR

from test_merchant import make_owner

PET = {"CRIT_PERC": 0, "REPLACE_PERC": 0, "DEF_PERC": 0, "DROP_PERC": 0, "LOWHP_PERC": 0, "SLOW_PERC": 10}


class Stop(Exception):
    """Ends a fight right after the wine was poured."""


async def holder(game, name="Ala", bottles=1):
    member = game.add_member(name)
    await make_owner(game.bot.db, member.id)
    if bottles:
        await items.grant(game.bot, member.id, items.WINE, bottles)
    return member


async def bottles_of(game, member) -> int:
    return await items.count(game.bot, member.id, items.WINE)


def test_the_wine_is_an_item_only_the_party_gives():
    item = items.BY_KEY[items.WINE]
    assert (item.loot_id, item.name, item.emoji) == (30, "100-letnie wino", "🍷")
    assert item.hint.startswith("**!wino**") and "25%" in item.hint
    for name in ("lootConfig.json", "mobLootConfig.json"):
        config = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
        assert not [row for table in config.values() for row in table if row["id"] == 30], name
    assert not [ware for ware in merchant.WARES.values() if ware.item == items.WINE]
    assert (wine.EXTRA_SLOW, wine.PARTY_CHANCE) == (25, 0.20)


async def test_the_partys_winner_gets_a_bottle_one_time_in_five(game_db, monkeypatch):
    game = game_db
    ala = await holder(game, bottles=0)
    monkeypatch.setattr(wine.random, "random", lambda: 0.19)
    line = await wine.party_prize(game.bot, ala)
    assert "**100-letnie wino**" in line and items.DROP_HINT in line and "czas" not in line
    assert await bottles_of(game, ala) == 1
    monkeypatch.setattr(wine.random, "random", lambda: 0.20)
    assert await wine.party_prize(game.bot, ala) == "" and await bottles_of(game, ala) == 1


async def test_a_glass_waits_for_the_next_opponent_and_only_one(game_db):
    game = game_db
    ala = await holder(game, bottles=2)
    assert await wine.drink(game.scene(ala, "!wino")) is True
    assert await bottles_of(game, ala) == 1 and wine.waiting(game.bot, ala.id)
    assert game.channel.contains(wine.MSG_DRUNK.format(player_id=ala.id))
    # A second glass before the opponent: refused, nothing taken.
    assert await wine.drink(game.scene(ala)) is False
    assert await bottles_of(game, ala) == 1 and game.channel.contains(wine.MSG_AGAIN.format(player_id=ala.id))
    ola = await holder(game, "Ola", bottles=0)
    assert await wine.drink(game.scene(ola)) is False
    assert game.channel.contains(wine.MSG_NONE.format(player_id=ola.id))


def test_pour_slows_only_the_drinkers_opponent_once(game):
    bot = game.bot
    bot.store.runtime_set(wine._KEY, {"1": 0})
    shared = dict(PET)
    pets = {1: shared, 2: dict(PET)}
    assert wine.pour(bot, pets) == [1]
    assert pets[1]["SLOW_PERC"] == 35 and pets[2]["SLOW_PERC"] == 10 and shared["SLOW_PERC"] == 10
    assert not wine.waiting(bot, 1)
    again = {1: dict(PET)}
    assert wine.pour(bot, again) == [] and again[1]["SLOW_PERC"] == 10
    bot.store.runtime_set(wine._KEY, {"3": 0})
    pet, drank = wine.pour_one(bot, 3, dict(PET))
    assert drank and pet["SLOW_PERC"] == 35


@pytest.fixture
def stop_at_the_countdown(monkeypatch):
    async def stop(*args, **kwargs):
        raise Stop

    async def skills(bot, player_id):
        return dict(PET)

    monkeypatch.setattr(items, "reserve_dust", stop)        # (the boss fights and the hunt: right after the wine)
    monkeypatch.setattr(challenge, "countdown", stop)       # (the tower)
    monkeypatch.setattr(boss, "_pet_skills", skills)
    monkeypatch.setattr(daily, "pet_skills", skills)


@pytest.mark.parametrize("fight", ["hunt", "single", "group", "tower"])
async def test_every_fight_with_a_monster_pours_the_glass(game_db, monkeypatch, stop_at_the_countdown, fight):
    game = game_db
    ala = game.add_member("Ala")
    game.bot.store.runtime_set(wine._KEY, {str(ala.id): 0})
    poured = []
    real = wine.pour

    def recording(bot, pets, players=None):
        result = real(bot, pets, players)
        poured.append({key: pet["SLOW_PERC"] for key, pet in pets.items()})
        return result

    monkeypatch.setattr(wine, "pour", recording)
    scene = game.scene(ala)
    with pytest.raises(Stop):
        if fight == "hunt":
            async def gathered(scene, first, panel=None):
                return [ala]

            monkeypatch.setattr(daily, "_gather_hunters", gathered)
            await daily.hunt_mobs(scene, 0, False, None, ala)
        elif fight == "single":
            await boss.single_fight(scene, ala, 0, False, None)
        elif fight == "group":
            await boss.group_fight(scene, [ala], False, None)
        else:
            monkeypatch.setattr(timing, "PAUSE_SCALE", 0)
            await tower.tower_fight(scene, 1, ala)
    assert poured == [{ala.id: 35}]
    assert not wine.waiting(game.bot, ala.id)
    assert game.channel.contains(wine.MSG_FELT.format(names=f"**{ala.name}**"))


def test_nothing_public_tells_what_it_does():
    for text in (wine.MSG_DRUNK, wine.MSG_FELT, wine.MSG_PRIZE):
        assert "czas" not in text and "wolniej" not in text and "25" not in text
    [entry] = [note for note in patchnotes.load_notes() if note.id == 21]
    [line] = [line for line in entry.changes if "Stasiek" in line]
    assert "wino" not in line.lower() and not any(char.isdigit() for char in line)
    from altermmo.cogs import help as help_cog

    assert "!wino" not in help_cog.HELP_TEXT
