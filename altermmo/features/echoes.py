"""The dynamic event "Echa rozmów": emojis hidden under the players' own past messages (owner, 2026-12-01).

Owner: "Jeśli na czacie Wordiana piszą co najmniej 4 osoby i wymieniły ponad 30
wiadomości, to jest szansa na aktywację specjalnego wydarzenia. Pod wiadomościami
w przeszłości pojawiają się emotki, które trzeba kliknąć; gdy wszystkie są
kliknięte, nagrody są rozdystrybuowane w zależności od klikniętych emotek. Nie na
wszystkich wiadomościach się pojawiają. Max raz dziennie."  Asked: the channel is
THE BOSS CHANNEL; not all found in time = NOBODY gets anything.

* **the trigger** (:func:`heard`, called for every message by ``cogs/echoes.py``):
  a sliding window (30 minutes) of the players' own messages on the boss
  channel - not bots, not commands, not anything written while a typed fight
  is on (most likely the word of a round).  When MORE than 30 of them from at
  least 4 different players are in the window, the event is rolled (30 %, own
  generator, :func:`roll` - the tests switch it off), at most once per 5
  minutes, and only while the channel is free (:func:`why_not_free`).  At most
  one event per Polish calendar day (``runtime.json``: :data:`DAY_KEY`, as the
  merchant's ``merchant_last_day``) - a forced one counts as well;
* **the start** (:func:`start`): 5 emojis + one per player above 4 (at most 8),
  each one a BOT reaction under a DIFFERENT random past message among the last
  40 players' messages older than a minute that still exist (no bot message,
  no command, no fight answer).  Fewer such messages: fewer emojis; below 4 the
  event does not start.  The reward of every emoji is drawn by weight from the
  config (emojis may repeat).  Then the announcement (picture
  ``assets/events/echoes/0.*`` when the owner has put one there) with the rules
  in the short, readable style; its footer counts ``Znalezione: X/N`` and is
  edited as the emojis are found (at most every 2 s, never while a typed fight
  is on);
* **a claim** (:func:`claim`, the raw reaction event): the first member (not a
  bot, not a fallen hunter) who adds THAT emoji under THAT message takes it.
  The check and the mark happen with no ``await`` in between, so two clicks at
  the same moment cannot both win; later clicks, other emojis and other
  messages are ignored.  The bot's own reaction stays.  No cap per player;
* **the time**: ONE MINUTE (owner, later that day: "Limit czasu to raczej
  minuta"), counted only from the moment every emoji is placed and the
  announcement is posted - Discord rate-limits the reactions, so they go first
  (each within :data:`REACTION_TIMEOUT`, all within :data:`PLACEMENT_BUDGET`);
* **success**: all found within the time -> every reward of the event is
  granted in ONE transaction (scrolls / fragments: the ``PETOWNER`` counters,
  ``pets.add_items_in``; items: ``items.grant_in``), exactly once (marked
  before the transaction; an error is never retried - the owner is told what
  to grant by hand).  The summary (one line per player, the item hint and
  "Wróć do Panelu gry") waits while a typed fight is on;
* **failure**: the time is up, the boss arrives / somebody closes the event
  (``!ResetBoss``, a ritual's boss), or a message holding an emoji nobody has
  taken is deleted (``!clear``, the channel cleared...) - the set can no longer
  be completed: NOTHING is granted, the bot's remaining reactions are taken
  away (best effort) and one line says so (also after a typed fight only);
* while it runs it is an OPEN event (``EventType.ECHOES``, passive like the
  merchant: the channel stays free for hunts, the tower, the stable).  The
  event loop skips its slots, the tournament / the Żniwiarz / a summoned boss
  wait for it (``boss_cycle._PASSIVE_EVENTS``: a summon is refused with "an
  event is on"), the scheduled boss waits for the channel as for the merchant
  and closes it when it spawns.  It is closed as soon as it is decided (and
  granted): the closing lines that wait for a typed fight - or for a boss's
  picture after the cleared channel - hold nothing up;
* a restart during the event loses it - only a log line (it still counts as
  the day's event: simplest and once-only); the reactions it left are taken
  back once the bot is connected (best effort);
* ``!SpawnEcho`` (administrators, ``cogs/echoes.py``) starts it at once,
  ignoring the thresholds and the daily cap, but still needs a free channel and
  enough eligible messages.

Every number is in ``config/echoesConfig.json``, read again whenever the file
changes and checked strictly: anything wrong -> the event is OFF until it is
fixed, and the owner is told once (:func:`load_config`).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import math
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping

import discord

from ..core import challenge, clock, io, timing, ui
from ..core.state import BossPhase, EventType
from ..settings import CONFIG_DIR, is_command_text
from . import events, items

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

CONFIG_FILE = CONFIG_DIR / "echoesConfig.json"
#: The owner's picture of the announcement (``0.gif``, ``0.png``... - the first one found).
PICTURES_DIR = events.EVENTS_DIR / "echoes"
PICTURE_SUFFIXES = (".gif", ".png", ".jpg", ".jpeg", ".webp")
#: ``runtime.json``: the Polish day (``YYYY-MM-DD``) of the last event (one a day).
DAY_KEY = "echoes_last_day"
#: ``runtime.json``: the event that runs now (a restart finds it and only logs that it is lost).
RUNNING_KEY = "echoes_running"
#: How many messages of the channel's history are looked through for hosts.
HISTORY_LIMIT = 200
#: How often (seconds) the running event looks at the channel (the boss, a closed event, the time).
WATCH_EVERY = 1.0
#: How often (seconds) a finished event looks whether the typed fight it waits for is over.
FIGHT_POLL = 1.0
#: The longest (seconds) a finished event waits for a typed fight before it gives up its last line.
FIGHT_PATIENCE = 2 * 3600.0
#: Busy holders that are clearing the channel for a boss (``boss_cycle``): the event's last line waits
#: until the boss's picture is there (it would land between the cleared channel and the picture).
BOSS_TAKEOVERS = ("boss-spawn", "boss-summon")
#: Message ids heard while a typed fight was on (never a host): how many are remembered.
FIGHT_IDS_KEPT = 500
#: The busy flag held while the emojis and the announcement are posted.
BUSY_OWNER = "event-spawn:ECHOES"
#: Adding a reaction is rate-limited by Discord (and may hang on a bad connection): the longest wait
#: (seconds) for one, and for all of them together - the busy flag above is never held longer.
REACTION_TIMEOUT = 15.0
PLACEMENT_BUDGET = 90.0
#: When posting the announcement took this long (seconds), its "koniec <t:...:R>" is shown again,
#: moved by as much (the time only starts once the announcement is there).
RESTAMP_AFTER = 1.0
#: The rewards that are counters of ``PETOWNER`` (``pets.add_items_in``); every other one is an item.
COUNTER_REWARDS = ("scrolls", "shards")
#: Phases in which the event may start (the Żniwiarz's rule: a boss standing there waits for ``!zaatakuj``).
FREE_PHASES = (BossPhase.IDLE, BossPhase.SCHEDULED, BossPhase.WAITING, BossPhase.VISIBLE)

COLOUR = 0x7B4FD6
TITLE = "🔮 Echa rozmów"
FLAVOUR = "*Wasze słowa odbiły się echem... i coś w nich utknęło.*"
RULES = ("👀 Pod **niektórymi** wcześniejszymi wiadomościami pojawiły się emotki.\n"
         "👆 Kliknij emotkę jako **pierwszy**, żeby ją zgarnąć.\n"
         "🤝 Nagrody dostaniecie, gdy znajdziecie **wszystkie**.")
TIME_LINE = "⏳ Macie na to **{duration}** - koniec {when}."
DONE_LINE = "✅ Wszystkie echa odnalezione!"
OVER_LINE = "⌛ Echa ucichły."
FOOTER = "Znalezione: {found}/{total}"
SUMMARY_TITLE = "🔮 Echa rozmów ucichły"
SUMMARY_FLAVOUR = "*Wszystkie echa odnalezione. Słowa wracają do tych, którzy ich słuchali.*"
SUMMARY_LINE = "<@{player_id}> - {rewards}"
#: The summary's item hint when it names several players (one player: ``items.DROP_HINT``).
SUMMARY_HINT_MANY = "Swoje przedmioty zobaczycie w **!przedmioty**."
MSG_FAILED = ("🔮 Echa ucichły, zanim wszystkie zostały odnalezione (znalezione: {found}/{total}). "
              "Tym razem nikt nic nie dostaje.")
MSG_GRANT_FAILED = ("⚠️ Coś poszło nie tak przy wydawaniu nagród <:Sadge:936907659142111273> "
                    "Administracja dostała już znać.")
LOG_GRANT_FAILED = ("Echa rozmów: błąd przy wydawaniu nagród (`{error}`). Transakcja nie jest powtarzana - "
                    "sprawdź w logu, czy gracze je dostali, i w razie potrzeby przyznaj ręcznie: {lines}")
LOG_CONFIG = ("Echa rozmów: plik `config/echoesConfig.json` ma błędy - {problems}. Do czasu poprawki "
              "wydarzenie jest wyłączone.")

#: ``!SpawnEcho`` (administrators).
MSG_SPAWN_STARTED = "🔮 Echa rozmów ruszyły na kanale gry (emotek: {count})."
MSG_SPAWN_REFUSED = "Nie mogę teraz uruchomić Ech rozmów: {reason}."
#: Why the event cannot start (:func:`why_not_free`, :func:`start`) - for ``!SpawnEcho`` and the log.
WHY_CONFIG = "plik `config/echoesConfig.json` ma błędy (szczegóły są na kanale logów)"
WHY_OFF = "wydarzenie jest wyłączone w `config/echoesConfig.json`"
WHY_TODAY = "Echa rozmów były już dziś"
WHY_FIGHT = "trwa walka"
WHY_BUSY = "kanał jest zajęty ({owner})"
WHY_GATHERING = "zbiera się polowanie"
WHY_BOSS = "boss nadciąga albo trwa walka z bossem"
WHY_EVENT = "trwa inne wydarzenie"
WHY_RUNNING = "Echa rozmów już trwają"
WHY_FEW = "za mało wiadomości graczy, pod którymi można ukryć emotki (jest {have}, potrzeba co najmniej {need})"
WHY_NO_CHANNEL = "nie widzę kanału gry"
WHY_SEND = "nie udało się wysłać ogłoszenia"


def _polish_count(number: int, one: str, few: str, many: str) -> str:
    """``1 minutę`` / ``3 minuty`` / ``5 minut`` (the accusative after "Macie na to")."""
    if number == 1:
        return f"1 {one}"
    if number % 10 in (2, 3, 4) and number % 100 not in (12, 13, 14):
        return f"{number} {few}"
    return f"{number} {many}"


def duration_text(seconds: float) -> str:
    """How long the players have, as "Macie na to **...**" says it: ``minutę``, ``2 minuty``, ``90 sekund``.

    Owner (2026-12-01, later): "Limit czasu to raczej minuta" - the default
    60 s reads ``minutę`` (no "1"); whole minutes read in minutes, anything
    else in seconds.
    """
    whole = max(1, round(float(seconds)))
    if whole == 60:
        return "minutę"
    if whole % 60 == 0:
        return _polish_count(whole // 60, "minutę", "minuty", "minut")
    return _polish_count(whole, "sekundę", "sekundy", "sekund")


def _norm(emoji: Any) -> str:
    """An emoji as text, without the variation selector Discord may drop (``🕊️`` == ``🕊``)."""
    return str(emoji or "").replace("️", "").strip()


# -- the config ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Reward:
    """One kind of emoji and what its finder gets."""

    emoji: str
    #: ``"scrolls"``, ``"shards"`` (:data:`COUNTER_REWARDS`) or the key of an item (``features/items.py``).
    reward: str
    count: int
    weight: float
    #: How it is written in the summary (``📜 Zwój odrodzenia``: the emoji is put before it).
    name: str

    @property
    def is_item(self) -> bool:
        return self.reward not in COUNTER_REWARDS

    @property
    def text(self) -> str:
        return f"{self.emoji} {self.name}"


@dataclass(frozen=True)
class Config:
    enabled: bool
    window_minutes: float
    messages_more_than: int
    min_authors: int
    chance_percent: float
    roll_every_minutes: float
    #: How long (seconds) the players have once every emoji is placed and the announcement is posted.
    duration_seconds: float
    emojis_base: int
    emojis_max: int
    emojis_min: int
    host_pool: int
    host_min_age_seconds: float
    progress_every_seconds: float
    rewards: tuple[Reward, ...]

    def emoji_count(self, authors: int) -> int:
        """How many emojis for ``authors`` players: the base + one per player above the minimum, capped."""
        return max(self.emojis_min, min(self.emojis_max, self.emojis_base + max(0, int(authors) - self.min_authors)))


#: Allowed values (inclusive) and whether they must be whole numbers.
LIMITS: dict[str, tuple[float, float, bool]] = {
    "window_minutes": (1.0, 24 * 60.0, False),
    "messages_more_than": (0.0, 10000.0, True),
    "min_authors": (1.0, 1000.0, True),
    "chance_percent": (0.0, 100.0, False),
    "roll_every_minutes": (0.0, 24 * 60.0, False),
    "duration_seconds": (10.0, 24 * 3600.0, False),
    "emojis_base": (1.0, 20.0, True),
    "emojis_max": (1.0, 20.0, True),
    "emojis_min": (1.0, 20.0, True),
    "host_pool": (1.0, 100.0, True),
    "host_min_age_seconds": (0.0, 24 * 3600.0, False),
    "progress_every_seconds": (0.0, 600.0, False),
    "reward.count": (1.0, 1000.0, True),
    "reward.weight": (0.0, 1_000_000.0, False),
}
KEYS = frozenset({"enabled", "rewards", *(key for key in LIMITS if "." not in key)})
REWARD_KEYS = frozenset({"emoji", "reward", "count", "weight", "name"})
MAX_REWARDS = 25


def _number(value: Any) -> float | None:
    """A finite JSON number (``true``/``false`` are not numbers here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def default_name(reward: str, count: int) -> str:
    """The summary's name of a reward that names none: ``Zwój odrodzenia``, ``3× Fragmenty zwojów``..."""
    if reward == "scrolls":
        return "Zwój odrodzenia" if count == 1 else f"{count}× Zwoje odrodzenia"
    if reward == "shards":
        return "Fragment zwoju" if count == 1 else f"{count}× Fragmenty zwojów"
    item = items.BY_KEY[reward]
    return item.name if count == 1 else f"{count}× {item.label}"


def parse(raw: Any) -> tuple[Config | None, list[str]]:
    """The config of ``raw`` (the file's JSON), or None and what is wrong with it.

    Strict on purpose: one wrong thing and the whole file is set aside (the
    event is off).  Keys starting with ``_`` are comments.
    """
    problems: list[str] = []
    if not isinstance(raw, dict):
        return None, ["plik musi zawierać obiekt JSON"]

    def unknown(keys: Iterable[Any], known: frozenset[str], where: str) -> None:
        for key in keys:
            if not str(key).startswith("_") and key not in known:
                problems.append(f"`{where}{key}`: nieznany klucz")

    def ranged(where: str, section: Mapping[str, Any], key: str, limit: str) -> float:
        if key not in section:
            problems.append(f"brak `{where}`")
            return 0.0
        value = section[key]
        number = _number(value)
        low, high, whole = LIMITS[limit]
        if number is None or not low <= number <= high or (whole and not number.is_integer()):
            problems.append(f"`{where}`: {value!r} (dozwolone {low:g}-{high:g}{', liczba całkowita' if whole else ''})")
            return 0.0
        return number

    unknown(raw, KEYS, "")
    enabled = raw.get("enabled")
    if "enabled" not in raw:
        problems.append("brak `enabled`")
    elif not isinstance(enabled, bool):
        problems.append(f"`enabled`: {enabled!r} (true albo false)")
    numbers = {key: ranged(key, raw, key, key) for key in LIMITS if "." not in key}
    if not problems:
        if not numbers["emojis_min"] <= numbers["emojis_base"] <= numbers["emojis_max"]:
            problems.append("musi być `emojis_min` <= `emojis_base` <= `emojis_max`")

    rewards: list[Reward] = []
    listed = raw.get("rewards")
    if "rewards" not in raw:
        problems.append("brak `rewards`")
    elif not isinstance(listed, list) or not 1 <= len(listed) <= MAX_REWARDS:
        problems.append(f"`rewards`: lista od 1 do {MAX_REWARDS} nagród")
    else:
        allowed = [*COUNTER_REWARDS, *(item.key for item in items.ITEMS if not item.in_petowner)]
        for number, entry in enumerate(listed, 1):
            where = f"rewards[{number}]"
            if not isinstance(entry, dict):
                problems.append(f"`{where}` musi być obiektem")
                continue
            unknown(entry, REWARD_KEYS, f"{where}.")
            emoji = entry.get("emoji")
            if not isinstance(emoji, str) or not emoji.strip() or len(emoji) > 64 or any(c.isspace() for c in emoji):
                problems.append(f"`{where}.emoji`: {emoji!r} (jedna emotka)")
                emoji = ""
            kind = entry.get("reward")
            if kind not in allowed:
                problems.append(f"`{where}.reward`: {kind!r} (dozwolone: {', '.join(allowed)})")
                kind = None
            count = ranged(f"{where}.count", entry, "count", "reward.count")
            weight = ranged(f"{where}.weight", entry, "weight", "reward.weight")
            name = entry.get("name")
            if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 80):
                problems.append(f"`{where}.name`: {name!r} (tekst do 80 znaków)")
                name = None
            if emoji and kind is not None and count:
                rewards.append(Reward(emoji.strip(), kind, int(count), weight,
                                      (name or default_name(kind, int(count))).strip()))
        if len(rewards) == len(listed):
            if len({_norm(reward.emoji) for reward in rewards}) != len(rewards):
                problems.append("`rewards`: każda nagroda musi mieć inną emotkę")
            if not any(reward.weight > 0 for reward in rewards):
                problems.append("`rewards`: co najmniej jedna nagroda musi mieć wagę większą od 0")

    if problems:
        return None, problems
    return Config(enabled=bool(enabled), window_minutes=numbers["window_minutes"],
                  messages_more_than=int(numbers["messages_more_than"]), min_authors=int(numbers["min_authors"]),
                  chance_percent=numbers["chance_percent"], roll_every_minutes=numbers["roll_every_minutes"],
                  duration_seconds=numbers["duration_seconds"], emojis_base=int(numbers["emojis_base"]),
                  emojis_max=int(numbers["emojis_max"]), emojis_min=int(numbers["emojis_min"]),
                  host_pool=int(numbers["host_pool"]), host_min_age_seconds=numbers["host_min_age_seconds"],
                  progress_every_seconds=numbers["progress_every_seconds"], rewards=tuple(rewards)), []


