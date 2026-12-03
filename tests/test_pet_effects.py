"""Monster-specific effects on the companions' cards: Mgła cienia (Żniwiarz) and Kaligrafia skryby (Kronikarz).

Owner, 2026-12-03: "dorzuciłem jeszcze mgłę i kaligrafię, które mogą się pojawiać jako efekty na towarzyszach.
Kaligrafia ... jest dostępna tylko po wypadnięciu towarzysza z kronikarza, tego potężnego bossa, a mgła z potwora
po poświęceniu. To są takie dwa wyjątkowe elementy kosmetyczne, które lecą tylko z konkretnych potworów."
"""

from __future__ import annotations

import discord
import pytest

from altermmo.core import guards
from altermmo.core.state import BossInfo
from altermmo.features import album, boss, daily, deity, petcards, pets, rarest, reaper

from test_items import run
from test_pets import add_owner, add_pet, owner_row, pet_row
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here (unless a test says so)

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


def administrator(game, name: str = "Alter"):
    member = game.add_member(name)
    member.guild_permissions = discord.Permissions(administrator=True)
    return member


@pytest.fixture(autouse=True)
def _always(monkeypatch):
    """Every egg made inside ``egg_effect`` gets it here (conftest switches the owner's 10 % off elsewhere)."""
    for effect in list(pets.EFFECT_CHANCE):
        monkeypatch.setitem(pets.EFFECT_CHANCE, effect, 100.0)


def test_the_owner_s_chance_is_10_percent():
    """Owner, 2026-12-03: "Szansa na efekt z mgłą albo kaligrafią to jakieś 10%"."""
    import importlib.util

    source = importlib.util.find_spec("altermmo.features.pets").origin
    text = open(source, encoding="utf-8").read()
    assert 'EFFECT_CHANCE: dict[str, float] = {"mgla": 10.0, "kaligrafia": 10.0}' in text


@pytest.fixture
def looks(monkeypatch, tmp_path):
    """The renderer replaced: notes the look of every card asked for."""
    asked: list = []

    async def card(source, look, cache_dir, *, max_bytes=petcards.DEFAULT_MAX_BYTES):
        asked.append(look)
        if look.plain:
            return source
        made = tmp_path / f"card-{len(asked)}.gif"
        made.write_bytes(b"a card")
        return made

    monkeypatch.setattr(pets.petcards, "card", card)
    return asked


# -- the card (petcards.py) -----------------------------------------------------------------------


def test_the_effects_and_their_files():
    assert set(petcards.EFFECTS) == {"mgla", "kaligrafia"}
    assert petcards.EFFECTS["mgla"].name == "Mgła cienia" and petcards.EFFECTS["kaligrafia"].name == "Kaligrafia skryby"
    for effect in petcards.EFFECTS.values():
        path = petcards.ASSETS / effect.file
        assert path.is_file()
        if Image is not None:
            with Image.open(path) as picture:
                assert picture.size == (512, 512) and picture.n_frames == 128
                assert picture.info.get("duration") == petcards.EFFECT_FRAME_MS


@pytest.mark.parametrize(("stored", "effect"), [
    ("mgla", "mgla"), (" Kaligrafia ", "kaligrafia"), ("", ""), (None, ""), ("ogien", ""), (5, ""),
])
def test_effect_of_a_row(stored, effect):
    assert petcards.effect_of({"effect": stored}) == effect
    assert petcards.effect_of({}) == "" and petcards.effect_of(None) == ""


def test_the_layer_order_is_the_owner_s():
    """Portrait, holo, effect, frame, bond, seal."""
    animated = next(frame for frame in petcards.FRAMES.values() if frame.animated and frame.tier == "U")
    look = petcards.Look(frame=animated.id, seal=2, foil=petcards.FOIL_FULL, bond=1, effect="mgla")
    names = [path.relative_to(petcards.ASSETS).as_posix() for path in petcards._overlays(look)]
    assert names == [petcards.HOLO_FILE, "effects/mgla-cienia.apng", animated.file,
                     petcards.BOND_FILES[1][1], "seal-2.png"]
    assert not petcards.Look(effect="kaligrafia").plain and petcards._moves(petcards.Look(effect="kaligrafia"))
    assert petcards._bond_moves(petcards.Look(bond=1, effect="mgla"))       # (the card moves: the bond's APNG)
    with pytest.raises(petcards.CardError):
        petcards._overlays(petcards.Look(effect="ogien"))


