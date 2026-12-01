"""The rarer shrine perks that act after the next boss fight (owner, 2026-12-01).

Owner's request: "Dodaj perki w kapliczce - rzadsze.  Gwarantowane jajo lub
level up z następnego bossa.  Przegrana to strata losowej liczby zwojów od 1
do 20 zwojów.  Przegrana to wyłączenie z gry aktualnego towarzysza na jeden
dzień.  Daj małą szansę na 2-3 perki jednocześnie."

The perks themselves are ordinary one-off modifiers of the shrine
(:mod:`altermmo.features.modifiers`: drawn rarer than every other outcome,
stored in ``data/bossModifier.json``, zeroed by ``boss.reset_end``).  This
module holds what they DO once the next boss fight is decided:

* **the guarantee** (``modifiers.GUARANTEED_PET_REWARD``) lives in the boss
  loot (``boss.rand_loot(..., guaranteed_pet=True)``), so its line is a line
  of the ordinary drop embed;
* **the lost scrolls** (``modifiers.LOSS_COSTS_SCROLLS``): every loser loses
  :func:`scroll_loss` (1-20) Zwoje odrodzenia, never more than he holds - one
  locked transaction, never retried (:func:`take_lost_scrolls`);
* **the injured companion** (``modifiers.LOSS_INJURES_PET``): the hatched pet
  at every loser's side is out of play for :data:`INJURY_HOURS` hours
  (:func:`injure`).  The injury is a row of :data:`TABLE` keyed by the pet
  (it survives a restart and ends by the database's clock, like a companion
  mission).  An injured pet gives no stats, no aura and no power in a fight
  (``pets._present_pet`` / ``pets.aura_bonus`` leave it out:
  :func:`sql_not_injured`), cannot go on a companion mission
  (``pets.mission_pets`` / ``pets.mission_pet_in``) nor to the training, and
  its window says when it is back (``pets._shown``).  It stays where it is:
  it can be looked at, renamed, put into the stable - and another pet taken
  out of the stable fights normally.

"The loser(s)" are those whom the shrine's ban would hit (the single
fighter; every member of a lost legendary party; the deity's challenger) -
:func:`after_loss` is called by the loss paths of ``boss.single_fight``,
``boss.group_fight`` and ``deity.fight``, right after the fight is decided,
and returns the lines for the loss message.  Hunts and duels are no boss
fight: nothing happens there.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ..core import clock, ui

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

# -- the table ---------------------------------------------------------------------------

TABLE = "PET_INJURIES"

SCHEMA: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        PET_ID     NUMERIC PRIMARY KEY,
        PLAYER_ID  NUMERIC NOT NULL,
        INJURED_AT TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNTIL      TIMESTAMPTZ NOT NULL)""",
)
#: New in v2: made at every start (``schema.create_new_tables``), and by :func:`table_ready`.
NEW_TABLES: tuple[str, ...] = SCHEMA
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = ()

#: Seconds after which a "the table is not there" is looked at again (as ``bond.READY_RECHECK``).
READY_RECHECK = 600.0

#: How long an injured companion is out of play (owner: "na jeden dzień").
INJURY_HOURS = 24
#: How many Zwoje odrodzenia a lost fight may cost (owner: "od 1 do 20 zwojów"), both included.
SCROLL_LOSS: tuple[int, int] = (1, 20)
#: Injuries that ended longer ago than this are cleaned up when a new one is written.
CLEANUP_DAYS = 7

#: "The pet ``{pet}`` (an SQL expression) is injured right now."
_SQL_INJURED = f"EXISTS (SELECT 1 FROM {TABLE} i WHERE i.PET_ID = {{pet}} AND i.UNTIL > now())"
_SQL_UNTIL = f"SELECT UNTIL FROM {TABLE} WHERE PET_ID = $1 AND UNTIL > now()"
_SQL_UNTIL_OF = f"SELECT MAX(UNTIL) FROM {TABLE} WHERE PLAYER_ID = $1 AND UNTIL > now()"
#: A new injury: from now, for ``$3`` hours; an older, longer one is kept (never shortened).
_SQL_INJURE = f"""INSERT INTO {TABLE} (PET_ID, PLAYER_ID, INJURED_AT, UNTIL)
                  VALUES ($1, $2, now(), now() + make_interval(hours => $3::int))
                  ON CONFLICT (PET_ID) DO UPDATE SET PLAYER_ID = EXCLUDED.PLAYER_ID,
                      INJURED_AT = EXCLUDED.INJURED_AT, UNTIL = GREATEST({TABLE}.UNTIL, EXCLUDED.UNTIL)
                  RETURNING UNTIL"""
_SQL_CLEANUP = f"DELETE FROM {TABLE} WHERE UNTIL < now() - make_interval(days => $1::int)"

# -- the texts ---------------------------------------------------------------------------

