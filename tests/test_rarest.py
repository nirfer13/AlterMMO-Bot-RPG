"""features/rarest.py: the rarest companion of Wordian (``!najrzadszy`` and the Panel gry's button).

Owner's request of 2026-12-01: "Pod panelem gry daj też przycisk najrzadszy towarzysz i pokazuje
najrzadszego peta i wypisuje właściciela. Chodzi o punktację tę, która jest również w albumie."
Tested here: the score is exactly the album's card value (class, frame, seal, foil, stage), the ties,
which pets count (at the side, the stable places a player has, the egg pouch, and since 2026-12-02 the cards
of the albums - nothing else), what is
shown (an egg never names its species, the value, the owner without a ping, the card by the card
rules), the busy and fight gates, the typed twin.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time

import discord
import pytest
import pytest_asyncio

from altermmo.core import challenge, ui
from altermmo.core.state import BossPhase
from altermmo.core.db import DatabaseUnavailable
from altermmo.features import album, albumrank, hub, patrons, petcards, pets, rarest

from test_album import put, specimen
from test_pets import add_owner, add_pet, run
from test_pets import plain_cards  # noqa: F401 - autouse: pets are sent as their plain pictures
from test_ui_hub import _clean, panel_on, pins, shape  # noqa: F401 - the fixtures

PATRON = patrons.PATRON_ROLES[0]


def held(owner_id: int = 1, pet_id: int = 5, species: str = "Cat", level: int = 0, **columns) -> dict:
    """A row as :func:`rarest.candidates` reads it: the owner and the pet's columns."""
    return {"owner_id": owner_id, **specimen(species, level, pet_id=pet_id, **columns)}


@pytest_asyncio.fixture
async def played(game_db, pins):
    """The game with the real database, the hub and the pet commands."""
    bot = game_db.bot
    for extension in ("altermmo.cogs.hub", "altermmo.cogs.pets"):
        await bot.load_extension(extension)
    for channel in bot.fake_channels.values():
        channel.type = discord.ChannelType.text
    return game_db


def spy_sends(monkeypatch, channel) -> list[dict]:
    """The keyword arguments of every ``send`` on ``channel`` (the fake one does not keep them)."""
    seen: list[dict] = []
    original = channel.send

    async def send(content=None, **kwargs):
        seen.append(kwargs)
        return await original(content, **kwargs)

    monkeypatch.setattr(channel, "send", send)
    return seen


def quiet(mentions) -> bool:
    return (isinstance(mentions, discord.AllowedMentions) and mentions.everyone is False
            and mentions.users is False and mentions.roles is False and mentions.replied_user is False)


# -- the score: the album's card value ---------------------------------------------------------

def test_the_rarest_is_scored_exactly_like_the_album_card():
    rows = [
        held(1, 10, "Cat", 0),                                              # a plain egg
        held(2, 11, "Dragon", 2, shiny=True),                               # shiny, level 2
        held(3, 12, "Bear", 1, ultra_shiny=True, seal=2),                   # ultra shiny + seal, level 1
        held(4, 13, "Void", 0, seal=1),                                     # a mythic egg
        held(5, 14, "Dog", 3, frame="S1", shiny=True, holo_partial=True),   # a rarer frame and a foil
    ]
    found = rarest.pick(rows)
    values = {row["pet_id"]: albumrank.card_points(row) for row in rows}
    assert found.points == max(values.values()) == values[found.pet["pet_id"]]
    assert found.pet["pet_id"] == 14 and found.owner_id == 5
    # (The numbers of the album's table: (10 + 36 + 36 + 66) x 3 for the level-3 shiny Dog with the S1
    # frame and a partial Holo; the mythic egg 10 + 84 + 33 = 127.)
    assert values == {10: 10, 11: 92, 12: 168, 13: 127, 14: 444}


def test_no_class_pre_filter_decides_and_the_stage_multiplies():
    """An ordinary pet with a rare seal and full Holo at level 3 beats a mythic egg: only the score decides."""
    ordinary = held(1, 20, "Cat", 3, seal=3, holo=True)                       # (10 + 90 + 100) x 3 = 600
    mythic_egg = held(2, 21, "Void", 0, holo=True, seal=3)                    # 10 + 84 + 90 + 100 = 284
    shiny = held(3, 22, "Dragon", 3, shiny=True)                              # 46 x 3 = 138
    found = rarest.pick([mythic_egg, shiny, ordinary])
    assert (found.pet["pet_id"], found.points) == (20, 600) == (20, albumrank.card_points(ordinary))
    # The same card one stage lower is worth less (the multiplier of the album).
    lower = held(4, 19, "Cat", 2, seal=3, holo=True)
    assert rarest.pick([lower, ordinary]).pet["pet_id"] == 20
    assert albumrank.card_points(lower) == 400 < 600


