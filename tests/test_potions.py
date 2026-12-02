"""The potions (features/potions.py) and the Zestaw do odpoczynku (features/restkit.py) - owner, 2026-12-02: "Dodaj
do dropa nowy przedmiot, zestaw do odpoczynku, który pozwala od razu zapolować jeszcze raz [...] nowe przedmioty
w postaci mikstur, które działają na następną stoczoną walkę"."""

from __future__ import annotations

import json

import pytest

from altermmo.core import challenge, timing
from altermmo.features import boss, daily, itembuttons, items, potions, restkit, tower
from altermmo.settings import CONFIG_DIR

from test_merchant import make_owner

PET = {"CRIT_PERC": 5, "REPLACE_PERC": 0, "DEF_PERC": 2, "DROP_PERC": 0, "LOWHP_PERC": 0, "SLOW_PERC": 10}


class Stop(Exception):
    """Ends a fight right after the potions were poured."""


async def holder(game, name="Ala", **counts):
    member = game.add_member(name)
    await make_owner(game.bot.db, member.id)
    for key, number in counts.items():
        await items.grant(game.bot, member.id, key, number)
    return member


# -- the items ----------------------------------------------------------------------------------------

def test_the_new_items_drop_everywhere_and_have_buttons():
    assert [(items.BY_KEY[key].loot_id, items.BY_KEY[key].name) for key in (items.REST_KIT, *items.POTIONS)] == [
        (41, "Zestaw do odpoczynku"), (42, "Mikstura spowolnienia"), (43, "Mikstura krytyka"),
        (44, "Mikstura bloku"), (45, "Mikstura zastąpienia ataku")]
    for name, tables in (("lootConfig.json", 5), ("mobLootConfig.json", 3)):
        config = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
        for loot_id in (41, 42, 43, 44, 45):
            rows = [row for table in config.values() for row in table if row["id"] == loot_id]
            assert len(rows) == tables and all(row["weight"] > 0 and "sources" not in row for row in rows)
    held = {action.held for action in itembuttons.ACTIONS}
    assert {(key,) for key in (items.REST_KIT, *items.POTIONS)} <= held
    assert [kind.stat for kind in potions.KINDS] == ["SLOW_PERC", "CRIT_PERC", "DEF_PERC", "REPLACE_PERC"]
    assert potions.BONUS == 10 and all("10%" in items.BY_KEY[key].hint for key in items.POTIONS)


@pytest.mark.parametrize("typed, item", [
    ("krytyk", items.POTION_CRIT), ("KRYT", items.POTION_CRIT), ("spowolnienie", items.POTION_SLOW),
    ("blok", items.POTION_BLOCK), ("zastąpienie", items.POTION_REPLACE), ("Mikstura bloku", items.POTION_BLOCK),
    ("potion_replace", items.POTION_REPLACE)])
def test_the_kind_is_named_in_many_ways(typed, item):
    assert potions.kind_of(typed).item == item


def test_an_unknown_kind_is_none():
    assert potions.kind_of("") is None and potions.kind_of("piwo") is None


# -- drinking -----------------------------------------------------------------------------------------

async def test_a_potion_waits_for_the_next_fight_and_kinds_add_up(game_db):
    game = game_db
    ala = await holder(game, potion_crit=2, potion_block=1)
    assert await potions.drink(game.scene(ala, "!mikstura krytyk"), "krytyk") is True
    assert await items.count(game.bot, ala.id, items.POTION_CRIT) == 1
    assert game.channel.contains("🧪") and game.channel.contains("**Mikstura krytyka**")
    # The same kind again: refused, nothing taken; another kind: fine.
    assert await potions.drink(game.scene(ala), "krytyk") is False
    assert await items.count(game.bot, ala.id, items.POTION_CRIT) == 1
    assert await potions.drink(game.scene(ala), "blok") is True
    assert [kind.item for kind in potions.waiting(game.bot, ala.id)] == [items.POTION_CRIT, items.POTION_BLOCK]
    # Without one, or without saying which.
    assert await potions.drink(game.scene(ala), "spowolnienie") is False
    assert game.channel.contains(potions.MSG_NONE.format(player_id=ala.id, name="Mikstura spowolnienia"))
    assert await potions.drink(game.scene(ala), "") is False
    assert game.channel.contains(potions.MSG_WHICH.format(player_id=ala.id))


