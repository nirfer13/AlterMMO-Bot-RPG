"""Charakter towarzysza - the core (features/traits): registry, config, roll at hatching, stores, hooks, static traits.

Owner, 2026-12-04: a companion hatches with one of 16 traits (50 %, all equally likely) or Neutralny; only new
hatchings; fixed for life; works only while the pet is the player's present active pet; everybody sees it.
"""

from __future__ import annotations

import json
import re
import random
from fractions import Fraction

import discord
import pytest

from altermmo import bot as bot_module
from altermmo import schema
from altermmo.core import challenge, timing
from altermmo.features import album, boss, daily, items, merchant, missions, pets, potions, shrineperks, tower, traits
from altermmo.features.traits import core, static
from altermmo.settings import CONFIG_DIR

from test_items import run
from test_pets import add_owner, add_pet, pet_row
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here

PET = {"CRIT_PERC": 0, "REPLACE_PERC": 0, "DEF_PERC": 0, "DROP_PERC": 5, "LOWHP_PERC": 0, "SLOW_PERC": 20}


class Stop(Exception):
    """Ends a fight right after the traits were applied."""


@pytest.fixture
def hooks(monkeypatch):
    """The hook lists of the core, emptied for the test (and put back afterwards) - plus the static ones."""
    for name in ("_before", "_after", "_weights", "_first_round", "_contest", "_shared"):
        monkeypatch.setattr(core, name, list(getattr(core, name)))
    return core


async def with_pet(db, player_id: int, pet_id: int, trait: str = "", *, level: int = 1, **columns) -> None:
    """A player with a pet at his side (``trait`` stored as it is)."""
    await add_owner(db, player_id, pet_id)
    await add_pet(db, pet_id, pet_lvl=level, trait=trait, **columns)


# -- the registry and the config -------------------------------------------------------------------

def test_the_owner_s_sixteen_traits():
    assert list(traits.TRAITS) == ["podroznik", "narwany", "miksturoholik", "prowodyr", "niesmialy", "atencjusz",
                                   "len", "kleptoman", "hojny", "towarzyski", "pamietliwy", "hazardzista",
                                   "szperacz", "alchemik", "sknera", "gadula"]
    assert all(len(trait_id) <= 16 and trait_id.isascii() for trait_id in traits.ALL_TRAITS)
    names = {trait.name for trait in traits.TRAITS.values()}
    assert "Łakomczuch" not in names and "Samotnik" not in names            # (turned down by the owner)
    assert traits.ALL_TRAITS[traits.NEUTRAL].name == "Neutralny" and traits.NEUTRAL not in traits.TRAITS
    for trait_id in traits.ALL_TRAITS:
        assert "{" not in traits.describe(trait_id), trait_id                # (every field has its number)


def test_the_shipped_config_holds_every_number_of_the_owner():
    raw = json.loads((CONFIG_DIR / core.CONFIG_FILE).read_text(encoding="utf-8"))
    assert raw["_opis"].isascii()
    assert {key: value for key, value in raw.items() if not key.startswith("_")} == core.DEFAULTS
    assert raw["chance_percent"] == 50 and raw["min_slow"] == -10
    assert raw["podroznik"] == {"mission_bonus": 10, "slow_factor": 0.8}
    assert raw["prowodyr"]["weight"] == 2 and raw["atencjusz"]["click_minutes"] == 15


def test_a_broken_config_keeps_the_code_s_numbers(pet_traits):
    cfg = pet_traits(chance_percent=150, szperacz={"slow": "dużo", "drop_boost": 12}, nieznane={"x": 1},
                     min_slow=None)
    assert cfg["chance_percent"] == 100.0
    assert cfg["szperacz"] == {"drop_boost": 12, "slow": -6}
    assert "nieznane" not in cfg and cfg["min_slow"] == -10
    (core.CONFIG_DIR_PATH / core.CONFIG_FILE).write_text("{nie json", encoding="utf-8")
    core.reset()
    assert core.config()["chance_percent"] == 50                             # (the code's)


def test_the_tests_start_with_no_traits():
    assert core.chance_percent() == 0
    assert traits.roll_trait() == ""


class NoDice(random.Random):
    def random(self):  # pragma: no cover - must not be called
        raise AssertionError("a die was cast")

    def choice(self, seq):  # pragma: no cover
        raise AssertionError("a die was cast")


def test_a_chance_of_zero_casts_no_die():
    assert traits.roll_trait(NoDice()) == ""


def test_the_roll_neutral_or_one_of_sixteen_equally(pet_traits):
    pet_traits(chance_percent=50)
    rng = random.Random(4)
    rolled = [traits.roll_trait(rng) for _ in range(8000)]
    assert 3700 < rolled.count(traits.NEUTRAL) < 4300
    counts = {trait_id: rolled.count(trait_id) for trait_id in traits.TRAITS}
    assert set(rolled) == {traits.NEUTRAL, *traits.TRAITS}
    assert max(counts.values()) - min(counts.values()) < 120                 # (~250 each)
    pet_traits(chance_percent=100)
    assert traits.NEUTRAL not in {traits.roll_trait(rng) for _ in range(200)}


@pytest.mark.parametrize(("stored", "works", "kept"), [
    ("kleptoman", "kleptoman", "kleptoman"), (" Hojny ", "hojny", "hojny"), ("HOJNY", "hojny", "hojny"),
    ("neutralny", "", "neutralny"), ("", "", ""), (None, "", ""), ("ogien", "", ""),
])
def test_trait_of_a_row(stored, works, kept):
    assert traits.trait_of({"trait": stored}) == works
    assert traits.stored_trait({"trait": stored}) == kept
    assert traits.trait_of({}) == "" and traits.trait_of(None) == ""


def test_find_a_typed_name():
    assert core.find("Nieśmiały") == "niesmialy" and core.find("LEŃ") == "len" and core.find("neutralny") == traits.NEUTRAL
    assert core.find("smok") == "" and core.find("") == ""


def test_the_window_line():
    assert traits.window_line({"trait": "kleptoman"}).startswith("🎭 Charakter: **Kleptoman**\n*")
    assert traits.window_line({"trait": "neutralny"}).startswith("🎭 Charakter: **Neutralny**")
    assert traits.window_line({"trait": ""}) == "" and traits.window_line({}) == ""
    assert "zleceniach" in traits.describe("podroznik") and "spowalnia" in traits.describe("podroznik")