def test_ties_go_to_the_higher_level_then_to_the_older_pet():
    # A shiny egg with the rarest seal and an ultra shiny pet of level 2: both worth 136 in the album.
    egg = held(1, 30, "Cat", 0, shiny=True, seal=3)
    grown = held(2, 31, "Dog", 2, ultra_shiny=True)
    assert albumrank.card_points(egg) == albumrank.card_points(grown) == 136
    assert rarest.pick([egg, grown]).pet["pet_id"] == 31
    assert rarest.pick([grown, egg]).pet["pet_id"] == 31
    # The same value at the same level: the older pet (the smaller PET_ID), whatever the order.
    younger, older = held(3, 41, "Cat", 1, shiny=True), held(4, 40, "Bear", 1, shiny=True)
    assert rarest.pick([younger, older]).pet["pet_id"] == 40
    assert rarest.pick([older, younger]).owner_id == 4


def test_nothing_to_show_and_odd_rows():
    assert rarest.pick([]) is None
    # A species the game does not know scores nothing in the album, so it is never the rarest.
    unknown = {**held(1, 50, "Cat", 3, seal=3, holo=True), "type": "Chimera"}
    assert albumrank.card_points(unknown) == 0 and rarest.pick([unknown]) is None
    plain = held(2, 51, "Cat", 0)
    assert rarest.pick([unknown, plain]).pet["pet_id"] == 51
    # Rows of a PETS table without the cosmetic columns are plain cards of their class.
    bare = {key: value for key, value in held(3, 52, "Cat", 1, shiny=True).items()
            if key not in ("seal", "holo", "frame", "holo_partial")}
    assert rarest.pick([bare, plain]).points == albumrank.card_points(bare) == 69
    # A row the score cannot read at all never hides the others.
    assert rarest.pick([None, plain]).pet["pet_id"] == 51


# -- which pets count -------------------------------------------------------------------------

async def test_every_held_pet_counts_and_nothing_else(played):
    game = played
    db = game.bot.db
    await add_owner(db, 101, 1, pet_id_alt2=2, pet_id_alt6=3, stable_places=5,
                    egg_pouch=True, pouch_pet_id=4, big_pouch=False, pouch_pet_id2=5)
    await add_owner(db, 102, 0, pet_id_alt10=6, stable_places=10, egg_pouch=True, big_pouch=True, pouch_pet_id2=7)
    await add_owner(db, 0, 8)                                                 # the legacy default row: nobody's
    for pet_id in range(1, 10):
        await add_pet(db, pet_id, type="Cat", pet_lvl=1)
    rows = await rarest.candidates(game.bot)
    assert sorted((pets._int(row["pet_id"]), pets._int(row["owner_id"])) for row in rows) == [
        (1, 101), (2, 101), (4, 101), (6, 102), (7, 102)]
    # (3: place 6 of a stable with five places; 5: the second egg of a pouch that is not the Duża
    # sakwa; 8: the default row's; 9: nobody holds it.)

    async def rarest_is(pet_id: int) -> int:
        await db.execute("UPDATE PETS SET SHINY = FALSE, SEAL = 0, HOLO = FALSE")
        await db.execute("UPDATE PETS SET SHINY = TRUE, SEAL = 3, HOLO = TRUE WHERE PET_ID = $1", pet_id)
        found = await rarest.find(game.bot)
        return pets._int(found.pet["pet_id"]), found.owner_id

    assert await rarest_is(2) == (2, 101)                                     # in the stable
    assert await rarest_is(4) == (4, 101)                                     # in the pouch
    assert await rarest_is(6) == (6, 102)                                     # stable place 10 of ten
    assert await rarest_is(7) == (7, 102)                                     # the Duża sakwa's egg
    for nobodys in (3, 5, 8, 9):                                               # never one nobody holds
        assert (await rarest_is(nobodys))[0] == 1

    # A pet id two owner rows name goes to the first place found: at the side before the stable.
    await add_owner(db, 100, 0, pet_id_alt1=1)
    assert (await rarest_is(1)) == (1, 101)
    assert len([row for row in await rarest.candidates(game.bot) if pets._int(row["pet_id"]) == 1]) == 1



