"""The mythic companions of 2026-12-01: the level's chance by class, the second mythic species
(Nereth, "Pani martwych wód"), the powers they bring into a fight and what the pet window lists.

Owner's request (2026-12-01): a mythic companion levels up 75% less often, an ultra shiny one 50%, a
shiny one 25% (by chance only - never a guaranteed level; not in the patch notes); the pet window
lists only the scrolls and their fragments; Pani martwych wód comes only from a deity (and the
owner's ``!DajMitycznegoTowarzysza``), never from an ordinary egg; the Void's power is told only
enigmatically, the Lady's exactly.
"""

from __future__ import annotations

import json
import random
from fractions import Fraction
from types import SimpleNamespace

import pytest

from altermmo.core import challenge, guards
from altermmo.core.db import DatabaseUnavailable
from altermmo.features import boss, daily, missions, petcards, petpowers, pets
from altermmo.features.pets import PetType

from test_album import put
from test_album_ui import cogs, page, show  # noqa: F401 - the album's cogs fixture
from test_daily import make_ctx, run_checks
from test_missions import Dice, config, offer_of, player_with
from test_pets import PATRON, add_owner, add_pet, cog, last_embed, owner_row, pet_row, rig  # noqa: F401
from test_pets import plain_cards  # noqa: F401 - autouse: pets are sent as their plain pictures

#: The real cut, before ``tests/conftest.py`` switches it off for every test.
REAL_LEVEL_ROLL = pets.level_roll
MYTHIC = dict(mythic=True, ultra_shiny=True, shiny=True, quality="Mythic", variant="0")


class Rng:
    """Stands in for ``pets._level_rng``: scripted ``random()`` answers; asked how often."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)
        self.asked = 0

    def random(self) -> float:
        self.asked += 1
        return self.values.pop(0) if self.values else 0.999


@pytest.fixture
def level_cut(monkeypatch):
    """The real class cut, with dice of the test's own (``level_cut.values``)."""
    rng = Rng()
    monkeypatch.setattr(pets, "level_roll", REAL_LEVEL_ROLL)
    monkeypatch.setattr(pets, "_level_rng", rng)
    return rng


@pytest.fixture
def dice(monkeypatch):
    stand_in = Dice()
    monkeypatch.setattr(missions, "random", stand_in)
    return stand_in


# -- the level's chance by class ----------------------------------------------------------------

@pytest.mark.parametrize("flags, tier, factor", [
    (dict(), "", Fraction(1)), (dict(shiny=True), "S", Fraction(3, 4)),
    (dict(shiny=True, ultra_shiny=True), "U", Fraction(1, 2)),
    (dict(shiny=True, ultra_shiny=True, mythic=True), "M", Fraction(1, 4)),
    (dict(mythic=True), "M", Fraction(1, 4))])                    # (the class decides, mythic first)
def test_the_factor_follows_the_class(flags, tier, factor):
    row = {"mythic": False, "ultra_shiny": False, "shiny": False, **flags}
    assert petcards.tier_of(row) == tier and pets.level_chance_factor(row) == factor
    assert pets.LEVEL_CHANCE_FACTOR == {"M": Fraction(1, 4), "U": Fraction(1, 2), "S": Fraction(3, 4),
                                        "": Fraction(1)}


def test_no_pet_keeps_the_whole_chance():
    assert pets.level_chance_factor(None) == 1


def test_the_roll_uses_its_own_dice_and_none_for_an_ordinary_pet(level_cut, monkeypatch):
    monkeypatch.setattr(random, "random", lambda: pytest.fail("the global random must not be used"))
    assert REAL_LEVEL_ROLL(Fraction(1)) is True and level_cut.asked == 0      # factor 1: no draw at all
    level_cut.values = [0.24, 0.25, 0.49, 0.5, 0.74, 0.75]
    assert [REAL_LEVEL_ROLL(Fraction(1, 4)), REAL_LEVEL_ROLL(Fraction(1, 4))] == [True, False]
    assert [REAL_LEVEL_ROLL(Fraction(1, 2)), REAL_LEVEL_ROLL(Fraction(1, 2))] == [True, False]
    assert [REAL_LEVEL_ROLL(Fraction(3, 4)), REAL_LEVEL_ROLL(Fraction(3, 4))] == [True, False]
    assert level_cut.asked == 6
    assert isinstance(pets._level_rng, Rng) and isinstance(REAL_LEVEL_ROLL.__globals__["_level_rng"], Rng)