def test_the_slow_clamp():
    assert traits.clamp_slow(-30) == -10 and traits.clamp_slow(5) == 5 and traits.clamp_slow(None) == 0
    stats = {"SLOW_PERC": -4.0}
    traits.add_slow(stats, -20)
    assert stats["SLOW_PERC"] == -10


# -- the pet's window, the album, the schema ---------------------------------------------------------

def test_the_window_shows_the_trait_after_the_talent():
    row = {"pet_id": 1, "pet_name": "Burek", "pet_lvl": 2, "pet_skills": 3, "quality": "Standard", "shiny": False,
           "ultra_shiny": False, "mythic": False, "type": "Cat", "variant": "0", "crit_perc": 0, "replace_perc": 0,
           "def_perc": 0, "lowhp_perc": 0, "slow_perc": 5, "drop_perc": 0, "init_perc": 0, "detection": False,
           "trait": "sknera"}
    items = {"reroll_scroll": 0, "reroll_scroll_shard": 0}
    text = pets._pet_embed(1, row, items).description
    assert "Talent:" in text and text.index("Talent:") < text.index("🎭 Charakter: **Sknera**")
    assert "🎭" not in pets._pet_embed(1, {**row, "trait": ""}, items).description     # (an old pet: unchanged)
    assert "🎭" not in pets._pet_embed(1, {**row, "pet_lvl": 0}, items).description    # (an egg has none)


def test_the_column_and_its_notes():
    assert ("pets", "trait", "VARCHAR(16) NOT NULL DEFAULT ''") in pets.NEW_COLUMNS
    assert ("pet_album", "trait", "VARCHAR(16) NOT NULL DEFAULT ''") in album.NEW_COLUMNS
    assert schema.EXPECTED_COLUMNS["pets"]["trait"] == schema.EXPECTED_COLUMNS["pet_album"]["trait"] == \
        "character varying"
    assert album.LATER_DEFAULTS["TRAIT"] == ""
    note = bot_module.new_columns_note(["x"], [schema.missing_column("pets", "trait")])
    assert note == bot_module.MSG_TRAIT_COLUMNS_FAILED.format(problems="x")
    note = bot_module.new_columns_note(["x"], [schema.missing_column("pet_album", "trait")])
    assert note == bot_module.MSG_ALBUM_TRAIT_COLUMNS_FAILED.format(problems="x")


async def test_the_album_keeps_the_trait(game_db):
    db = game_db.bot.db
    await with_pet(db, 1, 5, "hojny", level=2)
    async with db.transaction() as con:
        entry = await album.keep(con, 1, await con.fetchrow("SELECT * FROM PETS WHERE PET_ID = 5"))
    row = await db.fetchrow("SELECT * FROM PET_ALBUM WHERE ENTRY_ID = $1", entry)
    assert row["trait"] == "hojny"
    assert "Charakter: **Hojny**" in album.entry_embed(row, 1, 1).description


# -- the roll at hatching ----------------------------------------------------------------------------

async def test_an_egg_hatches_with_a_trait_the_drop_does_not_tell(game_db, pet_traits):
    """Owner, 2026-12-04: the drop does not say which trait hatched - "Ktoś musi sprawdzić po prostu towarzysza"."""
    pet_traits(chance_percent=100)
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, level=0)
    note: list[str] = []
    assert await pets.level_up_pet(game_db.scene(ala), ala, album_note=note)
    stored = (await pet_row(game_db.bot.db, 5))["trait"]
    assert stored in traits.TRAITS
    assert not any("charakter" in line.lower() or traits.name_of(stored) in line for line in note)
    # The next level rolls nothing: fixed for life.
    assert await pets.level_up_pet(game_db.scene(ala), ala)
    assert (await pet_row(game_db.bot.db, 5))["trait"] == stored


async def test_neutral_is_stored_and_a_chance_of_zero_stores_nothing(game_db, pet_traits, monkeypatch):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, level=0)
    await with_pet(game_db.bot.db, ola.id, 6, level=0)
    assert await pets.level_up_pet(game_db.scene(ala), ala)                  # (the tests' chance 0)
    assert (await pet_row(game_db.bot.db, 5))["trait"] == ""
    pet_traits(chance_percent=50)
    monkeypatch.setattr(core, "RNG", random.Random(0))
    monkeypatch.setattr(core.RNG, "random", lambda: 0.99)                     # (above 50 %: Neutralny)
    note: list[str] = []
    assert await pets.level_up_pet(game_db.scene(ola), ola, album_note=note)
    assert (await pet_row(game_db.bot.db, 6))["trait"] == traits.NEUTRAL
    assert core.MSG_HATCHED_NEUTRAL not in note and not any("charakter" in line.lower() for line in note)


async def test_the_roll_does_not_shift_the_level_s_draws(game_db, pet_traits):
    """The traits' own dice: the talent draws of a hatching are what they were."""
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, level=0)
    await with_pet(game_db.bot.db, ola.id, 6, level=0)
    random.seed(7)
    await pets.level_up_pet(game_db.scene(ala), ala)
    pet_traits(chance_percent=100)
    random.seed(7)
    await pets.level_up_pet(game_db.scene(ola), ola)
    first, second = await pet_row(game_db.bot.db, 5), await pet_row(game_db.bot.db, 6)
    stats = ("pet_skills", "crit_perc", "replace_perc", "def_perc", "drop_perc", "lowhp_perc", "slow_perc")
    assert [first[key] for key in stats] == [second[key] for key in stats]
    assert first["trait"] == "" and second["trait"] in traits.TRAITS


# -- who has a working trait --------------------------------------------------------------------------

async def test_only_the_present_active_pet_counts(game_db):
    db = game_db.bot.db
    await with_pet(db, 1, 5, "szperacz")
    await with_pet(db, 2, 6, "neutralny")
    await with_pet(db, 3, 7, "")
    await with_pet(db, 4, 8, "hojny", level=0)                               # (an egg: impossible, never counted)
    await add_owner(db, 9, 0, pet_id_alt1=10)
    await add_pet(db, 10, pet_lvl=2, trait="kleptoman")                      # (in the stable)
    assert await traits.active_traits(game_db.bot, [1, 2, 3, 4, 9]) == {1: "szperacz"}
    assert await traits.active_trait(game_db.bot, 1) == "szperacz"
    # Injured (the shrine) or asleep (a Leń): out of play.
    assert await traits.start_rest(game_db.bot, 1, 5, 24)
    assert await traits.active_traits(game_db.bot, [1]) == {}
    assert core.is_resting(game_db.bot, 5)