async def test_the_cards_of_the_albums_count_too(played):
    """Owner, 2026-12-02 ("bierz pod uwagę również towarzyszy, którzy nie zostali wrzuceni do albumu" -
    asked, he chose "Dolicz karty z albumu"): a sacrificed companion kept in an album competes too."""
    game = played
    db = game.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, 101, 1)
    await add_pet(db, 1, type="Cat", pet_lvl=1, shiny=True)
    await put(db, ala.id, "Dragon", 3, pet_id=40, shiny=True, seal=3)
    rows = await rarest.candidates(game.bot)
    assert sorted((pets._int(row["pet_id"]), rarest.album_entry(row) is not None) for row in rows) == [
        (1, False), (40, True)]
    found = await rarest.find(game.bot)
    assert found.in_album and found.owner_id == ala.id and pets._int(found.pet["pet_id"]) == 40
    await run(game, ala, "!najrzadszy")
    text = game.channel.messages[-1].embeds[0].description
    assert rarest.MSG_IN_ALBUM in text and f"W albumie gracza: <@{ala.id}>" in text and "Właściciel" not in text
    # A tie goes to the living companion.
    living = held(owner_id=5, pet_id=9, species="Dragon", level=3, shiny=True, seal=3)
    card = {**living, "pet_id": 2, "album_entry": 7}
    assert rarest.pick([card, living]).pet["pet_id"] == 9 and not rarest.pick([card, living]).in_album


async def test_no_album_table_yet_counts_nothing(played, monkeypatch):
    import asyncpg

    game = played

    async def fetch(query, *args, **kwargs):
        raise asyncpg.UndefinedTableError("relation \"pet_album\" does not exist")

    monkeypatch.setattr(game.bot.db, "fetch", fetch)
    assert await rarest.album_cards(game.bot) == []

async def test_an_old_petowner_and_pets_without_the_new_columns(played, monkeypatch):
    game = played
    """Without the merchant's / missions' / cosmetic columns the query names none of them."""
    sql = rarest._sql(upgrades=False, big=False, cosmetics=False, frames=False)
    for column in ("STABLE_PLACES", "EGG_POUCH", "POUCH_PET_ID", "PET_ID_ALT5", "SEAL", "HOLO", "FRAME"):
        assert column not in sql
    assert "PET_ID_ALT4" in sql and "BIG_POUCH" not in rarest._sql(upgrades=True, big=False, cosmetics=True,
                                                                    frames=False)
    full = rarest._sql(upgrades=True, big=True, cosmetics=True, frames=True)
    assert all(column in full for column in ("PET_ID_ALT10", "POUCH_PET_ID2", "p.SEAL", "p.HOLO_PARTIAL"))
    # The reduced query runs on the real tables and finds the same pets.
    db = game.bot.db
    await add_owner(db, 101, 1, pet_id_alt4=2)
    await add_pet(db, 1)
    await add_pet(db, 2, pet_lvl=2, shiny=True)
    rows = await db.fetch(sql)
    assert sorted(pets._int(row["pet_id"]) for row in rows) == [1, 2]
    assert rarest.pick(rows).pet["pet_id"] == 2


# -- what is shown -------------------------------------------------------------------------------

async def test_the_rarest_is_shown_with_its_card_value_and_its_owner_without_a_ping(played, monkeypatch):
    game = played
    db = game.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 7)
    await add_pet(db, 7, pet_name="Ognik", type="Dragon", pet_lvl=3, quality="Premium", shiny=True, variant="1")
    await add_owner(db, 999, 8)
    await add_pet(db, 8, pet_name="Mruczek")                                  # a plain egg
    sent = spy_sends(monkeypatch, game.channel)
    await run(game, ala, "!najrzadszy")
    message = game.channel.messages[-1]
    (embed,) = message.embeds
    assert embed.title == rarest.MSG_TITLE == "💠 Najrzadszy towarzysz Wordianu"
    points = albumrank.card_points({"type": "Dragon", "pet_lvl": 3, "shiny": True})
    assert points == 138
    assert embed.description == "\n".join([
        "**Smok Ognik**", "", "Gatunek: **Smok**", "Imię: **Ognik**", "Etap: **Poziom 3**", "Klasa: **Shiny**",
        "Wartość karty: **138 pkt**", f"Właściciel: <@{ala.id}>"])
    assert embed.colour.value == album.CLASS_COLOURS["S"] and embed.footer.text == rarest.MSG_FOOTER
    assert not re.search(r"\d", rarest.MSG_FOOTER)
    # The card is attached and the embed shows it; nobody is pinged by the answer.
    assert message.files and embed.image.url == f"attachment://{message.files[0]}"
    assert quiet(sent[-1]["allowed_mentions"])
    assert message.content == ""


