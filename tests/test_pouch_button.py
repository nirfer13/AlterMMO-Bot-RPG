""""Sprawdź jajo z sakwy" under the line that a new egg went into the pouch (owner, 2026-12-03).

Owner: "Gdy jajo trafia do sakwy, to daj również przycisk sprawdź jajo z sakwy, żeby ktoś nie musiał go
wyciągać. Tak jak przy towarzyszu, który trafia normalnie do zwykłego slota, tak zrób również z sakwą."
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from altermmo.core import ui
from altermmo.features import boss, daily, pets, shortcuts

from test_pets import add_owner, add_pet, owner_row, rig
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here
from test_shortcuts import EGG, MIRROR, drop_embed, shortcut, table


def pouch_line(game, member):
    return next(message for message in reversed(game.channel.sent)
                if message.text.startswith(f"👝 <@{member.id}>, nowe jajko trafia do sakwy"))


async def with_pet_and_pouch(game, *, big: bool = False):
    ala = game.add_member("Ala")
    await add_owner(game.bot.db, ala.id, 1, egg_pouch=True, **({"big_pouch": True} if big else {}))
    await add_pet(game.bot.db, 1, pet_lvl=3, pet_name="Mruczek")
    return ala


# -- the button itself --------------------------------------------------------------------------


async def test_the_button_carries_its_player_and_egg_and_survives_a_restart(game):
    view = shortcuts.pouch_view(SimpleNamespace(id=123456789012345678), 98765432109876543)
    (button,) = view.children
    assert isinstance(button, shortcuts.PouchButton) and view.timeout is None and view.is_persistent()
    assert button.custom_id == "altermmo:show:pouch:123456789012345678:98765432109876543"
    assert len(button.custom_id) <= 100 and not button.custom_id.startswith(ui.FLOW_PREFIX)
    assert button.item.label == "Sprawdź jajo z sakwy" and str(button.item.emoji) == "👝"
    cls = shortcuts.PouchButton
    rebuilt = await cls.from_custom_id(None, None, cls.__discord_ui_compiled_template__.fullmatch(
        "altermmo:show:pouch:77:1234"))
    assert (rebuilt.player_id, rebuilt.pet_id, rebuilt.custom_id) == (77, 1234, "altermmo:show:pouch:77:1234")
    for other in (shortcuts.PetButton, shortcuts.AlbumButton, shortcuts.EntryButton, shortcuts.MissionsButton,
                  shortcuts.KeyButton):
        assert other.__discord_ui_compiled_template__.fullmatch("altermmo:show:pouch:77:1234") is None
    await game.bot.load_extension("altermmo.cogs.hub")
    assert cls in set(game.bot._connection._view_store._dynamic_items.values())


# -- under the line, and what it shows ------------------------------------------------------------


@pytest.mark.parametrize("module", [boss, daily])
async def test_a_drop_into_the_pouch_has_the_button_and_it_shows_the_egg_there(game_db, monkeypatch, module):
    game, db = game_db, game_db.bot.db
    table(monkeypatch, module, EGG, MIRROR)
    ala = await with_pet_and_pouch(game)
    await module.rand_loot(game.scene(ala), 1, ala, 0)
    egg_id = (await owner_row(db, ala.id))["pouch_pet_id"]
    assert egg_id > 0 and (await owner_row(db, ala.id))["pet_id"] == 1           # (the pet stays at her side)
    line = pouch_line(game, ala)
    button = shortcut(line)
    assert isinstance(button, shortcuts.PouchButton) and (button.player_id, button.pet_id) == (ala.id, egg_id)
    assert shortcut(drop_embed(game)) is None                                  # (no "Pokaż towarzysza": she has hers)

    before = len(game.channel.sent)
    click = await game.click(line, ala, button.custom_id)
    assert click.response.deferred and click.replies == []
    (shown,) = game.channel.sent[before:]
    embed = shown.embeds[0]
    assert embed.title.startswith("Jajko") and f"Oto jajko z Twojej sakwy, <@{ala.id}>" in embed.description
    assert pets.MSG_SHOWN_IN_POUCH in embed.description and "ZWOJE" not in embed.description
    assert isinstance(shown.view, pets.PouchEggPanel)                          # (owner, 2026-12-03: its own buttons)
    assert shown.button_labels == ["Wyjmij jajko", "Do stajni", "Stajnia", "Porzuć"]
    row = await owner_row(db, ala.id)
    assert (row["pet_id"], row["pouch_pet_id"]) == (1, egg_id)                 # nothing was moved


async def test_somebody_else_is_told_whose_button_it_is(game_db, monkeypatch):
    game = game_db
    rig(monkeypatch, randint=0)
    ala = await with_pet_and_pouch(game)
    ola = game.add_member("Ola")
    assert await pets.assign_pet(game.scene(ala), ala) == pets.INTO_POUCH
    line = pouch_line(game, ala)
    before = len(game.channel.sent)
    click = await game.click(line, ola, shortcut(line).custom_id)
    assert click.answers == [ui.MSG_NOT_YOURS_NAMED.format(player_id=ala.id)]
    assert not [message for message in game.channel.sent[before:] if message.embeds]


async def test_the_big_pouch_button_shows_its_own_egg(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch, randint=0)
    ala = await with_pet_and_pouch(game, big=True)
    scene = game.scene(ala)
    assert await pets.assign_pet(scene, ala) == pets.INTO_POUCH
    first = shortcut(pouch_line(game, ala))
    assert await pets.assign_pet(scene, ala) == pets.INTO_POUCH
    second_line = pouch_line(game, ala)
    second = shortcut(second_line)
    row = await owner_row(db, ala.id)
    assert (first.pet_id, second.pet_id) == (row["pouch_pet_id"], row["pouch_pet_id2"]) and first.pet_id != second.pet_id
    await db.execute("UPDATE PETS SET PET_NAME = 'Drugie' WHERE PET_ID = $1", second.pet_id)
    before = len(game.channel.sent)
    await game.click(second_line, ala, second.custom_id)
    (shown,) = game.channel.sent[before:]
    assert shown.embeds[0].title == "Jajko Drugie"


async def test_an_egg_taken_out_since_is_shown_as_her_pet(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch, randint=0)
    ala = await with_pet_and_pouch(game)
    assert await pets.assign_pet(game.scene(ala), ala) == pets.INTO_POUCH
    line = pouch_line(game, ala)
    egg_id = shortcut(line).pet_id
    await db.execute("UPDATE PETOWNER SET PET_ID = $2, POUCH_PET_ID = 0 WHERE PLAYER_ID = $1", ala.id, egg_id)
    before = len(game.channel.sent)
    await game.click(line, ala, shortcut(line).custom_id)
    (shown,) = game.channel.sent[before:]
    assert f"Oto Twój towarzysz, <@{ala.id}>" in shown.text and isinstance(shown.view, pets.PetPanel)


async def test_an_egg_gone_from_the_pouch_is_said_so(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    rig(monkeypatch, randint=0)
    ala = await with_pet_and_pouch(game)
    assert await pets.assign_pet(game.scene(ala), ala) == pets.INTO_POUCH
    line = pouch_line(game, ala)
    await db.execute("UPDATE PETOWNER SET POUCH_PET_ID = 0 WHERE PLAYER_ID = $1", ala.id)
    await game.click(line, ala, shortcut(line).custom_id)
    assert game.channel.sent[-1].text == pets.MSG_POUCH_EGG_GONE.format(player_id=ala.id)
    assert await pets.show_pouch_egg(game.scene(ala), ala, 0) is False


async def test_a_mythic_gift_into_the_pouch_has_the_button(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    ala = await with_pet_and_pouch(game)
    species = next(iter(pets.MYTHIC_EGGS)).value
    assert await pets.give_mythic_egg(game.scene(ala), ala, species) is True
    line = pouch_line(game, ala)
    assert line.text == pets.MSG_EGG_TO_POUCH.format(player_id=ala.id)
    assert shortcut(line).pet_id == (await owner_row(db, ala.id))["pouch_pet_id"]
