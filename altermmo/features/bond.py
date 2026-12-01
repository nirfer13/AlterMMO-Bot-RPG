"""Więź towarzysza: the bond a player builds with each of his companions (owner, 2026-11-29).

The owner's package ``discord-rpg-wiez-towarzysza.zip`` (``assets/petcards/bond/``,
notes in ``assets/petcards/source/wiez/``) and his rules:

* **every player with every companion**: the bond belongs to the PAIR (player,
  pet instance) - table :data:`TABLE`.  It stays with the instance through
  growing, the mirror, the stable and a break in the game; a pet that passes
  to another player (``!PrzypiszTowarzysza``) starts from nothing with him.
* **built in fights only** ("póki co"): a typed fight that was played to its
  end - won or lost, not interrupted - with a HATCHED pet at the fighter's
  side (not an egg, not a pet on a mission) is one shared day of that pair
  (:func:`after_fight`: the hunt, also in the Mroczny las; a boss alone or
  with a party; a duel; a floor of the tower).  At most one day per pair per
  game day (from 02:30 to 02:30, Warsaw - :func:`game_day`), whatever happens
  in between - the database decides it in one statement (:data:`_SQL_CREDIT`).
* **three stages, never named as such** (owner: "Nie zdradzaj nigdzie, że są
  3 etapy więzi"): :data:`STAGES` - after 3, 9 and 18 shared days (the
  package's proposal: about a month at 4-5 days of play a week).  Each stage
  makes the pet's OWN fight stats better by its rate (+3 / +6 / +10 %,
  only the highest reached counts, :func:`boosted`; the auras of the other
  pets are not multiplied, ``DETECTION`` is a yes/no).  Nothing ever shows
  a number, a stage or how many days are left: a player learns about the
  bond only when it grows - an embed (:func:`announce`) with the pet's card,
  which from then on carries the bond's glow (``petcards.Look.bond``).
* **the treat** (``Przysmak``, loot id :data:`LOOT_TREAT`, a small chance in
  ``config/mobLootConfig.json`` and ``config/lootConfig.json``): eaten at once
  by the hatched pet at the hunter's side, it raises the bond by one stage
  (:func:`feed_treat`).  No pet, an egg, a pet on a mission or a bond that is
  already whole: nothing drops (the drop line is left out, as a pet level of
  a pet at the top).  The embed of a treat comes after the drop embed
  (:func:`flush`).

The table is new (:data:`NEW_TABLES`, made at every start); until it is there
nothing is credited and every pet fights and looks as before
(:func:`table_ready`).  Nothing here ever stops a fight or a drop: a failure
is logged and the bond simply does not grow this time.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Iterable, Mapping

import discord

from ..core import clock

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

# -- the table ---------------------------------------------------------------------------

TABLE = "PET_BOND"

SCHEMA: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        PLAYER_ID NUMERIC NOT NULL,
        PET_ID    NUMERIC NOT NULL,
        DAYS      INT NOT NULL DEFAULT 0 CHECK (DAYS >= 0),
        LAST_DAY  DATE,
        PRIMARY KEY (PLAYER_ID, PET_ID))""",
)
#: New in v2: made at every start (``schema.create_new_tables``), and by :func:`table_ready`.
NEW_TABLES: tuple[str, ...] = SCHEMA
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = ()

#: Seconds after which a "the table is not there" is looked at again (as ``items.READY_RECHECK``).
READY_RECHECK = 600.0

# -- the rules ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stage:
    """One stage of the bond (internal - never shown as a stage)."""

    level: int        # 1.. (the card's overlay: ``petcards.BOND_FILES``)
    days: int         # shared days it takes in all
    rate: float       # the pet's own fight stats x (1 + rate)
    title: str        # the embed's title when it is reached
    text: str         # the embed's text ({name}: the pet, {player_id}: its owner)


STAGES: tuple[Stage, ...] = (
    Stage(1, 3, 0.03, "💗 Rodzi się więź",
          "**{name}** coraz śmielej trzyma się blisko Ciebie, <@{player_id}>. Wspólne walki zrobiły swoje - "
          "na karcie towarzysza pojawiła się delikatna, różowa poświata."),
    Stage(2, 9, 0.06, "💞 Więź się zacieśnia",
          "**{name}** nie odstępuje Cię już na krok, <@{player_id}>. Ufa Ci i walczy u Twojego boku "
          "z jeszcze większym zapałem - poświata na jego karcie jaśnieje."),
    Stage(3, 18, 0.10, "💖 Nierozerwalna więź",
          "Nic już nie rozdzieli Ciebie i **{name}**, <@{player_id}>. Wasze serca biją jednym rytmem - "
          "widać to na jego karcie."),
)
MAX_LEVEL = STAGES[-1].level
#: The loot id of the Przysmak (not an item of ``features/items.py``: it is eaten at once).
LOOT_TREAT = 40
#: The stats :func:`boosted` multiplies (the fight's numbers; ``DETECTION`` is a yes/no).
BOOSTED_STATS: tuple[str, ...] = ("CRIT_PERC", "REPLACE_PERC", "DEF_PERC", "DROP_PERC", "LOWHP_PERC",
                                  "SLOW_PERC", "INIT_PERC")