#: ``(path, modification stamp, config, problem)`` of the last read (the file is read again when it changes).
_cache: tuple[Path, Any, Config | None, str | None] | None = None


def load_config(path: Path | None = None) -> tuple[Config | None, str | None]:
    """The config as it is on the disk now (None: the event is off) and what is wrong with it.  Never raises.

    Read again whenever the file's modification stamp or size changes - the
    trigger asks at every message, so an unchanged file is not read again.
    """
    global _cache
    path = CONFIG_FILE if path is None else path
    try:
        stat = path.stat()
        stamp: Any = (stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return None, "pliku nie ma"
    except OSError as exc:
        return None, f"nie da się go odczytać ({type(exc).__name__})"
    if _cache is not None and _cache[0] == path and _cache[1] == stamp:
        return _cache[2], _cache[3]
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        result: tuple[Config | None, str | None] = (None, f"nie da się go odczytać ({type(exc).__name__})")
    else:
        try:
            config, problems = parse(raw)
            result = (config, "; ".join(problems) if problems else None)
        except Exception as exc:  # noqa: BLE001 - whatever the file holds, the game goes on
            log.exception("%s could not be understood; the event is off.", path)
            result = (None, f"nie da się go zrozumieć ({type(exc).__name__})")
    _cache = (path, stamp, *result)
    return result


#: Problems the owner was told about (once each, until the bot restarts).
_reported: set[str] = set()


def _report(bot: "AlterBot", problem: str | None) -> None:
    """Log a problem of the config file and tell the owner the first time (in the background).  Never raises."""
    if not problem or problem in _reported:
        return
    _reported.add(problem)
    log.warning("%s: %s - the event is off.", CONFIG_FILE.name, problem)
    _spawn(bot.log_to_owner(LOG_CONFIG.format(problems=problem)), "echoes-config")


# -- the roll ------------------------------------------------------------------------------

#: The event's own generator: the game's global ``random`` (which many tests rig) is left alone.
_rng = random.Random()


def roll(chance_percent: float) -> bool:
    """True with ``chance_percent`` % (tests replace this; ``tests/conftest.py`` makes it never hit)."""
    return chance_percent > 0 and _rng.random() * 100.0 < chance_percent


def _now() -> float:
    """The trigger's clock (seconds; tests replace it)."""
    return time.monotonic()


# -- the trigger ---------------------------------------------------------------------------

class Chatter:
    """The players' messages of the window and the moment of the last roll (one per process)."""

    def __init__(self) -> None:
        #: ``(moment, author id)`` of every counted message, oldest first.
        self.window: collections.deque[tuple[float, int]] = collections.deque()
        #: The last roll (or the last look that found today's event played already): the next one comes
        #: ``roll_every_minutes`` later at the earliest.
        self.last_roll: float | None = None
        #: Ids of messages written while a typed fight was on (most likely a round's word: never a host).
        self.fight_ids: collections.deque[int] = collections.deque(maxlen=FIGHT_IDS_KEPT)

    def add(self, moment: float, author_id: int) -> None:
        self.window.append((moment, int(author_id)))

    def stats(self, moment: float, window_seconds: float) -> tuple[int, int]:
        """``(messages, distinct authors)`` of the last ``window_seconds`` (older ones are dropped)."""
        while self.window and moment - self.window[0][0] > window_seconds:
            self.window.popleft()
        return len(self.window), len({author for _, author in self.window})


_chatter = Chatter()


def _is_player_text(bot: "AlterBot", message: Any) -> bool:
    """A player's own message on the boss channel: not a bot, not a command, some text or a file."""
    author = getattr(message, "author", None)
    if author is None or getattr(author, "bot", False) or getattr(message, "guild", None) is None:
        return False
    if getattr(getattr(message, "channel", None), "id", None) != bot.ids.boss_channel:
        return False
    kind = getattr(message, "type", None)
    if kind is not None and kind not in (discord.MessageType.default, discord.MessageType.reply):
        return False  # (a pin notice, a member joining...)
    text = str(getattr(message, "content", "") or "").strip()
    if not text and not list(getattr(message, "attachments", None) or []):
        return False
    return not is_command_text(text)


def heard(bot: "AlterBot", message: Any) -> bool:
    """Count ``message`` for the trigger and maybe start the event; True when a start was set off.

    Synchronous and cheap (a look at a deque; the config is read only when its
    file changed); never raises - every message of the server passes here.
    """
    try:
        if not _is_player_text(bot, message):
            return False
        if challenge.fight_on(message.channel):
            _chatter.fight_ids.append(int(message.id))
            return False
        moment = _now()
        _chatter.add(moment, message.author.id)
        config, problem = load_config()
        _report(bot, problem)
        if config is None or not config.enabled:
            return False
        count, authors = _chatter.stats(moment, config.window_minutes * 60.0)
        if count <= config.messages_more_than or authors < config.min_authors:
            return False
        if _chatter.last_roll is not None and moment - _chatter.last_roll < config.roll_every_minutes * 60.0:
            return False
        if why_not_free(bot, message.channel) is not None:
            return False
        if done_today(bot):
            _chatter.last_roll = moment  # (the note on the disk is read again in five minutes, not per message)
            return False
        _chatter.last_roll = moment
        if not roll(config.chance_percent):
            log.info("Echoes: %s messages of %s players in the window - the roll missed.", count, authors)
            return False
        log.info("Echoes: %s messages of %s players in the window - the roll hit, the event starts.", count, authors)
        _spawn(_start_quietly(bot, authors), "echoes-start")
        return True
    except Exception:  # noqa: BLE001 - message handling must never break
        log.exception("Echoes: could not look at a message.")
        return False


async def _start_quietly(bot: "AlterBot", authors: int) -> None:
    reason = await start(bot, authors=authors)
    if reason is not None:
        log.info("Echoes did not start: %s.", reason)


def done_today(bot: "AlterBot") -> bool:
    """True when the event has already been played today (Polish day)."""
    try:
        return bot.store.runtime_get(DAY_KEY) == clock.now().date().isoformat()
    except Exception:  # noqa: BLE001 - a broken note must not stop the game
        log.exception("Cannot read when the echoes were last played.")
        return False


def _remember_today(bot: "AlterBot") -> None:
    try:
        bot.store.runtime_set(DAY_KEY, clock.now().date().isoformat())
    except Exception:  # noqa: BLE001 - at worst a second event that day
        log.exception("Cannot note that the echoes were played today.")


def why_not_free(bot: "AlterBot", channel: Any) -> str | None:
    """Why the event cannot start on ``channel`` now (a text for ``!SpawnEcho`` and the log), or None.

    Synchronous: the caller takes the channel with no ``await`` in between.
    No typed fight, no busy holder (hunt, tower, an event, a pet menu...), no
    hunt gathering, no boss coming or fought, no open event of any kind (the
    merchant, the mine, a chest, a shrine, a duel's sign-up) and no echoes
    already running or starting.
    """
    from . import daily

    state = bot.state
    if _current is not None or _starting:
        return WHY_RUNNING
    if challenge.fight_on(channel):
        return WHY_FIGHT
    if state.busy:
        return WHY_BUSY.format(owner=state.busy_owner)
    if state.boss_phase not in FREE_PHASES:
        return WHY_BOSS
    if state.event_alive or state.event_type is not EventType.NONE:
        return WHY_EVENT
    if daily.is_gathering(channel):
        return WHY_GATHERING
    return None


# -- the event -----------------------------------------------------------------------------

#: How an event ended.
SUCCESS, TIMEOUT, CLOSED, BOSS, DELETED = "success", "timeout", "closed", "boss", "deleted"


@dataclass
class Echo:
    """One emoji under one message."""

    message: Any
    reward: Reward
    #: The member who took it (None: nobody yet).
    claimer: Any = None

    @property
    def message_id(self) -> int:
        return int(self.message.id)


@dataclass
class Event:
    bot: Any
    channel: Any
    config: Config
    forced: bool = False
    echoes: list[Echo] = field(default_factory=list)
    announcement: Any = None
    ends_at: datetime | None = None
    #: When (``time.monotonic``) the time is up: counted from the moment the announcement was posted.
    deadline: float = 0.0
    #: True when the end shown on the announcement must be shown again (its posting took long).
    restamp: bool = False
    #: Set when something changed (a claim, a deleted host): the watch looks at once.
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    #: A reason the set can no longer be completed (:data:`DELETED`), or None.
    failure: str | None = None
    #: True once decided: no claim counts any more.
    over: bool = False
    granted: bool = False
    #: The found count the announcement shows now, and when it was last edited (``time.monotonic``).
    shown: int = 0
    last_edit: float = 0.0
    picture_name: str | None = None
    #: True while a boss that stood on the channel when the event opened is still there (it is no
    #: "arrival": a boss waiting for ``!zaatakuj`` lets the event start).
    boss_there: bool = False

    def by_message(self, message_id: int) -> Echo | None:
        return next((echo for echo in self.echoes if echo.message_id == int(message_id)), None)

    @property
    def found(self) -> int:
        return sum(echo.claimer is not None for echo in self.echoes)

    @property
    def total(self) -> int:
        return len(self.echoes)


#: The event that runs now (one at a time), and whether one is being started.
_current: Event | None = None
_starting = False
_tasks: set[asyncio.Future] = set()


def current() -> Event | None:
    return _current


def _spawn(coroutine: Any, name: str) -> asyncio.Future | None:
    """Run ``coroutine`` in the background, keeping a reference until it is done.  Never raises."""
    try:
        task = asyncio.ensure_future(coroutine)
    except Exception:  # noqa: BLE001 - e.g. no running loop
        with contextlib.suppress(Exception):
            coroutine.close()
        log.exception("Echoes: could not start %s.", name)
        return None
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def picture() -> Path | None:
    """``assets/events/echoes/0.<gif|png|jpg|jpeg|webp>`` (first found), or None.  Looked up every time."""
    for suffix in PICTURE_SUFFIXES:
        path = PICTURES_DIR / f"0{suffix}"
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def _host_ok(bot: "AlterBot", message: Any, cutoff: datetime) -> bool:
    """A past message that may hold an emoji: a player's own words, old enough, no fight answer, not pinned."""
    if not _is_player_text(bot, message) or getattr(message, "pinned", False):
        return False
    if int(message.id) in _chatter.fight_ids:
        return False
    created = getattr(message, "created_at", None)
    return isinstance(created, datetime) and created <= cutoff


async def eligible_hosts(bot: "AlterBot", channel: Any, config: Config) -> list[Any]:
    """The newest ``host_pool`` messages of the channel that may hold an emoji (newest first)."""
    cutoff = clock.utcnow() - timedelta(seconds=config.host_min_age_seconds)
    hosts: list[Any] = []
    async for message in channel.history(limit=HISTORY_LIMIT):
        if _host_ok(bot, message, cutoff):
            hosts.append(message)
            if len(hosts) >= config.host_pool:
                break
    return hosts


async def _items_ready(bot: "AlterBot") -> bool:
    """Whether item rewards can be stored now (``items.table_ready``).  Never raises."""
    try:
        return bool(await asyncio.wait_for(items.table_ready(bot), 15.0))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the item rewards stay out of this event
        log.exception("Echoes: cannot tell whether the item store is there; only scrolls and fragments come.")
        return False


def _announcement(event: Event, status: str | None = None) -> discord.Embed:
    config = event.config
    if status is None:
        status = TIME_LINE.format(duration=duration_text(config.duration_seconds), when=ui.when(event.ends_at))
    embed = discord.Embed(title=TITLE, description=f"{FLAVOUR}\n\n{RULES}\n{status}", color=COLOUR)
    embed.set_footer(text=FOOTER.format(found=event.found, total=event.total))
    if event.picture_name is not None:
        embed.set_image(url=f"attachment://{event.picture_name}")
    return embed


async def start(bot: "AlterBot", *, forced: bool = False, authors: int | None = None) -> str | None:
    """Start the event on the boss channel now; None when it started, else why not (Polish, for the log / admin).

    ``forced`` (``!SpawnEcho``): the thresholds, ``enabled`` and the daily cap do
    not matter; a free channel and enough eligible messages still do.
    ``authors``: the distinct players of the trigger's window (None: counted now).
    """
    global _current, _starting
    config, problem = load_config()
    _report(bot, problem)
    if config is None:
        return WHY_CONFIG
    if not forced and not config.enabled:
        return WHY_OFF
    if not forced and done_today(bot):
        return WHY_TODAY
    try:
        channel = bot.boss_channel
    except Exception:  # noqa: BLE001 - not connected yet
        return WHY_NO_CHANNEL
    state = bot.state
    reason = why_not_free(bot, channel)
    if reason is not None:
        return reason
    if authors is None:
        authors = _chatter.stats(_now(), config.window_minutes * 60.0)[1]
    _starting = True  # (no await since the look above)
    event: Event | None = None
    try:
        with state.hold_busy(BUSY_OWNER):
            hosts = await eligible_hosts(bot, channel, config)
            wanted = min(config.emoji_count(authors), len(hosts))
            if wanted < config.emojis_min:
                return WHY_FEW.format(have=len(hosts), need=config.emojis_min)
            pool = list(config.rewards)
            if any(reward.is_item for reward in pool) and not await _items_ready(bot):
                pool = [reward for reward in pool if not reward.is_item]
            pool = [reward for reward in pool if reward.weight > 0]
            if not pool:
                return WHY_CONFIG
            rewards = _rng.choices(pool, weights=[reward.weight for reward in pool], k=wanted)
            candidates = _rng.sample(hosts, len(hosts))
            strays: list[Echo] = []
            event = Event(bot=bot, channel=channel, config=config, forced=forced)
            _current = event  # (claims count from the first reaction on)
            # Discord rate-limits reactions: they are placed one by one (awaited: the loop and the other
            # features go on meanwhile), each and all of them within a time limit (the busy flag).
            placing_until = time.monotonic() + PLACEMENT_BUDGET
            for reward in rewards:
                while candidates and event.failure is None and time.monotonic() < placing_until:
                    host = candidates.pop()
                    try:
                        await asyncio.wait_for(host.add_reaction(reward.emoji),
                                               max(0.01, min(REACTION_TIMEOUT, placing_until - time.monotonic())))
                    except asyncio.CancelledError:
                        raise
                    except asyncio.TimeoutError:
                        log.info("Echoes: the emoji under message %s took too long.", getattr(host, "id", "?"))
                        strays.append(Echo(host, reward))  # (it may still show up: taken back below)
                        continue
                    except Exception as exc:  # noqa: BLE001 - deleted meanwhile, no permission...
                        log.info("Echoes: no emoji under message %s (%s).", getattr(host, "id", "?"),
                                 type(exc).__name__)
                        continue
                    event.echoes.append(Echo(host, reward))
                    break
            if strays:
                _spawn(_take_back(event, strays), "echoes-take-back")
            if len(event.echoes) < config.emojis_min or event.failure is not None:
                log.info("Echoes: only %s emojis could be placed - the event does not start.", len(event.echoes))
                _spawn(_take_back(event, event.echoes), "echoes-take-back")
                return WHY_FEW.format(have=len(event.echoes), need=config.emojis_min)
            # Owner (2026-12-01, later): "Limit czasu to raczej minuta" - and the minute starts only
            # once every emoji is placed and the announcement is posted.
            seconds = timing.timeout(config.duration_seconds)
            event.ends_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            shown = picture()
            event.picture_name = None if shown is None else shown.name
            extra = {} if shown is None else {"file_path": shown}
            # The placing took a while: a boss attacked meanwhile (an unclaimed one may be) or a typed
            # fight began - nothing is posted into it; the emojis go (no await between this and the send).
            if challenge.fight_on(channel) or state.boss_phase not in FREE_PHASES:
                log.info("Echoes: a fight began while the emojis were placed - the event does not start.")
                _spawn(_take_back(event, event.echoes), "echoes-take-back")
                return WHY_FIGHT if challenge.fight_on(channel) else WHY_BOSS
            sending = time.monotonic()
            try:
                event.announcement = await io.send(channel, embed=_announcement(event), **extra)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - without its announcement the event does not run
                log.exception("Echoes: the announcement could not be sent - the event does not start.")
                _spawn(_take_back(event, event.echoes), "echoes-take-back")
                return WHY_SEND
            posted = time.monotonic()
            event.deadline = posted + seconds
            if posted - sending >= RESTAMP_AFTER:  # (a slow send: the end shown moves with the clock)
                event.ends_at += timedelta(seconds=posted - sending)
                event.restamp = True
            event.shown, event.last_edit = event.found, posted
            state.open_event(EventType.ECHOES)
            event.boss_there = state.boss_phase >= BossPhase.VISIBLE
            _remember_today(bot)
            _remember_running(bot, event)
    except Exception as exc:  # noqa: BLE001 - e.g. the history could not be read: no event, nothing left behind
        log.exception("Echoes: the start failed.")
        if event is not None and event.announcement is None:
            _spawn(_take_back(event, event.echoes), "echoes-take-back")
        return f"błąd ({type(exc).__name__})"
    finally:
        _starting = False
        if event is not None and _current is event and event.announcement is None:
            _current = None
    log.info("Echoes start%s: %s emojis (%s players in the window) - %s.", " (forced)" if forced else "",
             event.total, authors, ", ".join(f"{echo.reward.reward} under {echo.message_id}" for echo in event.echoes))
    _spawn(_watch(event), "echoes-watch")
    return None


def _remember_running(bot: "AlterBot", event: Event | None) -> None:
    try:
        bot.store.runtime_set(RUNNING_KEY, None if event is None else {
            "started": clock.utcnow().isoformat(timespec="seconds"),
            "channel": int(event.channel.id),
            "messages": [echo.message_id for echo in event.echoes],
            "emojis": [echo.reward.emoji for echo in event.echoes]})
    except Exception:  # noqa: BLE001 - only a restart's log line depends on it
        log.exception("Cannot note the running echoes.")


def after_restart(bot: "AlterBot") -> bool:
    """An event the previous run left running is lost: one log line, the note goes.  True when there was one.

    The bot's reactions it left under the players' messages are taken back in
    the background once the bot is connected (best effort): a click on them
    would do nothing.
    """
    try:
        note = bot.store.runtime_get(RUNNING_KEY)
        if not note:
            return False
        log.info("Echoes: the event started %s was lost to a restart (nothing granted; it counts as the day's "
                 "event).", note.get("started") if isinstance(note, dict) else note)
        bot.store.runtime_set(RUNNING_KEY, None)
        if isinstance(note, dict):
            pairs = list(zip(note.get("messages") or [], note.get("emojis") or []))
            if pairs:
                _spawn(_take_back_after_restart(bot, note.get("channel"), pairs), "echoes-restart-take-back")
        return True
    except Exception:  # noqa: BLE001 - never worth the start
        log.exception("Echoes: could not look at the event of the previous run.")
        return False


async def _take_back_after_restart(bot: "AlterBot", channel_id: Any, pairs: list[tuple[Any, Any]]) -> None:
    """Remove the reactions a lost event left (``after_restart``).  Never raises (but a cancel)."""
    try:
        await bot.wait_until_ready()
        channel = bot.get_channel(int(channel_id)) if channel_id else bot.boss_channel
        if channel is None:
            return
        for message_id, emoji in pairs:
            try:
                message = await channel.fetch_message(int(message_id))
                await message.remove_reaction(str(emoji), bot.user)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - deleted meanwhile, no permission...
                log.debug("Echoes: old reaction under %s not removed (%s).", message_id, type(exc).__name__)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - only tidiness depends on it
        log.exception("Echoes: could not take back the reactions of the event lost to a restart.")


def still_open(bot: "AlterBot") -> bool:
    """True while the echoes' event is open (nobody - the boss, ``!ResetBoss``... - closed it)."""
    state = bot.state
    return state.event_alive and state.event_type is EventType.ECHOES


async def _watch(event: Event) -> None:
    """Wait until the event is decided, then grant (or not) and say so.  Never raises (but a cancel)."""
    global _current
    bot = event.bot
    try:
        if event.restamp and not challenge.fight_on(event.channel):
            await _edit(event)  # (the announcement's posting took long: its end is shown again, later)
        outcome = await _decide(event)
        event.over = True
        log.info("Echoes end: %s (found %s/%s).", outcome, event.found, event.total)
        failed_grant = False
        if outcome == SUCCESS:
            failed_grant = not await _grant(event)
        else:
            # (In the background: removing reactions is rate-limited too, and the channel is given back now.)
            _spawn(_take_back(event, [echo for echo in event.echoes if echo.claimer is None]), "echoes-take-back")
        # Decided (and granted): the open event ends now - the scheduled events and a summoned boss need
        # not wait for the closing lines, which may wait for a typed fight.
        if still_open(bot):
            bot.state.close_event()
        await _wait_for_the_fight(event)
        await _edit(event, DONE_LINE if outcome == SUCCESS else OVER_LINE)
        if outcome == SUCCESS:
            await _post_summary(event, failed_grant)
        else:
            await _post(event, MSG_FAILED.format(found=event.found, total=event.total))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the channel must be given back whatever happened
        log.exception("Echoes: the event failed.")
        await bot.log_to_owner(f"Echa rozmów przerwane przez błąd: `{type(exc).__name__}: {exc}`")
    finally:
        event.over = True
        if still_open(bot):
            bot.state.close_event()
        if _current is event:
            _current = None
        _remember_running(bot, None)


async def _decide(event: Event) -> str:
    """Wait until every emoji is found (:data:`SUCCESS`) or the set can no longer be completed."""
    bot = event.bot
    state = bot.state
    deadline = event.deadline
    while True:
        event.changed.clear()
        if event.failure is not None:
            return event.failure
        if event.found == event.total:
            return SUCCESS
        if not still_open(bot):
            return CLOSED
        phase = state.boss_phase
        if phase < BossPhase.VISIBLE:
            event.boss_there = False
        elif not event.boss_there:
            return BOSS  # a new boss stands on the channel
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return TIMEOUT
        wait = min(remaining, WATCH_EVERY)
        if event.found != event.shown:
            if challenge.fight_on(event.channel):
                pass  # (no edit while a typed fight is on: it waits until the fight is over)
            else:
                ready_in = event.config.progress_every_seconds - (time.monotonic() - event.last_edit)
                if ready_in <= 0:
                    await _edit(event)
                    continue
                wait = min(wait, ready_in)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(event.changed.wait(), wait)


async def _edit(event: Event, status: str | None = None) -> None:
    """Show the found count (and ``status`` instead of the time line) on the announcement.  Never raises."""
    event.shown, event.last_edit = event.found, time.monotonic()
    message = event.announcement
    if message is None:
        return
    try:
        await message.edit(embed=_announcement(event, status))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - e.g. the channel was cleared: the count is not worth more
        log.info("Echoes: the announcement could not be edited (%s).", type(exc).__name__)


async def _take_back(event: Event, echoes: Iterable[Echo]) -> None:
    """Remove the bot's reactions of ``echoes`` (best effort; a deleted message is simply skipped)."""
    me = event.bot.user
    for echo in list(echoes):
        try:
            await echo.message.remove_reaction(echo.reward.emoji, me)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - deleted meanwhile, no permission...
            log.debug("Echoes: reaction under %s not removed (%s).", echo.message_id, type(exc).__name__)


def _channel_taken(event: Event) -> bool:
    """True while the last line must wait: a typed fight, or a boss clearing the channel for its picture."""
    return challenge.fight_on(event.channel) or event.bot.state.busy_owner in BOSS_TAKEOVERS


async def _wait_for_the_fight(event: Event) -> None:
    """Nothing is posted into a typed fight (owner's rule), nor between a boss's cleared channel and its
    picture: wait until neither is on the channel."""
    deadline = time.monotonic() + FIGHT_PATIENCE
    while _channel_taken(event) and time.monotonic() < deadline:
        await asyncio.sleep(FIGHT_POLL)


def winnings(event: Event) -> dict[int, list[Reward]]:
    """``{player id: [rewards in the order found]}`` of the found emojis."""
    found: dict[int, list[Reward]] = {}
    for echo in event.echoes:
        if echo.claimer is not None:
            found.setdefault(int(echo.claimer.id), []).append(echo.reward)
    return found


def rewards_text(rewards: Iterable[Reward]) -> str:
    """``📜 Zwój odrodzenia, 🪤 Przynęta ×2`` (the same reward twice is written once, with a count)."""
    counted: dict[Reward, int] = {}
    for reward in rewards:
        counted[reward] = counted.get(reward, 0) + 1
    return ", ".join(reward.text + (f" ×{number}" if number > 1 else "") for reward, number in counted.items())


async def _grant(event: Event) -> bool:
    """Grant every found reward in ONE transaction, exactly once; False when it failed (the owner is told)."""
    from . import pets

    if event.granted:
        return True
    event.granted = True  # (before the first await: never a second time, whatever happens)
    found = winnings(event)
    try:
        async with event.bot.db.transaction() as con:
            for player_id in sorted(found):
                scrolls = sum(r.count for r in found[player_id] if r.reward == "scrolls")
                shards = sum(r.count for r in found[player_id] if r.reward == "shards")
                if scrolls or shards:
                    await pets._lock_player(con, player_id)
                    await pets.add_items_in(con, player_id, scrolls=scrolls, shards=shards)
                totals: dict[str, int] = {}
                for reward in found[player_id]:
                    if reward.is_item:
                        totals[reward.reward] = totals.get(reward.reward, 0) + reward.count
                for key, number in totals.items():
                    await items.grant_in(con, player_id, key, number)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - never retried: the owner checks and grants by hand
        log.exception("Echoes: the rewards could not be granted.")
        lines = "; ".join(f"<@{player_id}>: {rewards_text(rewards)}" for player_id, rewards in found.items())
        await event.bot.log_to_owner(LOG_GRANT_FAILED.format(error=type(exc).__name__, lines=lines), ping=True)
        return False
    log.info("Echoes: rewards granted - %s.", "; ".join(
        f"{player_id}: {', '.join(f'{r.reward} x{r.count}' for r in rewards)}" for player_id, rewards in found.items()))
    return True


async def _post_summary(event: Event, failed_grant: bool) -> None:
    lines = [SUMMARY_LINE.format(player_id=player_id, rewards=rewards_text(rewards))
             for player_id, rewards in winnings(event).items()]
    tail = MSG_GRANT_FAILED if failed_grant else SUMMARY_HINT_MANY if len(lines) > 1 else items.DROP_HINT
    embed = discord.Embed(title=SUMMARY_TITLE, description=f"{SUMMARY_FLAVOUR}\n\n" + "\n".join(lines)
                          + f"\n\n{tail}", color=COLOUR)
    await _post(event, embed=embed)


#: How long the event's last message keeps being tried on a Discord outage (as ``io.send_patient``).
POST_PATIENCE = 900.0


async def _post(event: Event, content: str | None = None, **kwargs: Any) -> None:
    """The event's last message, with "Wróć do Panelu gry".  Never raises (but a cancel).

    Like ``io.send_patient``, but every attempt waits first until no typed
    fight (nor a boss's arrival) holds the channel: the channel was given back
    before this message, and a retry must not land between a fight's prompts.
    """
    from . import shortcuts

    view = shortcuts.with_panel(event.bot, event.channel)
    if view is not None:
        kwargs["view"] = view
    loop = asyncio.get_running_loop()
    deadline = loop.time() + POST_PATIENCE
    delay = 1.0
    while True:
        await _wait_for_the_fight(event)
        try:
            await io.send(event.channel, content, attempts=1, allowed_mentions=discord.AllowedMentions.none(),
                          **kwargs)
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not io.is_transient(exc) or loop.time() + delay >= deadline:
                log.error("Echoes: the last message could not be sent (%s: %s).", type(exc).__name__, exc)
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)


