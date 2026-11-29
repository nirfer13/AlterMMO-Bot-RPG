"""The Martwa Gałązka (features/branch.py): only the Mroczny las drops it, ``!galazka`` calls a monster or a boss."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from altermmo.core.state import BossPhase, EventType
from altermmo.features import branch, daily, events, items, patchnotes
from altermmo.settings import CONFIG_DIR

from test_merchant import make_owner
from test_pets import confirms


class Draw:
    """Stands in for ``random`` in the branch: the boss test and the rarity are queued."""

    def __init__(self, boss: bool, rarity: int) -> None:
        self.boss, self.rarity = boss, rarity
        self.calls: list = []

    def randrange(self, stop: int) -> int:
        self.calls.append(("randrange", stop))
        return 0 if self.boss else stop - 1

    def choices(self, population, weights=None, k=1):
        self.calls.append(("choices", list(population), list(weights)))
        return [self.rarity]


def drawn(monkeypatch, *, boss: bool, rarity: int) -> Draw:
    stand_in = Draw(boss, rarity)
    monkeypatch.setattr(branch, "random", stand_in)
    return stand_in


@pytest.fixture
def summons(game_db, monkeypatch):
    box = SimpleNamespace(calls=[], result=True)

    async def summon(scene, rarity, **kwargs):
        box.calls.append((scene.author, rarity, kwargs))
        return box.result

    monkeypatch.setattr(game_db.bot.boss_cycle, "summon", summon)
    return box


@pytest.fixture
def hunts(game_db, monkeypatch):
    """Record the monster's picture and the hunt (with who held the channel meanwhile)."""
    box = SimpleNamespace(images=[], hunts=[], result=True, error=None)

    async def send_mob_image(scene, rarity, *, note=""):
        box.images.append(rarity)
        return False, None

    async def hunt_mobs(scene, rarity, is_player_boss, player_boss, player=None, *, progress=None):
        box.hunts.append((rarity, player, game_db.bot.state.busy_owner))
        if box.error is not None:
            raise box.error
        if box.result is not None and progress is not None:
            progress["decided"] = True
        return box.result

    monkeypatch.setattr(daily, "send_mob_image", send_mob_image)
    monkeypatch.setattr(daily, "hunt_mobs", hunt_mobs)
    return box


async def holder(game, name="Ala", branches=1):
    member = game.add_member(name)
    await make_owner(game.bot.db, member.id)
    if branches:
        await items.grant(game.bot, member.id, items.BRANCH, branches)
    return member


async def branches_of(game, member) -> int:
    return await items.count(game.bot, member.id, items.BRANCH)


# -- the item and where it drops ---------------------------------------------------------

def test_the_branch_is_an_item_whose_use_only_its_holder_reads():
    item = items.BY_KEY[items.BRANCH]
    assert (item.loot_id, item.name, item.label, item.emoji) == (29, "Martwa Gałązka", "Martwe Gałązki", "🪵")
    assert item.hint.startswith("**!galazka**") and "potwór" in item.hint and "boss" in item.hint
    assert items.find("gałązka") is None and items.find("martwa galazka") is item


def test_only_the_forests_monsters_drop_it():
    for name in ("lootConfig.json", "mobLootConfig.json"):
        config = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
        rows = {table: [row for row in config[table] if row["id"] == 29] for table in config}
        if name == "lootConfig.json":
            assert not any(rows.values())
            continue
        assert rows["loot_details_Normal"] == []
        assert [row["weight"] for row in rows["loot_details_Rare"]] == [8]
        assert [row["weight"] for row in rows["loot_details_Epic"]] == [15]
        for [row] in (rows["loot_details_Rare"], rows["loot_details_Epic"]):
            assert row["sources"] == ["forest"]
            # Its drop line tells nothing of what it does (owner, 2026-11-29).
            assert "!galazka" not in row["descr"] and "boss" not in row["descr"] and "potw" not in row["descr"]
    forest_row = {"id": 29, "weight": 8, "sources": ["forest"]}
    for source in (items.SOURCE_WORLD, items.SOURCE_BOSS, items.SOURCE_SUMMONED, items.SOURCE_DUEL,
                   items.SOURCE_TOWER):
        assert items.loot_weight(forest_row, 0, source) == 0
    assert items.loot_weight(forest_row, 0, items.SOURCE_FOREST) == 8
    # The forest is a part of the world: every "world" row drops there as before.
    assert items.drops_here({"sources": ["world"]}, items.SOURCE_FOREST)
    assert not items.drops_here({"sources": ["duel"]}, items.SOURCE_FOREST)


async def test_the_forest_hunt_draws_from_the_forest(game, monkeypatch):
    seen = []

    async def volunteer(scene, view, seconds):
        return member

    async def send_mob_image(scene, rarity, *, note=""):
        return False, None

    async def hunt_mobs(scene, rarity, *args, **kwargs):
        seen.append(items.current_source("none"))
        return True

    member = game.add_member("Ala")
    monkeypatch.setattr(events, "_volunteer", volunteer)
    monkeypatch.setattr(daily, "send_mob_image", send_mob_image)
    monkeypatch.setattr(daily, "hunt_mobs", hunt_mobs)
    assert await events.spawn_hunting(game.scene()) is True
    assert seen == [items.SOURCE_FOREST] and items.current_source("none") == "none"


# -- !galazka ----------------------------------------------------------------------------