def test_an_effect_changes_the_cache_name_and_no_effect_keeps_the_old_one():
    source = petcards.ASSETS.parent / "pets" / "Cat" / "0.png"
    plain_stem = petcards._stem(source, petcards.Look(seal=1), 1000)
    assert plain_stem == petcards._stem(source, petcards.Look(seal=1, effect=""), 1000)
    with_effect = petcards._stem(source, petcards.Look(seal=1, effect="mgla"), 1000)
    assert with_effect != plain_stem and "-fxmgla-" in with_effect
    assert with_effect != petcards._stem(source, petcards.Look(seal=1, effect="kaligrafia"), 1000)


@pytest.mark.skipif(Image is None, reason="Pillow is not installed")
def test_a_still_pet_with_an_effect_is_the_effect_s_animation(tmp_path):
    source = tmp_path / "kot.png"
    Image.new("RGB", (96, 96), (20, 120, 40)).save(source)
    card = petcards.render(source, petcards.Look(effect="mgla"), tmp_path / "cache")
    assert card.suffix == ".gif"
    with Image.open(card) as picture:
        assert picture.n_frames == 128 and picture.size == (96, 96)
        assert picture.info.get("duration") == 50
        picture.seek(64)
        bottom = picture.convert("RGB").getpixel((48, 88))
    assert bottom != (20, 120, 40)                                        # the mist lies at the bottom
    assert petcards.render(source, petcards.Look(effect="mgla"), tmp_path / "cache") == card   # cached


# -- the words and the card of a pet (pets.py) ---------------------------------------------------


@pytest.mark.parametrize("level", [0, 3])
def test_the_effect_is_named_for_everybody_on_an_egg_and_a_pet(level):
    row = {"pet_id": 5, "pet_name": "Towarzysz", "pet_lvl": level, "pet_skills": 3, "quality": "Standard",
           "type": "Cat", "variant": "0", "shiny": False, "ultra_shiny": False, "mythic": False, "crit_perc": 0,
           "replace_perc": 0, "def_perc": 0, "drop_perc": 0, "lowhp_perc": 0, "slow_perc": 0, "init_perc": 0,
           "detection": False, "effect": "kaligrafia"}
    items = {"reroll_scroll": 1, "reroll_scroll_shard": 2}
    for cosmetics in (True, False):
        text = pets._pet_embed(1, row, items, cosmetics=cosmetics).description
        assert "✨ Efekt: **Kaligrafia skryby**" in text
        assert pets.MSG_COSMETICS_HIDDEN not in text                       # (an effect is no supporter's ornament)
    assert "Efekt" not in pets._pet_embed(1, {**row, "effect": ""}, items).description
    assert pets.ornaments_of(row).any is False


async def test_the_card_of_somebody_who_does_not_support_shows_the_effect(game_db, looks):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, pet_lvl=2, effect="mgla", seal=3, holo=True)
    assert await pets.show_pet(game.scene(ala), ala) is True
    look = looks[-1]
    assert look.effect == "mgla" and look.seal == 0 and not look.foil        # earned yes, the supporter's no
    assert "✨ Efekt: **Mgła cienia**" in game.channel.messages[-1].embeds[0].description


# -- who gives it ---------------------------------------------------------------------------------


async def test_an_egg_made_in_the_block_gets_the_effect_and_the_channel_hears_it(game_db):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    with pets.egg_effect("mgla"):
        assert pets.current_effect() == "mgla"
        assert await pets.assign_pet(game.scene(ala), ala) is True
    assert pets.current_effect() == ""
    pet_id = (await owner_row(db, ala.id))["pet_id"]
    assert (await pet_row(db, pet_id))["effect"] == "mgla"
    assert game.channel.contains(pets.MSG_EFFECT_GIVEN["mgla"].format(player_id=ala.id))


async def test_an_egg_into_the_pouch_gets_it_too(game_db):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 1, egg_pouch=True)
    await add_pet(db, 1, pet_lvl=3)
    with pets.egg_effect("kaligrafia"):
        assert await pets.assign_pet(game.scene(ala), ala) == pets.INTO_POUCH
    egg = (await owner_row(db, ala.id))["pouch_pet_id"]
    assert (await pet_row(db, egg))["effect"] == "kaligrafia" and (await pet_row(db, 1))["effect"] == ""


