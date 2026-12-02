"""Experienced players skip the rules before the ordinary fights (owner, 2026-12-01, evening).

Owner: "Tłumaczone są zasady przy walce ze zwykłymi potworami albo
standardowymi bossami dla ludzi, którzy już wiele razy grali i walczyli.
Jeśli ktoś już zawalczył więcej niż 10 razy, albo ma więcej niż 15-20 zwojów,
to już nie wyświetlaj mu tego komunikatu, tylko po prostu odliczaj 3, 2, 1,
albo nie dawaj delaya po tej wiadomości, od razu zaczynaj odliczać."

* **experienced** (:func:`is_veteran`): at least :data:`MIN_FIGHTS` decided
  typed fights, or at least :data:`MIN_SCROLLS` Zwoje odrodzenia held now
  (``PETOWNER.REROLL_SCROLL``).  Both numbers live here only;
* **where** (:func:`experienced` + :func:`lead_in`): a boss alone (the mythic
  one too), the legendary party, every hunt, every floor of the tower.  A
  party skips only when ALL its fighters are experienced.  Skipped: the rules
  message and its pause - straight to ``challenge.countdown``.  What says
  something about THIS fight is still posted (the wine's line, the Wymiar
  Pustki's notice) and then gets a short pause (:data:`NOTICE_PAUSE`) so it
  can be read.  The Kronikarz's rules, a duel's start and the Żniwiarz's
  challenge are never skipped (other kinds of fights);
* **the check** is one database read for all the fighters before the fight
  starts, given :data:`READ_TIMEOUT` seconds; any trouble means NOT
  experienced - the rules are shown as before;
* **the counter**: the table ``PLAYER_FIGHTS`` (:data:`NEW_TABLES`), +1 per
  fighter of every typed fight the journal records as decided - won, lost or
  a draw, not an interrupted one (:func:`on_decided`, hooked once into
  ``core/fightlog.py``'s ``decided_hook`` by :func:`install`, not in every
  fight).  The write runs in the background after the fight's end, is never
  retried (a retry could count twice) and only logs a failure;
* **today's veterans** (:func:`seed`): once, at the start after this update,
  the fight archive (``logs/fights/*.jsonl``, every fight since 2026-11-26
  with its fighters' ids) is counted for the fights that began before the
  counter started (:data:`KEY_SINCE` - so a fight is never counted both from
  the archive and by the hook) and added in one statement.  The table's
  ``SEEDED`` column makes that statement harmless to repeat (a player whose
  archive count is in is never given it again); the flag :data:`KEY_SEEDED`
  in ``runtime.json`` only spares reading the archive at every start.
  Without an archive the counters start from zero - the scrolls' rule covers
  the veterans meanwhile.

Nothing here ever raises into a fight or slows one down.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from ..core import challenge, clock, fightlog, timing

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

# -- the owner's numbers -----------------------------------------------------------------

#: Decided typed fights that make a player experienced (owner: "zawalczył więcej niż 10 razy").
MIN_FIGHTS = 10
#: Zwoje odrodzenia held now that make a player experienced (owner: "więcej niż 15-20 zwojów").
MIN_SCROLLS = 15
#: A newcomer (owner, 2026-12-02: "nie ma żadnych zwojów ani nic, jest to jego pierwsza walka"):
#: fewer decided fights than this and no Zwój odrodzenia - his word typed with spaces is not a
#: mistake, he is told to type it without them (``challenge.coach``; my default: his first 3 fights).
NEWCOMER_FIGHTS = 3
#: The pause before the countdown when the rules were skipped but the wine's line or the Wymiar
#: Pustki's notice was posted - long enough to read it (seconds, scaled like every gameplay pause).
NOTICE_PAUSE = 2.0

#: The kinds of fights that count (``fightlog.KIND_*``): every typed fight - not the Żniwiarz's buttons.
COUNTED_KINDS: frozenset[str] = frozenset({
    fightlog.KIND_BOSS, fightlog.KIND_GROUP, fightlog.KIND_DUEL, fightlog.KIND_HUNT,
    fightlog.KIND_TOWER, fightlog.KIND_DEITY})
#: The ends that count (the archive's ``"end"``): a decided fight, not an interrupted one.
COUNTED_ENDS: frozenset[str] = frozenset({fightlog.End.WON.value, fightlog.End.LOST.value,
                                          fightlog.End.DRAW.value})
#: The end of the journal's ``detail`` of the owner's test fight of a deity (``deity.TEST_MARK``, kept
#: equal by a test): a rehearsal on a private channel, not a fight that makes anybody experienced.
TEST_MARK = " (test)"

# -- the table ---------------------------------------------------------------------------

TABLE = "PLAYER_FIGHTS"

SCHEMA: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        PLAYER_ID NUMERIC PRIMARY KEY,
        FIGHTS INTEGER NOT NULL DEFAULT 0,
        SEEDED INTEGER NOT NULL DEFAULT 0)""",
)
#: New in v2: made at every start (``schema.create_new_tables``).
NEW_TABLES: tuple[str, ...] = SCHEMA
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = ()