EMBED_COLOUR = 0xF2A7C3

_SQL_DAYS = f"SELECT DAYS FROM {TABLE} WHERE PLAYER_ID = $1 AND PET_ID = $2"
#: One shared day for the pair - only when its last day is not ``$3`` already.  No row: the update did
#: nothing (the day was credited before).  Atomic: two fights ending at once credit one day.
_SQL_CREDIT = f"""INSERT INTO {TABLE} (PLAYER_ID, PET_ID, DAYS, LAST_DAY) VALUES ($1, $2, 1, $3)
                  ON CONFLICT (PLAYER_ID, PET_ID) DO UPDATE SET DAYS = {TABLE}.DAYS + 1, LAST_DAY = EXCLUDED.LAST_DAY
                  WHERE {TABLE}.LAST_DAY IS NULL OR {TABLE}.LAST_DAY < EXCLUDED.LAST_DAY
                  RETURNING DAYS"""


def _next_days_sql(days: str) -> str:
    """SQL: the days of the next stage after ``days`` (``days`` itself at the top)."""
    cases = " ".join(f"WHEN {days} < {stage.days} THEN {stage.days}" for stage in STAGES)
    return f"CASE {cases} ELSE {days} END"


#: The treat: the pair goes up to the days of its next stage (no row: at the top already).
_SQL_TREAT = f"""INSERT INTO {TABLE} (PLAYER_ID, PET_ID, DAYS, LAST_DAY) VALUES ($1, $2, {STAGES[0].days}, NULL)
                 ON CONFLICT (PLAYER_ID, PET_ID) DO UPDATE SET DAYS = {_next_days_sql(TABLE + '.DAYS')}
                 WHERE {TABLE}.DAYS < {STAGES[-1].days}
                 RETURNING DAYS"""


def level_for(days: Any) -> int:
    """The stage (0 = none yet) of a pair with ``days`` shared days."""
    try:
        days = int(days or 0)
    except (TypeError, ValueError, ArithmeticError):
        return 0
    return max((stage.level for stage in STAGES if days >= stage.days), default=0)


def rate_for(level: int) -> float:
    """The rate of ``level`` (0.0 for none)."""
    return next((stage.rate for stage in STAGES if stage.level == level), 0.0)


def stage(level: int) -> Stage | None:
    return next((one for one in STAGES if one.level == level), None)


def game_day(at: datetime | None = None) -> date:
    """The game day of ``at`` (now): it starts at the daily reset, 02:30 Warsaw (``daily.DAILY_RESET_AT``)."""
    from .daily import DAILY_RESET_AT

    hour, minute = DAILY_RESET_AT
    return clock.previous_daily(hour, minute, before=at).astimezone(clock.WARSAW).date()


def boosted(stats: Mapping[str, Any], level: int) -> dict[str, Any]:
    """``stats`` (a pet's own fight stats) made better by the bond of ``level`` - a new dict.

    Only the highest stage counts (its rate, not a sum); the same input always
    gives the same numbers.  ``DETECTION`` and unknown keys are left as they are.
    """
    rate = rate_for(level)
    result = dict(stats)
    if rate <= 0:
        return result
    for key in BOOSTED_STATS:
        value = result.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value:
            result[key] = round(float(value) * (1 + rate), 4)
    return result


# -- the database ------------------------------------------------------------------------

def _pets():
    from . import pets
    return pets


def _pid(player: Any) -> int:
    return int(getattr(player, "id", player))


def _int(value: Any) -> int:
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError, ArithmeticError):
        return 0