# -- what Discord tells ----------------------------------------------------------------------

async def claim(bot: "AlterBot", payload: Any) -> bool:
    """A reaction was added (the raw gateway event); True when it took one of the event's emojis.

    The first member to add THAT emoji under THAT message takes it; the bot's
    own reaction, bots, fallen hunters, other emojis, other messages and every
    later click are ignored.  Never raises.
    """
    try:
        event = _current
        if event is None or event.over:
            return False
        me = getattr(bot, "user", None)
        if me is not None and int(payload.user_id) == int(me.id):
            return False
        echo = event.by_message(payload.message_id)
        if echo is None or echo.claimer is not None or _norm(payload.emoji) != _norm(echo.reward.emoji):
            return False
        member = getattr(payload, "member", None)
        if member is None:
            guild = getattr(event.channel, "guild", None)
            member = guild.get_member(int(payload.user_id)) if guild is not None else None
        if member is None:
            member = await bot.member(payload.user_id)
        if member is None or getattr(member, "bot", False) or not ui.may_play(event.channel, member):
            return False
        # (No await from this look to the mark: of two clicks at the same moment, the first one wins.)
        if event.over or _current is not event or echo.claimer is not None:
            return False
        if event.deadline and time.monotonic() >= event.deadline:
            return False  # (too late: the watch has not looked yet, but the time is up)
        echo.claimer = member
        event.changed.set()
        log.info("Echoes: %s (%s) found %s under %s (%s/%s).", member, member.id, echo.reward.reward,
                 echo.message_id, event.found, event.total)
        return True
    except Exception:  # noqa: BLE001 - a reaction must never break anything
        log.exception("Echoes: could not handle a reaction.")
        return False


