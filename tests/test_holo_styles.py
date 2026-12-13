"""Rarer styles of the Holo foil: Pryzmat, Widmowy pył, Płynny opal, Złoty szlif.

Owner, 2026-12-13: "Dorzuć nowe ramki, które wrzuciłem do grafik. Są to rzadsze alternatywy holo." - the package
``AlterMMO-4-efekty-holo-v2.zip``: four light layers, each one "na miejsce dotychczasowej folii holo".  A style is
a kind of foil: it is rolled only for an egg whose foil roll gave a foil (partial or full), drawn instead of
``holo.apng`` and shown (and hidden) exactly like the foil - a supporter's cosmetic.
"""

from __future__ import annotations

import discord
import pytest

from altermmo.core import guards
from altermmo.features import album, albumrank, petcards, pets, rarest

from test_items import run
from test_pet_cosmetics import FULL, NONE, PARTIAL, crafter, dice
from test_pets import add_owner, add_pet, pet_row, rig
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here (unless a test says so)

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


def administrator(game, name: str = "Alter"):
    member = game.add_member(name)
    member.guild_permissions = discord.Permissions(administrator=True)
    return member


# -- the catalogue and the card (petcards.py) -------------------------------------------------------


def test_the_styles_and_their_files():
    assert [style.name for style in petcards.HOLO_STYLES.values()] == [
        "Pryzmat", "Widmowy pył", "Płynny opal", "Złoty szlif"]
    for style in petcards.HOLO_STYLES.values():
        path = petcards.ASSETS / style.file
        assert path.is_file()
        if Image is not None:
            with Image.open(path) as picture:       # the format of holo.apng: 64 x 50 ms, RGBA
                assert picture.size == (512, 512) and picture.mode == "RGBA" and picture.n_frames == 64
                assert picture.info.get("duration") == petcards.HOLO_FRAME_MS


@pytest.mark.parametrize(("stored", "style"), [
    ("pryzmat", "pryzmat"), (" Zloty_Szlif ", "zloty_szlif"), ("", ""), (None, ""), ("tecza", ""), (3, ""),
])
def test_style_of_a_row(stored, style):
    assert petcards.style_of({"holo_style": stored}) == style
    assert petcards.style_of({}) == "" and petcards.style_of(None) == ""


def test_a_style_is_a_kind_of_foil():
    assert petcards.Look(style="pryzmat").style == ""                         # no foil: nothing
    assert petcards.Look(style="pryzmat").plain
    assert petcards.Look(foil=PARTIAL, style="pryzmat").style == "pryzmat"
    row = {"holo": False, "holo_partial": False, "holo_style": "pryzmat"}
    assert petcards.look_of(row) == petcards.Look()
    assert petcards.look_of({**row, "holo": True}) == petcards.Look(foil=FULL, style="pryzmat")
    assert petcards.base_look({**row, "holo": True}) == petcards.Look()       # hidden with the foil


def test_the_style_is_drawn_in_place_of_the_holo():
    animated = next(frame for frame in petcards.FRAMES.values() if frame.animated and frame.tier == "S")
    look = petcards.Look(frame=animated.id, seal=1, foil=FULL, style="zloty_szlif", effect="mgla")
    names = [path.relative_to(petcards.ASSETS).as_posix() for path in petcards._overlays(look)]
    assert names == ["holo/zloty-szlif.apng", "effects/mgla-cienia.apng", animated.file, "seal-1.png"]
    plain = petcards.Look(foil=FULL)
    assert [path.name for path in petcards._overlays(plain)] == [petcards.HOLO_FILE]
    with pytest.raises(petcards.CardError):
        petcards._overlays(petcards.Look(foil=FULL, style="tecza"))