#: +1 for every fighter of one decided fight (never retried: a retry could count twice).
_SQL_COUNT = f"""INSERT INTO {TABLE} (PLAYER_ID, FIGHTS)
                 SELECT ids.id, 1 FROM unnest($1::numeric[]) AS ids(id)
                 ON CONFLICT (PLAYER_ID) DO UPDATE SET FIGHTS = {TABLE}.FIGHTS + 1"""
#: The archive's counts, added once per player: a player whose ``SEEDED`` is set is left alone,
#: so the statement may be repeated (and retried) without counting anything twice.
_SQL_SEED = f"""INSERT INTO {TABLE} (PLAYER_ID, FIGHTS, SEEDED)
                SELECT s.id, s.n, s.n FROM unnest($1::numeric[], $2::int[]) AS s(id, n) WHERE s.n > 0
                ON CONFLICT (PLAYER_ID) DO UPDATE
                SET FIGHTS = {TABLE}.FIGHTS + EXCLUDED.SEEDED, SEEDED = EXCLUDED.SEEDED
                WHERE {TABLE}.SEEDED = 0"""
#: Every fighter's fights and scrolls in one read (a player without a row: 0 and 0).  ``PETOWNER`` may
#: hold more rows of a player: the scrolls are read the way the rest of the game reads them (MAX).
_SQL_READ = f"""SELECT ids.id AS player_id,
                       COALESCE((SELECT f.FIGHTS FROM {TABLE} f WHERE f.PLAYER_ID = ids.id), 0) AS fights,
                       COALESCE((SELECT MAX(COALESCE(o.REROLL_SCROLL, 0)) FROM PETOWNER o
                                 WHERE o.PLAYER_ID = ids.id), 0) AS scrolls
                FROM unnest($1::numeric[]) AS ids(id)"""

#: How long the check before a fight may take (seconds): never worth more - the rules are shown then.
READ_TIMEOUT = 3.0
#: How long one write of the counter / the seeding may take (seconds).
WRITE_TIMEOUT = 10.0

#: ``runtime.json``: the moment the counter started counting (ISO, UTC; set once, never moved).  The
#: archive's fights that began before it are seeded; the later ones were counted by the hook.
KEY_SINCE = "fight_counter_since"
#: ``runtime.json``: the archive was seeded (ISO moment of the seeding) - it is not read again.
KEY_SEEDED = "fight_counter_seeded"

_DAY_FILE = re.compile(re.escape(fightlog.ARCHIVE_PREFIX) + r"(\d{4}-\d{2}-\d{2})" + re.escape(fightlog.ARCHIVE_SUFFIX))


def _ids(players: Iterable[Any]) -> list[int]:
    """The distinct positive ids of ``players`` (members or bare ids), in their order."""
    seen: list[int] = []
    for player in players:
        try:
            player_id = int(getattr(player, "id", player))
        except (TypeError, ValueError):
            continue
        if player_id > 0 and player_id not in seen:
            seen.append(player_id)
    return seen


def _int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


# -- the check before a fight ------------------------------------------------------------

def is_newcomer(fights: int, scrolls: int) -> bool:
    """True for a player with fewer than :data:`NEWCOMER_FIGHTS` decided fights and no scroll."""
    return _int(fights) < NEWCOMER_FIGHTS and _int(scrolls) <= 0


def is_veteran(fights: int, scrolls: int) -> bool:
    """True for a player with :data:`MIN_FIGHTS` decided fights or :data:`MIN_SCROLLS` scrolls."""
    return _int(fights) >= MIN_FIGHTS or _int(scrolls) >= MIN_SCROLLS


async def _read(bot: Any, ids: list[int]) -> dict[int, tuple[int, int]]:
    """``{player id: (fights, scrolls)}`` (``tests/conftest.py`` switches it off unless a test asks)."""
    rows = await bot.db.fetch(_SQL_READ, ids, timeout=READ_TIMEOUT)
    return {int(row["player_id"]): (_int(row["fights"]), _int(row["scrolls"])) for row in rows}


