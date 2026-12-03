""""Potwierdzam bez dodawania do albumu" - a supporter's sacrifice without the album (owner, 2026-12-03).

Owner: "Gdy pyta o poświęcenie i o potwierdzenie poświęcenia, to dodaj jeszcze dodatkowy przycisk potwierdzam
bez dodawania do albumu."  (The mine's questions: tests/test_dungeon.py, at the end.)
"""

from __future__ import annotations

import discord

from altermmo.core import ui
from altermmo.features import album, pets

from test_album import PATRON, album_rows, own_pet, sacrifices  # noqa: F401 - fixture
from test_album import _no_open_questions  # noqa: F401 - autouse
from test_pets import add_owner, add_pet, owner_row, pet_row
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here

LABELS = ["Potwierdzam", pets.NO_ALBUM_LABEL, "Anuluj"]


def question_of(game):
    return next(m for m in game.channel.sent if m.content.endswith(pets.CONFIRM_HINT))


async def test_the_extra_button_confirms_and_says_which_it_was(game):
    ala = game.add_member("Ala")
    game.auto_click(ala, pets.NO_ALBUM)
    answer = await ui.confirm(game.bot, game.channel, ala, "Na pewno?", timeout=5, extra=pets.NO_ALBUM_CHOICE)
    assert answer and answer.choice == pets.NO_ALBUM and not pets.wants_album(answer)
    game.auto_click(ala, "yes")
    plain = await ui.confirm(game.bot, game.channel, ala, "Na pewno?", timeout=5, extra=pets.NO_ALBUM_CHOICE)
    assert plain and plain.choice == "yes" and pets.wants_album(plain)
    assert pets.wants_album(ui.Confirmation(True))                       # (typed / stand-ins keep the album)
    assert len(pets.NO_ALBUM_LABEL) <= 80 and pets.NO_ALBUM_CHOICE.style is discord.ButtonStyle.danger


async def test_a_supporter_sacrifices_without_the_album(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await own_pet(db, ala.id, 5, pet_name="Mruczek", pet_lvl=2)
    labels: list = []
    game.channel.send_hooks.append(lambda sent: labels.append(sent.button_labels) if sent.view else None)
    game.auto_click(ala, pets.NO_ALBUM)
    assert await pets.discard_pet(game.scene(ala)) is True
    assert labels[0] == LABELS
    assert album.MSG_DISCARD_KEPT in question_of(game).content          # (the question still says what "yes" does)
    assert await pet_row(db, 5) is None and (await owner_row(db, ala.id))["pet_id"] == 0
    assert await album_rows(db, ala.id) == [] and sacrifices == [ala]  # gone - with the boss modifier as always
    assert not game.channel.ever_sent(album.MSG_DISCARD_SAVED.format(player_id=ala.id))


async def test_potwierdzam_still_keeps_it_in_the_album(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await own_pet(db, ala.id, 5)
    game.auto_click(ala, "yes")
    assert await pets.discard_pet(game.scene(ala)) is True
    assert len(await album_rows(db, ala.id)) == 1


async def test_somebody_without_an_album_gets_no_such_button(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ola = game.add_member("Ola")
    await own_pet(db, ola.id, 5)
    labels: list = []
    game.channel.send_hooks.append(lambda sent: labels.append(sent.button_labels) if sent.view else None)
    game.auto_click(ola, "yes")
    assert await pets.discard_pet(game.scene(ola)) is True
    assert labels[0] == ["Potwierdzam", "Anuluj"]


async def test_cancel_still_keeps_the_pet(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await own_pet(db, ala.id, 5)
    game.auto_click(ala, "no")
    assert await pets.discard_pet(game.scene(ala)) is False
    assert await pet_row(db, 5) is not None and sacrifices == []


async def test_a_pouch_egg_sacrificed_without_the_album(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await add_owner(db, ala.id, 5, egg_pouch=True, pouch_pet_id=30)
    await add_pet(db, 5, pet_lvl=2)
    await add_pet(db, 30, pet_lvl=0)
    labels: list = []
    game.channel.send_hooks.append(lambda sent: labels.append(sent.button_labels) if sent.view else None)
    game.auto_click(ala, pets.NO_ALBUM)
    assert await pets.discard_pouch_egg(game.scene(ala), 30) is True
    assert labels[0] == LABELS
    assert await pet_row(db, 30) is None and (await owner_row(db, ala.id))["pouch_pet_id"] == 0
    assert await album_rows(db, ala.id) == [] and sacrifices == [ala]


async def test_place_egg_keeps_nothing_when_told_so(game_db, sacrifices):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala", roles=[PATRON])
    await own_pet(db, ala.id, 5)
    egg = pets.roll_egg(ala)
    placed = await pets.place_egg(game.scene(ala), ala, egg, pets.EGG_SACRIFICE, keep_in_album=False)
    assert placed.status == pets.EGG_SACRIFICED and placed.kept is None
    assert await album_rows(db, ala.id) == [] and sacrifices == [ala]