async def test_a_monster_comes_outside_the_daily_hunt(game_db, monkeypatch, hunts, summons):
    game = game_db
    draw = drawn(monkeypatch, boss=False, rarity=2)
    ala = await holder(game, branches=2)
    confirms(game, ala)
    assert await branch.use_branch(game.scene(ala, "!galazka")) is True
    assert hunts.images == [2] and hunts.hunts == [(2, ala, "hunt")] and summons.calls == []
    assert await branches_of(game, ala) == 1
    assert game.channel.contains(branch.MSG_BROKEN.format(player_id=ala.id))
    assert not daily.load_daily_from_file(game.bot, ala.id)  # (his daily attempt is still his)
    assert draw.calls == [("randrange", 20), ("choices", [0, 1, 2], [55, 33, 12])]
    assert game.bot.state.busy_owner is None


async def test_a_boss_comes_for_everybody(game_db, monkeypatch, hunts, summons):
    game = game_db
    draw = drawn(monkeypatch, boss=True, rarity=3)
    ala = await holder(game)
    confirms(game, ala)
    assert await branch.use_branch(game.scene(ala)) is True
    assert summons.calls == [(ala, 3, {})] and hunts.hunts == []  # (no origin: the scheduled boss's notice)
    assert await branches_of(game, ala) == 0
    assert draw.calls[-1] == ("choices", [0, 1, 2, 3, 4], [40, 28, 18, 10, 4])


async def test_a_boss_that_does_not_come_gives_the_branch_back(game_db, monkeypatch, summons):
    game = game_db
    drawn(monkeypatch, boss=True, rarity=0)
    summons.result = False
    ala = await holder(game)
    confirms(game, ala)
    assert await branch.use_branch(game.scene(ala)) is False
    assert await branches_of(game, ala) == 1
    assert game.channel.contains(branch.MSG_GIVEN_BACK.format(player_id=ala.id))


async def test_an_undecided_hunt_gives_the_branch_back(game_db, monkeypatch, hunts):
    game = game_db
    drawn(monkeypatch, boss=False, rarity=0)
    hunts.result = None
    ala = await holder(game)
    confirms(game, ala)
    assert await branch.use_branch(game.scene(ala)) is False
    assert await branches_of(game, ala) == 1


async def test_a_failed_undecided_hunt_gives_it_back_and_a_decided_one_keeps_it_spent(game_db, monkeypatch, hunts):
    game = game_db
    drawn(monkeypatch, boss=False, rarity=1)
    ala = await holder(game)
    confirms(game, ala)
    hunts.error, hunts.result = RuntimeError("Discord"), None
    with pytest.raises(RuntimeError):
        await branch.use_branch(game.scene(ala))
    assert await branches_of(game, ala) == 1 and game.bot.state.busy_owner is None
    hunts.result = True  # (decided before the error)

    async def decided_then_broken(scene, rarity, is_player_boss, player_boss, player=None, *, progress=None):
        progress["decided"] = True
        raise RuntimeError("Discord")

    monkeypatch.setattr(daily, "hunt_mobs", decided_then_broken)
    assert await branch.use_branch(game.scene(ala)) is True
    assert await branches_of(game, ala) == 0
    assert any("już po rozstrzygnięciu" in line for line in game.bot.owner_log)


@pytest.mark.parametrize("situation, text", [
    ("boss", branch.MSG_BOSS_THERE), ("busy", branch.MSG_BUSY), ("duel", branch.MSG_BUSY),
    ("merchant", branch.MSG_BUSY),
])
async def test_nothing_breaks_while_a_monster_or_a_boss_could_not_come(game_db, monkeypatch, hunts, summons,
                                                                       situation, text):
    game = game_db
    state = game.bot.state
    drawn(monkeypatch, boss=False, rarity=0)
    ala = await holder(game)
    confirms(game, ala)
    if situation == "boss":
        await state.set_boss_phase(BossPhase.VISIBLE)
    elif situation == "busy":
        state._busy_owner = "hunt"
    elif situation == "duel":
        state.open_event(EventType.DUEL)
    else:
        state.open_event(EventType.MERCHANT)
    assert await branch.use_branch(game.scene(ala)) is False
    assert hunts.hunts == [] and summons.calls == [] and await branches_of(game, ala) == 1
    assert game.channel.contains(text.format(player_id=ala.id))
    assert not game.channel.contains("Czy na pewno chcesz złamać")
    state._busy_owner = None


async def test_without_a_branch_or_without_a_yes_nothing_happens(game_db, monkeypatch, hunts, summons):
    game = game_db
    drawn(monkeypatch, boss=False, rarity=0)
    ola = await holder(game, "Ola", branches=0)
    assert await branch.use_branch(game.scene(ola)) is False
    assert game.channel.contains(branch.MSG_NONE.format(player_id=ola.id))
    ala = await holder(game)
    confirms(game, ala, "!anuluj")
    assert await branch.use_branch(game.scene(ala)) is False
    assert hunts.hunts == [] and summons.calls == [] and await branches_of(game, ala) == 1


def test_nothing_public_tells_what_it_does():
    """Owner, 2026-11-29: what the branch does is told only to its holder; the patch notes say little."""
    assert "Gałązk" not in branch.MSG_BROKEN and "boss" not in branch.MSG_BROKEN
    [entry] = [note for note in patchnotes.load_notes() if note.id == 21]
    [forest] = [line for line in entry.changes if "Mrocznym lesie" in line]
    assert "Gałązk" not in " ".join(entry.changes) and "!galazka" not in " ".join(entry.changes)
    assert "boss" not in forest and "potw" not in forest and patchnotes.spoiler_in(entry) is None
    from altermmo.cogs import help as help_cog

    assert "galazka" not in help_cog.HELP_TEXT and "Gałązk" not in help_cog.HELP_TEXT