def test_the_cut_is_off_in_every_test_by_default():
    assert pets.level_roll is not REAL_LEVEL_ROLL and pets.level_roll(Fraction(0)) is True


async def test_a_mythic_pet_keeps_a_loot_level_with_a_quarter_of_the_chance(game_db, level_cut):
    db, scene = game_db.bot.db, game_db.scene()
    await add_owner(db, 1, 5)
    await add_pet(db, 5, pet_lvl=1, pet_skills=2, type="Void", **MYTHIC)
    level_cut.values = [0.25]                                                  # not below 1/4: no level
    assert await pets.level_up_pet(scene, 1, chance=True) is False
    assert (await pet_row(db, 5))["pet_lvl"] == 1
    level_cut.values = [0.249]
    assert await pets.level_up_pet(scene, 1, chance=True) is True
    assert (await pet_row(db, 5))["pet_lvl"] == 2 and level_cut.asked == 2


async def test_a_guaranteed_level_is_never_cut(game_db, level_cut):
    """The mine's treasury, the story, the owner's !PetLvlUp: no ``chance`` - no draw, the level comes."""
    db, scene = game_db.bot.db, game_db.scene()
    await add_owner(db, 1, 5)
    await add_pet(db, 5, pet_lvl=1, pet_skills=2, type="Nereth", **MYTHIC)
    assert await pets.level_up_pet(scene, 1) is True
    assert (await pet_row(db, 5))["pet_lvl"] == 2 and level_cut.asked == 0


async def test_an_ordinary_pet_draws_nothing_for_its_level(game_db, level_cut):
    db, scene = game_db.bot.db, game_db.scene()
    await add_owner(db, 1, 5)
    await add_pet(db, 5, pet_lvl=1, pet_skills=2)
    assert await pets.level_up_pet(scene, 1, chance=True) is True and level_cut.asked == 0


async def test_no_draw_for_a_pet_that_could_not_take_the_level_anyway(game_db, level_cut):
    db, scene = game_db.bot.db, game_db.scene()
    await add_owner(db, 1, 5)
    await add_pet(db, 5, pet_lvl=3, type="Void", **MYTHIC)
    assert await pets.level_up_pet(scene, 1, chance=True) is False and level_cut.asked == 0


@pytest.mark.parametrize("module", [boss, daily])
async def test_a_loot_level_is_a_chance(game_db, monkeypatch, module):
    calls = []

    async def level_up_pet(scene, player, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(pets, "level_up_pet", level_up_pet)
    ala = game_db.add_member("Ala")
    assert await module._grant_loot(game_db.scene(ala), ala, {"id": module.LOOT_PET_LEVEL}) is True
    assert calls == [{"album_note": None, "chance": True}]


@pytest.mark.parametrize("module", [boss, daily])
async def test_a_loot_level_of_a_shiny_pet_can_be_lost_to_its_class(game_db, level_cut, module):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, pet_lvl=1, pet_skills=2, shiny=True)
    level_cut.values = [0.75, 0.7]
    loot = {"id": module.LOOT_PET_LEVEL}
    assert await module._grant_loot(game_db.scene(ala), ala, loot, notes=[]) is False   # the drop drops its line
    assert (await pet_row(db, 5))["pet_lvl"] == 1
    assert await module._grant_loot(game_db.scene(ala), ala, loot, notes=[]) is True
    assert (await pet_row(db, 5))["pet_lvl"] == 2


