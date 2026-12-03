"""The pace of the random events follows how many players play (owner, 2026-12-01, variant "Hybryda").

Owner: "Przyspiesz też pojawianie się eventów w zależności od tego ilu graczy
aktywnie gra np. w ciągu ostatnich 3 dni."  Of the four variants offered he
chose the hybrid one:

* **an active player** is a member (not a bot) who used a game command or a
  game button (a component interaction) on the boss channel.  The bot keeps
  the last such moment of every player (:func:`heard_command`,
  :func:`heard_interaction` - hooked once, in ``AlterBot.on_command`` and
  ``AlterBot.on_interaction``, not in every feature).  The administrators'
  commands are not playing (:func:`admin_tool`: their cogs, and every command
  behind ``guards.owner_or_admin`` - many live in the game's own cogs);
* **the level**: the event loop's drawn pause (``uniform(event_gap_min,
  event_gap_max)``, today ~35 minutes on average) is multiplied by
  ``minutes / base_minutes`` of the level the number of distinct players
  active in the last 72 hours reaches: 0-2 -> 35 min (today's pace), 3-5 -> 33,
  6-9 -> 30, 10+ -> 28 (owner, 2026-12-03: "zredukuj jednak częstotliwość eventów
  na kanale" - they were 30 / 25 / 20 and the floor 15 minutes);
* **the live bonus**: at least 2 distinct players active in the last 60
  minutes -> a further x0.8;
* **the silence**: nobody active for the last 3 hours -> today's pace (x1.0),
  so the events do not burn away while nobody watches;
* **the floor**: a pause is never made shorter than 20 minutes (1200 s).  The
  floor only stops the speed-up - it never makes a pause longer than the
  drawn one - and it scales with the configured pauses (the debug run's
  15..20 s and the tests' hundredths of a second keep working):
  ``floor_seconds x min(1, event_gap_min / 1667)``.

Every number is in ``config/eventPace.json``, read again at every drawn pause
(no restart needed) and checked strictly: anything wrong in it -> today's pace
(x1.0) until it is fixed, and the owner is told once (:func:`load_config`).

The moments live in memory (counting is a look at a dictionary: drawing a
pause never waits for the database) and in the table ``PLAYER_ACTIVITY``
(made at every start, :data:`NEW_TABLES`), so a restart does not forget who
played: the table is read once, before the first pause is drawn
(:func:`ensure_loaded`).  A player's moment is written at most once per
:data:`WRITE_EVERY` seconds; a write runs in the listener's own task, so it
never slows a command, and a failure is only logged.  Nothing here ever
raises into the game: the worst case is today's pace.

One log line per drawn pause tells the owner the numbers
(``Event pace: 7 players in 72 h, 2 in 60 min, x0.571 (...), pause ...``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from ..core import clock
from ..settings import CONFIG_DIR, Timings

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

# -- the table ---------------------------------------------------------------------------

TABLE = "PLAYER_ACTIVITY"

SCHEMA: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        PLAYER_ID NUMERIC PRIMARY KEY,
        LAST_SEEN TIMESTAMPTZ NOT NULL)""",
)
#: New in v2: made at every start (``schema.create_new_tables``).
NEW_TABLES: tuple[str, ...] = SCHEMA
NEW_COLUMNS: tuple[tuple[str, str, str], ...] = ()

#: A later moment never goes back: two writes crossing each other keep the later one (harmless to repeat).
_SQL_WRITE = f"""INSERT INTO {TABLE} (PLAYER_ID, LAST_SEEN) VALUES ($1, $2)
                 ON CONFLICT (PLAYER_ID) DO UPDATE
                 SET LAST_SEEN = GREATEST({TABLE}.LAST_SEEN, EXCLUDED.LAST_SEEN)"""
_SQL_LOAD = f"SELECT PLAYER_ID, LAST_SEEN FROM {TABLE} WHERE LAST_SEEN > $1"

#: At most one write per player per this many seconds (owner's design: "~5 minutes").
WRITE_EVERY = 300.0
#: How long one database call of this module may take (seconds) - it is never worth more.
DB_TIMEOUT = 10.0
#: After a failed read of the table, the next pause tries again no sooner than this (seconds).
LOAD_RETRY = 600.0
#: How far back the table is read (days): more than any window the config may name.
LOAD_DAYS = 31