async def table_ready(bot: "AlterBot", *, refresh: bool = False) -> bool:
    """True when :data:`TABLE` exists (cached on ``bot._pet_bond``; a "no" is looked at again after 10 minutes).

    A "no" also tries to make it (the database did not answer at the start).
    """
    known = getattr(bot, "_pet_bond", None)
    if known is not None and (known[0] or (not refresh and clock.monotonic() - known[1] < READY_RECHECK)):
        return bool(known[0])
    ready = bool(await bot.db.fetchval(f"SELECT to_regclass('{TABLE.lower()}') IS NOT NULL"))
    if not ready:
        try:
            for statement in SCHEMA:
                await bot.db.execute(statement, idempotent=True)
            ready = bool(await bot.db.fetchval(f"SELECT to_regclass('{TABLE.lower()}') IS NOT NULL"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the bond is off until it works
            log.error("Table %s is missing and could not be made (%s: %s): the bond is off.",
                      TABLE, type(exc).__name__, exc)
        else:
            log.warning("Table %s was missing (not made at start-up); it is made now.", TABLE)
    bot._pet_bond = (ready, clock.monotonic())  # type: ignore[attr-defined]
    return ready


async def days_of(bot: "AlterBot", player_id: Any, pet_id: Any) -> int:
    """The shared days of the pair (0 without a row or without the table)."""
    if not await table_ready(bot):
        return 0
    return _int(await bot.db.fetchval(_SQL_DAYS, _pid(player_id), _int(pet_id)))


async def level_of(bot: "AlterBot", player_id: Any, pet_id: Any) -> int:
    """The bond's stage of the pair; 0 also when it cannot be read (logged - the pet is shown without it)."""
    try:
        return level_for(await days_of(bot, player_id, pet_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - decoration and a bonus: never in the way
        log.warning("Bond of %s with pet %s could not be read (%s: %s).", player_id, pet_id,
                    type(exc).__name__, exc)
        return 0


def _bonds(pet: Any) -> bool:
    """Whether a ``PETS`` row is a pet a bond can grow with: a hatched one."""
    return pet is not None and _int(pet["pet_lvl"]) >= 1


async def _pet_at_side(bot: "AlterBot", player_id: int) -> Any:
    """The hatched pet at the player's side (not on a mission), or None."""
    pet = await _pets()._present_pet(bot, bot.db, player_id)
    return pet if _bonds(pet) else None


async def credit(bot: "AlterBot", player_id: Any, *, day: date | None = None) -> tuple[Any, int] | None:
    """One shared day for the player and the hatched pet at his side.

    Returns ``(the pet's row, the stage just reached)`` when the day made the
    bond reach a new stage, else None (no pet, an egg, today's day already
    credited, no new stage).  Raises on a database error (see :func:`after_fight`).
    """
    player_id = _pid(player_id)
    if not await table_ready(bot):
        return None
    pet = await _pet_at_side(bot, player_id)
    if pet is None:
        return None
    days = await bot.db.fetchval(_SQL_CREDIT, player_id, _int(pet["pet_id"]), day or game_day(),
                                 idempotent=False)
    if days is None:
        return None
    reached = level_for(days)
    if reached > level_for(_int(days) - 1):
        log.info("Bond of %s with pet %s reached stage %s (%s days).", player_id, pet["pet_id"], reached, days)
        return pet, reached
    return None


async def feed_treat(bot: "AlterBot", player_id: Any) -> tuple[Any, int] | None:
    """The Przysmak: the bond of the player and the hatched pet at his side goes up one stage.

    ``(the pet's row, the stage reached)``, or None when there is nothing to
    feed (no table, no pet, an egg, a pet on a mission, a bond that is whole).
    """
    player_id = _pid(player_id)
    if not await table_ready(bot):
        return None
    pet = await _pet_at_side(bot, player_id)
    if pet is None:
        return None
    days = await bot.db.fetchval(_SQL_TREAT, player_id, _int(pet["pet_id"]), idempotent=False)
    if days is None:
        return None
    reached = level_for(days)
    log.info("Player %s fed a treat to pet %s: stage %s (%s days).", player_id, pet["pet_id"], reached, days)
    return pet, reached


# -- what the players see ----------------------------------------------------------------

def _name(pet: Any) -> str:
    return _pets()._called(pet)


async def announce(scene: "Scene", player: Any, pet: Any, level: int, *, view: Any = None) -> bool:
    """The embed of a bond that has just grown, with the pet's card (now with its glow).  Never raises.

    ``view``: buttons under it (the "Wróć do Panelu gry" of a fight's last message, :func:`flush`).
    """
    found = stage(level)
    if found is None:
        return False
    bot = scene.bot
    player_id = _pid(player)
    try:
        embed = discord.Embed(title=found.title, color=EMBED_COLOUR,
                              description=found.text.format(name=_name(pet), player_id=player_id))
        embed.set_footer(text=_pets().PET_FOOTER)
        guild = getattr(scene.channel, "guild", None)
        image = await _pets().card_of(bot, guild, player, pet, bond_level=level)
        files = {}
        if image is not None:
            embed.set_image(url=f"attachment://{image.name}")
            files = {"file_path": image}
        await scene.send(embed=embed, **files, **({"view": view} if view is not None else {}))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the bond is stored; only the news is lost
        log.warning("Bond of %s with pet %s grew to %s but the embed could not be posted (%s: %s).",
                    player_id, pet["pet_id"], level, type(exc).__name__, exc)
        return False


async def after_fight(scene: "Scene", fighters: Iterable[Any], *, credited: bool = False,
                      view: Any = None) -> None:
    """A fight was played to its end: one shared day for each fighter and his pet, the news of a new stage.

    Called by every typed fight once it is decided (won or lost), after its
    loot.  Never raises: a failure is logged and the bond does not grow this
    time.  Also posts what a treat of this fight left waiting (:func:`flush`).

    ``credited=True``: the fight credited the day already (:func:`credit_fighters`,
    before its closing message) - only the news that still waits is posted,
    ``view`` under the last of it: the "Wróć do Panelu gry" of the fight's end
    (owner, 2026-12-01), which then is no longer under the closing message.
    """
    fighters = list(fighters)
    if not credited:
        await credit_fighters(scene, fighters)
    last = max((index for index, fighter in enumerate(fighters) if has_news(scene.bot, fighter)), default=-1)
    for index, fighter in enumerate(fighters):
        await flush(scene, fighter, view=view if index == last else None)


async def credit_fighters(scene: "Scene", fighters: Iterable[Any]) -> None:
    """The shared day of a decided fight for each fighter; the news of a new stage waits.  Never raises.

    A fight calls it before its closing message (the loss, the last drop),
    so that it knows whether a bond's embed will come after it
    (:func:`news_waiting`) - the fight's truly last message gets "Wróć do
    Panelu gry".  The news is posted by the fighter's drop (``rand_loot`` ->
    :func:`flush`) or by ``after_fight(credited=True)``.
    """
    for fighter in fighters:
        player_id = _pid(fighter)
        try:
            grown = await credit(scene.bot, player_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never in the way of a fight
            log.warning("Bond of %s not credited after a fight (%s: %s).", player_id, type(exc).__name__, exc)
            grown = None
        if grown is not None:
            _pending(scene.bot).setdefault(player_id, []).append((fighter, *grown))


def news_waiting(bot: "AlterBot", fighters: Iterable[Any]) -> bool:
    """True when the news of one of ``fighters`` waits for its embed (:func:`has_news`)."""
    return any(has_news(bot, fighter) for fighter in fighters)


def _pending(bot: "AlterBot") -> dict[int, list[tuple[Any, Any, int]]]:
    """News of a grown bond waiting for its embed (a treat's waits for the drop embed), per player."""
    waiting = getattr(bot, "_bond_news", None)
    if waiting is None:
        waiting = bot._bond_news = {}  # type: ignore[attr-defined]
    return waiting


async def treat_drop(scene: "Scene", hunter: Any) -> bool:
    """The Przysmak rolled in a drop: fed at once; True when it was eaten (the drop line stays).

    Its embed waits until the drop embed is out (:func:`flush`, called by
    ``rand_loot``).  Raises on a database error (the drop reports it to the owner).
    """
    grown = await feed_treat(scene.bot, hunter)
    if grown is None:
        return False
    _pending(scene.bot).setdefault(_pid(hunter), []).append((hunter, *grown))
    return True


def has_news(bot: "AlterBot", player: Any) -> bool:
    """True when :func:`flush` would post an embed for ``player`` now (a drop's last message, ``rand_loot``)."""
    return any(stage(level) is not None for _who, _pet, level in _pending(bot).get(_pid(player), []))


async def flush(scene: "Scene", player: Any, *, view: Any = None) -> None:
    """Post the embeds of the player's bond news that wait.  Never raises.

    ``view`` goes under the last of them ("Wróć do Panelu gry" of a drop that
    closes a fight: ``rand_loot(panel=True)``).
    """
    news = _pending(scene.bot).pop(_pid(player), [])
    last = max((index for index, (_who, _pet, level) in enumerate(news) if stage(level) is not None), default=-1)
    for index, (who, pet, level) in enumerate(news):
        await announce(scene, who, pet, level, **({"view": view} if index == last and view is not None else {}))