async def test_outside_the_block_no_egg_gets_an_effect(game_db):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    assert await pets.assign_pet(game.scene(ala), ala) is True
    pet_id = (await owner_row(db, ala.id))["pet_id"]
    assert (await pet_row(db, pet_id))["effect"] == ""
    assert not game.channel.contains("Mgła cienia") and not game.channel.contains("Kaligrafia")


async def test_a_mythic_gift_in_the_block_gets_it(game_db):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    with pets.egg_effect("kaligrafia"):
        assert await pets.give_mythic_egg(game.scene(ala), ala, "Nereth") is True
    pet_id = (await owner_row(db, ala.id))["pet_id"]
    row = await pet_row(db, pet_id)
    assert row["type"] == "Nereth" and row["effect"] == "kaligrafia"
    assert game.channel.contains(pets.MSG_EFFECT_GIVEN["kaligrafia"].format(player_id=ala.id))


async def test_eggs_placed_by_missions_stories_and_the_mine_never_get_it(game_db):
    """Only ``assign_pet`` (drops) and ``give_mythic_egg`` read the block - even nested in it, place_egg does not."""
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    with pets.egg_effect("mgla"):
        egg = pets.roll_egg(ala)
        placed = await pets.place_egg(game.scene(ala), ala, egg, pets.EGG_TO_ROOM)
    assert placed.done and (await pet_row(db, placed.pet_id))["effect"] == ""