async def experienced(bot: Any, players: Iterable[Any], *, channel: Any = None) -> bool:
    """True when EVERY one of ``players`` is experienced (:func:`is_veteran`).  Never raises.

    One read for all of them, at most :data:`READ_TIMEOUT` seconds; whatever
    goes wrong (no database, a slow one, a broken row) is False - the rules
    are shown as before.

    ``channel``: the fight about to start there - its newcomers
    (:func:`is_newcomer`) are told to type without spaces instead of losing
    the round (``challenge.coach``; nobody when the read fails).
    """
    ids = _ids(players)
    if channel is not None:
        challenge.coach(channel, ())  # (a newcomer only when the read below says so)
    if not ids:
        return False
    try:
        known = await asyncio.wait_for(_read(bot, ids), READ_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the rules are shown, the fight goes on
        log.warning("Veterans: the fights and scrolls of %s could not be read (%s: %s); the rules are shown.",
                    ids, type(exc).__name__, exc)
        return False
    if channel is not None:
        _coach(channel, ids, known)
    try:
        result = all(is_veteran(*known.get(player_id, (0, 0))) for player_id in ids)
    except Exception:  # noqa: BLE001 - a row of a strange shape: not experienced
        log.exception("Veterans: the read of %s could not be understood; the rules are shown.", ids)
        return False
    if result:
        log.info("Veterans: %s skip the rules (fights, scrolls: %s).", ids, [known.get(i) for i in ids])
    return result


def _coach(channel: Any, ids: list[int], known: dict[int, tuple[int, int]]) -> None:
    """Name the newcomers among ``ids`` to ``challenge.coach``.  Never raises."""
    try:
        newcomers = [player_id for player_id in ids if is_newcomer(*known.get(player_id, (0, 0)))]
        challenge.coach(channel, newcomers)
        if newcomers:
            log.info("Veterans: newcomers %s are told to type without spaces.", newcomers)
    except Exception:  # noqa: BLE001 - a row of a strange shape: nobody is coached
        log.exception("Veterans: the newcomers of %s could not be named.", ids)


def opening(text: str, skip_rules: bool) -> str:
    """The fight's opening message: whole for a newcomer, only its first line for the experienced.

    Owner, 2026-12-01: "Jeśli doświadczony walczy, to zostaw jedną linię, która mówi, że zaatakowałeś
    bossa i @gracz. Bez zasad i bez pauzy" - the first line names who fights ("Zaatakowałeś bossa @X!"),
    the rule bullets under it are left out (and :func:`lead_in` skips the pause).
    """
    return str(text).split("\n", 1)[0].rstrip() if skip_rules else str(text)


async def lead_in(skip: bool, seconds: float, *, noticed: bool = False) -> None:
    """The pause between the start messages and ``challenge.countdown``.

    ``seconds`` when the rules were shown (as before); with the rules skipped
    no pause at all - or :data:`NOTICE_PAUSE` when ``noticed`` (the wine's
    line or the Wymiar Pustki's notice was posted and should be read).
    """
    if not skip:
        await timing.pause(seconds)
    elif noticed:
        await timing.pause(NOTICE_PAUSE)


# -- the counter -------------------------------------------------------------------------

async def _write(bot: Any, ids: list[int]) -> bool:
    """+1 for each of ``ids`` (``tests/conftest.py`` switches it off unless a test asks).  Never retried."""
    await bot.db.execute(_SQL_COUNT, ids, timeout=WRITE_TIMEOUT, idempotent=False)
    return True


async def count(bot: Any, players: Iterable[Any]) -> bool:
    """Count one decided fight for each of ``players``; True when it was written.  Never raises."""
    ids = _ids(players)
    if not ids:
        return False
    try:
        return bool(await _write(bot, ids))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - only logged: the scrolls' rule still counts
        log.warning("Veterans: the fight of %s could not be counted (%s: %s).", ids, type(exc).__name__, exc)
        return False


def counts(fight: Any) -> bool:
    """True when the journal's ``fight`` is a decided typed fight that counts."""
    end = getattr(fight, "end", None)
    return (getattr(fight, "kind", None) in COUNTED_KINDS
            and getattr(end, "value", end) in COUNTED_ENDS
            and not _rehearsal(getattr(fight, "detail", None)))


def _rehearsal(detail: Any) -> bool:
    """True for the ``detail`` of the owner's test fight of a deity (:data:`TEST_MARK`)."""
    return isinstance(detail, str) and detail.endswith(TEST_MARK)


def on_decided(bot: Any, fight: Any) -> None:
    """``fightlog.decided_hook``: count ``fight`` for its fighters in the background.  Never raises."""
    try:
        if not counts(fight):
            return
        ids = _ids(player_id for player_id, _name in fight.fighters)
        if ids:
            fightlog.spawn(count(bot, ids), name="count-fight")
    except Exception:  # noqa: BLE001 - a by-product of the fight
        log.exception("Veterans: a decided fight could not be handed to the counter.")


# -- today's veterans: the archive -------------------------------------------------------

def _moment(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=clock.UTC)


def count_archive(directory: Path, before: datetime | None = None) -> dict[int, int]:
    """``{player id: decided fights}`` of the archive's fights that began before ``before``.

    Synchronous (run it in a thread).  A file or a line that cannot be read
    is skipped; never raises.
    """
    found: dict[int, int] = {}
    try:
        files = sorted(Path(directory).glob(f"{fightlog.ARCHIVE_PREFIX}*{fightlog.ARCHIVE_SUFFIX}"))
    except Exception:  # noqa: BLE001
        log.exception("Veterans: the fight archive %s could not be listed.", directory)
        return found
    last_day = before.astimezone(clock.UTC).date().isoformat() if before is not None else None
    for path in files:
        day = _DAY_FILE.fullmatch(path.name)
        if day is None or (last_day is not None and day.group(1) > last_day):
            continue
        try:
            with open(path, encoding="utf-8") as file:
                for line in file:
                    _count_line(line, before, found)
        except Exception:  # noqa: BLE001 - the rest of the archive still counts
            log.warning("Veterans: %s could not be read; its fights are not counted.", path.name)
    return found


def _count_line(line: str, before: datetime | None, found: dict[int, int]) -> None:
    try:
        record = json.loads(line)
        if not isinstance(record, dict):
            return
        if record.get("kind") not in COUNTED_KINDS or record.get("end") not in COUNTED_ENDS:
            return
        if _rehearsal(record.get("detail")):
            return
        if before is not None:
            started = _moment(record.get("started_at"))
            if started is None or started >= before:
                return
        fighters = record.get("fighters")
        if not isinstance(fighters, list):
            return
        ids = _ids(fighter.get("id") for fighter in fighters
                   if isinstance(fighter, dict) and not isinstance(fighter.get("id"), bool))
        for player_id in ids:
            found[player_id] = found.get(player_id, 0) + 1
    except (ValueError, TypeError, AttributeError, RecursionError):
        return


async def _seed_table(bot: Any, found: dict[int, int]) -> None:
    """Add the archive's counts (``tests/conftest.py`` switches it off unless a test asks)."""
    ids = sorted(found)
    await bot.db.execute(_SQL_SEED, ids, [int(found[player_id]) for player_id in ids],
                         timeout=WRITE_TIMEOUT * 3, idempotent=True)


async def seed(bot: Any) -> int:
    """Seed the counters from the fight archive once; the number of players seeded.  Never raises.

    Done = :data:`KEY_SEEDED` in ``runtime.json`` (set only after the
    statement went through; a failure is tried again at the next start - the
    statement itself never adds a player's archive twice).
    """
    try:
        if bot.store.runtime_get(KEY_SEEDED):
            return 0
        since = _moment(bot.store.runtime_get(KEY_SINCE))
        directory = fightlog.archive_directory()
        if since is None or directory is None:
            return 0
        found = await asyncio.to_thread(count_archive, directory, since)
        if found:
            await _seed_table(bot, found)
        bot.store.runtime_set(KEY_SEEDED, clock.utcnow().isoformat())
        log.info("Veterans: the fight counters of %d players seeded from the archive %s (fights before %s).",
                 len(found), directory, since.isoformat())
        return len(found)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - tried again at the next start; the scrolls' rule meanwhile
        log.warning("Veterans: seeding the fight counters from the archive failed (%s: %s).",
                    type(exc).__name__, exc)
        return 0


def install(bot: "AlterBot") -> None:
    """``AlterBot.setup_hook``: count every decided fight from now on and seed the archive once.  Never raises.

    Call it after the database is set up and ``fightlog.configure_archive``.
    """
    try:
        if not bot.store.runtime_get(KEY_SINCE):
            bot.store.runtime_set(KEY_SINCE, clock.utcnow().isoformat())
        fightlog.decided_hook = lambda fight: on_decided(bot, fight)
        fightlog.spawn(seed(bot), name="seed-fight-counters")
    except Exception:  # noqa: BLE001 - the rules are shown to everybody without a scroll stack then
        log.exception("Veterans: the fight counter could not be set up.")
