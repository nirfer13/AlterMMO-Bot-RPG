"""The active skill gem's "Dodatkowe spowolnienie" works in the fights (owner, 2026-12-01: "31 powinno działać w walce")."""

from __future__ import annotations

from altermmo.features import pets, skills

from test_pets import add_owner, add_pet


async def _gem(db, skill_id: int, slow: int) -> None:
    await db.execute("INSERT INTO SKILLS (SKILL_ID, GEM_NAME, SKILL_VARIANT, SLOW_PERC) VALUES ($1, $2, $3, $4)",
                     skill_id, "Klejnot", 0, slow)


async def test_the_active_gems_slow_is_added_to_the_pets(game_db):
    db = game_db.bot.db
    await add_pet(db, 10, slow_perc=7, pet_lvl=2)
    await add_owner(db, 1, pet_id=10, skill_gem=5)
    await _gem(db, 5, 12)
    assert await skills.active_gem_slow(game_db.bot, 1) == 12
    stats = await pets.get_pet_skills(game_db.bot, 1)
    assert stats["SLOW_PERC"] == 19


async def test_the_gem_works_without_a_pet_at_the_side(game_db):
    db = game_db.bot.db
    await add_owner(db, 2, pet_id=0, skill_gem=6)
    await _gem(db, 6, 9)
    assert (await pets.get_pet_skills(game_db.bot, 2))["SLOW_PERC"] == 9


async def test_no_active_gem_adds_nothing(game_db):
    db = game_db.bot.db
    await add_owner(db, 3, pet_id=0, skill_gem=0)
    await _gem(db, 7, 15)                                    # (a gem nobody has active)
    assert await skills.active_gem_slow(game_db.bot, 3) == 0
    assert await skills.active_gem_slow(game_db.bot, 404) == 0   # (no PETOWNER row at all)
    assert (await pets.get_pet_skills(game_db.bot, 3))["SLOW_PERC"] == 0


async def test_a_database_problem_counts_as_no_gem(game_db, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(game_db.bot.db, "fetchval", broken)
    assert await skills.active_gem_slow(game_db.bot, 1) == 0


def test_the_tip_says_it_works():
    import json
    from altermmo.settings import CONFIG_DIR

    tips = json.loads((CONFIG_DIR / "missionTips.json").read_text(encoding="utf-8"))
    text = " ".join(tip["text"] for tip in tips)
    assert "tylko ozdoba" not in text and "aktywnym klejnocie" in text
