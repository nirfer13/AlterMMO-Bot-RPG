""""Do stajni" under !towarzysz and the buttons under an egg shown from the pouch (owner, 2026-12-03).

Owner: "jak sprawdzasz towarzysza, to stajnia daje możliwość tylko sprawdzenia stajni, ale chciałbym, żeby
można było przerzucić do stajni od razu również" - and under the egg shown from the pouch "przerzuć do stajni",
"poświęć", as after a drop.
"""

from __future__ import annotations

from altermmo.core import ui
from altermmo.features import pets

from test_pets import add_owner, add_pet, owner_row, pet_row, rig
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here
from test_ui_pets import sacrifices  # noqa: F401 - fixture


async def shown_pet(game, player):
    assert await pets.show_pet(game.scene(player), player) is True
    return game.channel.messages[-1]


async def pouch_panel(game, player, pet_id):
    assert await pets.show_pouch_egg(game.scene(player), player, pet_id) is True
    return game.channel.messages[-1]


async def player_with(game, *, pet: int = 5, pouch: tuple[int, ...] = (), stable: dict | None = None, big=False):
    ala = game.add_member("Ala")
    db = game.bot.db
    owner = dict(egg_pouch=bool(pouch), **({"big_pouch": True} if big else {}))
    for index, egg in enumerate(pouch):
        owner["pouch_pet_id" if index == 0 else "pouch_pet_id2"] = egg
        await add_pet(db, egg, pet_lvl=0, pet_name=f"Jajo{egg}")
    for place, stabled in (stable or {}).items():
        owner[f"pet_id_alt{place}"] = stabled
        await add_pet(db, stabled, pet_lvl=1)
    await add_owner(db, ala.id, pet, **owner)
    if pet:
        await add_pet(db, pet, pet_lvl=2, pet_skills=3)
    return ala


# -- "Do stajni" under !towarzysz ---------------------------------------------------------------


async def test_the_pet_goes_to_the_first_free_stable_place(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, stable={1: 20})
    panel = await shown_pet(game, ala)
    assert "Do stajni" in panel.button_labels
    clicked = await game.click(panel, ala, "pet:to-stable")
    assert clicked.response.deferred and panel.view is None and not ui.is_live(panel.id)
    row = await owner_row(db, ala.id)
    assert (row["pet_id"], row["pet_id_alt1"], row["pet_id_alt2"]) == (0, 20, 5)
    assert game.channel.messages[-1].content == pets.MSG_TO_STABLE.format(
        player_id=ala.id, what=pets.MSG_TO_STABLE_PET, place=2)


async def test_a_full_stable_moves_nothing(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, stable={1: 21, 2: 22, 3: 23, 4: 24})
    await game.click(await shown_pet(game, ala), ala, "pet:to-stable")
    assert game.channel.messages[-1].content == pets.MSG_STABLE_FULL.format(player_id=ala.id)
    assert (await owner_row(db, ala.id))["pet_id"] == 5


async def test_a_panel_of_another_pet_moves_nothing(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, stable={1: 20})
    panel = await shown_pet(game, ala)
    await db.execute("UPDATE PETOWNER SET PET_ID = 20, PET_ID_ALT1 = 5 WHERE PLAYER_ID = $1", ala.id)
    assert await pets.stable_pet(game.scene(ala), 5) is False
    assert game.channel.messages[-1].content == pets.MSG_OTHER_PET
    assert (await owner_row(db, ala.id))["pet_id"] == 20
    refused = await game.click(panel, ala, "pet:to-stable")                  # (the panel says so too)
    assert refused.answers == [pets.MSG_OTHER_PET]


async def test_an_old_panel_without_any_pet_says_she_is_alone(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, stable={1: 20})
    panel = await shown_pet(game, ala)
    await db.execute("UPDATE PETOWNER SET PET_ID = 0, PET_ID_ALT2 = 5 WHERE PLAYER_ID = $1", ala.id)
    await game.click(panel, ala, "pet:to-stable")
    assert game.channel.messages[-1].content == pets._msg_alone(ala.id)
    assert game.channel.messages[-1].content != pets.MSG_OTHER_PET


async def test_a_supporter_keeps_the_egg_in_the_album_said_in_the_neuter():
    from altermmo.features import album
    assert "zachowasz je " in album.MSG_DISCARD_KEPT_EGG and "go" not in album.MSG_DISCARD_KEPT_EGG.split()