async def test_a_chance_below_100_draws_once(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    monkeypatch.setitem(pets.EFFECT_CHANCE, "mgla", 50.0)
    egg: dict = {}
    monkeypatch.setattr(pets.random, "random", lambda: 0.6)
    with pets.egg_effect("mgla"):
        assert pets._stamp_effect(egg) == "" and "EFFECT" not in egg
    monkeypatch.setattr(pets.random, "random", lambda: 0.4)
    with pets.egg_effect("mgla"):
        assert pets._stamp_effect(egg) == "mgla" and egg["EFFECT"] == "mgla"
    monkeypatch.setitem(pets.EFFECT_CHANCE, "mgla", 100.0)
    monkeypatch.setattr(pets.random, "random", lambda: (_ for _ in ()).throw(AssertionError("no draw at 100")))
    with pets.egg_effect("mgla"):
        assert pets._stamp_effect({}) == "mgla"
    with pets.egg_effect("ogien"):                                       # (an unknown id is nothing)
        assert pets.current_effect() == "" and pets._stamp_effect({}) == ""


async def test_the_reaper_s_drop_brings_the_mist_and_nothing_after_it(game, monkeypatch):
    seen: list = []

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        seen.append(pets.current_effect())
        return ""

    async def ash(self):
        return True

    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    monkeypatch.setattr(reaper.Reaper, "_store_ash", ash)
    ala = game.add_member("Ala")
    await reaper.Reaper(game.scene(ala), ala, "")._prize()
    assert seen == ["mgla"] and pets.current_effect() == ""


async def test_the_kronikarz_s_loot_and_gift_bring_the_calligraphy(game_db, monkeypatch):
    from test_deity import fighter, panel, writes

    seen: list = []

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        seen.append(("loot", pets.current_effect()))
        return ""

    async def give_mythic_egg(scene, member, species):
        seen.append(("gift", pets.current_effect()))
        return True

    monkeypatch.setattr(boss, "rand_loot", rand_loot)
    monkeypatch.setattr(pets, "give_mythic_egg", give_mythic_egg)
    monkeypatch.setattr(deity, "roll_pet", lambda: True)
    panel(game_db)
    ala = await fighter(game_db)
    writes(game_db, ala, transform=lambda text: text.lower().replace(",", ""))
    result = await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    assert result.won and seen == [("loot", "kaligrafia"), ("gift", "kaligrafia")]
    assert pets.current_effect() == ""


async def test_a_normal_hunt_and_boss_drop_give_no_effect(game_db, monkeypatch):
    game, db = game_db, game_db.bot.db
    egg = {"id": boss.LOOT_EGG, "descr": "Jajko", "weight": 100}
    for module in (daily, boss):
        monkeypatch.setattr(module, "_loot_table", lambda rarity: [dict(egg)])
        member = game.add_member(f"Gracz{module.__name__[-4:]}")
        await module.rand_loot(game.scene(member), 1, member, 0)
        pet_id = (await owner_row(db, member.id))["pet_id"]
        assert pet_id > 0 and (await pet_row(db, pet_id))["effect"] == ""


# -- the album, the rarest, the admin --------------------------------------------------------------


async def test_the_album_keeps_the_effect(game_db):
    db = game_db.bot.db
    await add_pet(db, 7, pet_lvl=3, effect="mgla")
    row = await pet_row(db, 7)
    async with db.transaction() as con:
        entry_id = await album.keep(con, 4242, row)
    kept = await db.fetchrow("SELECT * FROM PET_ALBUM WHERE ENTRY_ID = $1", entry_id)
    assert kept["effect"] == "mgla"
    assert "efekt „Mgła cienia”" in album.card_words(kept)
    assert album.LATER_DEFAULTS["EFFECT"] == ""


async def test_the_rarest_reads_the_effect_for_the_card(game_db):
    db = game_db.bot.db
    await add_owner(db, 9, 5)
    await add_pet(db, 5, pet_lvl=2, effect="kaligrafia")
    rows = await rarest.candidates(game_db.bot)
    held = [row for row in rows if int(row["pet_id"]) == 5]
    assert held and held[0]["effect"] == "kaligrafia"
    assert "p.EFFECT" not in rarest._sql(upgrades=True, big=True, cosmetics=True, frames=True)


async def test_admin_sets_and_clears_the_effect(game_db):
    game, db = game_db, game_db.bot.db
    await game.bot.load_extension("altermmo.cogs.pets")
    for channel in game.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
        channel.permissions_for = lambda member: member.guild_permissions
    guards._last_notice.clear()
    alter, ala, ola = administrator(game), game.add_member("Ala"), game.add_member("Ola")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, pet_lvl=1)
    await add_owner(db, ola.id, 0)

    def said() -> str:
        return game.channel.messages[-1].content

    await run(game, ala, f"!DajEfekt <@{ala.id}> mgla")                       # not an administrator
    assert (await pet_row(db, 5))["effect"] == ""
    await run(game, alter, f"!DajEfekt <@{ala.id}> mgla")
    assert (await pet_row(db, 5))["effect"] == "mgla" and "efekt **Mgła cienia**" in said()
    await run(game, alter, f"!DajEfekt {ala.id} Kaligrafia")
    assert (await pet_row(db, 5))["effect"] == "kaligrafia"
    await run(game, alter, f"!DajEfekt {ala.id} ogien")
    assert (await pet_row(db, 5))["effect"] == "kaligrafia" and "Nie ma efektu **ogien**" in said()
    await run(game, alter, f"!DajEfekt {ala.id} brak")
    assert (await pet_row(db, 5))["effect"] == "" and "nie ma już efektu" in said()
    await run(game, alter, f"!DajEfekt <@{ola.id}> mgla")
    assert "nie ma przy sobie towarzysza" in said()
    await run(game, alter, "!DajEfekt kto mgla")
    assert said() == "Podaj gracza: **!DajEfekt @gracz mgla** (albo jego ID)."


def test_a_missing_effect_column_gets_its_own_start_up_note():
    """(Review 2026-12-03) The owner is told - and not by the aura's or the album's note."""
    from altermmo import bot as bot_module
    from altermmo import schema

    pets_only = bot_module.new_columns_note(["x"], [schema.missing_column("pets", "effect")])
    assert pets_only == bot_module.MSG_EFFECT_COLUMNS_FAILED.format(problems="x")
    album_only = bot_module.new_columns_note(["x"], [schema.missing_column("pet_album", "effect")])
    assert album_only == bot_module.MSG_ALBUM_EFFECT_COLUMNS_FAILED.format(problems="x")
    assert "aur" not in album_only
    # (A whole table that failed - the effect AND older columns - has the older, broader note: all or none.)
    both = bot_module.new_columns_note(["x"], [schema.missing_column("pets", "effect"),
                                               schema.missing_column("pets", "aura")])
    assert both == bot_module.MSG_AURA_COLUMNS_FAILED.format(problems="x")