async def test_a_pet_on_a_mission_has_no_working_trait(game_db, monkeypatch):
    await with_pet(game_db.bot.db, 1, 5, "szperacz")

    def away(pet, ready):
        return "FALSE"

    monkeypatch.setattr(pets, "sql_not_away", away)
    assert await traits.active_traits(game_db.bot, [1]) == {}


async def test_without_a_database_nothing_is_read(game):
    assert await traits.active_traits(game.bot, [1, 2]) == {}


async def test_the_window_of_a_sleeping_pet_says_so(game_db):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "len", level=2)
    await traits.start_rest(game_db.bot, ala, 5, 24)
    assert await pets.show_pet(game_db.scene(ala), ala, buttons=False)
    text = game_db.channel.messages[-1].embeds[0].description
    assert "💤 **Śpi**" in text and "Ranny" not in text


# -- the "next fight notes" ----------------------------------------------------------------------------

def test_a_note_of_a_source_replaces_the_old_one(game):
    bot = game.bot
    assert traits.add_note(bot, 7, "pamietliwy", 10, "przegrana boli")
    assert traits.add_note(bot, 7, "pamietliwy", -5, "wygrana rozleniwia")
    assert traits.add_note(bot, 7, "atencjusz", 10, "pobawił się")
    assert {source: note["slow"] for source, note in traits.notes_of(bot, 7).items()} == \
        {"pamietliwy": -5.0, "atencjusz": 10.0}
    core.drop_note(bot, 7, "atencjusz")
    assert list(traits.notes_of(bot, 7)) == ["pamietliwy"]


async def test_the_notes_work_in_the_next_fight_once(game):
    bot, ala = game.bot, game.add_member("Ala")
    traits.add_note(bot, ala.id, "pamietliwy", 10, "przegrana boli")
    traits.add_note(bot, ala.id, "atencjusz", -50, "zignorowany")
    pets_ = {ala.id: dict(PET)}
    fight = await traits.fight_start(game.scene(ala), [ala], pets_, kind=traits.KIND_HUNT)
    assert pets_[ala.id]["SLOW_PERC"] == -10                                # (20 + 10 - 50, clamped)
    assert fight.felt and game.channel.contains("🎭 **Ala**: -40% spowolnienia (przegrana boli, zignorowany)")
    assert traits.notes_of(bot, ala.id) == {}
    again = {ala.id: dict(PET)}
    await traits.fight_start(game.scene(ala), [ala], again, kind=traits.KIND_HUNT)
    assert again[ala.id]["SLOW_PERC"] == 20


async def test_a_test_fight_only_shows_the_notes(game):
    bot, ala = game.bot, game.add_member("Ala")
    traits.add_note(bot, ala.id, "pamietliwy", 10, "przegrana boli")
    one, fight = await traits.fight_start_one(game.scene(ala), ala, dict(PET), kind=traits.KIND_DEITY,
                                              consume=False)
    assert one["SLOW_PERC"] == 30 and not fight.consume
    assert list(traits.notes_of(bot, ala.id)) == ["pamietliwy"]