def test_pour_strengthens_only_the_drinker_once(game):
    bot = game.bot
    bot.store.runtime_set(potions._KEY, {"1": {items.POTION_CRIT: 0, items.POTION_SLOW: 0}})
    shared = dict(PET)
    pets = {1: shared, 2: dict(PET)}
    poured = potions.pour(bot, pets)
    assert [kind.item for kind in poured[1]] == [items.POTION_SLOW, items.POTION_CRIT] and 2 not in poured
    assert (pets[1]["CRIT_PERC"], pets[1]["SLOW_PERC"], pets[1]["DEF_PERC"]) == (15, 20, 2)
    assert pets[2] == PET and shared == PET                                  # (copies: nothing shared changes)
    assert potions.waiting(bot, 1) == [] and potions.pour(bot, {1: dict(PET)}) == {}
    # A deity's test fight only shows them: they stay for the real one.
    bot.store.runtime_set(potions._KEY, {"3": {items.POTION_REPLACE: 0}})
    pet, poured = potions.pour_one(bot, 3, dict(PET), consume=False)
    assert pet["REPLACE_PERC"] == 10 and poured and potions.waiting(bot, 3)


@pytest.fixture
def stop_at_the_countdown(monkeypatch):
    async def stop(*args, **kwargs):
        raise Stop

    async def skills(bot, player_id):
        return dict(PET)

    monkeypatch.setattr(items, "reserve_dust", stop)        # (the boss fights and the hunt: right after the potions)
    monkeypatch.setattr(challenge, "countdown", stop)       # (the tower)
    monkeypatch.setattr(boss, "_pet_skills", skills)
    monkeypatch.setattr(daily, "pet_skills", skills)


@pytest.mark.parametrize("fight", ["hunt", "single", "group", "tower"])
async def test_every_fight_with_a_monster_takes_the_potions(game_db, monkeypatch, stop_at_the_countdown, fight):
    game = game_db
    ala = game.add_member("Ala")
    game.bot.store.runtime_set(potions._KEY, {str(ala.id): {items.POTION_CRIT: 0, items.POTION_REPLACE: 0}})
    poured = []
    real = potions.pour

    def recording(bot, pets, **kwargs):
        result = real(bot, pets, **kwargs)
        poured.append({key: (pet["CRIT_PERC"], pet["REPLACE_PERC"]) for key, pet in pets.items()})
        return result

    monkeypatch.setattr(potions, "pour", recording)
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
    assert poured == [{ala.id: (15, 10)}]
    assert potions.waiting(game.bot, ala.id) == []
    assert game.channel.contains(potions.MSG_FELT.format(who=f"**{ala.name}** (krytyk, zastąpienie ataku)"))


# -- the rest kit ----------------------------------------------------------------------------------------

async def test_the_rest_kit_lets_a_hunter_hunt_again(game_db):
    game = game_db
    ala = await holder(game, rest_kit=1)
    daily.save_daily_to_file(game.bot, ala.id)
    assert await restkit.use_rest_kit(game.scene(ala, "!odpoczynek")) is True
    assert not daily.load_daily_from_file(game.bot, ala.id)
    assert await items.count(game.bot, ala.id, items.REST_KIT) == 0
    assert game.channel.contains(restkit.MSG_USED.format(player_id=ala.id))


async def test_a_rested_hunter_keeps_his_kit(game_db):
    game = game_db
    ala = await holder(game, rest_kit=1)
    assert await restkit.use_rest_kit(game.scene(ala)) is False
    assert await items.count(game.bot, ala.id, items.REST_KIT) == 1
    assert game.channel.contains(restkit.MSG_RESTED.format(player_id=ala.id))


async def test_without_a_kit_nothing_changes(game_db):
    game = game_db
    ola = await holder(game, "Ola")
    daily.save_daily_to_file(game.bot, ola.id)
    assert await restkit.use_rest_kit(game.scene(ola)) is False
    assert daily.load_daily_from_file(game.bot, ola.id)
    assert game.channel.contains(restkit.MSG_NONE.format(player_id=ola.id))


async def test_the_kit_goes_back_when_the_list_cannot_be_changed(game_db, monkeypatch):
    game = game_db
    ala = await holder(game, rest_kit=1)
    daily.save_daily_to_file(game.bot, ala.id)

    async def broken(bot, ids):
        raise OSError("disk full")

    monkeypatch.setattr(daily, "remove_player_daily_file", broken)
    assert await restkit.use_rest_kit(game.scene(ala)) is False
    assert await items.count(game.bot, ala.id, items.REST_KIT) == 1
    assert game.channel.contains(restkit.MSG_FAILED.format(player_id=ala.id))


# -- the potions window (!mikstury) ------------------------------------------------------------------------

async def test_the_window_shows_only_the_potions_and_their_buttons(game_db):
    """Owner, 2026-12-02: "jak ktoś wpisze wykrzyknik mikstury [...] pojawiają się tylko mikstury do użycia"."""
    game = game_db
    ala = await holder(game, potion_crit=2, potion_block=1, bait=3, rest_kit=1)
    game.bot.store.runtime_set(potions._KEY, {str(ala.id): {items.POTION_SLOW: 0}})
    assert await potions.show_potions(game.scene(ala, "!mikstury")) is True
    message = game.channel.sent[-1]
    text = message.embeds[0].description
    assert "Mikstury krytyka" not in text and "**Mikstura krytyka**: 2" in text and "**Mikstura bloku**: 1" in text
    assert "Przynęt" not in text and "Zestaw" not in text and "spowolnienia**:" not in text
    assert potions.MSG_VIEW_WAITING.format(names="**spowolnienie**") in text
    labels = [child.item.label for child in message.view.children]
    assert labels == ["Mikstura krytyka", "Mikstura bloku"]