# -- the companion missions' level ---------------------------------------------------------------

@pytest.mark.parametrize("factor", [Fraction(1), Fraction(3, 4), Fraction(1, 2), Fraction(1, 4)])
def test_a_missions_level_chance_is_cut_by_the_class(dice, factor):
    cfg, offer = config(), offer_of("zniwa")                                  # ★ level: its chance doubled
    chance = cfg.tier(int(offer["tier"])).success["level"] * missions._exact(offer["mult"]) * 2 * factor
    dice.chance = float(chance) - 0.0001
    assert {"kind": "level"} in missions.draw_rewards(cfg, offer, level=1, level_factor=factor)
    dice.chance = float(chance) + 0.0001
    assert {"kind": "level"} not in missions.draw_rewards(cfg, offer, level=1, level_factor=factor)
    dice.rolls = [0]
    dice.chance = float(chance) + 0.0001
    outcome = missions.roll_outcome(cfg, offer, 50, level=1, level_factor=factor)
    assert {"kind": "level"} not in outcome["rewards"]


def test_the_missions_default_is_the_whole_chance(dice):
    cfg, offer = config(), offer_of("zniwa")
    dice.chance = float(cfg.tier(0).success["level"] * 2) - 0.0001
    assert {"kind": "level"} in missions.draw_rewards(cfg, offer, level=1)


@pytest.mark.parametrize("flags, offered", [(dict(), True), (dict(shiny=True), True),
                                            (dict(mythic=True, ultra_shiny=True, shiny=True), False)])
async def test_a_mission_sent_with_a_mythic_pet_brings_a_level_more_rarely(game_db, dice, flags, offered):
    db = game_db.bot.db
    ala = await player_with(game_db, level=1)
    if flags:
        await db.execute("UPDATE PETS SET MYTHIC = $2, ULTRA_SHINY = $3, SHINY = $4 WHERE PET_ID = $1", 5,
                         flags.get("mythic", False), flags.get("ultra_shiny", False), flags.get("shiny", False))
    dice.keys = ["zniwa"]
    row = await missions.roll_board(game_db.bot, ala.id)
    offer = json.loads(row["offers"])[0]
    chance = missions.chance_of(offer, await pet_row(db, 5))
    level_chance = config().tier(0).success["level"] * missions._exact(offer["mult"]) * 2
    # Between a quarter and three quarters of the level's chance: the shiny pet gets it, the mythic does not.
    dice.rolls, dice.chance = [chance - 1], float(level_chance) / 2
    sent = await missions.send(game_db.bot, ala, row["mission_id"], 0, "active:5", chance)
    kinds = [reward["kind"] for reward in json.loads(sent.row["outcome"])["rewards"]]
    assert ("level" in kinds) is offered


# -- the second mythic species ------------------------------------------------------------------

def test_the_random_mythic_roll_never_gives_nereth(monkeypatch):
    pools, _ = rig(monkeypatch, randint=lambda low, high: 1000 if high == 1000 else 0)
    egg = pets._roll_egg(None)
    assert pools == [[PetType.VOID]] and egg["TYPE"] == "Void"


@pytest.mark.parametrize("species", [PetType.NERETH, "Nereth", PetType.VOID])
def test_a_forced_mythic_egg_draws_nothing_but_the_cosmetics(monkeypatch, species):
    pools, ranges = rig(monkeypatch)
    asked = []
    monkeypatch.setattr(random, "randrange", lambda *args: asked.append(args) or 0)
    egg = pets._roll_egg(None, min_class=900, species=species)                # (no supporter: no cosmetics)
    assert pools == [] and ranges == [] and asked == []
    assert egg == {"TYPE": PetType(species).value, "QUALITY": "Mythic", "VARIANT": 0, "SHINY": True,
                   "ULTRA_SHINY": True, "MYTHIC": True, "SEAL": 0, "HOLO": False, "FRAME": "",
                   "HOLO_PARTIAL": False}