def test_a_style_changes_the_cache_name_and_no_style_keeps_the_old_one():
    source = petcards.ASSETS.parent / "pets" / "Cat" / "0.png"
    holo = petcards._stem(source, petcards.Look(foil=FULL), 1000)
    assert holo == petcards._stem(source, petcards.Look(foil=FULL, style=""), 1000)
    styled = petcards._stem(source, petcards.Look(foil=FULL, style="plynny_opal"), 1000)
    assert styled != holo and "-holo_plynny_opal-" in styled
    assert petcards._CARD_NAME.fullmatch(styled + ".gif")
    assert styled != petcards._stem(source, petcards.Look(foil=PARTIAL, style="plynny_opal"), 1000)


@pytest.mark.skipif(Image is None, reason="Pillow is not installed")
@pytest.mark.parametrize("foil", [FULL, PARTIAL])
def test_a_card_with_a_style_moves_like_the_holo(tmp_path, foil):
    source = tmp_path / "kot.png"
    Image.new("RGB", (96, 96), (20, 60, 40)).save(source)
    card = petcards.render(source, petcards.Look(foil=foil, style="pryzmat"), tmp_path / "cache")
    assert card.suffix == ".gif"
    with Image.open(card) as picture:
        assert picture.n_frames == 64 and picture.size == (96, 96)
    other = petcards.render(source, petcards.Look(foil=foil), tmp_path / "cache")
    assert other != card


@pytest.mark.parametrize(("foil", "style", "words"), [
    (FULL, "pryzmat", "Holo pełne „Pryzmat”"), (PARTIAL, "widmowy_pyl", "Holo częściowe „Widmowy pył”"),
    (FULL, "", "Holo pełne"), (FULL, "tecza", "Holo pełne"), (NONE, "pryzmat", ""),
])
def test_the_foil_in_words(foil, style, words):
    assert petcards.foil_label(foil, style) == words


# -- the roll (pets.py) -----------------------------------------------------------------------------


def test_the_style_table():
    assert pets.STYLE_ROLL_BELOW == (
        (80, "pryzmat"), (140, "widmowy_pyl"), (180, "plynny_opal"), (200, "zloty_szlif"))
    assert albumrank.STYLE_PERCENT == {ident: style.share / 10 for ident, style in petcards.HOLO_STYLES.items()}


@pytest.mark.parametrize(("roll", "style"), [
    (0, "pryzmat"), (79, "pryzmat"), (80, "widmowy_pyl"), (139, "widmowy_pyl"), (140, "plynny_opal"),
    (179, "plynny_opal"), (180, "zloty_szlif"), (199, "zloty_szlif"), (200, ""), (999, ""),
])
def test_style_roll_boundaries(monkeypatch, roll, style):
    asked = dice(monkeypatch, 500, 0, roll)
    assert pets._roll_cosmetics() == pets.Rolled(0, FULL, "", style)
    assert asked == [(1000,), (1000,), (1000,)]               # seal, foil, then the style


def test_no_foil_no_style_roll(monkeypatch):
    asked = dice(monkeypatch, 500, 500, 9999, 0)
    assert pets._roll_cosmetics("S") == pets.Rolled(0, NONE, "R7-A", "")
    assert asked == [(1000,), (1000,), (10000,)]               # (exactly the draws of before)
    asked = dice(monkeypatch, 500, 10, 9999, 180)
    assert pets._roll_cosmetics("S") == pets.Rolled(0, PARTIAL, "R7-A", "zloty_szlif")
    assert asked == [(1000,), (1000,), (10000,), (1000,)]      # the style comes after the frame


def test_a_supporter_s_egg_keeps_its_style(monkeypatch):
    rig(monkeypatch, randint=lambda low, high: 0)
    dice(monkeypatch, 500, 0, 0)
    egg = pets._roll_egg(crafter())
    assert egg["HOLO"] is True and egg["HOLO_STYLE"] == "pryzmat"
    dice(monkeypatch, 500, 10, 80)
    egg = pets._roll_egg(crafter())
    assert egg["HOLO_PARTIAL"] is True and egg["HOLO_STYLE"] == "widmowy_pyl"
    dice(monkeypatch, 500, 10, 0)
    egg = pets._roll_egg(crafter(), frames=False)                # the partial foil is lost, so is its style
    assert "HOLO_PARTIAL" not in egg and "HOLO_STYLE" not in egg
    dice(monkeypatch, 500, 500)
    assert "HOLO_STYLE" not in pets._roll_egg(crafter())         # no foil: no key at all


