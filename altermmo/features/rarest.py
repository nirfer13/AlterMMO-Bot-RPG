"""The rarest companion of Wordian: ``!najrzadszy`` and the Panel gry's "Najrzadszy towarzysz".

Owner's request of 2026-12-01: "Pod panelem gry daj też przycisk najrzadszy towarzysz i pokazuje
najrzadszego peta i wypisuje właściciela. Chodzi o punktację tę, która jest również w albumie."

* **Which pets** (:func:`candidates`): every companion that exists - the one at a player's side
  (``PETOWNER.PET_ID``, also while it is away on a mission: it is still his), the places of his
  stable he has (``PET_ID_ALT1`` .. ``PET_ID_ALT4``, and 5 .. 10 only up to ``STABLE_PLACES``, as
  the stable shows them) and the eggs in his pouch (``POUCH_PET_ID`` with ``EGG_POUCH``,
  ``POUCH_PET_ID2`` with ``BIG_POUCH`` too, as :func:`pets._pouch` reads them).  The legacy default
  row (player 0, pet 0) is nobody's.  A ``PETS`` row nobody holds is not a companion of anybody
  and is not shown.  A pet id that two owner rows name (a repaired accident) belongs to the first
  place found (at the side before the stable before the pouch, then the smaller player id).
  **And the cards of the albums** (owner, 2026-12-02: "bierz pod uwagę również towarzyszy, którzy
  nie zostali wrzuceni do albumu" - asked what was meant, he chose "Dolicz karty z albumu"): every
  ``PET_ALBUM`` entry - a supporter's sacrificed companion kept there - competes too, shown as
  "W albumie gracza <@id>" (:func:`album_cards`; an album that is not there yet counts nothing).
* **The score** is EXACTLY the value of the pet's card in the album (:func:`albumrank.card_points`
  through its memo :class:`albumrank._Scorer`: the class, the frame, the seal, the foil and the
  stage multiplier) - nothing is computed here.  Like the album's value it is a property of the
  stored card: whether the owner supports right now does not change it (it only changes what his
  card SHOWS).  A pet the album could not score (a species the game does not know) is never the
  rarest.
* **Ties** (:func:`pick`): the higher level, then a living pet before an album card, then the older
  pet (the smaller ``PET_ID``).
* **Cost**: ONE query (only the columns the score and the card need, every held pet) and the score
  in Python in a worker thread - the same memo as the album's ranking, so a card is computed once
  per distinct look.  No class pre-filter: an ordinary pet with a rare seal and foil at level 3 is
  worth more than a plain shiny egg, so only the album's own score may decide.
* **What is shown** (:func:`show_rarest`): an embed with the pet's card (the card of
  ``!towarzysz``: :func:`pets._pet_card`, the owner's bond glow included; a rarer frame, the seal
  and the foil only while the owner supports - the card rules), its name, species and stage (an egg
  is "Jajko", never its species), class, the card's value as the album shows it and "Właściciel:
  <@id>" - nobody is pinged (``allowed_mentions`` none).  An empty game gets one short line.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

import asyncpg
import discord

from ..core import waiting
from . import album, albumrank, petcards, pets

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

# -- texts ---------------------------------------------------------------------------------------

MSG_TITLE = "💠 Najrzadszy towarzysz Wordianu"
MSG_NOBODY = "Nikt w Wordianie nie ma jeszcze towarzysza - może pierwszy będzie Twój? <:peepoBlush:984769061340737586>"
MSG_SPECIES = "Gatunek: **{species}**"
MSG_NAME = "Imię: **{name}**"
MSG_STAGE = "Etap: **{stage}**"
MSG_CLASS = "Klasa: **{tier}**"
MSG_OWNER = "Właściciel: <@{owner_id}>"
#: A card of an album (a sacrificed companion kept there) - since 2026-12-02.
MSG_ALBUM_OWNER = "W albumie gracza: <@{owner_id}>"
MSG_IN_ALBUM = "📔 Karta z albumu - ten towarzysz został poświęcony."
#: How the value is counted - no number and no ornament named (owner's spoiler rule).
MSG_FOOTER = ("Wartość karty liczona jak w albumie: im rzadsza karta i wyższy etap towarzysza, tym więcej punktów. "
              "Liczą się żywi towarzysze i karty z albumów.")
#: Nobody is pinged: the owner is named, not called.
QUIET = discord.AllowedMentions.none()


# -- the query -----------------------------------------------------------------------------------

#: The ``PETS`` columns the score (:data:`albumrank._SCORED_COLUMNS`) and the card (``pets._pet_image``,
#: ``petcards.look_of``) read - the cosmetic ones only when the table has them (:func:`_sql`).
_PET_COLUMNS = ("PET_ID", "PET_NAME", "PET_LVL", "QUALITY", "TYPE", "VARIANT", "SHINY", "ULTRA_SHINY", "MYTHIC")
#: Where a held pet is, in the order a pet named twice is given to (:func:`_places`).
PLACE_SIDE = 0
PLACE_POUCH = pets.STABLE_MAX_PLACES + 1


def _places(upgrades: bool, big: bool) -> list[tuple[int, str]]:
    """``(place, SQL of the pet id there)`` of one ``PETOWNER`` row ``o``.

    ``upgrades`` (:func:`pets.upgrades_available`): the stable places 5-10 (only those the player
    has) and the egg pouch; ``big`` (:func:`pets.mission_columns_available`): the Duża sakwa's egg.
    """
    places = [(PLACE_SIDE, "o.PET_ID")]
    places += [(place, f"o.PET_ID_ALT{place}") for place in range(1, pets.STABLE_BASE_PLACES + 1)]
    if upgrades:
        places += [(place, f"CASE WHEN o.STABLE_PLACES >= {place} THEN o.PET_ID_ALT{place} END")
                   for place in range(pets.STABLE_BASE_PLACES + 1, pets.STABLE_MAX_PLACES + 1)]
        places.append((PLACE_POUCH, "CASE WHEN o.EGG_POUCH IS TRUE THEN o.POUCH_PET_ID END"))
        if big:
            places.append((PLACE_POUCH + 1,
                           "CASE WHEN o.EGG_POUCH IS TRUE AND o.BIG_POUCH IS TRUE THEN o.POUCH_PET_ID2 END"))
    return places


def _sql(*, upgrades: bool, big: bool, cosmetics: bool, frames: bool, effects: bool = False,
         styles: bool = False) -> str:
    """The one query of :func:`candidates`: every held pet once, with its owner."""
    columns = list(_PET_COLUMNS)
    if cosmetics:
        columns += [column.upper() for column in pets.COSMETIC_COLUMNS]
        if frames:
            columns += [column.upper() for column in pets.FRAME_COLUMNS]
        if styles:   # (the foil's style: scored and drawn, petcards.style_of)
            columns += [column.upper() for column in pets.STYLE_COLUMNS]
    if effects:   # (the monster's effect, drawn on the card: petcards.effect_of)
        columns += [column.upper() for column in pets.EFFECT_COLUMNS]
    held = ", ".join(f"({place}, {value})" for place, value in _places(upgrades, big))
    return (f"SELECT DISTINCT ON (p.PET_ID) o.PLAYER_ID AS OWNER_ID, "
            + ", ".join(f"p.{column}" for column in columns)
            + f" FROM PETOWNER o CROSS JOIN LATERAL (VALUES {held}) AS h(PLACE, HELD)"
              " JOIN PETS p ON p.PET_ID = h.HELD"
              " WHERE o.PLAYER_ID > 0 AND h.HELD > 0"
              " ORDER BY p.PET_ID, h.PLACE, o.PLAYER_ID")


async def candidates(bot: "AlterBot") -> list[Any]:
    """Every held pet (one row each, ``owner_id`` + the pet's columns), then every album card
    (:func:`album_cards`).  Raises like every read."""
    upgrades, big = await pets._owner_shape(bot)
    cosmetics = await pets.cosmetics_available(bot)
    frames = cosmetics and await pets.frames_available(bot)
    effects = await pets.effect_columns_available(bot)
    styles = cosmetics and await pets.style_columns_available(bot)
    held = list(await bot.db.fetch(_sql(upgrades=upgrades, big=big, cosmetics=cosmetics, frames=frames,
                                        effects=effects, styles=styles)))
    return held + await album_cards(bot)


#: Every card of every album (the snapshot has the ``PETS`` column names: scored and drawn alike).
_SQL_ALBUM = f"SELECT * FROM {album.TABLE} WHERE PLAYER_ID > 0"


async def album_cards(bot: "AlterBot") -> list[dict[str, Any]]:
    """Every ``PET_ALBUM`` entry as a row of :func:`candidates`: its columns, ``owner_id`` (the
    album's player) and ``album_entry`` (its ``ENTRY_ID``).  An album table that is not there yet
    (made at the first sacrifice / start-up) holds nothing.  Raises like every other read."""
    try:
        rows = await bot.db.fetch(_SQL_ALBUM)
    except asyncpg.UndefinedTableError:
        return []
    return [{**dict(row), "owner_id": row["player_id"], "album_entry": row["entry_id"]} for row in rows]


def album_entry(row: Any) -> int | None:
    """The ``ENTRY_ID`` of an album card of :func:`candidates`; None for a living pet."""
    try:
        entry = row["album_entry"]
    except (KeyError, IndexError, TypeError):
        return None
    return None if entry is None else pets._int(entry)


# -- the choice ----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Rarest:
    """The rarest companion: its ``PETS`` row (as read by :func:`candidates`), owner and card value."""

    pet: Any
    owner_id: int
    points: int

    @property
    def in_album(self) -> bool:
        """True for a card of an album (a sacrificed companion), False for a living pet."""
        return album_entry(self.pet) is not None


def pick(rows: Iterable[Any]) -> Rarest | None:
    """The row whose album card is worth the most; ties: the higher level, then a living pet before an
    album card, then the smaller ``PET_ID``.

    None when no row scores (no pet at all, or only pets the album cannot score).  Never raises
    for a row: one the score cannot read is worth what :func:`albumrank.card_points` says.
    """
    score = albumrank._Scorer()
    best: tuple[tuple[int, int, bool, int], Any, int] | None = None
    for row in rows:
        try:
            _slot, points = score(row)
            key = (points, pets._int(row["pet_lvl"]), album_entry(row) is None, -pets._int(row["pet_id"]))
        except Exception:  # noqa: BLE001 - one odd row never hides the others
            log.exception("Rarest companion: pet row %r could not be scored.", row)
            continue
        if points <= 0:
            continue
        if best is None or key > best[0]:
            best = (key, row, points)
    if best is None:
        return None
    _key, row, points = best
    return Rarest(row, pets._int(row["owner_id"]), points)


async def find(bot: "AlterBot") -> Rarest | None:
    """The rarest companion of the game now (None: nobody has one).  Raises like every read."""
    rows = await candidates(bot)
    # (In a worker thread like the album's ranking: the event loop - a typed fight on another
    # channel - must not wait for the score of every pet.)
    return await asyncio.to_thread(pick, rows)


# -- showing it ----------------------------------------------------------------------------------

def rarest_embed(found: Rarest, *, cosmetics: bool) -> discord.Embed:
    """The embed of the rarest companion (its card is attached by :func:`show_rarest`).

    ``cosmetics``: whether the owner's rarer frame, seal and foil are shown (he supports) - they
    are named in words then, as under ``!towarzysz``.  An egg never names its species.
    """
    pet = found.pet
    tier = petcards.tier_of(pet)
    level = pets._int(pet["pet_lvl"])
    name = album.shown_name(pet) if album._named(pet) else ""
    if level == 0:
        headline = f"{album.STAGE_EGG} {name}" if name else album.STAGE_EGG
        lines = []
    else:
        species = album.species_name(str(pet["type"]))
        headline = f"{species} {name}" if name else species
        lines = [MSG_SPECIES.format(species=species)]
    if name:
        lines.append(MSG_NAME.format(name=name))
    lines += [MSG_STAGE.format(stage=album.stage_name(level)), MSG_CLASS.format(tier=album.CLASS_NAMES[tier])]
    if cosmetics:
        lines += pets.ornament_lines(pet)
    if found.in_album:
        lines.append(MSG_IN_ALBUM)
    owner = MSG_ALBUM_OWNER if found.in_album else MSG_OWNER
    lines += [albumrank.MSG_CARD_VALUE.format(points=albumrank.points_text(found.points)),
              owner.format(owner_id=found.owner_id)]
    embed = discord.Embed(title=MSG_TITLE, description=f"**{headline}**\n\n" + "\n".join(lines),
                          color=album.CLASS_COLOURS[tier])
    embed.set_footer(text=MSG_FOOTER)
    return embed


async def show_rarest(scene: "Scene") -> bool:
    """``!najrzadszy`` / the panel's "Najrzadszy towarzysz": the rarest companion, publicly.

    False when nobody has a companion (one short line instead).  A card that cannot be drawn
    never stops the answer (it is then the plain picture, or no picture).  A database outage
    raises :class:`DatabaseUnavailable` like every display (answered by the caller).
    """
    bot = scene.bot
    found = await find(bot)
    if found is None:
        await scene.send(MSG_NOBODY)
        return False
    pet = found.pet
    cosmetics = pets.ornaments_of(pet).any and await pets._is_supporter(bot, found.owner_id)
    source = pets._pet_image(pet)
    if source is not None and not source.is_file():
        log.warning("Rarest companion %s has no picture (%s); shown without one.", pet["pet_id"], source)
        source = None
    embed = rarest_embed(found, cosmetics=cosmetics)
    async with waiting.notice(scene.channel) as wait:
        image = await pets._pet_card(bot, getattr(scene.channel, "guild", None), pet, source, cosmetics=cosmetics,
                                     wait=wait, bond_level=0 if found.in_album else await pets._bond_level(
                                         bot, found.owner_id, pet))
        files = {}
        if image is not None:
            embed.set_image(url=f"attachment://{image.name}")
            files = {"file_path": image}
        await scene.send(embed=embed, allowed_mentions=QUIET, **files)
    log.info("Rarest companion shown: pet %s of %s (%s points).", pet["pet_id"], found.owner_id, found.points)
    return True