def test_a_supporters_forced_egg_rolls_the_cosmetics_of_the_mythic_class(monkeypatch, game):
    pools, ranges = rig(monkeypatch)
    rolls = iter([0, 0, pets.FRAME_ROLL - 1, pets.STYLE_ROLL - 1])        # Arcyłowcy, full Holo, rarest frame, no style
    monkeypatch.setattr(random, "randrange", lambda *args: next(rolls))
    egg = pets.roll_egg(game.add_member("Patron", roles=[PATRON]), species=PetType.NERETH)
    assert pools == [] and ranges == []
    assert (egg["TYPE"], egg["SEAL"], egg["HOLO"], egg["FRAME"]) == ("Nereth", 3, True, petcards.POOLS["M"][-1].id)
    assert "HOLO_STYLE" not in egg


@pytest.mark.parametrize("species", [PetType.CAT, "Ghost", "Nope"])
def test_only_a_mythic_species_can_be_forced(species):
    with pytest.raises(ValueError):
        pets._roll_egg(None, species=species)


async def test_a_mythic_egg_goes_to_the_side_then_the_pouch_then_the_stable(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch)
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 0, egg_pouch=True, pet_id_alt1=50, pet_id_alt2=51, pet_id_alt3=52)
    assert await pets.give_mythic_egg(game.scene(ala), ala, PetType.NERETH) is True
    row = await owner_row(db, ala.id)
    egg = await pet_row(db, row["pet_id"])
    assert (egg["type"], egg["quality"], egg["pet_lvl"], egg["variant"]) == ("Nereth", "Mythic", 0, "0")
    assert (egg["mythic"], egg["ultra_shiny"], egg["shiny"]) == (True, True, True)
    assert game.channel.contains(
        f"Łowca <@{ala.id}> zdobył mitycznego towarzysza! <a:AlterHype:1587501588577001603>")   # (no species)

    assert await pets.give_mythic_egg(game.scene(ala), ala, "Void") is True
    row = await owner_row(db, ala.id)
    assert (await pet_row(db, row["pouch_pet_id"]))["type"] == "Void"
    assert game.channel.contains(pets.MSG_EGG_TO_POUCH.format(player_id=ala.id))

    assert await pets.give_mythic_egg(game.scene(ala), ala, PetType.NERETH) is True
    row = await owner_row(db, ala.id)
    assert (await pet_row(db, row["pet_id_alt4"]))["type"] == "Nereth"
    assert game.channel.messages[-1].content == pets.MSG_MYTHIC_TO_STABLE.format(player_id=ala.id, place=4)
    assert game.channel.messages[-1].content == (
        f"🏠 <@{ala.id}>, Twój towarzysz zostaje przy Tobie, a nowe jajko trafia do stajni (miejsce 4). W stajni "
        "jajko nie rośnie - żeby je wychować, weź je do siebie z listy pod **!stajnia**.")
    assert "Nereth" not in pets.MSG_MYTHIC_TO_STABLE and "wód" not in game.channel.transcript

    before = await db.fetchval("SELECT COUNT(*) FROM PETS")
    sent = len(game.channel.sent)
    assert await pets.give_mythic_egg(game.scene(ala), ala, PetType.NERETH) is False   # no room anywhere
    assert await db.fetchval("SELECT COUNT(*) FROM PETS") == before and len(game.channel.sent) == sent


async def test_a_mythic_egg_counts_for_the_mythic_trophy(game_db, monkeypatch):
    from altermmo.features import achievements

    game, db = game_db, game_db.bot.db
    rig(monkeypatch)
    ala = game.add_member("Ala")
    assert await pets.give_mythic_egg(game.scene(ala), ala, PetType.NERETH) is True
    assert "pet_mythic" in await achievements._pet_keys(game.bot, ala.id)