#: Cogs whose commands are the administrators' tools, not playing.
ADMIN_COGS: frozenset[str] = frozenset({"Admin", "Moderation", "Backup", "PatchNotes", "Collector"})
#: The checks that make a command an administrator's tool wherever its cog is (``guards.owner_or_admin``
#: is ``commands.has_permissions(administrator=True)``: ``!status``, ``!walka``, ``!SpawnEvent``, ``!clear`` ...
#: live in the game's own cogs).  Matched by the ``__qualname__`` of the check's predicate.
ADMIN_CHECKS: tuple[str, ...] = ("has_permissions.", "has_guild_permissions.", "is_owner.")

# -- the config --------------------------------------------------------------------------

CONFIG_FILE = CONFIG_DIR / "eventPace.json"
#: Today's shortest pause in production (``Timings.event_gap_min``): the floor is meant for it and
#: scales down with shorter configured pauses (debug, tests).
BASE_GAP_MIN = Timings().event_gap_min

LOG_CONFIG = ("Tempo wydarzeń: plik `config/eventPace.json` ma błędy - {problems}. Do czasu poprawki "
              "wydarzenia przychodzą w zwykłym tempie (bez przyspieszenia za aktywnych graczy).")


@dataclass(frozen=True)
class Level:
    #: Distinct players active in the window this level starts at.
    players: int
    #: The mean pause between event slots at this level (minutes).
    minutes: float


@dataclass(frozen=True)
class Config:
    enabled: bool
    window_hours: float
    base_minutes: float
    #: Ascending by ``players``, the first one at 0.
    levels: tuple[Level, ...]
    live_minutes: float
    live_players: int
    live_factor: float
    #: 0: the silence rule is off.
    silence_hours: float
    floor_seconds: float


#: What ``config/eventPace.json`` ships with (the owner's numbers of 2026-12-01, slowed down on 2026-12-03:
#: fewer events on the channel - the levels were 30 / 25 / 20 minutes and the floor 900 s).
DEFAULTS = Config(
    enabled=True,
    window_hours=72.0,
    base_minutes=35.0,
    levels=(Level(0, 35.0), Level(3, 33.0), Level(6, 30.0), Level(10, 28.0)),
    live_minutes=60.0,
    live_players=2,
    live_factor=0.8,
    silence_hours=3.0,
    floor_seconds=1200.0,
)

#: Allowed values (inclusive).
LIMITS: dict[str, tuple[float, float]] = {
    "window_hours": (1.0, 24.0 * LOAD_DAYS),
    "base_minutes": (1.0, 600.0),
    "level.players": (0.0, 10000.0),
    "level.minutes": (1.0, 600.0),
    "live.minutes": (1.0, 24.0 * 60.0),
    "live.players": (1.0, 10000.0),
    "live.factor": (0.1, 2.0),
    "silence_hours": (0.0, 24.0 * LOAD_DAYS),
    "floor_seconds": (0.0, 7200.0),
}
MAX_LEVELS = 20
KEYS = frozenset({"enabled", "window_hours", "base_minutes", "levels", "live", "silence_hours", "floor_seconds"})
LIVE_KEYS = frozenset({"minutes", "players", "factor"})
LEVEL_KEYS = frozenset({"players", "minutes"})