async def test_an_egg_is_stored_with_its_style_and_the_owner_hears_of_it(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    told: list[str] = []

    async def log_to_owner(text, *args, **kwargs):
        told.append(text)

    monkeypatch.setattr(game.bot, "log_to_owner", log_to_owner)
    monkeypatch.setattr(pets, "_roll_egg", lambda *args, **kwargs: {
        "TYPE": "Cat", "QUALITY": "Standard", "VARIANT": 0, "SHINY": False, "ULTRA_SHINY": False, "MYTHIC": False,
        "SEAL": 0, "HOLO": False, "FRAME": "", "HOLO_PARTIAL": True, "HOLO_STYLE": "zloty_szlif"})
    assert await pets.assign_pet(game.scene(ala), ala) is True
    pet_id = int(await db.fetchval("SELECT PET_ID FROM PETOWNER WHERE PLAYER_ID = $1", ala.id))
    assert (await pet_row(db, pet_id))["holo_style"] == "zloty_szlif"
    assert any("częściową folię Holo „Złoty szlif”" in text for text in told)


async def test_a_missing_style_column_loses_only_the_style(game_db):
    db = game_db.bot.db
    await db.execute("ALTER TABLE PETS DROP COLUMN HOLO_STYLE")
    egg = {"TYPE": "Cat", "QUALITY": "Standard", "VARIANT": 0, "SHINY": False, "ULTRA_SHINY": False,
           "MYTHIC": False, "SEAL": 2, "HOLO": True, "FRAME": "", "HOLO_PARTIAL": False, "HOLO_STYLE": "pryzmat"}
    async with db.transaction() as con:
        pet_id = await pets._insert_egg(con, egg)
    row = await pet_row(db, pet_id)
    assert row["holo"] is True and row["seal"] == 2 and "HOLO_STYLE" not in egg


# -- shown, hidden, kept, scored ---------------------------------------------------------------------


def test_the_statistics_name_the_style():
    row = {"seal": 0, "holo": True, "holo_partial": False, "holo_style": "plynny_opal"}
    assert pets.ornament_lines(row) == ["Folia: Holo „Płynny opal”"]
    assert pets.ornament_lines({**row, "holo": False, "holo_partial": True}) == [
        "Folia: Holo częściowe „Płynny opal”"]
    assert pets.ornament_lines({**row, "holo": False}) == []


async def test_the_album_keeps_and_names_the_style(game_db):
    db = game_db.bot.db
    await add_pet(db, 7, pet_lvl=2, holo=True, holo_style="pryzmat")
    async with db.transaction() as con:
        entry_id = await album.keep(con, 4242, await pet_row(db, 7))
    kept = await db.fetchrow("SELECT * FROM PET_ALBUM WHERE ENTRY_ID = $1", entry_id)
    assert kept["holo_style"] == "pryzmat"
    assert "Holo „Pryzmat”" in album.card_words(kept)
    assert album.LATER_DEFAULTS["HOLO_STYLE"] == ""


def test_a_style_is_worth_more_than_the_holo():
    base = {"type": "Cat", "pet_lvl": 0, "holo": True}
    holo = albumrank.foil_points(base)
    pryzmat = albumrank.foil_points({**base, "holo_style": "pryzmat"})
    gold = albumrank.foil_points({**base, "holo_style": "zloty_szlif"})
    assert holo == albumrank.bonus(0.1) and pryzmat == albumrank.bonus(0.008) and gold == albumrank.bonus(0.002)
    assert holo < pryzmat < gold
    partial = {**base, "holo": False, "holo_partial": True}
    assert albumrank.foil_points({**partial, "holo_style": "pryzmat"}) == albumrank.bonus(0.08)
    assert albumrank.foil_points({**base, "holo": False, "holo_style": "zloty_szlif"}) == 0   # no foil
    assert "holo_style" in albumrank._SCORED_COLUMNS
    assert ("HOLO_STYLE",) in albumrank._later_choices()


async def test_the_ranking_reads_the_style(game_db):
    db = game_db.bot.db
    await add_pet(db, 7, pet_lvl=1, holo=True, holo_style="zloty_szlif")
    async with db.transaction() as con:
        await album.keep(con, 4242, await pet_row(db, 7))
    rows = await albumrank._all_rows(db)
    assert rows and rows[0]["holo_style"] == "zloty_szlif"


async def test_the_rarest_reads_the_style(game_db):
    db = game_db.bot.db
    await add_owner(db, 9, 5)
    await add_pet(db, 5, pet_lvl=2, holo=True, holo_style="pryzmat")
    rows = await rarest.candidates(game_db.bot)
    held = [row for row in rows if int(row["pet_id"]) == 5]
    assert held and held[0]["holo_style"] == "pryzmat"
    assert "p.HOLO_STYLE" not in rarest._sql(upgrades=True, big=True, cosmetics=True, frames=True)


# -- the administrator ------------------------------------------------------------------------------


async def test_admin_sets_and_clears_the_style(game_db):
    game, db = game_db, game_db.bot.db
    await game.bot.load_extension("altermmo.cogs.pets")
    for channel in game.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
        channel.permissions_for = lambda member: member.guild_permissions
    guards._last_notice.clear()
    alter, ala, ola = administrator(game), game.add_member("Ala"), game.add_member("Ola")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, pet_lvl=1, holo=True)
    await add_owner(db, ola.id, 0)

    def said() -> str:
        return game.channel.messages[-1].content

    await run(game, ala, f"!DajStylHolo <@{ala.id}> pryzmat")                   # not an administrator
    assert (await pet_row(db, 5))["holo_style"] == ""
    await run(game, alter, f"!DajStylHolo <@{ala.id}> pryzmat")
    assert (await pet_row(db, 5))["holo_style"] == "pryzmat" and "stylu **Pryzmat**" in said()
    assert "nie ma folii" not in said()
    await run(game, alter, f"!DajStylHolo {ala.id} tecza")
    assert (await pet_row(db, 5))["holo_style"] == "pryzmat" and "Nie ma stylu **tecza**" in said()
    await run(game, alter, f"!DajStylHolo {ala.id} brak")
    assert (await pet_row(db, 5))["holo_style"] == "" and "zwykłą folię Holo" in said()
    await db.execute("UPDATE PETS SET HOLO = FALSE WHERE PET_ID = 5")
    await run(game, alter, f"!DajStylHolo {ala.id} Zloty_Szlif")
    assert (await pet_row(db, 5))["holo_style"] == "zloty_szlif" and "nie ma folii" in said()
    await run(game, alter, f"!DajStylHolo <@{ola.id}> pryzmat")
    assert "nie ma przy sobie towarzysza" in said()
    await run(game, alter, "!DajStylHolo kto")
    assert said() == "Podaj gracza i styl: **!DajStylHolo @gracz pryzmat** (albo ID gracza)."


def test_a_missing_style_column_gets_its_own_start_up_note():
    from altermmo import bot as bot_module
    from altermmo import schema

    pets_only = bot_module.new_columns_note(["x"], [schema.missing_column("pets", "holo_style")])
    assert pets_only == bot_module.MSG_STYLE_COLUMNS_FAILED.format(problems="x")
    album_only = bot_module.new_columns_note(["x"], [schema.missing_column("pet_album", "holo_style")])
    assert album_only == bot_module.MSG_ALBUM_STYLE_COLUMNS_FAILED.format(problems="x")
    assert "aur" not in album_only