def deleted(bot: "AlterBot", channel_id: Any, message_ids: Iterable[Any]) -> bool:
    """Messages were deleted: an emoji nobody has taken is gone -> the event fails.  True when it did.

    A taken emoji keeps its finder (it was found).  Never raises.
    """
    try:
        event = _current
        if event is None or event.over or int(channel_id) != int(event.channel.id):
            return False
        gone = {int(message_id) for message_id in message_ids}
        if event.announcement is not None and int(event.announcement.id) in gone:
            event.announcement = None  # (nothing left to edit)
        lost = [echo for echo in event.echoes if echo.message_id in gone and echo.claimer is None]
        if not lost:
            return False
        log.info("Echoes: %s message(s) holding an emoji nobody had found were deleted.", len(lost))
        event.failure = DELETED
        event.changed.set()
        return True
    except Exception:  # noqa: BLE001 - never worth breaking a deletion's handling
        log.exception("Echoes: could not handle a deletion.")
        return False


# -- life cycle ------------------------------------------------------------------------------

async def stop() -> None:
    """Cancel the event's tasks (shutdown, the end of a test).  Never raises."""
    global _current, _starting
    tasks = [task for task in _tasks if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
    _current = None
    _starting = False


def reset() -> None:
    """Forget everything (tests; no event loop needed)."""
    global _chatter, _current, _starting, _cache
    for task in list(_tasks):
        with contextlib.suppress(Exception):  # (a task of a loop that is closed already)
            task.cancel()
    _tasks.clear()
    _current = None
    _starting = False
    _chatter = Chatter()
    _cache = None
    _reported.clear()