async def test_a_mythic_egg_is_not_given_when_the_database_fails(game_db, monkeypatch):
    game = game_db
    ala = game.add_member("Ala")

    async def down(*args, **kwargs):
        raise DatabaseUnavailable("test: database is down")

    monkeypatch.setattr(pets, "place_egg", down)
    assert await pets.give_mythic_egg(game.scene(ala), ala, PetType.NERETH) is False
    with pytest.raises(ValueError):
        await pets.give_mythic_egg(game.scene(ala), ala, PetType.CAT)


async def test_the_owners_command_gives_a_mythic_egg(game_db, cog, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch)
    alter, ala = game.add_member("Alter"), game.add_member("Ala")
    command = cog.give_mythic
    await run_checks(command, make_ctx(game, alter, "!DajMitycznegoTowarzysza", admin=True))
    with pytest.raises(Exception):
        await run_checks(command, make_ctx(game, ala, "!DajMitycznegoTowarzysza"))
    # Silent while a typed fight runs on the channel: the announcement must not land between its prompts.
    with challenge.round_running(game.channel):
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game, alter, "!DajMitycznegoTowarzysza", admin=True))
    assert game.channel.sent == []

    ctx = make_ctx(game, alter, "!DajMitycznegoTowarzysza", admin=True)
    await command.callback(cog, ctx, ala, "smok")
    assert game.channel.messages[-1].content == (
        "Podaj gatunek mitycznego towarzysza: **Void** albo **Nereth**, np. **!DajMitycznegoTowarzysza "
        "@gracz Nereth**.")
    assert await db.fetchval("SELECT COUNT(*) FROM PETS") == 0

    await command.callback(cog, ctx, ala, "nereth")
    assert (await pet_row(db, (await owner_row(db, ala.id))["pet_id"]))["type"] == "Nereth"
    assert game.channel.contains(f"Łowca <@{ala.id}> zdobył mitycznego towarzysza!")

    await db.execute("UPDATE PETOWNER SET PET_ID_ALT1 = 9, PET_ID_ALT2 = 9, PET_ID_ALT3 = 9, PET_ID_ALT4 = 9")
    await command.callback(cog, ctx, ala, "VOID")
    assert game.channel.messages[-1].content == pets_cog_text("MSG_MYTHIC_NO_ROOM").format(player_id=ala.id)
    assert await db.fetchval("SELECT COUNT(*) FROM PETS WHERE TYPE = 'Void'") == 0


def pets_cog_text(name: str) -> str:
    from altermmo.cogs import pets as pets_cog

    return getattr(pets_cog, name)


# -- the powers ---------------------------------------------------------------------------------

def test_the_dead_waters_fall_by_five_down_to_nothing():
    assert [petpowers.dead_waters_extra(n) for n in range(1, 10)] == [30, 25, 20, 15, 10, 5, 0, 0, 0]
    assert petpowers.dead_waters_extra(0) == 30 and petpowers.dead_waters_extra(100) == 0
    assert (petpowers.VOID, petpowers.DEAD_WATERS) == ("void", "dead_waters")
    assert (petpowers.DEAD_WATERS_START, petpowers.DEAD_WATERS_STEP) == (30, 5)


@pytest.mark.parametrize("columns, power", [
    (dict(type="Void", pet_lvl=1, **MYTHIC), "void"),
    (dict(type="Nereth", pet_lvl=3, **MYTHIC), "dead_waters"),
    (dict(type="Nereth", pet_lvl=0, **MYTHIC), ""),                            # an egg: nothing yet
    (dict(type="Void", pet_lvl=2), ""),                                        # (not mythic: no power)
    (dict(type="Cat", pet_lvl=3, **MYTHIC), ""),                               # a species without a power
    (dict(type="Dragon", pet_lvl=2, shiny=True), "")])
async def test_the_power_of_the_pet_at_the_players_side(game_db, columns, power):
    db, bot = game_db.bot.db, game_db.bot
    await add_owner(db, 1, 5)
    await add_pet(db, 5, **columns)
    assert await pets.fight_ability(bot, 1) == power
    assert await petpowers.abilities(bot, [1]) == {1: power}