#: Under the loss message: the scrolls the shrine took (``count``: "1 zwój odrodzenia", "5 zwojów odrodzenia").
MSG_SCROLLS_TAKEN = "📜 Kapliczka zabiera <@{player_id}> **{count}**."
#: Under the loss message: the loser had no scroll to take.
MSG_NO_SCROLLS = "📜 Kapliczka sięga po zwoje <@{player_id}>, ale nie znajduje żadnego."
#: Under the loss message: the companion at the loser's side is injured (``when``: Discord's relative time).
MSG_INJURED = "🤕 Towarzysz <@{player_id}>, **{name}**, jest ranny - wraca do walki {when}."
#: The pet's window while it is injured (``when``: Discord's relative time): a paragraph of its
#: own under the scrolls; its stats stay listed, so it says they do not count meanwhile.
MSG_SHOWN_INJURED = "\n\n🤕 **Ranny** - wraca do walki {when} (do tego czasu nie pomaga w walkach)."
#: The owner's log when a perk could not be applied (the fight stays lost).
LOG_FAILED = ("Kapliczka: nie udało się {what} graczowi <@{player_id}> po przegranej z bossem "
              "(`{error}`). Walka jest przegrana - zrób to ręcznie, jeśli trzeba.")

# -- the rolls ---------------------------------------------------------------------------

#: The dice of :func:`scroll_loss` - its own, so the global ``random`` the tests rig is left alone.
_rng = random.Random()


def scroll_loss() -> int:
    """How many Zwoje odrodzenia this loser is to lose (:data:`SCROLL_LOSS`; tests replace this)."""
    return _rng.randint(*SCROLL_LOSS)


# -- the table's helpers ------------------------------------------------------------------

async def table_ready(bot: "AlterBot", *, refresh: bool = False) -> bool:
    """True when :data:`TABLE` exists (cached on ``bot._pet_injuries``; a "no" is looked at again after 10 minutes).

    A "no" also tries to make it (the database did not answer at the start).
    Without the table nobody is injured, and no fight runs a statement
    against it (a failed statement would abort the caller's transaction).
    """
    known = getattr(bot, "_pet_injuries", None)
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
        except Exception as exc:  # noqa: BLE001 - no injuries until it works
            log.error("Table %s is missing and could not be made (%s: %s): nobody is injured.",
                      TABLE, type(exc).__name__, exc)
        else:
            log.warning("Table %s was missing (not made at start-up); it is made now.", TABLE)
    bot._pet_injuries = (ready, clock.monotonic())  # type: ignore[attr-defined]
    return ready


def sql_not_injured(pet: str, ready: bool) -> str:
    """The SQL condition "the pet ``pet`` (an SQL expression) is not injured"; "TRUE" without the table."""
    return f"NOT {_SQL_INJURED.format(pet=pet)}" if ready else "TRUE"