async def test_a_pet_on_a_mission_stays_at_her_side(game_db, monkeypatch):
    game = game_db
    ala = await player_with(game)

    async def away(bot, con, pet_id):
        return pets.clock.utcnow()

    monkeypatch.setattr(pets, "away_until", away)
    assert await pets.stable_pet(game.scene(ala), 5) is False
    assert (await owner_row(game.bot.db, ala.id))["pet_id"] == 5


# -- the egg shown from the pouch -------------------------------------------------------------------


async def test_the_pouch_panel_has_its_buttons_and_only_its_owner_may_click(game_db):
    game = game_db
    ala = await player_with(game, pouch=(30,))
    ola = game.add_member("Ola")
    panel = await pouch_panel(game, ala, 30)
    assert panel.button_labels == ["Wyjmij jajko", "Do stajni", "Stajnia", "Porzuć"]
    refused = await game.click(panel, ola, "pouch:to-stable")
    assert refused.answers == [ui.MSG_NOT_YOURS_NAMED.format(player_id=ala.id)]
    assert (await owner_row(game.bot.db, ala.id))["pouch_pet_id"] == 30


async def test_the_egg_goes_from_the_pouch_to_the_stable(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, pouch=(30,))
    panel = await pouch_panel(game, ala, 30)
    await game.click(panel, ala, "pouch:to-stable")
    row = await owner_row(db, ala.id)
    assert (row["pet_id"], row["pouch_pet_id"], row["pet_id_alt1"]) == (5, 0, 30)
    assert game.channel.messages[-1].content == pets.MSG_TO_STABLE.format(
        player_id=ala.id, what=pets.MSG_TO_STABLE_EGG, place=1)
    assert panel.view is None


async def test_the_egg_stays_in_the_pouch_when_the_stable_is_full(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, pouch=(30,), stable={1: 21, 2: 22, 3: 23, 4: 24})
    await game.click(await pouch_panel(game, ala, 30), ala, "pouch:to-stable")
    assert game.channel.messages[-1].content == pets.MSG_STABLE_FULL_EGG.format(player_id=ala.id)
    assert "schowajtowarzysza" not in pets.MSG_STABLE_FULL_EGG
    assert (await owner_row(db, ala.id))["pouch_pet_id"] == 30


async def test_take_out_takes_this_very_egg_of_the_big_pouch(game_db):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, pouch=(30, 31), big=True)
    await game.click(await pouch_panel(game, ala, 31), ala, "pouch:take")
    row = await owner_row(db, ala.id)
    assert (row["pet_id"], row["pouch_pet_id"], row["pouch_pet_id2"], row["pet_id_alt1"]) == (31, 30, 0, 5)
    assert game.channel.messages[-1].content.startswith("🥚 Jajko z sakwy jest teraz przy Tobie")


async def test_an_egg_gone_from_the_pouch_is_said_so_by_every_button(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, pouch=(30,))
    await db.execute("UPDATE PETOWNER SET POUCH_PET_ID = 0 WHERE PLAYER_ID = $1", ala.id)
    gone = pets.MSG_POUCH_EGG_GONE.format(player_id=ala.id)
    for flow in (pets.take_pouch_egg, pets.stable_pouch_egg, pets.discard_pouch_egg):
        assert await flow(game.scene(ala), 30) is False
        assert game.channel.messages[-1].content == gone, flow.__name__
    assert sacrifices == [] and await pet_row(db, 30) is not None


async def test_discard_sacrifices_the_egg_after_the_question(game_db, sacrifices, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch)
    ala = await player_with(game, pouch=(30,))
    game.auto_click(ala, "yes")
    await game.click(await pouch_panel(game, ala, 30), ala, "pouch:discard")
    assert game.channel.ever_sent(pets.MSG_POUCH_DISCARD_ASK.format(player_id=ala.id)[:40])
    row = await owner_row(db, ala.id)
    assert (row["pet_id"], row["pouch_pet_id"]) == (5, 0) and await pet_row(db, 30) is None
    assert sacrifices == [ala]                                    # (the boss modifier of every sacrifice)


async def test_discard_said_no_keeps_the_egg(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = await player_with(game, pouch=(30,))
    game.auto_click(ala, "no")
    assert await pets.discard_pouch_egg(game.scene(ala), 30) is False
    assert game.channel.messages[-1].content == pets.MSG_POUCH_DISCARD_NO
    assert (await owner_row(db, ala.id))["pouch_pet_id"] == 30 and sacrifices == []