async def test_no_power_without_a_pet_at_the_side(game_db):
    db, bot = game_db.bot.db, game_db.bot
    assert await pets.fight_ability(bot, 1) == ""                              # no PETOWNER row
    await add_owner(db, 1, 0, pet_id_alt1=5)
    await add_pet(db, 5, type="Void", pet_lvl=2, **MYTHIC)
    assert await pets.fight_ability(bot, 1) == ""                              # it rests in the stable
    await db.execute("UPDATE PETOWNER SET PET_ID = 5, PET_ID_ALT1 = 0")
    assert await pets.fight_ability(bot, 1) == "void"


async def test_no_power_while_the_pet_is_on_a_mission(game_db, monkeypatch):
    db, bot = game_db.bot.db, game_db.bot
    await add_owner(db, 1, 5)
    await add_pet(db, 5, type="Nereth", pet_lvl=2, **MYTHIC)

    async def present_pet(bot, q, player_id):
        return None                                                            # (_present_pet: away = None)

    monkeypatch.setattr(pets, "_present_pet", present_pet)
    assert await pets.fight_ability(bot, 1) == ""


async def test_the_power_is_never_a_reason_to_fail(game, monkeypatch):
    """No database answers: no power, no exception, and every fighter asked once."""
    async def present_pet(bot, q, player_id):
        raise DatabaseUnavailable("test: database is down")

    monkeypatch.setattr(pets, "_present_pet", present_pet)
    game.bot.db = SimpleNamespace(_dsn="postgresql://nowhere")              # (past the conftest guard)
    assert await pets.fight_ability(game.bot, 1) == ""

    asked = []

    async def fight_ability(bot, player_id):
        asked.append(player_id)
        if player_id == 2:
            raise RuntimeError("boom")
        return "void" if player_id == 1 else ""

    monkeypatch.setattr(pets, "fight_ability", fight_ability)
    ala = SimpleNamespace(id=1)
    assert await petpowers.abilities(game.bot, [ala, 2, 3, 1, "x"]) == {1: "void", 2: "", 3: ""}
    assert asked == [1, 2, 3]


async def test_no_database_no_power_in_the_tests(game):
    """The ``game`` fixture's bot has no database: the guard of conftest answers at once."""
    assert await pets.fight_ability(game.bot, 1) == ""


# -- the pet window -----------------------------------------------------------------------------

ITEMS = {"reroll_scroll": 2, "reroll_scroll_shard": 7, "rebirth_stones": 4, "mirrors": 3, "summon_scrolls": 1}


def window_row(**columns) -> dict:
    row = {"pet_id": 5, "pet_name": "Towarzysz", "pet_lvl": 2, "pet_skills": 3, "quality": "Standard",
           "type": "Cat", "variant": "0", "shiny": False, "ultra_shiny": False, "mythic": False, "crit_perc": 4,
           "replace_perc": 0, "def_perc": 0, "drop_perc": 0, "lowhp_perc": 0, "slow_perc": 0, "init_perc": 0,
           "detection": False}
    return {**row, **columns}


def test_the_window_lists_only_the_scrolls():
    for level in (0, 2):
        text = pets._pet_embed(1, window_row(pet_lvl=level), ITEMS).description
        assert "\n**📜 ZWOJE:**\nZwoje odrodzenia: 2\nFragmenty zwojów: 7" in text
        assert "przywołania" not in text  # (owner, 2026-12-03: not in the pet's window, even with one)
        assert "Kamien" not in text and "Lustr" not in text and "PRZEDMIOTY" not in text