async def injured_until(bot: "AlterBot", pet_id: Any) -> datetime | None:
    """When the pet ``pet_id`` is back in play; None when it is not injured.  Never raises (None)."""
    try:
        pet_id = int(pet_id or 0)
        if pet_id <= 0 or not await table_ready(bot):
            return None
        return await bot.db.fetchval(_SQL_UNTIL, pet_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a window line: shown without it
        log.warning("The injury of pet %s could not be read: %s: %s", pet_id, type(exc).__name__, exc)
        return None


async def injured_of(bot: "AlterBot", player_id: Any) -> datetime | None:
    """When the last of the player's injured pets is back in play; None when none is injured.  Never raises.

    "The player's" = injured while he owned it (:data:`TABLE`'s ``PLAYER_ID``)
    - only for the words of a refusal (``missions``: nobody can go because
    the companion is injured, not because it is an egg).
    """
    try:
        if not await table_ready(bot):
            return None
        return await bot.db.fetchval(_SQL_UNTIL_OF, int(player_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the ordinary words then
        log.warning("The injuries of player %s could not be read: %s: %s", player_id, type(exc).__name__, exc)
        return None


async def forget_in(con: Any, pet_id: Any) -> None:
    """The pet ``pet_id`` left ``PETS`` (a sacrifice): its injury goes too, inside the caller's transaction.

    A new pet takes ``MAX(PET_ID) + 1`` (``pets._SQL_INSERT_EGG``): without
    this, the next egg of anybody could be born "injured" under the id of a
    sacrificed injured pet.  The table is asked for first, so a missing table
    never aborts the caller's transaction.  Raises on a database error (the
    caller's transaction decides).
    """
    if await con.fetchval(f"SELECT to_regclass('{TABLE.lower()}') IS NOT NULL"):
        await con.execute(f"DELETE FROM {TABLE} WHERE PET_ID = $1", int(pet_id))


def _pets() -> Any:
    from . import pets  # lazily: pets builds on this module

    return pets


async def injure(bot: "AlterBot", player_id: Any) -> tuple[str, datetime] | None:
    """Injure the hatched pet at the player's side for :data:`INJURY_HOURS` hours: ``(its name, until)``.

    None when there is nobody to injure: no pet, an egg (it does not fight
    anyway), a pet on a companion mission (it was not at his side).  The
    pet's row is locked first and "away" is asked in a statement of its own
    (the race rule of ``pets``).  Raises on a database error.
    """
    pets = _pets()
    player_id = int(player_id)
    if not await table_ready(bot):
        raise RuntimeError(f"table {TABLE} is not there")
    async with bot.db.transaction() as con:
        pet = await pets._active_pet(con, player_id, lock=True)
        if pet is None or pets._int(pet["pet_lvl"]) < 1:
            return None
        if await pets.away_until(bot, con, pet["pet_id"]):
            return None
        until = await con.fetchval(_SQL_INJURE, pets._int(pet["pet_id"]), player_id, INJURY_HOURS)
        await con.execute(_SQL_CLEANUP, CLEANUP_DAYS)
    log.info("Shrine: pet %s of player %s is injured until %s.", pet["pet_id"], player_id, until)
    return pets._called(pet), until


async def take_lost_scrolls(bot: "AlterBot", player_id: Any, number: int) -> int:
    """Take ``number`` Zwoje odrodzenia from the player, but never more than he holds: how many were taken.

    One transaction under the player's lock (read, then one UPDATE) -
    never retried, so a lost fight costs its scrolls once.  0 without a row
    or without scrolls.  Raises on a database error.
    """
    pets = _pets()
    player_id, number = int(player_id), max(0, int(number))
    async with bot.db.transaction() as con:
        await pets._lock_player(con, player_id)
        held = pets._int(await con.fetchval(
            "SELECT MAX(COALESCE(REROLL_SCROLL, 0)) FROM PETOWNER WHERE PLAYER_ID = $1", player_id))
        taken = min(number, max(0, held))
        if taken > 0 and await pets.take_scrolls_in(con, player_id, taken) is None:
            taken = 0  # (cannot happen under the lock: nothing taken rather than too much)
    log.info("Shrine: player %s lost %s of %s reroll scroll(s) (drawn %s).", player_id, taken, held, number)
    return taken


def _scrolls_text(number: int) -> str:
    """``1 zwój odrodzenia`` / ``3 zwoje odrodzenia`` / ``12 zwojów odrodzenia``."""
    return _pets()._scrolls(number) + " odrodzenia"


# -- after a lost boss fight ------------------------------------------------------------------

async def after_loss(bot: "AlterBot", losers: Sequence[Any], mods: Mapping[str, Any]) -> str:
    """Apply the loss perks of ``mods`` to every loser; the lines for the loss message ("" or ``"\\n..."``).

    ``mods``: what ``modifiers.load_modifiers`` returned at the start of the
    fight.  Called once, by the loss path, after the fight is decided.  Never
    raises: what cannot be done is logged and told to the owner, and the
    fight stays lost.
    """
    from . import modifiers  # lazily: modifiers is imported by nearly everything

    scrolls = int(mods.get(modifiers.LOSS_COSTS_SCROLLS, 0) or 0) > 0
    injury = int(mods.get(modifiers.LOSS_INJURES_PET, 0) or 0) > 0
    if not losers or not (scrolls or injury):
        return ""
    lines: list[str] = []
    for loser in losers:
        player_id = int(loser.id)
        if scrolls:
            try:
                taken = await take_lost_scrolls(bot, player_id, scroll_loss())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the fight stays lost
                log.exception("Shrine: the scrolls of player %s could not be taken.", player_id)
                await _tell_owner(bot, "zabrać zwojów odrodzenia", player_id, exc)
            else:
                lines.append(MSG_SCROLLS_TAKEN.format(player_id=player_id, count=_scrolls_text(taken)) if taken
                             else MSG_NO_SCROLLS.format(player_id=player_id))
        if injury:
            try:
                hurt = await injure(bot, player_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the fight stays lost
                log.exception("Shrine: the pet of player %s could not be injured.", player_id)
                await _tell_owner(bot, "zranić towarzysza", player_id, exc)
            else:
                if hurt is not None:
                    name, until = hurt
                    lines.append(MSG_INJURED.format(player_id=player_id, name=name, when=ui.when(until)))
                else:
                    log.info("Shrine: player %s has no hatched pet at his side to injure.", player_id)
    return "".join("\n" + line for line in lines)


async def _tell_owner(bot: "AlterBot", what: str, player_id: int, exc: BaseException) -> None:
    try:
        await bot.log_to_owner(LOG_FAILED.format(what=what, player_id=player_id,
                                                 error=f"{type(exc).__name__}: {exc}"), ping=True)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Shrine: the owner could not be told.")