def _number(value: Any) -> float | None:
    """A finite JSON number (``true``/``false`` are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def parse(raw: Any) -> tuple[Config | None, list[str]]:
    """The config of ``raw`` (the file's JSON), or None and what is wrong with it.

    Strict on purpose: one wrong thing and the whole file is set aside (None:
    today's pace) - a half-understood file must not make the events race.
    Keys starting with ``_`` are comments.
    """
    problems: list[str] = []
    absent: set[str] = set()  # (a missing key is reported once: "brak `x`", not its value as well)
    if not isinstance(raw, dict):
        return None, ["plik musi zawierać obiekt JSON"]

    def unknown(keys: Any, known: frozenset[str], where: str) -> None:
        for key in keys:
            if not str(key).startswith("_") and key not in known:
                problems.append(f"`{where}{key}`: nieznany klucz")

    def ranged(where: str, value: Any, limit: str, *, whole: bool = False) -> float:
        number = _number(value)
        low, high = LIMITS[limit]
        if value is None and where in absent:
            return 0.0
        if number is None or not low <= number <= high or (whole and not number.is_integer()):
            problems.append(f"`{where}`: {value!r} (dozwolone {low:g}-{high:g}{', liczba całkowita' if whole else ''})")
            return 0.0
        return number

    def required(section: dict, key: str, where: str) -> Any:
        if key not in section:
            problems.append(f"brak `{where}{key}`")
            absent.add(f"{where}{key}")
            return None
        return section[key]

    unknown(raw, KEYS, "")
    enabled = required(raw, "enabled", "")
    if enabled is not None and not isinstance(enabled, bool):
        problems.append(f"`enabled`: {enabled!r} (true albo false)")
    window = ranged("window_hours", required(raw, "window_hours", ""), "window_hours")
    base = ranged("base_minutes", required(raw, "base_minutes", ""), "base_minutes")
    silence = ranged("silence_hours", required(raw, "silence_hours", ""), "silence_hours")
    floor = ranged("floor_seconds", required(raw, "floor_seconds", ""), "floor_seconds")

    levels: list[Level] = []
    listed = required(raw, "levels", "")
    if listed is not None:
        if not isinstance(listed, list) or not 1 <= len(listed) <= MAX_LEVELS:
            problems.append(f"`levels`: lista od 1 do {MAX_LEVELS} poziomów")
        else:
            for number, entry in enumerate(listed, 1):
                where = f"levels[{number}]"
                if not isinstance(entry, dict):
                    problems.append(f"`{where}` musi być obiektem")
                    continue
                unknown(entry, LEVEL_KEYS, f"{where}.")
                players = ranged(f"{where}.players", required(entry, "players", f"{where}."), "level.players",
                                 whole=True)
                minutes = ranged(f"{where}.minutes", required(entry, "minutes", f"{where}."), "level.minutes")
                levels.append(Level(int(players), minutes))
            if levels and len(levels) == len(listed):
                if levels[0].players != 0:
                    problems.append("`levels[1].players` musi być 0 (poziom dla najmniejszej liczby graczy)")
                if any(later.players <= earlier.players for earlier, later in zip(levels, levels[1:])):
                    problems.append("`levels`: liczby graczy muszą rosnąć z poziomu na poziom")

    live = required(raw, "live", "")
    live_minutes = live_players = live_factor = 0.0
    if live is not None:
        if not isinstance(live, dict):
            problems.append("`live` musi być obiektem")
        else:
            unknown(live, LIVE_KEYS, "live.")
            live_minutes = ranged("live.minutes", required(live, "minutes", "live."), "live.minutes")
            live_players = ranged("live.players", required(live, "players", "live."), "live.players", whole=True)
            live_factor = ranged("live.factor", required(live, "factor", "live."), "live.factor")

    if problems:
        return None, problems
    return Config(enabled=bool(enabled), window_hours=window, base_minutes=base, levels=tuple(levels),
                  live_minutes=live_minutes, live_players=int(live_players), live_factor=live_factor,
                  silence_hours=silence, floor_seconds=floor), []


def load_config(path: Path | None = None) -> tuple[Config | None, str | None]:
    """The config as it is on the disk now (None: today's pace) and what is wrong with it.  Never raises."""
    path = CONFIG_FILE if path is None else path
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, "pliku nie ma"
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"nie da się go odczytać ({type(exc).__name__})"
    try:
        config, problems = parse(raw)
    except Exception as exc:  # noqa: BLE001 - whatever the file holds, the game goes on
        log.exception("%s could not be understood; today's pace applies.", path)
        return None, f"nie da się go zrozumieć ({type(exc).__name__})"
    return config, ("; ".join(problems) if problems else None)


#: Problems the owner was told about (once each, until the bot restarts).
_reported: set[str] = set()


async def _report(bot: "AlterBot", problem: str | None) -> None:
    """Log a problem of the config file, and tell the owner the first time.  Never raises."""
    if not problem:
        return
    log.warning("%s: %s - today's event pace applies.", CONFIG_FILE.name, problem)
    if problem in _reported:
        return
    _reported.add(problem)
    try:
        await bot.log_to_owner(LOG_CONFIG.format(problems=problem))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - log_to_owner never raises; just in case
        log.exception("Could not tell the owner about %s.", CONFIG_FILE.name)


# -- who played when ---------------------------------------------------------------------


class Activity:
    """The last moment each player played (one per bot: :func:`activity`)."""

    def __init__(self) -> None:
        #: player id -> his latest moment (aware UTC).
        self.seen: dict[int, datetime] = {}
        #: player id -> ``clock.monotonic()`` of his last write (the throttle).
        self.written: dict[int, float] = {}
        #: The table was read (or there is nothing to read).
        self.loaded = False
        #: ``clock.monotonic()`` of the last failed read, None: not failed.
        self.load_failed_at: float | None = None

    def note(self, player_id: int, when: datetime) -> None:
        if player_id not in self.seen or when > self.seen[player_id]:
            self.seen[player_id] = when

    def count(self, since: datetime) -> int:
        """Distinct players whose latest moment is after ``since``."""
        return sum(1 for moment in self.seen.values() if moment > since)


def activity(bot: Any) -> Activity:
    """The bot's :class:`Activity` (made on first use; per bot, so no test leaks into another)."""
    tracker = getattr(bot, "_pace_activity", None)
    if not isinstance(tracker, Activity):
        tracker = Activity()
        bot._pace_activity = tracker
    return tracker


def _on_boss_channel(bot: Any, channel: Any, channel_id: Any = None) -> bool:
    if channel_id is None:
        channel_id = getattr(channel, "id", None)
    try:
        return channel_id in bot.settings.boss_channel_ids
    except Exception:  # noqa: BLE001 - a bot without settings: no boss channel
        return False


def counts_command(bot: Any, ctx: Any) -> bool:
    """True when ``ctx`` is a player's game command on the boss channel."""
    author = getattr(ctx, "author", None)
    if author is None or getattr(author, "bot", False) or getattr(ctx, "guild", None) is None:
        return False
    if not _on_boss_channel(bot, getattr(ctx, "channel", None)):
        return False
    command = getattr(ctx, "command", None)
    if command is None:
        return False
    return not admin_tool(command)


def admin_tool(command: Any) -> bool:
    """True for an administrator's command: one of :data:`ADMIN_COGS`, or guarded by a permission check
    (:data:`ADMIN_CHECKS`) - on itself or on the group it belongs to."""
    if getattr(command, "cog_name", None) in ADMIN_COGS:
        return True
    for one in (command, *(getattr(command, "parents", None) or ())):
        for check in getattr(one, "checks", None) or ():
            if getattr(check, "__qualname__", "").startswith(ADMIN_CHECKS):
                return True
    return False


def counts_interaction(bot: Any, interaction: Any) -> bool:
    """True when ``interaction`` is a player's click (button / menu) on the boss channel."""
    if getattr(interaction, "type", None) != discord.InteractionType.component:
        return False
    user = getattr(interaction, "user", None)
    if user is None or getattr(user, "bot", False) or getattr(interaction, "guild", None) is None:
        return False
    return _on_boss_channel(bot, getattr(interaction, "channel", None), getattr(interaction, "channel_id", None))


async def record(bot: Any, player_id: int) -> bool:
    """Note that ``player_id`` played now; True when his moment was written to the table.  Never raises.

    The moment is noted in memory at once; the table gets it only when the
    player's last write is :data:`WRITE_EVERY` seconds old (the throttle is set
    before the write: two clicks at once write once).  A failed write is only
    logged - the next try comes after the throttle, not with the next click.
    """
    try:
        player_id = int(player_id)
        now = clock.utcnow()
        tracker = activity(bot)
        tracker.note(player_id, now)
        mono = clock.monotonic()
        last = tracker.written.get(player_id)
        if last is not None and mono - last < WRITE_EVERY:
            return False
        tracker.written[player_id] = mono
        return await _write(bot, player_id, now)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - who played when is never worth a command
        log.exception("Could not note a player's activity.")
        return False


async def _write(bot: Any, player_id: int, when: datetime) -> bool:
    """Write one moment (``tests/conftest.py`` switches it off unless a test asks).  Never raises."""
    try:
        await bot.db.execute(_SQL_WRITE, player_id, when, timeout=DB_TIMEOUT, idempotent=True)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - only logged (owner's design)
        log.warning("Could not write the activity of player %s (%s: %s).", player_id, type(exc).__name__, exc)
        return False


async def _load(bot: Any, since: datetime) -> list[tuple[int, datetime]]:
    """The table's moments after ``since`` (``tests/conftest.py`` switches it off unless a test asks)."""
    rows = await asyncio.wait_for(bot.db.fetch(_SQL_LOAD, since, timeout=DB_TIMEOUT), DB_TIMEOUT * 3)
    return [(int(row["player_id"]), row["last_seen"]) for row in rows]


async def ensure_loaded(bot: Any) -> bool:
    """Read the table into memory once (a failed read is tried again after :data:`LOAD_RETRY`).  Never raises."""
    tracker = activity(bot)
    if tracker.loaded:
        return True
    if tracker.load_failed_at is not None and clock.monotonic() - tracker.load_failed_at < LOAD_RETRY:
        return False
    try:
        rows = await _load(bot, clock.utcnow() - timedelta(days=LOAD_DAYS))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the moments since the start still count
        tracker.load_failed_at = clock.monotonic()
        log.warning("Could not read %s (%s: %s); counting only the players seen since the start.",
                    TABLE, type(exc).__name__, exc)
        return False
    for player_id, moment in rows:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=clock.UTC)
        tracker.note(player_id, moment)
    tracker.loaded = True
    tracker.load_failed_at = None
    log.info("Event pace: %d players' last activity read from %s.", len(rows), TABLE)
    return True


async def heard_command(bot: Any, ctx: Any) -> None:
    """``AlterBot.on_command``: a game command on the boss channel counts.  Never raises."""
    try:
        if counts_command(bot, ctx):
            await record(bot, ctx.author.id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Could not look at a command for the event pace.")


async def heard_interaction(bot: Any, interaction: Any) -> None:
    """``AlterBot.on_interaction``: a click on the boss channel counts.  Never raises."""
    try:
        if counts_interaction(bot, interaction):
            await record(bot, interaction.user.id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Could not look at a click for the event pace.")


# -- the pace ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Pace:
    """What :func:`pace_of` worked out (the log line's numbers)."""

    players: int        # distinct players active in the window (72 h)
    live: int           # distinct players active in the live window (1 h)
    factor: float       # the drawn pause is multiplied by this
    reason: str         # why (the log line)


def pace_of(tracker: Activity, config: Config | None, now: datetime) -> Pace:
    """The factor for the counts at ``now`` (no config / switched off: x1.0)."""
    if config is None:
        return Pace(0, 0, 1.0, "config off")
    players = tracker.count(now - timedelta(hours=config.window_hours))
    live = tracker.count(now - timedelta(minutes=config.live_minutes))
    if not config.enabled:
        return Pace(players, live, 1.0, "disabled")
    if config.silence_hours > 0 and tracker.count(now - timedelta(hours=config.silence_hours)) == 0:
        return Pace(players, live, 1.0, "silence")
    level = [candidate for candidate in config.levels if candidate.players <= players][-1]
    factor = level.minutes / config.base_minutes
    reason = f"level {level.players}+ ({level.minutes:g} min)"
    if live >= config.live_players:
        factor *= config.live_factor
        reason += f", live x{config.live_factor:g}"
    return Pace(players, live, factor, reason)


def floor_of(config: Config | None, gap_min: float) -> float:
    """The floor for the configured shortest pause ``gap_min``: scaled down with shorter pauses."""
    if config is None:
        return 0.0
    return config.floor_seconds * min(1.0, max(0.0, gap_min) / BASE_GAP_MIN)


async def paced_gap(bot: Any, drawn: float) -> float:
    """The pause before the next event slot: ``drawn`` (today's draw) at the players' pace.  Never raises.

    ``max(drawn x factor, min(drawn, floor))``: the floor only stops the
    speed-up, it never lengthens today's draw.  Any problem: ``drawn``.
    """
    try:
        await ensure_loaded(bot)
        config, problem = load_config()
        await _report(bot, problem)
        pace = pace_of(activity(bot), config, clock.utcnow())
        floor = floor_of(config, bot.timings.event_gap_min)
        gap = max(drawn * pace.factor, min(drawn, floor))
        log.info("Event pace: %d players in %g h, %d in %g min, x%.3f (%s), pause %.0f s (drawn %.0f s, "
                 "floor %.0f s).", pace.players, config.window_hours if config else 0, pace.live,
                 config.live_minutes if config else 0, pace.factor, pace.reason, gap, drawn, floor)
        return gap
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the worst case is today's pace
        log.exception("Could not work out the event pace; today's pause applies.")
        return drawn