def test_the_lady_says_what_she_does_and_the_void_only_hints():
    lady = pets._pet_embed(1, window_row(type="Nereth", **MYTHIC), ITEMS)
    assert lady.title == "Pani martwych wód"
    assert ("Szansa na krytyczne uderzenie: 4 %\n"
            "🌊 **Martwe wody:** na początku każdej walki przeciwnik jest wyraźnie spowolniony, ale z każdą turą "
            "ten efekt słabnie.\n\n**📜 ZWOJE:**") in lady.description
    assert not any(char.isdigit() for char in pets.MSG_ABILITY_LINES["dead_waters"])  # (the numbers: a tip)
    void = pets._pet_embed(1, window_row(type="Void", **MYTHIC), ITEMS)
    line = pets.MSG_ABILITY_LINES["void"]
    assert line == ("🌌 *Bywa, że walka z nim u boku toczy się gdzie indziej - tam, gdzie słowa brzmią obco, "
                    "a czas płynie wolniej.*")
    assert f"4 %\n{line}\n\n**📜 ZWOJE:**" in void.description
    assert not any(char.isdigit() for char in line) and "%" not in line         # enigmatic: no numbers


@pytest.mark.parametrize("kind", ["Void", "Nereth"])
def test_an_egg_tells_neither_its_species_nor_its_power(kind):
    egg = pets._pet_embed(1, window_row(type=kind, pet_lvl=0, **MYTHIC), ITEMS)
    shown = f"{egg.title}\n{egg.description}"
    assert egg.title == "Jajko" and "*Mityczny towarzysz.*" in shown
    for word in ("Pani", "wód", "Istota", "pustki", "🌊", "🌌", "Martwe"):
        assert word not in shown, word


def test_an_ordinary_pet_has_no_power_line():
    text = pets._pet_embed(1, window_row(type="Dragon", shiny=True), ITEMS).description
    assert "🌊" not in text and "🌌" not in text


async def test_show_pet_of_a_hatched_lady(game_db):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 5, reroll_scroll=1, rebirth_stones=2, mirrors=1)
    await add_pet(db, 5, pet_lvl=1, pet_skills=2, type="Nereth", **MYTHIC)
    assert await pets.show_pet(game_db.scene(ala), ala) is True
    embed = last_embed(game_db)
    assert embed.title == "Pani martwych wód" and "**Martwe wody:**" in embed.description
    assert "Kamienie" not in embed.description and "Lustra" not in embed.description
    assert game_db.channel.messages[-1].files == ["0.gif"]


@pytest.mark.parametrize("refusal", ["transform_pet", "enlight_pet"])
async def test_the_refusals_send_the_player_to_his_items(game_db, refusal):
    db = game_db.bot.db
    ala = game_db.add_member("Ala", roles=[PATRON])                           # (the mirror is for supporters)
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, pet_lvl=3, pet_skills=3, type="Dog")
    assert await getattr(pets, refusal)(game_db.scene(ala), ala) is False
    text = game_db.channel.messages[-1].content
    assert "Wpisz **!przedmioty**, żeby sprawdzić ich ilość." in text and "!towarzysz" not in text


# -- the album and the ranking with a second mythic species --------------------------------------

async def test_the_album_keeps_the_lady_out_of_the_collection(cogs):
    game = cogs
    db = game.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await put(db, ala.id, "Cat", 1)
    await put(db, ala.id, "Nereth", 2)
    await put(db, ala.id, "Void", 1)
    await put(db, ala.id, "Nereth", 0)
    text = page(await show(game, ala))
    assert "Kolekcja: **1 z 68**" in text
    assert "✨ **Poza kolekcją:**\nIstota pustki: Poziom 1 ×1\nPani martwych wód: Poziom 2 ×1\n🥚 Jajko ×1" in text


def test_the_ranking_names_the_lady_and_hides_her_egg():
    hatched = pets._ranking_entry(1, window_row(type="Nereth", pet_name="Nera", **MYTHIC))
    egg = pets._ranking_entry(2, window_row(type="Nereth", pet_lvl=0, **MYTHIC))
    assert "Pani martwych wód" in hatched and "🔮 Mityczny" in hatched
    assert "Pani" not in egg and "jajko" in egg
