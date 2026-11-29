"""Więź towarzysza (features/bond.py): shared days in fights, hidden stages, the card's glow, the Przysmak."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta

import pytest

from altermmo.core import clock
from altermmo.features import bond, boss, daily, items, petcards, pets
from altermmo.settings import ASSETS_DIR, CONFIG_DIR

from test_merchant import make_owner, make_pet

DAY = date(2026, 11, 29)


async def pair(game, name="Ala", *, level=1, crit=20, pet_id=101):
    """A player with a pet (hatched unless ``level=0``) at his side."""
    member = game.add_member(name)
    await make_pet(game.bot.db, pet_id, level=level, name="Mruczek")
    await game.bot.db.execute("UPDATE PETS SET CRIT_PERC = $2, SLOW_PERC = 10 WHERE PET_ID = $1", pet_id, crit)
    await make_owner(game.bot.db, member.id, pet_id=pet_id)
    return member


async def days(game, member, pet_id=101) -> int:
    return await bond.days_of(game.bot, member.id, pet_id)


# -- the rules ------------------------------------------------------------------------------

def test_three_hidden_stages_about_a_month_of_play():
    assert [(s.level, s.days, s.rate) for s in bond.STAGES] == [(1, 3, 0.03), (2, 9, 0.06), (3, 18, 0.10)]
    assert [bond.level_for(d) for d in (0, 2, 3, 8, 9, 17, 18, 99, None, "x")] == [0, 0, 1, 1, 2, 2, 3, 3, 0, 0]


def test_the_bond_multiplies_the_pets_own_stats_by_the_highest_stage_only():
    stats = {"CRIT_PERC": 20, "SLOW_PERC": 10, "DEF_PERC": 0, "DETECTION": True, "OTHER": 5}
    assert bond.boosted(stats, 0) == stats
    full = bond.boosted(stats, 3)
    assert full == {"CRIT_PERC": 22.0, "SLOW_PERC": 11.0, "DEF_PERC": 0, "DETECTION": True, "OTHER": 5}
    assert bond.boosted(stats, 3) == full and stats["CRIT_PERC"] == 20  # (the same every time; a new dict)
    assert bond.boosted(stats, 1)["CRIT_PERC"] == pytest.approx(20.6)


def test_the_game_day_starts_at_the_daily_reset():
    warsaw = clock.WARSAW
    assert bond.game_day(datetime(2026, 11, 29, 2, 29, tzinfo=warsaw)) == date(2026, 11, 28)
    assert bond.game_day(datetime(2026, 11, 29, 2, 30, tzinfo=warsaw)) == date(2026, 11, 29)


def test_no_text_tells_how_many_stages_there_are():
    for one in bond.STAGES:
        text = one.title + one.text
        assert not re.search(r"\d", text.replace("{player_id}", "")), text
        assert "etap" not in text.lower() and "poziom" not in text.lower()


# -- shared days ----------------------------------------------------------------------------

async def test_one_shared_day_per_pair_and_game_day(game_db):
    game = game_db
    ala = await pair(game)
    assert await bond.credit(game.bot, ala.id, day=DAY) is None  # (day 1: no stage yet)
    assert await bond.credit(game.bot, ala.id, day=DAY) is None and await days(game, ala) == 1
    assert await bond.credit(game.bot, ala.id, day=DAY + timedelta(days=1)) is None
    pet, level = await bond.credit(game.bot, ala.id, day=DAY + timedelta(days=5))  # (a break: kept)
    assert (int(pet["pet_id"]), level) == (101, 1) and await days(game, ala) == 3
    assert await bond.level_of(game.bot, ala.id, 101) == 1


async def test_an_egg_no_pet_or_a_pet_on_a_mission_builds_nothing(game_db, monkeypatch):
    game = game_db
    egg = await pair(game, "Ola", level=0, pet_id=102)
    assert await bond.credit(game.bot, egg.id, day=DAY) is None and await days(game, egg, 102) == 0
    nobody = game.add_member("Ela")
    await make_owner(game.bot.db, nobody.id)
    assert await bond.credit(game.bot, nobody.id, day=DAY) is None
    away = await pair(game, "Iza", pet_id=103)

    async def on_mission(bot, q, player_id):
        return None

    monkeypatch.setattr(pets, "_present_pet", on_mission)
    assert await bond.credit(game.bot, away.id, day=DAY) is None and await days(game, away, 103) == 0


async def test_the_bond_belongs_to_the_player_and_the_pet_instance(game_db):
    game = game_db
    ala = await pair(game)
    for offset in range(3):
        await bond.credit(game.bot, ala.id, day=DAY + timedelta(days=offset))
    assert await bond.level_of(game.bot, ala.id, 101) == 1
    assert await bond.level_of(game.bot, ala.id + 1, 101) == 0  # (another player with the same pet)
    await make_pet(game.bot.db, 104, level=1)
    assert await bond.level_of(game.bot, ala.id, 104) == 0      # (the same player, another pet)


async def test_the_fight_stats_carry_the_bond(game_db):
    game = game_db
    ala = await pair(game)
    assert (await pets.get_pet_skills(game.bot, ala.id))["CRIT_PERC"] == 20
    await game.bot.db.execute("INSERT INTO PET_BOND (PLAYER_ID, PET_ID, DAYS) VALUES ($1, 101, 18)", ala.id)
    skills = await pets.get_pet_skills(game.bot, ala.id)
    assert skills["CRIT_PERC"] == pytest.approx(22) and skills["SLOW_PERC"] == pytest.approx(11)
    assert skills["DETECTION"] is False


async def test_after_a_fight_the_news_of_a_new_stage_comes_once_with_the_card(game_db, monkeypatch):
    game = game_db
    ala = await pair(game)
    await game.bot.db.execute("INSERT INTO PET_BOND (PLAYER_ID, PET_ID, DAYS, LAST_DAY) VALUES ($1, 101, 2, $2)",
                              ala.id, DAY)
    monkeypatch.setattr(bond, "game_day", lambda at=None: DAY + timedelta(days=1))
    scene = game.scene(ala)
    await bond.after_fight(scene, [ala])
    news = [m for m in game.channel.sent if bond.STAGES[0].title in m.text]
    assert len(news) == 1 and "**Mruczek**" in news[0].text and f"<@{ala.id}>" in news[0].text
    assert news[0].files and "bond1" in news[0].files[0]
    await bond.after_fight(scene, [ala])  # (the same game day: nothing more)
    assert game.channel.sent_count(bond.STAGES[0].title) == 1


async def test_a_won_hunt_is_a_shared_day(game_db, monkeypatch):
    game = game_db
    ala = await pair(game)
    seen = []

    async def credit(bot, player_id, **kwargs):
        seen.append(player_id)

    monkeypatch.setattr(bond, "credit", credit)
    monkeypatch.setattr(daily, "_loot_table", lambda rarity: [])
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 2)
    game.auto_answer(ala)
    assert await daily.hunt_mobs(game.scene(ala), 0, False, None) is True
    assert seen == [ala.id]


# -- the treat ------------------------------------------------------------------------------

def test_the_treat_drops_rarely_everywhere_without_the_drop_boost():
    for name in ("mobLootConfig.json", "lootConfig.json"):
        config = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
        for table, rows in config.items():
            treats = [row for row in rows if row["id"] == bond.LOOT_TREAT]
            assert len(treats) == 1, (name, table)
            assert 0 < treats[0]["weight"] <= 3 and treats[0]["boost"] is False and "sources" not in treats[0]
            assert "**Przysmak**" in treats[0]["descr"] and "więź" not in treats[0]["descr"].lower()
    assert items.by_loot_id(bond.LOOT_TREAT) is None  # (eaten at once: no item in the store)


async def test_the_treat_raises_the_bond_one_stage_at_once(game_db):
    game = game_db
    ala = await pair(game)
    expected = [(1, 3), (2, 9), (3, 18)]
    for level, total in expected:
        pet, reached = await bond.feed_treat(game.bot, ala.id)
        assert (reached, await days(game, ala)) == (level, total)
    assert await bond.feed_treat(game.bot, ala.id) is None and await days(game, ala) == 18


async def test_a_treat_without_a_hatched_pet_does_not_drop(game_db):
    game = game_db
    egg = await pair(game, "Ola", level=0, pet_id=102)
    loot = {"id": bond.LOOT_TREAT, "descr": "🦴 **Przysmak**!", "weight": 100}
    assert await daily._grant_loot(game.scene(egg), egg, loot) is False
    assert await boss._grant_loot(game.scene(egg), egg, loot) is False


async def test_a_dropped_treat_tells_its_news_after_the_drop_embed(game_db, monkeypatch):
    game = game_db
    ala = await pair(game)
    rows = [{"id": bond.LOOT_TREAT, "descr": "🦴 **Przysmak**!", "weight": 100, "boost": False}]
    monkeypatch.setattr(daily, "_loot_table", lambda rarity: rows)
    line = await daily.rand_loot(game.scene(ala), 0, ala, 0)
    assert "**Przysmak**" in line
    texts = [m.text for m in game.channel.sent]
    drop = next(i for i, text in enumerate(texts) if "Przysmak" in text)
    news = next(i for i, text in enumerate(texts) if bond.STAGES[0].title in text)
    assert drop < news and await bond.level_of(game.bot, ala.id, 101) == 1


# -- the card -------------------------------------------------------------------------------

def test_the_bonds_overlays_are_there_and_drawn_between_frame_and_seal():
    for still, animated in petcards.BOND_FILES.values():
        assert (petcards.ASSETS / still).is_file() and (petcards.ASSETS / animated).is_file()
    look = petcards.Look(frame="S0", seal=2, bond=2)
    names = [path.name for path in petcards._overlays(look)]
    assert names == ["frame-shiny.png", "02-przywiazanie.png", "seal-2.png"]
    assert not petcards._moves(look) and petcards._moves(petcards.Look(bond=3))
    assert petcards._overlays(petcards.Look(frame="S1-A", bond=1))[-1].suffix == ".apng"
    assert not petcards.Look(bond=1).plain


def test_a_card_with_the_bond_is_drawn(tmp_path):
    source = ASSETS_DIR / "pets" / "Cat" / "1.png"
    plain = petcards.render(source, petcards.Look(), tmp_path)
    still = petcards.render(source, petcards.Look(bond=1), tmp_path)
    assert plain == source and still.suffix == ".png" and "bond1" in still.name
    moving = petcards.render(source, petcards.Look(frame="S0", seal=1, bond=3), tmp_path)
    assert moving.suffix == ".gif" and "bond3" in moving.name
    # (No bond: the digest - so the cached cards of before - stays as it was.)
    assert "bond" not in petcards._stem(source, petcards.Look(frame="S0"), 1000)


async def test_the_bond_is_on_the_card_also_for_a_player_who_does_not_support(game_db):
    game = game_db
    ala = await pair(game)
    await game.bot.db.execute("INSERT INTO PET_BOND (PLAYER_ID, PET_ID, DAYS) VALUES ($1, 101, 9)", ala.id)
    assert await pets.show_pet(game.scene(ala), ala, buttons=False) is True
    shown = game.channel.sent[-1]
    assert shown.files and "bond2" in shown.files[0]