async def test_an_egg_never_names_its_species(played):
    game = played
    db = game.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 7)
    await add_pet(db, 7, type="Void", quality="Mythic", mythic=True, pet_lvl=0, variant="0")
    await run(game, ala, "!najrzadszy")
    (embed,) = game.channel.messages[-1].embeds
    text = embed.description
    assert text.startswith("**Jajko**\n\n") and "Etap: **Jajko**" in text and "Klasa: **Mityczny**" in text
    assert "Gatunek" not in text and "Imię" not in text                      # (the default name is no name)
    for word in ("Void", "Pustk", pets.POLISH_TYPES.get("Void", "Void")):
        assert word not in text
    assert f"Wartość karty: **{albumrank.card_points({'type': 'Void', 'mythic': True})} pkt**" in text

    # A named egg: "Jajko Name", still without the species.
    await db.execute("UPDATE PETS SET PET_NAME = 'Kruczek' WHERE PET_ID = 7")
    await run(game, ala, "!najrzadszy")
    text = game.channel.messages[-1].embeds[0].description
    assert text.startswith("**Jajko Kruczek**\n\n") and "Imię: **Kruczek**" in text and "Gatunek" not in text


async def test_the_card_follows_the_card_rules_of_its_owner(played, monkeypatch):
    game = played
    """A supporter's ornaments are on the card and named; a non-supporter's card shows the base look."""
    db = game.bot.db
    ala = game.add_member("Ala")                                              # does not support
    await add_owner(db, ala.id, 7)
    await add_pet(db, 7, pet_name="Iskra", type="Cat", pet_lvl=2, shiny=True, seal=3, holo=True, frame="S1")
    drawn: list = []

    async def card(source, look, cache_dir, *, max_bytes=None):
        drawn.append(look)
        return source

    monkeypatch.setattr(pets.petcards, "card", card)
    await run(game, ala, "!najrzadszy")
    text = game.channel.messages[-1].embeds[0].description
    row = {"type": "Cat", "pet_lvl": 2, "shiny": True, "seal": 3, "holo": True, "frame": "S1"}
    value = albumrank.card_points(row)
    assert value == (10 + 36 + 36 + 90 + 100) * 2                              # the stored card is the value
    assert f"Wartość karty: **{value} pkt**" in text
    assert drawn[-1] == petcards.base_look(row)                              # the base frame of the class only
    assert "Pieczęć" not in text and "Folia" not in text and "Ramka" not in text

    ala.roles.append(game.guild.add_role(PATRON))                             # now a supporter
    await run(game, ala, "!najrzadszy")
    text = game.channel.messages[-1].embeds[0].description
    assert drawn[-1] == petcards.look_of(row) and drawn[-1].seal == 3 and drawn[-1].foil == petcards.FOIL_FULL
    for line in pets.ornament_lines(row):
        assert line in text
    assert f"Wartość karty: **{value} pkt**" in text


async def test_an_empty_game_gets_one_short_line(played):
    game = played
    ala = game.add_member("Ala")
    await add_pet(game.bot.db, 7)                                             # nobody holds it
    await run(game, ala, "!najrzadszy")
    assert game.channel.messages[-1].content == rarest.MSG_NOBODY and game.channel.messages[-1].embeds == []


async def test_a_pet_without_a_picture_is_shown_without_one(played):
    game = played
    db = game.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 7)
    await add_pet(db, 7, pet_lvl=1, variant="999")                            # no such picture
    await run(game, ala, "!najrzadszy")
    message = game.channel.messages[-1]
    assert message.files == [] and message.embeds[0].image.url is None
    assert f"Właściciel: <@{ala.id}>" in message.embeds[0].description


# -- the panel button and the gates ---------------------------------------------------------------

def test_the_panel_button_sits_next_to_the_rankings_with_its_permanent_id():
    view = hub.HubView()
    try:
        children = list(view.children)
        button = next(item for item in children if item.custom_id == hub.RAREST_ID)
        assert hub.RAREST_ID == "altermmo:hub:rarest" and button.label == "Najrzadszy towarzysz"
        assert str(button.emoji) == "💠" and button.style is discord.ButtonStyle.secondary and button.row == 2
        labels = [item.label for item in children]
        assert labels.index("Najrzadszy towarzysz") == labels.index("Rankingi") + 1
        rows = [item.row for item in children]
        assert all(rows.count(row) <= 5 for row in set(rows)) and len(children) <= 25
        from altermmo.features import guide

        assert "💠 **Najrzadszy towarzysz** - " in guide.BUTTONS_TEXT
    finally:
        view.stop()


