"""Charakter towarzysza - the traits of shared rewards (features/traits/loot.py): Kleptoman and Hojny.

Owner, 2026-12-04: when several players are rewarded at once, a Kleptoman may steal one SAFE item of another
participant's loot (20 %), and 30 % of his tries are a "wpadka" (he pays the victim with one of his own items of
that loot, or only gets a shameful line); a Hojny may give one of his safe items of that loot to a random
co-participant (20 %) and gets +10 drop in group fights.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from altermmo.features import daily, echoes, items, training, traits
from altermmo.features.traits import core, loot

from test_items import stored
from test_pets import add_owner, add_pet
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here

PET = {"CRIT_PERC": 0, "REPLACE_PERC": 0, "DEF_PERC": 0, "DROP_PERC": 5, "LOWHP_PERC": 0, "SLOW_PERC": 20}
BAIT_ROW = {"id": 19, "descr": "Przynęta", "weight": 100, "boost": False}


async def with_pet(db, player_id: int, pet_id: int, trait: str = "", *, level: int = 1) -> None:
    """A player with a hatched pet at his side (``trait`` stored as it is)."""
    await add_owner(db, player_id, pet_id)
    await add_pet(db, pet_id, pet_lvl=level, trait=trait)


async def give(db_bot, player, key: str, number: int = 1) -> None:
    await items.grant(db_bot, player.id, key, number)


async def count(game, player, key: str) -> int:
    return await stored(game.bot.db, player.id, key) or 0


class NoDice:
    """``core.RNG`` that must not be asked."""

    def random(self):  # pragma: no cover - must not be called
        raise AssertionError("a die was cast")

    def choice(self, seq):  # pragma: no cover
        raise AssertionError("a die was cast")


async def settle(game, players, granted: dict) -> tuple[list[str], core.SharedLoot]:
    """A shared reward of ``players`` (an event: the traits are read now) whose loot gave ``granted``."""
    with traits.rewards(game.scene(players[0]), players) as shared:
        for player, keys in granted.items():
            for key in keys:
                traits.note_granted(player, key)
        for player in players[:-1]:
            assert await traits.lines_for_drop(player) == []
        lines = await traits.lines_for_drop(players[-1])
    return lines, shared


# -- Kleptoman --------------------------------------------------------------------------------------

async def test_a_kleptoman_steals_one_safe_item_of_another_s_loot(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await with_pet(game.bot.db, ola.id, 6)
    await give(game.bot, ola, items.BAIT)
    lines, shared = await settle(game, [ala, ola], {ola: [items.BAIT, items.FEATHER]})
    assert lines == [loot.MSG_STOLEN.format(thief="Ala", victim="Ola", item="🪤 **Przynęta**")]
    assert await count(game, ola, items.BAIT) == 0 and await count(game, ala, items.BAIT) == 1
    assert shared.granted == {ola.id: [items.FEATHER], ala.id: [items.BAIT]}


async def test_a_kleptoman_never_takes_what_is_not_safe(game_db, pet_traits, monkeypatch):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await give(game.bot, ola, items.FEATHER)
    monkeypatch.setattr(core, "RNG", NoDice())                                # (no victim: no try, no die)
    lines, _shared = await settle(game, [ala, ola], {ola: [items.FEATHER, items.DUST, items.SUMMON_SCROLL]})
    assert lines == [] and await count(game, ola, items.FEATHER) == 1


async def test_the_kleptoman_s_wpadka_pays_the_victim(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 100})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await give(game.bot, ala, items.POTION_SLOW)
    await give(game.bot, ola, items.ROPE)
    lines, _shared = await settle(game, [ala, ola], {ala: [items.POTION_SLOW], ola: [items.ROPE]})
    assert lines == [loot.MSG_CAUGHT_PAID.format(thief="Ala", victim="Ola", item="🧪 **Mikstura spowolnienia**")]
    assert await count(game, ala, items.POTION_SLOW) == 0 and await count(game, ola, items.POTION_SLOW) == 1
    assert await count(game, ola, items.ROPE) == 1                            # (nothing stolen)


async def test_a_caught_kleptoman_with_nothing_only_feels_ashamed(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 100})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await give(game.bot, ala, items.BAIT)                                     # (his own, but not from this loot)
    await give(game.bot, ola, items.ROPE)
    lines, _shared = await settle(game, [ala, ola], {ola: [items.ROPE]})
    assert lines == [loot.MSG_CAUGHT_SHAME.format(thief="Ala", victim="Ola")]
    assert await count(game, ola, items.ROPE) == 1 and await count(game, ala, items.BAIT) == 1


async def test_a_kleptoman_s_luck_is_the_config_s(game_db, pet_traits, monkeypatch):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 0, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await give(game.bot, ola, items.BAIT)
    monkeypatch.setattr(core, "RNG", NoDice())                                # (0 %: no die at all)
    lines, _shared = await settle(game, [ala, ola], {ola: [items.BAIT]})
    assert lines == [] and await count(game, ola, items.BAIT) == 1


async def test_a_kleptoman_in_the_stable_steals_nothing(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await add_owner(game.bot.db, ala.id, 7, pet_id_alt1=5)                   # (the Kleptoman waits in the stable)
    await add_pet(game.bot.db, 5, pet_lvl=1, trait="kleptoman")
    await add_pet(game.bot.db, 7, pet_lvl=1)
    await give(game.bot, ola, items.BAIT)
    lines, _shared = await settle(game, [ala, ola], {ola: [items.BAIT]})
    assert lines == [] and await count(game, ola, items.BAIT) == 1


async def test_one_player_is_no_shared_reward(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala = game.add_member("Ala")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    with traits.rewards(game.scene(ala), [ala]):
        traits.note_granted(ala, items.BAIT)
        assert await traits.lines_for_drop(ala) == []


# -- Hojny ------------------------------------------------------------------------------------------

async def test_a_hojny_gives_one_of_his_items_away(game_db, pet_traits):
    game = game_db
    pet_traits(hojny={"give_chance_percent": 100})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "hojny")
    await give(game.bot, ala, items.REVIVE_SCROLL)
    lines, shared = await settle(game, [ala, ola], {ala: [items.REVIVE_SCROLL]})
    assert lines == [loot.MSG_GIVEN.format(giver="Ala", receiver="Ola", item="🕊️ **Zwój wskrzeszenia**")]
    assert await count(game, ala, items.REVIVE_SCROLL) == 0 and await count(game, ola, items.REVIVE_SCROLL) == 1
    assert shared.granted == {ala.id: [], ola.id: [items.REVIVE_SCROLL]}


async def test_a_hojny_with_nothing_safe_gives_nothing(game_db, pet_traits, monkeypatch):
    game = game_db
    pet_traits(hojny={"give_chance_percent": 100})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "hojny")
    await give(game.bot, ala, items.FEATHER)
    monkeypatch.setattr(core, "RNG", NoDice())
    lines, _shared = await settle(game, [ala, ola], {ala: [items.FEATHER]})
    assert lines == [] and await count(game, ala, items.FEATHER) == 1


async def test_a_kleptoman_robs_a_hojny_who_then_has_nothing_to_give(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0}, hojny={"give_chance_percent": 100})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    await with_pet(game.bot.db, ola.id, 6, "hojny")
    await give(game.bot, ola, items.TOWER_KEY)
    lines, _shared = await settle(game, [ala, ola], {ola: [items.TOWER_KEY]})
    assert lines == [loot.MSG_STOLEN.format(thief="Ala", victim="Ola", item="🗝️ **Klucz do wieży**")]
    assert await count(game, ala, items.TOWER_KEY) == 1 and await count(game, ola, items.TOWER_KEY) == 0


async def test_a_hojny_finds_more_in_a_group_fight_only(game_db, pet_traits):
    game = game_db
    pet_traits(hojny={"drop_boost": 10})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "hojny")
    stats = {ala.id: dict(PET), ola.id: dict(PET)}
    await traits.fight_start(game.scene(ala), [ala, ola], stats, kind=traits.KIND_GROUP)
    assert stats[ala.id]["DROP_PERC"] == 15 and stats[ola.id]["DROP_PERC"] == 5
    alone, _fight = await traits.fight_start_one(game.scene(ala), ala, dict(PET), kind=traits.KIND_HUNT)
    assert alone["DROP_PERC"] == 5                                            # (alone: no group fight)


# -- the move ---------------------------------------------------------------------------------------

async def test_a_move_is_all_or_nothing(game_db):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    assert await loot.move_item(game.bot, ala, ola, items.BAIT) is False     # (she has none: nothing moves)
    assert await count(game, ola, items.BAIT) == 0
    await give(game.bot, ala, items.BAIT)
    assert await loot.move_item(game.bot, ala, ola, items.BAIT) is True
    assert (await count(game, ala, items.BAIT), await count(game, ola, items.BAIT)) == (0, 1)
    await give(game.bot, ala, items.FEATHER)
    assert await loot.move_item(game.bot, ala, ola, items.FEATHER) is False  # (never an unsafe item)
    assert await loot.move_item(game.bot, ola, ola, items.BAIT) is False


async def test_a_failed_move_is_told_to_the_owner(game_db, monkeypatch):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    told = []

    async def broken(con, player_id, key, number=1):
        raise RuntimeError("boom")

    async def log_to_owner(text, ping=False):
        told.append((text, ping))

    monkeypatch.setattr(items, "take_in", broken)
    monkeypatch.setattr(game.bot, "log_to_owner", log_to_owner)
    await give(game.bot, ala, items.BAIT)
    assert await loot.move_item(game.bot, ala, ola, items.BAIT, why="Kleptoman") is False
    assert await count(game, ala, items.BAIT) == 1
    assert told and told[0][1] is True and "Przynęta" in told[0][0] and "Kleptoman" in told[0][0]


# -- where it happens -------------------------------------------------------------------------------

async def test_the_line_goes_into_the_last_drop_embed(game_db, pet_traits, monkeypatch):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    monkeypatch.setattr(daily, "_loot_table", lambda rarity: [BAIT_ROW])
    with traits.rewards(game.scene(ala), [ola, ala]):                        # (the invasion's loop: Ola, then Ala)
        await daily.rand_loot(game.scene(ola), 0, ola, 0)
        await daily.rand_loot(game.scene(ala), 0, ala, 0)
    first, last = [message.embeds[0].description for message in game.channel.messages if message.embeds][-2:]
    assert "Kleptoman" not in first
    assert last.endswith(loot.MSG_STOLEN.format(thief="Ala", victim="Ola", item="🪤 **Przynęta**"))
    assert await count(game, ala, items.BAIT) == 2 and await count(game, ola, items.BAIT) == 0


async def test_the_training_is_a_shared_reward_with_the_winner_last(game, monkeypatch):
    ala, ola, ela = (training.Fighter(member=game.add_member(name), pet_id=index, name=name, species="Kot", level=1,
                                      stats={}) for index, name in enumerate(("Ala", "Ola", "Ela"), start=1))
    seen = []

    async def rand_loot(scene, rarity, hunter, boost, panel=False):
        seen.append(([player.id for player in core._SHARED.get().players], hunter.id))
        return ""

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    monkeypatch.setattr(training.pets, "assign_shard", nothing)
    monkeypatch.setattr(training.pets, "assign_scroll", nothing)
    await training._hand_out(game.scene(ala.member), ola, ala, [ala, ola, ela])
    assert seen == [([ala.member.id, ela.member.id, ola.member.id], ola.member.id)]


async def test_the_echoes_settle_their_items_and_say_so(game_db, pet_traits):
    game = game_db
    pet_traits(kleptoman={"steal_chance_percent": 100, "caught_percent": 0})
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "kleptoman")
    config, _problems = echoes.parse({
        "enabled": True, "window_minutes": 30, "messages_more_than": 30, "min_authors": 4, "chance_percent": 30,
        "roll_every_minutes": 5, "duration_seconds": 60, "emojis_base": 5, "emojis_max": 8, "emojis_min": 4,
        "host_pool": 40, "host_min_age_seconds": 60, "progress_every_seconds": 0,
        "rewards": [{"emoji": "📜", "reward": "scrolls", "count": 1, "weight": 30, "name": "Zwój odrodzenia"},
                    {"emoji": "🪤", "reward": "bait", "count": 1, "weight": 15}]})
    scroll, bait = config.rewards
    event = echoes.Event(bot=game.bot, channel=game.channel, config=config, echoes=[
        echoes.Echo(SimpleNamespace(id=1), scroll, ala), echoes.Echo(SimpleNamespace(id=2), bait, ola)])
    await give(game.bot, ola, items.BAIT)                                    # (as _grant did)
    lines = await echoes._trait_lines(event)
    assert lines == [loot.MSG_STOLEN.format(thief="Ala", victim="Ola", item="🪤 **Przynęta**")]
    assert await count(game, ala, items.BAIT) == 1
    await echoes._post_summary(event, False, lines)
    description = game.channel.sent[-1].embeds[0].description
    assert lines[0] in description and description.rstrip().endswith("**!przedmioty**.")


async def test_the_echoes_of_one_player_are_no_shared_reward(game_db, pet_traits, monkeypatch):
    game = game_db
    ala = game.add_member("Ala")
    config, _problems = echoes.parse({
        "enabled": True, "window_minutes": 30, "messages_more_than": 30, "min_authors": 4, "chance_percent": 30,
        "roll_every_minutes": 5, "duration_seconds": 60, "emojis_base": 5, "emojis_max": 8, "emojis_min": 4,
        "host_pool": 40, "host_min_age_seconds": 60, "progress_every_seconds": 0,
        "rewards": [{"emoji": "🪤", "reward": "bait", "count": 1, "weight": 15}]})
    (bait,) = config.rewards
    event = echoes.Event(bot=game.bot, channel=game.channel, config=config, echoes=[
        echoes.Echo(SimpleNamespace(id=1), bait, ala), echoes.Echo(SimpleNamespace(id=2), bait, ala)])

    async def must_not(*args, **kwargs):  # pragma: no cover
        raise AssertionError("settled")

    monkeypatch.setattr(loot, "settle_items", must_not)
    assert await echoes._trait_lines(event) == []


def test_the_texts_fit_the_owner_s_tone():
    for text in (loot.MSG_STOLEN, loot.MSG_CAUGHT_PAID, loot.MSG_CAUGHT_SHAME, loot.MSG_GIVEN):
        assert text[0] in "🦝🎁" and "**" in text
    assert loot.item_text(items.BAIT) == "🪤 **Przynęta**"


@pytest.mark.parametrize("key", sorted(core.SAFE_ITEMS))
def test_every_safe_item_lives_in_the_item_store(key):
    assert key in items.BY_KEY and not items.BY_KEY[key].in_petowner


async def test_no_kleptoman_in_the_training_but_a_hojny_still_gives(game, monkeypatch):
    """Owner, 2026-12-04: "Przy treningu nie aktywuj kleptomana"."""
    ala, ola = (training.Fighter(member=game.add_member(name), pet_id=index, name=name, species="Kot", level=1,
                                 stats={}) for index, name in enumerate(("Ala", "Ola"), start=1))
    seen = []

    async def rand_loot(scene, rarity, hunter, boost, panel=False):
        seen.append(core._SHARED.get().data.get("without"))
        return ""

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    monkeypatch.setattr(training.pets, "assign_shard", nothing)
    monkeypatch.setattr(training.pets, "assign_scroll", nothing)
    await training._hand_out(game.scene(ala.member), ola, ala, [ala, ola])
    assert seen == [frozenset({"kleptoman"})]
    called = []
    monkeypatch.setattr(core.RNG, "random", lambda: called.append(1) or 0.0)
    shared = core.SharedLoot(scene=game.scene(ala.member), players=[ala.member, ola.member])
    shared.data["without"] = frozenset({"kleptoman"})
    shared.traits = {ala.member.id: "kleptoman"}
    shared.granted = {ola.member.id: ["bait"]}
    await traits.loot._kleptoman(shared)
    assert called == [] and shared.granted == {ola.member.id: ["bait"]}             # (no die, nothing moved)