async def test_without_potions_the_window_says_where_they_come_from(game_db):
    game = game_db
    ola = await holder(game, "Ola", bait=1)
    assert await potions.show_potions(game.scene(ola)) is False
    assert game.channel.contains(potions.MSG_VIEW_EMPTY.format(player_id=ola.id))


async def test_the_commands_are_there(game_db):
    game = game_db
    await game.bot.load_extension("altermmo.cogs.items")
    for name in ("mikstury", "mikstura", "odpoczynek"):
        assert game.bot.get_command(name) is not None, name
    from altermmo.cogs import help as help_cog
    assert "!mikstury" in str(help_cog.__dict__)


# -- review 2026-12-02 -------------------------------------------------------------------------------------

async def test_a_double_click_takes_one_potion(game_db, monkeypatch):
    import asyncio

    game = game_db
    ala = await holder(game, potion_crit=2)
    real_take = items.take

    async def slow_take(*args, **kwargs):
        await asyncio.sleep(0.05)                                            # (the database's round trip)
        return await real_take(*args, **kwargs)

    monkeypatch.setattr(items, "take", slow_take)
    results = await asyncio.gather(potions.drink(game.scene(ala), "krytyk"), potions.drink(game.scene(ala), "krytyk"))
    assert sorted(results) == [False, True] and await items.count(game.bot, ala.id, items.POTION_CRIT) == 1


async def test_the_potions_come_back_with_a_given_back_hunt(game_db, monkeypatch):
    game = game_db
    ala = await holder(game)
    game.bot.store.runtime_set(potions._KEY, {str(ala.id): {items.POTION_CRIT: 0}})

    async def mob_image(scene, rarity, note=None):
        return False, None

    async def broken_hunt(scene, rarity, is_player_boss, boss_player, progress=None):
        potions.pour(game.bot, {ala.id: dict(PET)})                         # (the fight began: poured)
        assert potions.waiting(game.bot, ala.id) == []
        return None                                                          # (Discord's lag: the hunt does not count)

    monkeypatch.setattr(daily, "send_mob_image", mob_image)
    monkeypatch.setattr(daily, "hunt_mobs", broken_hunt)
    assert await daily.daily_hunt(game.scene(ala)) is None
    assert [kind.item for kind in potions.waiting(game.bot, ala.id)] == [items.POTION_CRIT]


async def test_a_double_use_of_the_rest_kit_takes_one(game_db, monkeypatch):
    import asyncio

    game = game_db
    ala = await holder(game, rest_kit=2)
    daily.save_daily_to_file(game.bot, ala.id)
    real_take = items.take

    async def slow_take(*args, **kwargs):
        await asyncio.sleep(0.05)
        return await real_take(*args, **kwargs)

    monkeypatch.setattr(items, "take", slow_take)
    results = await asyncio.gather(restkit.use_rest_kit(game.scene(ala)), restkit.use_rest_kit(game.scene(ala)))
    assert sorted(results) == [False, True] and await items.count(game.bot, ala.id, items.REST_KIT) == 1


async def test_the_rest_kit_waits_while_a_boss_blocks_the_hunts(game_db, monkeypatch):
    from altermmo.core.state import GameState

    game = game_db
    ala = await holder(game, rest_kit=1)
    daily.save_daily_to_file(game.bot, ala.id)
    monkeypatch.setattr(GameState, "boss_blocks_activities", property(lambda self: True))
    monkeypatch.setattr(game.bot, "debug", False)
    assert await restkit.use_rest_kit(game.scene(ala)) is False
    assert await items.count(game.bot, ala.id, items.REST_KIT) == 1 and daily.load_daily_from_file(game.bot, ala.id)
    assert game.channel.contains(restkit.MSG_BOSS.format(player_id=ala.id))


async def test_a_list_cleared_meanwhile_gives_the_kit_back(game_db, monkeypatch):
    game = game_db
    ala = await holder(game, rest_kit=1)
    daily.save_daily_to_file(game.bot, ala.id)

    async def nobody(bot, ids):
        return 0                                                             # (the night's reset came first)

    monkeypatch.setattr(daily, "remove_player_daily_file", nobody)
    assert await restkit.use_rest_kit(game.scene(ala)) is False
    assert await items.count(game.bot, ala.id, items.REST_KIT) == 1