async def test_the_button_posts_what_the_typed_command_posts(played):
    game = played
    db = game.bot.db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await add_owner(db, ala.id, 7)
    await add_pet(db, 7, pet_name="Burek", pet_lvl=2, shiny=True)
    panel = await panel_on(game)
    before = len(game.channel.sent)
    click = await game.click(panel, ola, "Najrzadszy towarzysz")
    assert click.response.deferred and click.replies == []
    clicked = game.channel.sent[before:]
    await run(game, ola, "!najrzadszy")
    typed = game.channel.sent[before + len(clicked):]
    assert [shape(m) for m in clicked] == [shape(m) for m in typed] and len(clicked) == 1
    assert f"Właściciel: <@{ala.id}>" in clicked[0].embeds[0].description
    # The typed twin's alias works as well.
    await run(game, ola, "!najrzadszytowarzysz")
    assert shape(game.channel.messages[-1]) == shape(clicked[0])


async def test_the_button_and_the_command_wait_while_the_channel_is_busy(played, monkeypatch):
    game = played
    bot = game.bot
    ala = game.add_member("Ala")
    await add_owner(bot.db, ala.id, 7)
    await add_pet(bot.db, 7)
    panel = await panel_on(game)
    with bot.state.hold_busy("hunt"):
        busy = await game.click(panel, ala, "Najrzadszy towarzysz")
        assert busy.public == [f"<@{ala.id}> {ui.MSG_BUSY}"]
        await run(game, ala, "!najrzadszy")
        assert not any(message.embeds and message.embeds[0].title == rarest.MSG_TITLE
                       for message in game.channel.messages)
        # Under "read_only_free" displays work while busy - the button and the command alike.
        monkeypatch.setattr(bot, "settings", dataclasses.replace(bot.settings, busy_policy="read_only_free"))
        assert (await game.click(panel, ala, "Najrzadszy towarzysz")).replies == []
        assert game.channel.messages[-1].embeds[0].title == rarest.MSG_TITLE
        await run(game, ala, "!najrzadszy")
        assert game.channel.messages[-1].embeds[0].title == rarest.MSG_TITLE


async def test_nothing_is_posted_into_a_running_fight(played):
    game = played
    bot = game.bot
    bot.debug = False
    ala = game.add_member("Ala")
    await add_owner(bot.db, ala.id, 7)
    await add_pet(bot.db, 7)
    panel = await panel_on(game)
    await bot.state.set_boss_phase(BossPhase.FIGHTING)
    fight = asyncio.ensure_future(challenge.ask(bot, game.channel, "1. **Ala**: wpisz **miecz**",
                                                players=[ala], timeout=30))
    try:
        deadline = time.monotonic() + 3
        while not challenge.fight_on(game.channel):
            assert time.monotonic() < deadline
            await asyncio.sleep(0.005)
        posted = len(game.channel.sent)
        silent = await game.click(panel, ala, "Najrzadszy towarzysz")
        assert silent.response.deferred and silent.replies == []
        await run(game, ala, "!najrzadszy")
        assert game.channel.sent[posted:] == []
    finally:
        fight.cancel()
        await asyncio.gather(fight, return_exceptions=True)
    await run(game, ala, "!najrzadszy")
    assert game.channel.messages[-1].embeds[0].title == rarest.MSG_TITLE


async def test_a_database_outage_is_answered_like_every_display(played, monkeypatch):
    game = played
    ala = game.add_member("Ala")
    panel = await panel_on(game)

    async def down(bot):
        raise DatabaseUnavailable("no connection")

    monkeypatch.setattr(rarest, "candidates", down)
    assert (await game.click(panel, ala, "Najrzadszy towarzysz")).answers == [hub.MSG_DB_DOWN]
    assert game.bot.owner_log == []


def test_the_help_and_the_patch_note_name_it():
    from altermmo.cogs import help as help_cog
    from altermmo.features import patchnotes

    field = dict(help_cog.HELP_FIELDS)["🏆 Rankingi i rekordy"]
    assert "- !najrzadszy - " in field and len(field) <= 1024
    note = {item.id: item for item in patchnotes.load_notes()}[24]
    line = next(change for change in note.changes if "Najrzadszy towarzysz" in change)
    assert "**Panelu gry**" in line and not re.search(r"\d", line)