async def test_the_notes_come_back_with_a_given_back_attempt(game):
    bot, ala = game.bot, game.add_member("Ala")
    traits.add_note(bot, ala.id, "pamietliwy", 10, "przegrana boli")
    with traits.tracking():
        await traits.fight_start(game.scene(ala), [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
        assert traits.notes_of(bot, ala.id) == {}
        assert traits.restore_tracked(bot) == [ala.id]
    assert traits.notes_of(bot, ala.id)["pamietliwy"]["slow"] == 10


async def test_a_given_back_hunt_gives_the_notes_back(game_db, monkeypatch):
    game = game_db
    ala = game.add_member("Ala")
    await add_owner(game.bot.db, ala.id, 0)
    traits.add_note(game.bot, ala.id, "pamietliwy", 10, "przegrana boli")

    async def mob_image(scene, rarity, note=None):
        return False, None

    async def broken_hunt(scene, rarity, is_player_boss, boss_player, progress=None):
        await traits.fight_start(scene, [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
        assert traits.notes_of(game.bot, ala.id) == {}
        return None

    monkeypatch.setattr(daily, "send_mob_image", mob_image)
    monkeypatch.setattr(daily, "hunt_mobs", broken_hunt)
    assert await daily.daily_hunt(game.scene(ala)) is None
    assert list(traits.notes_of(game.bot, ala.id)) == ["pamietliwy"]


async def test_the_end_of_a_sleep_is_told_once(game_db):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await with_pet(db, ala.id, 5, "len")
    rests = {"5": {"until": 1.0, "player": ala.id}}                           # (ended long ago)
    game_db.bot.store.runtime_set(core._REST_KEY, rests)
    fight = await traits.fight_start(game_db.scene(ala), [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
    assert fight.rest_ended == {ala.id: 5}
    again = await traits.fight_start(game_db.scene(ala), [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
    assert again.rest_ended == {}


# -- the hooks --------------------------------------------------------------------------------------

async def test_the_hooks_run_and_never_break_a_fight(game, hooks):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    seen = []

    @core.register_before(core.ORDER_DRINKS)
    def first(fight, pets_):
        seen.append(("before", fight.kind, sorted(pets_)))
        fight.lines.append("🍾 linia przed walką")

    @core.register_before()
    async def broken(fight, pets_):
        raise RuntimeError("boom")

    @core.register_after()
    def after(fight, outcome):
        for player_id, won in outcome.won.items():
            outcome.lines[player_id].append(f"wynik {won}")

    @core.register_after()
    def broken_after(fight, outcome):
        raise RuntimeError("boom")

    pets_ = {ala.id: dict(PET), ola.id: dict(PET)}
    fight = await traits.fight_start(game.scene(ala), [ala, ola], pets_, kind=traits.KIND_GROUP)
    assert seen == [("before", "group", sorted([ala.id, ola.id]))]
    assert game.channel.contains("🍾 linia przed walką") and fight.felt
    lines = await fight.finish({ala: True, ola.id: False})
    assert lines == {ala.id: ["wynik True"], ola.id: ["wynik False"]}
    assert fight.lines_for(ola) == ["wynik False"]
    assert fight.closing_text() == "\nwynik True\nwynik False"
    assert await fight.finish(False) is lines                                 # (once)


async def test_a_test_fight_runs_no_after_hook(game, hooks):
    ala = game.add_member("Ala")
    core.register_after()(lambda fight, outcome: outcome.lines[ala.id].append("nie"))
    fight = await traits.fight_start(game.scene(ala), [ala], {ala.id: dict(PET)}, kind=traits.KIND_DEITY,
                                     consume=False)
    assert await fight.finish(True) == {ala.id: []} and fight.closing_text() == ""


async def test_deferred_effects_wait_for_the_close(game, hooks):
    ala = game.add_member("Ala")
    done = []
    fight = await traits.fight_start(game.scene(ala), [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
    fight.defer(done.append, "sen")
    assert done == []
    await fight.close()
    await fight.close()
    assert done == ["sen"]


async def test_the_pick_is_the_old_draw_until_a_weight_counts(game, hooks, monkeypatch):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    fight = await traits.fight_start(game.scene(ala), [ala, ola], {}, kind=traits.KIND_GROUP)
    asked = []
    monkeypatch.setattr(random, "choice", lambda pool: asked.append(list(pool)) or pool[-1])
    assert fight.pick([ala, ola]) is ola and asked == [[ala, ola]]
    fight.traits[ala.id] = "prowodyr"
    core.register_prompt_weight(lambda fight_, player_id, trait: 1000.0 if trait == "prowodyr" else 1.0)
    monkeypatch.setattr(core, "RNG", random.Random(1))
    picks = [fight.pick([ala, ola]) for _ in range(50)]
    assert asked == [[ala, ola]] and picks.count(ala) > 45                  # (the traits' own dice)


async def test_the_first_word_and_the_contest_window(game, hooks):
    ala = game.add_member("Ala")
    fight = await traits.fight_start(game.scene(ala), [ala], {}, kind=traits.KIND_BOSS)
    assert fight.first_round_seconds(ala, 7) == 7
    assert await traits.contest_seconds(game.bot, ala, 60) == 60
    core.register_first_round(lambda fight_, player_id, trait, seconds: seconds - 2)
    core.register_contest(lambda bot, player_id, trait, seconds: seconds / 2)
    assert fight.first_round_seconds(ala, 7) == 5
    assert await traits.contest_seconds(game.bot, ala, 60) == 30


async def test_the_shared_loot_notes_the_items_of_its_players(game, hooks):
    ala, ola, ela = game.add_member("Ala"), game.add_member("Ola"), game.add_member("Ela")
    seen = []

    @core.register_shared_loot()
    def hook(shared):
        seen.append({player_id: list(keys) for player_id, keys in shared.granted.items()})
        shared.lines.append("🦝 coś zniknęło")

    traits.note_granted(ala, "bait")                                          # (outside: nothing)
    assert await traits.lines_for_drop(ala) == []
    with traits.rewards(game.scene(ala), [ala, ola]) as shared:
        traits.note_granted(ala, "bait")
        traits.note_granted(ola, "feather")
        traits.note_granted(ela, "bait")                                      # (not a participant)
        assert shared.safe_items(ala) == ["bait"] and shared.safe_items(ola) == []
        assert await traits.lines_for_drop(ala) == []                         # (not the last one)
        assert await traits.lines_for_drop(ola) == ["🦝 coś zniknęło"]       # (the last: settled before his embed)
        assert await traits.settle_shared_loot(shared) == []                  # (once)
    assert seen == [{ala.id: ["bait"], ola.id: ["feather"]}]
    with traits.rewards(game.scene(ala), [ala]) as alone:
        assert await traits.settle_shared_loot(alone) == []                   # (one player: no shared reward)
    assert len(seen) == 1


async def test_each_fighter_s_lines_go_into_his_drop_embed(game_db, hooks, monkeypatch):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    core.register_after()(lambda fight, outcome: [outcome.lines[player_id].append(f"linia {player_id}")
                                                  for player_id in outcome.lines])
    core.register_shared_loot()(lambda shared: shared.lines.append("🎁 wspólna"))
    fight = await traits.fight_start(game.scene(ala), [ala, ola], {}, kind=traits.KIND_GROUP)
    await fight.finish(True)

    monkeypatch.setattr(boss, "_loot_table", lambda rarity: [])
    monkeypatch.setattr(daily, "_loot_table", lambda rarity: [])
    with traits.rewards(game.scene(ala), [ala, ola], fight):
        await boss.rand_loot(game.scene(ala), 0, ala, 0)
        await daily.rand_loot(game.scene(ala), 0, ola, 0)
    first, second = [message.embeds[0].description for message in game.channel.messages if message.embeds][-2:]
    assert first.endswith(f"linia {ala.id}") and "wspólna" not in first
    assert second.endswith(f"linia {ola.id}\n🎁 wspólna")


def test_the_safe_items():
    assert traits.SAFE_ITEMS == {"potion_slow", "potion_crit", "potion_block", "potion_replace", "rest_kit",
                                 "bait", "revive_scroll", "rope", "tower_key"}


async def test_once_a_game_day(game):
    assert core.use_daily(game.bot, "gadula", 1) and not core.use_daily(game.bot, "gadula", 1)
    assert core.use_daily(game.bot, "gadula", 2)
    assert core.use_daily(game.bot, "atencjusz", 1, per_day=2) and core.use_daily(game.bot, "atencjusz", 1, per_day=2)
    assert not core.use_daily(game.bot, "atencjusz", 1, per_day=2) and core.daily_count(game.bot, "atencjusz", 1) == 2


# -- every typed fight calls the core -------------------------------------------------------------

@pytest.fixture
def stop_at_the_countdown(monkeypatch):
    async def stop(*args, **kwargs):
        raise Stop

    async def skills(bot, player_id):
        return dict(PET)

    monkeypatch.setattr(boss.items, "reserve_dust", stop)
    monkeypatch.setattr(challenge, "countdown", stop)
    monkeypatch.setattr(boss, "_pet_skills", skills)
    monkeypatch.setattr(daily, "pet_skills", skills)


@pytest.mark.parametrize(("fight", "kind"), [("hunt", "hunt"), ("single", "boss"), ("group", "group"),
                                             ("tower", "tower")])
async def test_every_fight_applies_the_traits(game_db, monkeypatch, stop_at_the_countdown, hooks, fight, kind):
    game = game_db
    ala = game.add_member("Ala")
    await with_pet(game.bot.db, ala.id, 5, "szperacz")
    seen = []

    @core.register_before(core.ORDER_FACTOR + 1)
    def look(trait_fight, pets_):
        seen.append((trait_fight.kind, trait_fight.traits, dict(pets_[ala.id])))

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
    assert len(seen) == 1
    assert seen[0][0] == kind and seen[0][1] == {ala.id: "szperacz"}
    assert seen[0][2]["DROP_PERC"] == 15 and seen[0][2]["SLOW_PERC"] == 14    # (Szperacz: +10 drop, -6 slow)


# -- the static traits in a fight ---------------------------------------------------------------------

async def test_podroznik_slows_less(game_db):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "podroznik")
    traits.add_note(game_db.bot, ala.id, "atencjusz", 10, "pobawił się")
    one, _fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert one["SLOW_PERC"] == pytest.approx(24)                             # ((20 + 10) × 0.8, after the notes)
    negative, _fight = await traits.fight_start_one(game_db.scene(ala), ala, {**PET, "SLOW_PERC": -5},
                                                    kind=traits.KIND_HUNT)
    assert negative["SLOW_PERC"] == -5                                        # (only a positive slow shrinks)


async def test_alchemik_potions_give_less_and_one_may_stay(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "alchemik")
    game_db.bot.store.runtime_set(potions._KEY, {str(ala.id): {"potion_slow": 0, "potion_crit": 0}})
    pet, poured = potions.pour_one(game_db.bot, ala.id, dict(PET))
    assert pet["SLOW_PERC"] == 30 and pet["CRIT_PERC"] == 10
    rolls = iter([0.1, 0.5])                                                  # (the slow potion stays, the crit not)
    monkeypatch.setattr(core.RNG, "random", lambda: next(rolls))
    one, fight = await traits.fight_start_one(game_db.scene(ala), ala, pet, kind=traits.KIND_HUNT, poured=poured)
    assert one["SLOW_PERC"] == 27 and one["CRIT_PERC"] == 7
    assert [kind.item for kind in potions.waiting(game_db.bot, ala.id)] == ["potion_slow"]
    # (the player is not the Alchemik - his companion is: review R2)
    kept = static.MSG_ALCHEMIST_KEPT.format(who="Ala", names=potions.BY_ITEM["potion_slow"].short)
    assert kept.startswith("⚗️ **Ala**: towarzysz-alchemik coś pomieszał - mikstura (")
    assert game_db.channel.contains(kept) and not game_db.channel.contains("Alchemik **Ala**") and fight.felt


async def test_alchemik_in_a_test_fight_keeps_nothing(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "alchemik")
    monkeypatch.setattr(core.RNG, "random", lambda: 0.0)
    poured = {ala.id: [potions.KINDS[0]]}
    one, _fight = await traits.fight_start_one(game_db.scene(ala), ala, {**PET, "SLOW_PERC": 30},
                                               kind=traits.KIND_DEITY, poured=poured, consume=False)
    assert one["SLOW_PERC"] == 27 and potions.waiting(game_db.bot, ala.id) == []


async def test_a_trait_in_the_stable_does_nothing(game_db):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 0, pet_id_alt1=10)
    await add_pet(db, 10, pet_lvl=2, trait="szperacz")
    one, fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert one == PET and fight.traits == {} and not fight.felt


# -- the missions (the sent pet's own row) -------------------------------------------------------------

def _offer(tier: int = 1) -> dict:
    tier_config = missions.load_config().tier(tier)
    return {"needs": [["CRIT_PERC", 1]], "base": tier_config.base, "talent": tier_config.talent,
            "span": tier_config.span, "min": tier_config.min, "max": tier_config.max}


def _row(**columns) -> dict:
    return {"pet_skills": 3, "crit_perc": 0, "replace_perc": 0, "def_perc": 0, "drop_perc": 0, "lowhp_perc": 0,
            "slow_perc": 0, "detection": False, **columns}


def test_podroznik_and_hazardzista_change_the_mission_chance():
    offer = _offer(1)
    plain = missions.chance_of(offer, _row())
    assert plain == 20
    assert missions.chance_of(offer, _row(trait="podroznik")) == 30
    assert missions.chance_of(offer, _row(trait="hazardzista")) == 12
    assert missions.chance_of(offer, _row(trait="neutralny")) == plain
    assert missions.chance_of(offer, _row(trait="hazardzista", mission_perc=10)) == 22
    best = _offer(0)
    assert missions.chance_of(best, _row(pet_skills=9, crit_perc=99, trait="podroznik")) == missions.MAX_CHANCE
    worst = {**_offer(2), "min": 3, "max": 3}
    assert missions.chance_of(worst, _row(trait="hazardzista")) == 0


def test_the_traits_of_the_outcome():
    assert static.great_factor(_row(trait="hazardzista")) == 2 and static.great_factor(_row()) == 1
    assert static.mission_scroll_factor(_row(trait="sknera")) == Fraction(4, 5)
    assert static.mission_scroll_factor(_row(trait="hojny")) == 1
    cfg = missions.load_config()
    offer = missions._offer(cfg, cfg.missions[0], 0)

    class Roll:
        def __init__(self, value):
            self.value = value

        def randrange(self, stop):
            return self.value if stop == 100 else 0

        def random(self):
            return 0.0

    old = missions.random
    try:
        chance = 60
        edge = chance // cfg.great_divisor                                    # (6: the first roll that is no great)
        missions.random = Roll(edge)
        assert missions.roll_outcome(cfg, offer, chance)["result"] == missions.SUCCESS
        assert missions.roll_outcome(cfg, offer, chance, great_factor=Fraction(2))["result"] == missions.GREAT
        missions.random = Roll(2 * edge)
        assert missions.roll_outcome(cfg, offer, chance, great_factor=Fraction(2))["result"] == missions.SUCCESS
    finally:
        missions.random = old


def test_a_sknera_s_mission_pays_fewer_scrolls():
    cfg = missions.load_config()
    tier = cfg.tier(2)
    offer = next(missions._offer(cfg, mission, 0) for mission in cfg.missions if mission.tier == 2)
    expected = tier.success["scrolls"] * Fraction(str(offer["mult"]))
    random.seed(3)
    plain = missions.draw_rewards(cfg, offer)
    random.seed(3)
    stingy = missions.draw_rewards(cfg, offer, scroll_factor=Fraction(4, 5))
    scrolls = lambda rewards: sum(item.get("n", 0) for item in rewards if item["kind"] == "scrolls")  # noqa: E731
    assert expected > 0 and scrolls(stingy) <= scrolls(plain)
    random.seed(3)
    assert missions.draw_rewards(cfg, offer, scroll_factor=Fraction(1)) == plain   # (1: the same draws)


# -- the merchant (Sknera) -----------------------------------------------------------------------------

@pytest.mark.parametrize(("price", "paid"), [(0, 0), (1, 1), (4, 4), (5, 4), (9, 8), (10, 9), (20, 18), (35, 32)])
def test_the_sknera_s_price(price, paid):
    assert static.stingy_price(price) == paid


async def test_the_merchant_charges_a_sknera_less(game_db):
    db = game_db.bot.db
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(db, ala.id, 5, "sknera")
    await with_pet(db, ola.id, 6, "hojny")
    assert await traits.merchant_price(game_db.bot, ala, 20) == 18
    assert await traits.merchant_price(game_db.bot, ola, 20) == 20
    offer = merchant.Offer(merchant.WARES[next(iter(merchant.WARES))], "Sakwa", 20, {})
    line = merchant.bought_line(ala, offer, merchant.Purchase(True, "Gotowe.", price=18))
    assert "za ~~20 zwojów~~ 18 zwojów!" in line and "Sknera utargował 2 zwoje" in line
    plain = merchant.bought_line(ola, offer, merchant.Purchase(True, "Gotowe."))
    assert "~~" not in plain and "Sknera" not in plain


async def test_a_sknera_pays_the_lower_price(game_db, monkeypatch):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await with_pet(db, ala.id, 5, "sknera")
    await db.execute("UPDATE PETOWNER SET REROLL_SCROLL = 20 WHERE PLAYER_ID = $1", ala.id)

    async def check(bot, player_id, offer):
        return None

    async def hand(scene, offer):
        return True, "Gotowe."

    ware = merchant.Ware(**{**merchant.WARES[next(iter(merchant.WARES))].__dict__, "check": check, "hand": hand}) \
        if hasattr(merchant.Ware, "__dataclass_fields__") else None
    if ware is None:
        pytest.skip("Ware is not a dataclass")
    purchase = await merchant.buy(game_db.scene(ala), merchant.Offer(ware, "Coś", 10, {}))
    assert purchase.sold and purchase.price == 9
    assert (await db.fetchval("SELECT REROLL_SCROLL FROM PETOWNER WHERE PLAYER_ID = $1", ala.id)) == 11


# -- !DajCeche, !towarzysz @gracz, the lobby ---------------------------------------------------------------

def administrator(game, name: str = "Alter"):
    member = game.add_member(name)
    member.guild_permissions = discord.Permissions(administrator=True)
    return member


async def with_cog(game):
    """The pets' cog loaded, every channel a text channel (as in test_pet_effects)."""
    from altermmo.core import guards

    await game.bot.load_extension("altermmo.cogs.pets")
    for channel in game.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
        channel.permissions_for = lambda member: member.guild_permissions
    guards._last_notice.clear()


async def test_dajceche_sets_and_clears_the_trait(game_db):
    await with_cog(game_db)
    admin, ala = administrator(game_db), game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, level=2)
    await run(game_db, admin, f"!DajCeche <@{ala.id}> Kleptoman")
    assert (await pet_row(game_db.bot.db, 5))["trait"] == "kleptoman"
    assert game_db.channel.contains("ma teraz charakter **Kleptoman**")
    await run(game_db, admin, f"!DajCeche {ala.id} neutralny")
    assert (await pet_row(game_db.bot.db, 5))["trait"] == traits.NEUTRAL
    await run(game_db, admin, f"!DajCeche {ala.id} brak")
    assert (await pet_row(game_db.bot.db, 5))["trait"] == ""
    await run(game_db, admin, f"!DajCeche {ala.id} smok")
    assert game_db.channel.contains("Nie ma cechy **smok**")
    await run(game_db, admin, "!DajCeche")
    assert game_db.channel.contains("Podaj gracza i cechę")


async def test_dajceche_is_for_administrators_and_not_for_eggs(game_db):
    await with_cog(game_db)
    admin, ala = administrator(game_db), game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, level=0)
    await run(game_db, ala, f"!DajCeche {ala.id} kleptoman")
    assert (await pet_row(game_db.bot.db, 5))["trait"] == ""
    await run(game_db, admin, f"!DajCeche {ala.id} kleptoman")
    assert (await pet_row(game_db.bot.db, 5))["trait"] == "" and game_db.channel.contains("to jeszcze jajko")


async def test_another_player_sees_the_trait(game_db):
    await with_cog(game_db)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "gadula", level=2)
    await run(game_db, ola, f"!towarzysz <@{ala.id}>")
    shown = game_db.channel.messages[-1]
    assert "🎭 Charakter: **Gaduła**" in shown.embeds[0].description and not shown.button_labels


def test_the_lobby_roster_names_the_trait():
    assert boss._trait_tag("kleptoman") == " - 🦝 Kleptoman" and boss._trait_tag("") == ""
    assert boss._trait_tag(traits.NEUTRAL) == ""


# -- review fixes (2026-12-04) -------------------------------------------------------------------------

def test_the_descriptions_sign_once_and_speak_of_the_owner():
    """Review R6: "zignorujesz - -10%" and "Twojej sakwy" when somebody else looks (!towarzysz @gracz)."""
    for trait_id in traits.ALL_TRAITS:
        text = traits.describe(trait_id)
        assert "- -" not in text and "--" not in text and "+-" not in text and "++" not in text, text
        assert "{" not in text, text
        lowered = text.lower()
        assert not any(word in lowered for word in ("ciebie", "twoj", "twoje", "tobie", "pobawisz",
                                                    "zignorujesz")), text
        # Owner, 2026-12-04: no numbers in the descriptions - those are the missions' tips ("Zebranie informacji").
        assert not re.search(r"\d", text), text
    assert "z sakwy właściciela" in traits.describe("miksturoholik")
    assert "częściej trafiają do jego właściciela" in traits.describe("prowodyr")


def test_the_daily_counter_is_stored_as_its_comment_says(game):
    """Review R9: ``{"<name>": {"<player id>": {"day": "<game day ISO>", "count": n}}}``."""
    from altermmo.features import bond

    assert core.use_daily(game.bot, "gadula", 7)
    assert game.bot.store.runtime_get(core._DAILY_KEY) == {
        "gadula": {"7": {"day": bond.game_day().isoformat(), "count": 1}}}
    assert core.unuse_daily(game.bot, "gadula", 7) and core.daily_count(game.bot, "gadula", 7) == 0
    assert not core.unuse_daily(game.bot, "gadula", 7)


def test_the_trait_column_note_speaks_proper_polish():
    """Review R17."""
    assert "wykluci towarzysze nie dostają cechy" in bot_module.MSG_TRAIT_COLUMNS_FAILED
    assert "wyklute towarzysze" not in bot_module.MSG_TRAIT_COLUMNS_FAILED


async def test_a_pet_bound_note_waits_for_its_own_pet(game_db):
    """The owner's rule: the Pamiętliwy's / Atencjusz's note works only with the pet that left it at his side."""
    bot, db = game_db.bot, game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 6, pet_id_alt1=5)
    await add_pet(db, 5, pet_lvl=2, trait="pamietliwy")
    await add_pet(db, 6, pet_lvl=2, trait="")
    traits.add_note(bot, ala.id, "pamietliwy", 10, "pamięta", pet_id=5)
    traits.add_note(bot, ala.id, "gracza", 3, "gracza")                      # (no pet: any companion)
    assert core.note_pet(traits.notes_of(bot, ala.id)["pamietliwy"]) == 5
    assert core.note_pet(traits.notes_of(bot, ala.id)["gracza"]) == 0
    stats, fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert stats["SLOW_PERC"] == 23 and list(fight.notes[ala.id]) == ["gracza"]
    assert list(traits.notes_of(bot, ala.id)) == ["pamietliwy"]              # (another pet at his side: waits)
    # Nobody at his side: it waits too; a given-back attempt changes nothing about it.
    await db.execute("UPDATE PETOWNER SET PET_ID = 0 WHERE PLAYER_ID = $1", ala.id)
    with traits.tracking():
        stats, fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
        assert stats["SLOW_PERC"] == 20 and fight.notes == {}
        assert traits.restore_tracked(bot) == []
    assert list(traits.notes_of(bot, ala.id)) == ["pamietliwy"]
    # A test fight with its pet shows it and keeps it; then the real fight takes it, once.
    await db.execute("UPDATE PETOWNER SET PET_ID = 5, PET_ID_ALT1 = 6 WHERE PLAYER_ID = $1", ala.id)
    stats, _fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_DEITY,
                                                 consume=False)
    assert stats["SLOW_PERC"] == 30 and list(traits.notes_of(bot, ala.id)) == ["pamietliwy"]
    with traits.tracking():
        stats, _fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
        assert stats["SLOW_PERC"] == 30 and traits.notes_of(bot, ala.id) == {}
        assert traits.restore_tracked(bot) == [ala.id]                       # (given back with the attempt)
    assert core.note_pet(traits.notes_of(bot, ala.id)["pamietliwy"]) == 5
    stats, _fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert stats["SLOW_PERC"] == 30 and traits.notes_of(bot, ala.id) == {}


async def test_a_given_back_hunt_and_tower_run_give_the_rested_len_back(game_db, monkeypatch):
    """Review R0: the "wypoczęty" was taken by a hunt / tower run that was given back - and lost."""
    game = game_db
    ala = game.add_member("Ala")
    await with_pet(game.bot.db, ala.id, 5, "len", level=2)
    game.bot.store.runtime_set(core._REST_KEY, {"5": {"until": 1.0, "player": ala.id}})    # (ended)
    seen: list[dict[int, int]] = []

    async def mob_image(scene, rarity, note=None):
        return False, None

    async def broken_hunt(scene, rarity, is_player_boss, boss_player, progress=None):
        fight = await traits.fight_start(scene, [ala], {ala.id: dict(PET)}, kind=traits.KIND_HUNT)
        seen.append(dict(fight.rest_ended))
        assert core.rest_marker(game.bot, 5) is None                          # (taken for this fight)
        return None

    monkeypatch.setattr(daily, "send_mob_image", mob_image)
    monkeypatch.setattr(daily, "hunt_mobs", broken_hunt)
    assert await daily.daily_hunt(game.scene(ala)) is None
    assert seen == [{ala.id: 5}] and core.rest_marker(game.bot, 5) is not None
    stats, fight = await traits.fight_start_one(game.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert fight.rest_ended == {ala.id: 5} and stats["SLOW_PERC"] == 30       # (the next fight has it)
    # The same for a tower run given back before its first rewarded floor.
    game.bot.store.runtime_set(core._REST_KEY, {"5": {"until": 1.0, "player": ala.id}})

    async def no_image(scene, level):
        return None

    async def broken_floor(scene, level, player, progress=None):
        fight = await traits.fight_start(scene, [ala], {ala.id: dict(PET)}, kind=traits.KIND_TOWER)
        seen.append(dict(fight.rest_ended))
        return None

    monkeypatch.setattr(tower, "tower_image", no_image)
    monkeypatch.setattr(tower, "tower_fight", broken_floor)
    assert await tower.explore_tower(game.scene(ala)) == 0
    assert seen[-1] == {ala.id: 5}
    _stats, fight = await traits.fight_start_one(game.scene(ala), ala, dict(PET), kind=traits.KIND_TOWER)
    assert fight.rest_ended == {ala.id: 5}


async def test_an_ended_sleep_of_a_pet_that_is_no_len_is_taken_without_a_word(game_db):
    """Review R14: a reused PET_ID must not hand a new pet an unearned "wypoczęty"."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "szperacz")
    bot.store.runtime_set(core._REST_KEY, {"5": {"until": 1.0, "player": ala.id}})
    stats, fight = await traits.fight_start_one(game_db.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert fight.rest_ended == {} and core.rest_marker(bot, 5) is None and stats["SLOW_PERC"] == 14


async def test_a_sacrifice_forgets_the_len_s_sleep(game_db, monkeypatch):
    """Review R14: the marker of a sacrificed Leń goes with its row (its id may be the next egg's)."""
    from test_pets import confirms

    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "len", level=2)
    assert await traits.start_rest(bot, ala, 5, 24)
    assert core.rest_marker(bot, 5) is not None

    async def no_modifier(scene, msg=True, sacrefice=False):
        return "points_boost"

    monkeypatch.setattr(pets.modifiers, "random_modifiers", no_modifier)
    confirms(game_db, ala)
    assert await pets.discard_pet(game_db.scene(ala)) is True
    assert core.rest_marker(bot, 5) is None
    core.forget_rest(bot, 5)                                                  # (nothing left: no harm)


async def test_another_player_without_a_pet_is_named_not_pinged(game_db, monkeypatch):
    """Review R3: "!towarzysz @gracz" on a player without a pet pinged him with "Niestety jesteś sam"."""
    await with_cog(game_db)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await add_owner(game_db.bot.db, ala.id, 0)
    sent = []
    send = game_db.channel.send

    async def recording(*args, **kwargs):
        sent.append(kwargs.get("allowed_mentions"))
        return await send(*args, **kwargs)

    monkeypatch.setattr(game_db.channel, "send", recording)
    await run(game_db, ola, f"!towarzysz <@{ala.id}>")
    assert game_db.channel.messages[-1].content == "**Ala** nie ma teraz przy sobie towarzysza."
    assert sent[-1] is not None and sent[-1].users is False and sent[-1].everyone is False
    zosia = game_db.add_member("Zosia")                                      # (no PETOWNER row at all)
    await run(game_db, ola, f"!towarzysz <@{zosia.id}>")
    assert game_db.channel.messages[-1].content == "**Zosia** nie ma teraz przy sobie towarzysza."
    # His own !towarzysz keeps its words.
    await run(game_db, ala, "!towarzysz")
    assert game_db.channel.messages[-1].content.startswith(f"Niestety jesteś sam jak palec na tym świecie <@{ala.id}>")


def test_a_closing_message_is_kept_within_discord_s_limit():
    """Review R11: the traits' lines of every fighter end the loss message - whole lines, at most 2000."""
    short = "Przegrana!\nlinia"
    assert core.fit(short) == short
    long = "Przegrana!" + "".join(f"\n🐘 **Słoń {number}** zapamięta tę porażkę." for number in range(200))
    cut = core.fit(long)
    assert len(cut) <= 2000 and long.startswith(cut) and long[len(cut)] == "\n"
    assert core.fit("x" * 2500) == "x" * 2000


async def test_a_lost_hunt_s_message_fits_and_pings_no_everyone(game, monkeypatch):
    """Review R11: ``daily.say_lost`` - within 2000 characters, no @everyone / role pings."""
    sent = []
    send = game.channel.send

    async def recording(*args, **kwargs):
        sent.append(kwargs.get("allowed_mentions"))
        return await send(*args, **kwargs)

    monkeypatch.setattr(game.channel, "send", recording)
    await daily.say_lost(game.scene(), "Przegrana!" + "\n🗣️ **@everyone** gada i gada" * 200)
    text = game.channel.messages[-1].content
    assert len(text) <= 2000 and text.startswith("Przegrana!")
    assert sent[-1] is not None and sent[-1].everyone is False and sent[-1].roles is False


async def test_a_sleeping_len_sleeps_in_the_refusals(game_db):
    """Review R16: the missions and the training called a sleeping Leń "ranny"."""
    from altermmo.core import ui

    from fakes import FakeInteraction

    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "len", level=2)
    assert await traits.start_rest(bot, ala, 5, 24)
    assert await missions.show_board(game_db.scene(ala)) is False
    until = await shrineperks.injured_of(bot, ala.id)
    assert game_db.channel.messages[-1].content == (
        f"Twój towarzysz śpi, <@{ala.id}> - wraca do walki {ui.when(until)} i dopiero wtedy wyruszy na zlecenie "
        "<:AlterSpi:1587514113863716944>")
    from altermmo.features import training

    sign_up = type("SignUp", (), {"_clicked": set(), "scene": game_db.scene()})()
    answer = await training._TrainingSignUp._allow(sign_up, FakeInteraction(bot, ala), "join")
    assert answer == training.MSG_TRAINING_ASLEEP.format(when=ui.when(await shrineperks.injured_until(bot, 5)))
    assert answer.startswith("Twój towarzysz śpi - wraca do walki <t:") and "ranny" not in answer


# -- the screenshots' review (2026-12-04) ------------------------------------------------------------


async def test_another_player_s_pet_is_shown_as_his_not_yours(game_db):
    """"Oto Twój towarzysz" was the opening also when somebody else looked (!towarzysz @gracz)."""
    await with_cog(game_db)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "kleptoman")
    await run(game_db, ola, f"!towarzysz <@{ala.id}>")
    shown = game_db.channel.messages[-1].embeds[0].description
    assert shown.startswith(pets.MSG_VIEWER_PET.format(player_id=ala.id)) and "Twój" not in shown.split("\n")[0]
    await run(game_db, ala, "!towarzysz")                                     # (his own window keeps its words)
    assert game_db.channel.messages[-1].embeds[0].description.startswith(f"Oto Twój towarzysz, <@{ala.id}>.")


async def test_an_alchemik_s_owner_is_told_the_weaker_bonus_when_drinking(game_db):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "alchemik")
    await with_pet(game_db.bot.db, ola.id, 6, "")
    for member in (ala, ola):
        await items.grant(game_db.bot, member.id, "potion_slow")
        assert await potions.drink(game_db.scene(member), "spowolnienia") is True
    texts = [m.content for m in game_db.channel.messages]
    assert any(f"<@{ala.id}> wypija" in t and "(+7%)" in t for t in texts)
    assert any(f"<@{ola.id}> wypija" in t and "(+10%)" in t for t in texts)


def test_the_hatching_note_goes_on_in_lower_case():
    text = core.hatched_note("gadula")
    assert " - po walce" in text.lower() and " - Po " not in text


def test_every_trait_has_its_numbers_in_the_missions_tips():
    """Owner, 2026-12-04: the descriptions name no numbers - the "Zebranie informacji" tips do."""
    from altermmo.features import missionspecials

    tips = {tip.id: tip.text for tip in missionspecials.load_tips()}
    assert "cecha-charakter" in tips
    for trait_id in traits.TRAITS:
        assert f"cecha-{trait_id}" in tips, trait_id
    assert "+10 punktów" in tips["cecha-podroznik"] and "0,8" in tips["cecha-podroznik"]
    assert "30 sekund" in tips["cecha-narwany"] and "5 s" in tips["cecha-narwany"]
    assert "Przy treningu" in tips["cecha-kleptoman"]
