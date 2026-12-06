"""The fight journal: what happened in every typed fight, round by round.

Why it exists: a player lost a tower floor on a word with a 1.6 s limit and
the owner asked how late her answer was.  The bot could not tell - a round
that times out only knew "nobody answered in time", an answer that arrived a
moment later was mentioned at DEBUG only (off in production), and one that
arrived after the bot had stopped listening was never seen.

What is kept (in memory only, see the bounds below):

* every typed fight - a boss, a duel, a legendary boss fought by a party, a
  hunt, a floor of the tower: :class:`Fight` with its :class:`Round` s (who
  was asked, the word, the limit, what came back and when, by Discord's own
  timestamps, the bot's latency, whether the connection was disturbed);
* **the answer after the time is up**: when a round ends as a timeout the
  journal keeps listening for the first message of the asked player for
  :data:`LATE_WATCH` s (:func:`heard`), or until that player is asked the
  next word, and records by how much it missed - or that nothing came; one
  that was written in time and still came after the verdict is a WARNING and
  a line in the owner's log channel (:data:`owner_hook`, owner 2026-12-04);
* how the fight ended, and - for the owner who reads ``logs/altermmo.log`` -
  one INFO line per lost fight plus one per late answer;
* **when every answer reached Discord and the bot** (:class:`Arrival`,
  owner, 2026-11-26: "Zrób 2 i zapisuj dane z 1 testowo"): the time the
  player's own app put into the message's ``nonce`` when Enter was pressed
  (the official apps use a snowflake of their clock), Discord's timestamp and
  the moment the bot got it.  Nonce -> Discord is the trip from the player's
  device to Discord plus the constant offset of that device's clock, so only
  its excess over the same player's best says something (a lag on the way
  up); nothing decides by it yet - it is collected to be analysed;
* **when the prompt reached the players' apps** (owner, 2026-12-04): the
  moment the bot heard its own prompt come back over the gateway and how much
  later than usual that was (:attr:`Round.fanout_excess`) - a late fan-out
  lengthens the round (``challenge.round_bonus``) and the answer to a lag
  complaint judges the bot's side by it;
* **the archive** (:func:`configure_archive`): every fight, once it ended
  and its late answers are in, is written as one JSON line to
  ``logs/fights/fights-YYYY-MM-DD.jsonl`` by a background thread (a fight
  never waits for the disk), kept :data:`ARCHIVE_KEEP_DAYS` days -
  ``tools/fight_lag_report.py`` reads it.

Rules the code keeps:

* **recording never raises into a fight and never awaits**: every function
  here is synchronous and swallows its own errors (:func:`_never_raises`);
* **no listener, no task per watch**: the bot hands every message to
  :func:`heard` (a dictionary look-up while nothing is watched) and a watch
  ends by a timer of the event loop, so nothing can leak, nothing is taken
  away from the next round or from the commands;
* **bounded**: the last fight of each player plus a ring of :data:`RING`
  fights, at most :data:`MAX_ROUNDS` rounds each, forgotten
  :data:`EXPIRE_AFTER` s after they ended.

The fights call :func:`begin` / :func:`lost` / :func:`won` / :func:`draw` /
:func:`pet_attack` / :func:`saved`; the round itself is recorded by
:func:`altermmo.core.challenge.ask` through :func:`open_round`; the shared
round helpers call :func:`interrupted`.  What players are told about a fight
is in :mod:`altermmo.features.fightreport`.

The Żniwiarz (``features/reaper.py``, 2026-11-30) is fought with buttons, not
words: :data:`KIND_REAPER`, its rounds recorded through :func:`open_click_round`
with their times in :class:`ClickTimes` - among them, per click, the time from
the click to the next layout by Discord's clock (the owner asked how fast that is).
"""

from __future__ import annotations

import asyncio
import enum
import functools
import json
import logging
import queue
import re
import statistics
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Iterable, TypeVar

from ..settings import is_command_text

log = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

#: How long the journal listens for an answer after a round timed out (seconds).
LATE_WATCH = 20.0
#: An answer created at most this long after the limit was written in time (``challenge.TOLERANCE``;
#: the same number - the journal cannot import the round's module, which imports it).
IN_TIME_TOLERANCE = 0.25
#: A fight is forgotten this long after it ended (or, never ended, after it began).
EXPIRE_AFTER = 30 * 60.0
#: Fights kept besides the last one of each player.
RING = 20
#: Players whose last fight is remembered (the oldest go first).
MAX_PLAYERS = 200
#: Rounds kept per fight (the oldest go first; a duel has at most 40).
MAX_ROUNDS = 80
#: What a player typed / the prompt: only this many characters are kept.
TEXT_LIMIT = 60
PROMPT_LIMIT = 160
#: ... and in a round whose answer is a whole sentence (:attr:`Round.loose`, the Kronikarz Wszechświata):
#: the sentence itself must fit, or the lag analysis could not tell a late right answer from another.
LOOSE_TEXT_LIMIT = 300

#: Days the archive files are kept (the owner analyses a week or more at a time).
ARCHIVE_KEEP_DAYS = 60
#: The archive file of one UTC day: ``fights-2026-11-26.jsonl``.
ARCHIVE_PREFIX, ARCHIVE_SUFFIX = "fights-", ".jsonl"
#: Version of the archive's records (a reader can tell old lines from new ones).
#: 2 (2026-11-30): every round has ``"click"`` - the times of a button round (the Żniwiarz),
#: null for a typed one; nothing else changed.
#: 3 (2026-12-04): every round has ``"echo_at"``, ``"fanout"``, ``"fanout_base"``, ``"fanout_excess"``,
#: ``"fanout_extra"`` and ``"echo_loop"`` - when the bot heard its own prompt come back over the gateway, how
#: much later than usual that was and how late the bot's event loop ran then (:attr:`Round.echo_at` and the
#: rest); null / 0 when not known (and in older lines, which simply lack them: read them with ``.get``).
#: Nothing else changed.
ARCHIVE_VERSION = 3
#: Discord's epoch (2015-01-01 UTC) in milliseconds: a snowflake holds the ms since then.
DISCORD_EPOCH_MS = 1_420_070_400_000
#: A nonce whose time is further than this from Discord's timestamp is not a time (seconds).
NONCE_SANE = 24 * 3600.0

#: Kinds of fights (:attr:`Fight.kind`); ``detail`` is the rarity or the floor.
KIND_BOSS = "boss"
KIND_GROUP = "group"
KIND_DUEL = "duel"
KIND_HUNT = "hunt"
KIND_TOWER = "tower"
#: The Żniwiarz's button rounds (``features/reaper.py``): a round is a click, not a word -
#: :func:`open_click_round` records it (its times in :class:`ClickTimes`).
KIND_REAPER = "reaper"
#: A deity's fight (``features/deity.py``, the Kronikarz Wszechświata): its rounds are whole sentences
#: (:attr:`Round.loose`); ``detail`` is the deity's id (with " (test)" for the owner's ``!TestBoga``).
KIND_DEITY = "deity"

#: Who saved a failed round (:attr:`Round.saved`).
SAVED_BY_PET = "pet"
SAVED_BY_SPARE = "spare"   # the party's spare chance against a legendary boss
SAVED_BY_DUST = "dust"     # the Nieuchwytny pył of the player at fault (features/items.py)


class Outcome(enum.Enum):
    """How a round ended."""

    CORRECT = "correct"            # the asked player typed the word in time
    WRONG_WORD = "wrong word"      # the asked player typed something else in time
    WRONG_PLAYER = "wrong player"  # somebody else of the fight answered in time
    TIMEOUT = "timeout"            # nobody answered in time
    DISRUPTED = "disrupted"        # connection / event-loop trouble: repeated, not counted
    PET_ATTACK = "pet attack"      # the pet attacked instead: nothing was asked


#: Outcomes that cost the player something (unless the pet saves the round).
FAILED = (Outcome.TIMEOUT, Outcome.WRONG_WORD, Outcome.WRONG_PLAYER)


class LateState(enum.Enum):
    """What is known about an answer after the time of a timed-out round."""

    NONE = "none"                # not looked for (the round did not time out)
    WATCHING = "watching"        # still listening
    FOUND = "found"              # :attr:`Round.late` has it
    NOTHING = "nothing"          # no message within LATE_WATCH
    NEXT_PROMPT = "next prompt"  # the player was asked the next word first
    STOPPED = "stopped"          # the bot shut down while listening


class End(enum.Enum):
    WON = "won"
    LOST = "lost"
    DRAW = "draw"
    INTERRUPTED = "interrupted"  # technical reasons; nobody lost


@dataclass
class Arrival:
    """When a player's message was sent, created and received (see the module's docstring).

    ``nonce_at`` - the clock of the player's device when the message was sent
    (decoded from the nonce the app attached; None when there is none or it
    is not a time: other clients, bots, an app that changed its format).
    ``created_at`` - Discord's timestamp.  ``received_at`` - the bot's clock
    when the message was handled.  The two differences include the offsets of
    the clocks involved: compare each only with others of the same player.
    """

    message_id: int
    created_at: datetime | None
    received_at: datetime
    nonce: str | None = None
    nonce_at: datetime | None = None

    @property
    def upload(self) -> float | None:
        """Seconds from the player's Enter (by the device's clock) to Discord's timestamp."""
        if self.nonce_at is None or self.created_at is None:
            return None
        return (self.created_at - self.nonce_at).total_seconds()

    @property
    def delivery(self) -> float | None:
        """Seconds from Discord's timestamp to the bot handling the message (by the bot's clock)."""
        return None if self.created_at is None else (self.received_at - self.created_at).total_seconds()


def nonce_time(nonce: Any, created_at: datetime | None) -> datetime | None:
    """The moment a snowflake nonce stands for, if it is one close to ``created_at``.  Never raises."""
    try:
        if isinstance(nonce, bool) or nonce is None:
            return None
        text = str(nonce).strip()
        if not text.isdigit() or len(text) > 20:
            return None
        value = int(text)
        if value <= 0:
            return None
        moment = datetime.fromtimestamp(((value >> 22) + DISCORD_EPOCH_MS) / 1000, tz=timezone.utc)
        if created_at is not None and abs((created_at - moment).total_seconds()) > NONCE_SANE:
            return None
        return moment
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def arrival_of(message: Any, received_at: datetime | None = None) -> Arrival | None:
    """The :class:`Arrival` of ``message``, now.  Never raises (None when it cannot be told)."""
    try:
        received = received_at or datetime.now(timezone.utc)
        created = getattr(message, "created_at", None)
        created = created if isinstance(created, datetime) else None
        raw = getattr(message, "nonce", None)
        nonce = None if raw is None else clip(raw, 40)
        return Arrival(message_id=int(getattr(message, "id", 0) or 0), created_at=created,
                       received_at=received, nonce=nonce, nonce_at=nonce_time(raw, created))
    except Exception:  # noqa: BLE001 - a by-product, see _never_raises
        log.exception("Fight journal: reading the arrival of a message failed.")
        return None


@dataclass
class Late:
    """The first message of the asked player after the time of a round was up."""

    #: Seconds after the prompt at which Discord created it.
    after: float
    text: str
    #: True when it arrived while the round was still listening (inside the grace window).
    in_grace: bool = False
    arrival: Arrival | None = None
    #: Seconds after the round stopped listening at which the bot got it (the late watch's; None: not known).
    #: Not archived - the owner's alert about an answer written in time tells it (:func:`_report_in_time`).
    heard_after: float | None = None
    #: It came before the round's verdict (the round was still reading the channel's history).  Not archived.
    before_verdict: bool = False
    #: The message itself (a typed round's; None for a click): a loss may still be retracted by it
    #: (:func:`stuck_in_time`, ``features/lossmsg.py``).  Not archived.
    message: Any = field(default=None, repr=False, compare=False)


@dataclass
class Retraction:
    """A timed-out round's answer was typed in time but stuck on its way to Discord: the loss was retracted.

    Owner, 2026-12-06: a player presses Enter in time, his message hangs about
    2.2-2.4 s between his device and Discord, arrives after the limit and he
    loses a fight he had won.  The player's app stamps the message (its nonce)
    when Enter is pressed; :attr:`upload` - Discord's stamp minus that one -
    carries the offset of the device's clock, so only its :attr:`excess` over
    the player's :attr:`best` in the same fight tells the lag (:func:`judge_stuck`).
    """

    #: This answer's nonce -> Discord time and the player's best one among his :attr:`samples` answers before it.
    upload: float
    best: float
    samples: int
    #: :attr:`upload` - :attr:`best`: how much longer than usual the message took to reach Discord.
    excess: float
    #: Seconds after the prompt at which Discord created the answer, and at which Enter was pressed
    #: (:attr:`after` - :attr:`excess`), against the round's limit (+ :data:`IN_TIME_TOLERANCE`).
    after: float
    press: float
    limit: float


@dataclass
class ClickTimes:
    """The times of a button round (the Żniwiarz, ``features/reaper.py``), by Discord's clock where it says so.

    The owner's question (2026-11-30): how fast does a click reach the bot and
    the answer reach the players?  :attr:`next_after` is that number for every
    click that was answered with the next layout: Discord's stamp of the new
    layout minus Discord's stamp of the click - the way to the bot, the bot's
    handling and the way back, free of the bot's clock offset.
    """

    #: The emoji the player had to click and how many buttons the layout had.
    target: str
    buttons: int = 0
    #: Discord's stamp of the layout (the edit that showed it), or an estimate (:attr:`shown_by`).
    shown_at: datetime | None = None
    #: How :attr:`shown_at` was learnt: "edit" (``message.edit``), "response" (the click's own
    #: ``edit_message``), "estimate" (Discord gave no usable stamp: the last one plus the time since).
    shown_by: str = ""
    #: Discord's stamp of the click that decided the round (``interaction.created_at``).
    clicked_at: datetime | None = None
    #: The bot's clock when that click was handled (only for the log: it carries the clock's offset).
    received_at: datetime | None = None
    #: The emoji that was clicked.
    clicked: str | None = None
    #: Seconds from :attr:`clicked_at` to Discord's stamp of what the click made the player see next.
    next_after: float | None = None
    next_by: str = ""
    #: Clicks acknowledged without counting: other players', on the layout before, too fast to be real.
    ignored: int = 0
    #: The click in :attr:`Round.late` was made in time (Discord's clock) but reached the bot only after
    #: the round had ended (``ClickRound.after_deadline``): trouble on the way to the bot.
    delivered_late: bool = False


@dataclass
class Round:
    number: int
    asked_id: int | None
    asked_name: str
    word: str
    prompt: str = ""
    #: The time limit of the round in seconds.
    limit: float = 0.0
    #: None while the round is running.
    outcome: Outcome | None = None
    #: Reaction time by Discord's clock (prompt created -> answer created); None without an answer.
    elapsed: float | None = None
    typed: str | None = None
    typed_by_id: int | None = None
    typed_by_name: str = ""
    #: The bot's gateway latency when the prompt was sent (seconds).
    latency: float = 0.0
    #: How long the bot listened after the limit (seconds).
    grace: float = 0.0
    #: How long sending the prompt took (seconds).
    send_time: float = 0.0
    #: Seconds added to :attr:`limit` because the prompt was sent slowly (``challenge.slow_send_bonus``).
    stretch: float = 0.0
    #: Seconds added to :attr:`limit` because a newcomer typed the word with spaces and was told how to type it
    #: (``challenge.coach``) - not a slow prompt (:attr:`stretch`), nothing the bot did wrong.
    coach_extra: float = 0.0
    #: The gateway connection dropped during the round.
    disturbed: bool = False
    #: The event loop was late by this much when the listening ended (seconds).
    stall: float = 0.0
    #: :data:`SAVED_BY_PET` / :data:`SAVED_BY_SPARE` / :data:`SAVED_BY_DUST` when the failed round cost nothing.
    saved: str | None = None
    late: Late | None = None
    late_state: LateState = LateState.NONE
    #: How long the journal listened for a late answer after the round (seconds).
    watched: float = 0.0
    #: Nothing was heard while listening, but the gateway connection dropped meanwhile:
    #: an answer written then would not have reached the bot.
    watch_disturbed: bool = False
    #: The typed word was the one of this earlier round (it arrived after that round's time).
    stale_of: int | None = None
    #: The owner was told that the late answer was written in time (:func:`_report_in_time`; not archived).
    in_time_reported: bool = False
    prompt_id: int = 0
    prompt_at: datetime | None = None
    #: The bot's clock when sending the prompt returned, minus Discord's timestamp of it (seconds).
    prompt_lag: float | None = None
    #: The bot's wall clock when Discord's gateway handed it its own prompt back (``challenge``: the same
    #: fan-out the players' apps get); None when it did not come while the round listened.
    echo_at: datetime | None = None
    #: That arrival (by the bot's steady clock, ``challenge.steady_now``) minus :attr:`prompt_at` (seconds):
    #: the fan-out delay plus the offset between the bot's clock and Discord's.
    fanout: float | None = None
    #: The usual :attr:`fanout` of the bot's recent prompts then (``challenge.fanout_baseline``); None: too few.
    fanout_base: float | None = None
    #: :attr:`fanout` minus :attr:`fanout_base`: how much later than usual the prompt reached the players'
    #: apps (seconds); None when not known (no echo, or no baseline).
    fanout_excess: float | None = None
    #: The part of :attr:`stretch` added because of that late fan-out, over the slow-send rule (seconds).
    fanout_extra: float = 0.0
    #: How late the bot's event loop ran when the echo was heard (seconds; ``challenge.LOOP_LAG_LIMIT``):
    #: over the limit the delay may be the bot's own, so the fan-out was not judged (:attr:`fanout_excess` None).
    echo_loop: float = 0.0
    #: The arrival of the answer given in time (the late one is in :attr:`late`).
    arrival: Arrival | None = None
    #: A button round (:data:`KIND_REAPER`): its times; None for a typed round.
    click: ClickTimes | None = None
    #: The answer is a whole sentence (:data:`KIND_DEITY`): judged like the fight judges it
    #: (``challenge.matches_sentence``) and kept longer (:data:`LOOSE_TEXT_LIMIT`).
    loose: bool = False
    #: The round timed out, but its answer was typed in time and stuck on the way (:func:`retract`): it counts
    #: as answered correctly (:attr:`outcome` CORRECT, the answer in :attr:`late`) and the fight went on.
    retracted: Retraction | None = None
    #: When the round was declared a timeout (``time.monotonic``; not archived): the loss's retraction
    #: window counts from here (``features/lossmsg.py``).
    verdict_at: float | None = None

    @property
    def over(self) -> float | None:
        """By how many seconds the late answer missed the limit (None without one)."""
        return None if self.late is None else self.late.after - self.limit


@dataclass
class Fight:
    kind: str
    channel_id: int
    #: ``(player id, name)`` in the order the fight knows them.
    fighters: list[tuple[int, str]]
    detail: Any = None
    serial: int = 0
    started: float = field(default_factory=time.monotonic)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    rounds: list[Round] = field(default_factory=list)
    #: None while the fight runs (or when it broke without saying how it ended).
    end: End | None = None
    ended: float | None = None
    #: Ids of the players who lost it (a duel: the loser; otherwise everybody).
    losers: tuple[int, ...] = ()
    winners: tuple[int, ...] = ()
    #: The round that lost the fight (a duel: the loser's last failed round), if any.
    decisive: Round | None = None
    reason: str = ""
    #: A complaint about this fight was answered (:mod:`altermmo.features.fightreport`).
    answered: bool = False
    owner_told: bool = False
    #: Handed to the archive (:func:`_archive`); at most once.
    archived: bool = False

    def has(self, player_id: int) -> bool:
        return any(fighter_id == player_id for fighter_id, _ in self.fighters)

    def name_of(self, player_id: int | None) -> str:
        return next((name for fighter_id, name in self.fighters if fighter_id == player_id), str(player_id))

    @property
    def party(self) -> bool:
        return len(self.fighters) > 1

    def rounds_of(self, player_id: int) -> list[Round]:
        """The rounds in which ``player_id`` was asked a word."""
        return [entry for entry in self.rounds
                if entry.asked_id == player_id and entry.outcome not in (None, Outcome.PET_ATTACK)]

    def disrupted_rounds(self) -> list[Round]:
        return [entry for entry in self.rounds if entry.outcome is Outcome.DISRUPTED]


# -- state --------------------------------------------------------------------------------

#: channel id -> the fight running there.
_open: dict[int, Fight] = {}
#: player id -> the last fight he took part in.
_last: dict[int, Fight] = {}
_recent: deque[Fight] = deque(maxlen=RING)
_serial = 0


@dataclass(eq=False)
class _Watch:
    """Listening for the answer after the time of ``entry`` (see :func:`heard`)."""

    fight: Fight
    entry: Round
    keys: tuple[tuple[int, int], ...]
    started: float
    handle: asyncio.TimerHandle | None = None
    #: The bot's connection monitor (``bot.net``), asked at the end whether the link held.
    net: Any = None
    #: Told how the watch ended - with its :class:`Late` or None (:func:`late_answer`).
    waiters: list[asyncio.Future] = field(default_factory=list)


#: ``(channel id, player id)`` -> the watch waiting for that player's next message.
_watches: dict[tuple[int, int], _Watch] = {}
#: Background tasks started through :func:`spawn` (cancelled by :func:`stop`).
_tasks: set[asyncio.Task] = set()

#: Told of every DECIDED fight (won, lost, a draw - not an interrupted one) the moment it is decided:
#: ``features/veterans.py`` counts the fighters' fights (owner, 2026-12-01: the experienced skip the rules).
#: Synchronous and quick (it may only start background work); whatever it raises is swallowed.
decided_hook: Callable[[Fight], None] | None = None

#: Told (one Polish line for the owner's log channel) when an answer written IN TIME reached the bot only
#: after its round's verdict (:func:`_report_in_time`; ``AlterBot.setup_hook`` sends it with
#: ``log_to_owner``, no ping).  Synchronous and quick (it may only start background work); errors are swallowed.
owner_hook: Callable[[str], None] | None = None


def _never_raises(default: Any = None) -> Callable[[F], F]:
    """The journal is a by-product: whatever goes wrong in it must not reach a fight."""

    def decorate(function: F) -> F:
        @functools.wraps(function)
        def safe(*args: Any, **kwargs: Any) -> Any:
            try:
                return function(*args, **kwargs)
            except Exception:  # noqa: BLE001 - see the docstring
                log.exception("Fight journal: %s failed (the fight is not affected).", function.__name__)
                return default
        return safe  # type: ignore[return-value]

    return decorate


def _ident(player: Any) -> tuple[int, str]:
    """``(id, name)`` of a member (or of a bare id)."""
    player_id = int(getattr(player, "id", player))
    return player_id, (str(player) if hasattr(player, "id") else str(player_id))


def clip(text: Any, limit: int = TEXT_LIMIT) -> str:
    """``text`` on one line, at most ``limit`` characters."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _without_invisible(text: Any) -> str:
    """``text`` without its format characters (the anti-copy marks inside a deity's sentences)."""
    return "".join(char for char in str(text or "") if unicodedata.category(char) != "Cf")


def _typed(entry: Round, text: Any) -> str:
    """What a player typed in ``entry``, as the journal keeps it (longer in a sentence round)."""
    return clip(text, LOOSE_TEXT_LIMIT if entry.loose else TEXT_LIMIT)


def answer_matches(entry: Round, typed: Any) -> bool:
    """True when ``typed`` is the right answer of ``entry``: its word - or, a sentence round, its sentence.

    A sentence round (:attr:`Round.loose`) is judged by ``challenge.matches_sentence``,
    exactly as the fight judged it; every other round by the exact word.
    """
    if entry.loose:
        from . import challenge  # (lazily: challenge imports this module)

        return challenge.matches_sentence(typed, entry.word)
    return str(typed or "").strip().lower() == entry.word


def _prune(now: float | None = None) -> None:
    """Forget what is older than :data:`EXPIRE_AFTER`."""
    now = time.monotonic() if now is None else now

    def expired(fight: Fight) -> bool:
        return now - (fight.ended if fight.ended is not None else fight.started) > EXPIRE_AFTER

    if any(expired(fight) for fight in _recent):
        kept = [fight for fight in _recent if not expired(fight)]
        _recent.clear()
        _recent.extend(kept)
    for player_id in [player_id for player_id, fight in _last.items() if expired(fight)]:
        del _last[player_id]
    for channel_id in [channel_id for channel_id, fight in _open.items() if expired(fight)]:
        del _open[channel_id]


# -- the fight ------------------------------------------------------------------------------

@_never_raises()
def begin(channel: Any, kind: str, fighters: Iterable[Any], *, detail: Any = None) -> Fight | None:
    """A typed fight starts on ``channel`` now; its rounds are recorded until it says how it ended.

    A fight still open there (it raised instead of ending) is left as it is:
    without a result.
    """
    global _serial
    channel_id = int(channel.id)
    _prune()
    unended = _open.pop(channel_id, None)
    if unended is not None:
        _archive(unended)  # (as it is: without an end)
    _serial += 1
    fight = Fight(kind=kind, channel_id=channel_id, fighters=[_ident(fighter) for fighter in fighters],
                  detail=detail, serial=_serial)
    _open[channel_id] = fight
    _recent.append(fight)
    for player_id, _ in fight.fighters:
        _last.pop(player_id, None)  # (re-inserted: the dictionary keeps the oldest first)
        _last[player_id] = fight
    while len(_last) > MAX_PLAYERS:
        del _last[next(iter(_last))]
    return fight


def open_fight(channel: Any) -> Fight | None:
    """The fight being recorded on ``channel`` (None when there is none)."""
    channel_id = getattr(channel, "id", channel)
    return _open.get(int(channel_id)) if channel_id is not None else None


def _close(channel: Any, end: End, *, losers: Iterable[int] = (), winners: Iterable[int] = (),
           reason: str = "") -> Fight | None:
    fight = _open.pop(int(channel.id), None)
    if fight is None:
        return None
    fight.end = end
    fight.ended = time.monotonic()
    fight.losers = tuple(losers)
    fight.winners = tuple(winners)
    fight.reason = reason
    return fight


def _decided(fight: Fight) -> None:
    """Tell :data:`decided_hook` that ``fight`` was decided.  Never raises."""
    hook = decided_hook
    if hook is None:
        return
    try:
        hook(fight)
    except Exception:  # noqa: BLE001 - a by-product, see _never_raises
        log.exception("Fight journal: the hook of a decided fight failed (the fight is not affected).")


def _last_asked(fight: Fight) -> Round | None:
    """The newest round in which somebody was asked a word."""
    return next((entry for entry in reversed(fight.rounds) if entry.outcome is not Outcome.PET_ATTACK), None)


@_never_raises()
def lost(channel: Any, *, timed_out: bool | None = None) -> Fight | None:
    """The fight on ``channel`` is lost by all its fighters (its last asked round decided it).

    ``timed_out`` is what the fight itself says about that round; it is only
    compared with the journal (a difference is logged, the journal is kept).
    """
    fight = _close(channel, End.LOST)
    if fight is None:
        return None
    fight.losers = tuple(player_id for player_id, _ in fight.fighters)
    entry = _last_asked(fight)
    if entry is not None and entry.outcome in FAILED:
        fight.decisive = entry
        fight.reason = entry.outcome.value
        if timed_out is not None and timed_out != (entry.outcome is Outcome.TIMEOUT):
            log.warning("Fight journal: the fight says timed_out=%s, the journal has %r for round %s.",
                        timed_out, entry.outcome.value, entry.number)
    else:
        fight.reason = "timeout" if timed_out else "mistake" if timed_out is not None else ""
    log.info("%s", lost_line(fight))
    _decided(fight)
    _settle(fight)
    return fight


@_never_raises()
def won(channel: Any, *, winner: Any = None, loser: Any = None) -> Fight | None:
    """The fight on ``channel`` is won - by everybody, or (a duel) by ``winner`` against ``loser``."""
    fight = _close(channel, End.WON)
    if fight is None:
        return None
    if loser is None:
        fight.winners = tuple(player_id for player_id, _ in fight.fighters)
        _decided(fight)
        _settle(fight)
        return fight
    loser_id = _ident(loser)[0]
    fight.losers = (loser_id,)
    fight.winners = (_ident(winner)[0],) if winner is not None else ()
    # A duel is decided by the damage of many rounds; the loser's last failed one is the
    # nearest thing to "the round that lost it".
    fight.decisive = next((entry for entry in reversed(fight.rounds_of(loser_id))
                           if entry.outcome in (Outcome.TIMEOUT, Outcome.WRONG_WORD)), None)
    fight.reason = "duel"
    log.info("%s", lost_line(fight))
    _decided(fight)
    _settle(fight)
    return fight


@_never_raises()
def draw(channel: Any) -> Fight | None:
    """The fight on ``channel`` ended without a winner or a loser."""
    fight = _close(channel, End.DRAW)
    if fight is not None:
        _decided(fight)
        _settle(fight)
    return fight


@_never_raises()
def interrupted(channel: Any, reason: str = "") -> Fight | None:
    """The fight on ``channel`` was given up for technical reasons: nobody lost it."""
    fight = _close(channel, End.INTERRUPTED, reason=reason)
    if fight is not None:
        log.info("Fight interrupted: %s | %s | %s", kind_text(fight), fighters_text(fight),
                 reason or "technical reasons")
        _settle(fight)
    return fight


@_never_raises()
def pet_attack(channel: Any, turn: int | None, asked: Any, word: str = "") -> None:
    """Round ``turn`` was not asked: the pet of ``asked`` attacked instead."""
    fight = open_fight(channel)
    if fight is None:
        return
    asked_id, asked_name = _ident(asked) if asked is not None else (None, "")
    _append(fight, Round(number=int(turn) if turn is not None else len(fight.rounds) + 1,
                         asked_id=asked_id, asked_name=asked_name, word=str(word or ""),
                         outcome=Outcome.PET_ATTACK))


@_never_raises()
def saved(channel: Any, by: str = SAVED_BY_PET) -> None:
    """The failed round just played on ``channel`` cost nothing (the pet protected, a spare chance, a dust)."""
    fight = open_fight(channel)
    entry = _last_asked(fight) if fight is not None else None
    if entry is not None and entry.outcome in FAILED:
        entry.saved = by


def _append(fight: Fight, entry: Round) -> None:
    fight.rounds.append(entry)
    if len(fight.rounds) > MAX_ROUNDS:
        del fight.rounds[0]


# -- one round (called by challenge.ask) ----------------------------------------------------

class _NoRound:
    """What :func:`open_round` returns when nothing is recorded: every call does nothing."""

    def sent(self, prompt: Any, *, latency: float = 0.0, grace: float = 0.0, send_time: float = 0.0) -> None:
        pass

    def stretched(self, extra: float) -> None:
        pass

    def fanned_out(self, echo_at: Any, *, raw: float | None, baseline: float | None, excess: float | None,
                   extra: float = 0.0, loop_lag: float = 0.0) -> None:
        pass

    def late_in_grace(self, message: Any, elapsed: float) -> None:
        pass

    def silent(self, net: Any = None) -> None:
        pass

    def answered(self, message: Any, elapsed: float, *, net: Any = None, since: float | None = None) -> None:
        pass

    def disrupted(self, *, gateway: bool = False, stall: float = 0.0) -> None:
        pass

    def timed_out(self, *, stall: float = 0.0) -> None:
        pass

    def coached(self, message: Any, extra: float) -> None:
        pass


NO_ROUND = _NoRound()


class RoundEntry(_NoRound):
    """The round being played; :func:`altermmo.core.challenge.ask` tells it what happens."""

    def __init__(self, fight: Fight, entry: Round, channel_id: int, players: tuple[int, ...]) -> None:
        self.fight = fight
        self.entry = entry
        self.channel_id = channel_id
        #: Whose message after the time is looked for: the asked player (else everybody asked).
        self.targets = (entry.asked_id,) if entry.asked_id is not None else players

    @_never_raises()
    def sent(self, prompt: Any, *, latency: float = 0.0, grace: float = 0.0, send_time: float = 0.0) -> None:
        """The prompt is on Discord.  Whoever is asked now is no longer waited for by an older round."""
        entry = self.entry
        entry.prompt_id = int(prompt.id)
        entry.prompt_at = prompt.created_at
        entry.latency, entry.grace, entry.send_time = float(latency), float(grace), float(send_time)
        if isinstance(prompt.created_at, datetime):
            entry.prompt_lag = (datetime.now(timezone.utc) - prompt.created_at).total_seconds()
        for player_id in self.targets:
            watch = _watches.get((self.channel_id, player_id))
            if watch is not None:
                _end_watch(watch, LateState.NEXT_PROMPT)

    @_never_raises()
    def stretched(self, extra: float) -> None:
        """The round's limit grew by ``extra`` s because the prompt was sent slowly (the limit then holds both)."""
        self.entry.stretch = float(extra)
        self.entry.limit += float(extra)

    @_never_raises()
    def fanned_out(self, echo_at: Any, *, raw: float | None, baseline: float | None, excess: float | None,
                   extra: float = 0.0, loop_lag: float = 0.0) -> None:
        """The prompt came back over the gateway at ``echo_at``; its fan-out was ``excess`` s later than usual.

        ``raw`` / ``baseline``: ``challenge.fanout_raw`` / ``challenge.fanout_baseline``;
        ``extra``: what the round's limit grew by because of it, on top of :meth:`stretched`;
        ``loop_lag``: how late the bot's event loop ran when the echo was heard.
        """
        entry = self.entry
        entry.echo_loop = max(0.0, float(loop_lag))
        entry.echo_at = echo_at if isinstance(echo_at, datetime) else None
        entry.fanout = None if raw is None else float(raw)
        entry.fanout_base = None if baseline is None else float(baseline)
        entry.fanout_excess = None if excess is None else float(excess)
        if extra > 0:
            entry.fanout_extra = float(extra)
            entry.stretch += float(extra)
            entry.limit += float(extra)

    @_never_raises()
    def coached(self, message: Any, extra: float) -> None:
        """A newcomer typed the word with spaces and was told so (``challenge.coach``): the limit grew by ``extra``."""
        self.entry.coach_extra += float(extra)
        self.entry.limit += float(extra)

    @_never_raises()
    def late_in_grace(self, message: Any, elapsed: float) -> None:
        """A message arrived while the round still listened, but it was created after the limit."""
        entry = self.entry
        author_id = int(message.author.id)
        if author_id in self.targets and entry.late is None:
            entry.late = Late(after=float(elapsed), text=_typed(entry, message.content), in_grace=True,
                              arrival=arrival_of(message), message=message)
            entry.late_state = LateState.FOUND

    @_never_raises()
    def silent(self, net: Any = None) -> None:
        """The round stopped listening without an answer: from now on :func:`heard` listens.

        ``net``: the bot's connection monitor - a watch that ends with nothing
        notes whether the gateway connection dropped while it listened.
        """
        if self.entry.late is None and self.entry.prompt_at is not None:
            _start_watch(self.fight, self.entry, self.channel_id, self.targets, net)

    @_never_raises()
    def answered(self, message: Any, elapsed: float, *, net: Any = None, since: float | None = None) -> None:
        """A fighter answered in time (the right word or not).

        ``net`` / ``since``: the connection monitor and the start of the round -
        an answered round is not checked for a dropped connection by the fight,
        the journal notes it all the same.
        """
        entry = self.entry
        _drop_watch(entry)
        entry.late, entry.late_state = None, LateState.NONE
        author_id, author_name = _ident(message.author)
        text = str(message.content or "").strip().lower()
        entry.elapsed = float(elapsed)
        entry.typed = _typed(entry, message.content)
        entry.typed_by_id, entry.typed_by_name = author_id, author_name
        entry.arrival = arrival_of(message)
        entry.disturbed = bool(net is not None and since is not None and net.disrupted_since(since))
        if entry.asked_id is not None and author_id != entry.asked_id:
            entry.outcome = Outcome.WRONG_PLAYER
        elif answer_matches(entry, message.content):
            entry.outcome = Outcome.CORRECT
        else:
            entry.outcome = Outcome.WRONG_WORD
            self._answer_of_the_previous_round(message, text)

    def _answer_of_the_previous_round(self, message: Any, text: str) -> None:
        """A wrong word that is the word of the player's previous, timed-out round was that round's answer.

        It arrived after the next prompt, so the bot took it for the answer
        to that one.  The journal says so: the earlier round gets its late
        answer, this one a note (:attr:`Round.stale_of`).
        """
        entry = self.entry
        mine = [other for other in self.fight.rounds_of(entry.asked_id) if other is not entry]  # type: ignore[arg-type]
        previous = mine[-1] if mine else None
        if (previous is None or previous.outcome is not Outcome.TIMEOUT or previous.late is not None
                or previous.late_state is not LateState.NEXT_PROMPT or previous.prompt_at is None
                or not answer_matches(previous, message.content)):
            return
        previous.late = Late(after=(message.created_at - previous.prompt_at).total_seconds(),
                             text=_typed(previous, message.content), arrival=arrival_of(message))
        previous.late_state = LateState.FOUND
        entry.stale_of = previous.number
        log.info("%s", late_line(self.fight, previous))
        _report_in_time(self.fight, previous)

    @_never_raises()
    def disrupted(self, *, gateway: bool = False, stall: float = 0.0) -> None:
        """The round does not count: the connection dropped or the event loop stalled."""
        entry = self.entry
        _drop_watch(entry)
        entry.late, entry.late_state = None, LateState.NONE
        entry.outcome = Outcome.DISRUPTED
        entry.disturbed = bool(gateway)
        entry.stall = max(float(stall), 0.0)

    @_never_raises()
    def timed_out(self, *, stall: float = 0.0) -> None:
        """Nobody answered in time (and it was not the bot's connection)."""
        entry = self.entry
        entry.outcome = Outcome.TIMEOUT
        entry.elapsed = None
        entry.stall = max(float(stall), 0.0)
        entry.verdict_at = time.monotonic()
        if entry.late is not None and entry.late.in_grace:
            log.info("%s", late_line(self.fight, entry))  # (it used to be a DEBUG line of the round)
        elif entry.late is not None:
            # (heard while the round still looked into the channel's history - the round takes such an answer
            # itself when it is written in time; should one still be left here: told now that it is a timeout)
            _report_in_time(self.fight, entry)


@_never_raises(NO_ROUND)
def open_round(channel_id: int, *, turn: int | None, asked: Any, word: str | None, prompt: str,
               limit: float, players: Iterable[int] | None, loose: bool = False) -> _NoRound:
    """Start recording a round of the fight open on the channel.

    :data:`NO_ROUND` when there is nothing to record: no fight is open there,
    or the question has no expected ``word`` (it is not a fight round).
    ``loose``: ``word`` is a whole sentence (:attr:`Round.loose`).
    """
    if word is None:
        return NO_ROUND
    fight = _open.get(int(channel_id))
    if fight is None:
        return NO_ROUND
    asked_id, asked_name = _ident(asked) if asked is not None else (None, "")
    entry = Round(number=int(turn) if turn is not None else len(fight.rounds) + 1,
                  asked_id=asked_id, asked_name=asked_name, word=str(word).strip().lower(),
                  prompt=clip(_without_invisible(prompt), LOOSE_TEXT_LIMIT) if loose else clip(prompt, PROMPT_LIMIT),
                  limit=float(limit),
                  loose=bool(loose))
    _append(fight, entry)
    return RoundEntry(fight, entry, int(channel_id), tuple(int(player) for player in players or ()))


# -- one button round (the Żniwiarz) ---------------------------------------------------------

class _NoClick:
    """What :func:`open_click_round` returns when nothing is recorded: every call does nothing."""

    def shown(self, message_id: Any, at: datetime | None, *, how: str, latency: float = 0.0, grace: float = 0.0,
              send_time: float = 0.0) -> None:
        pass

    def stretched(self, extra: float) -> None:
        pass

    def ignored(self) -> None:
        pass

    def clicked(self, player: Any, emoji: str, *, correct: bool, clicked_at: datetime | None, reaction: float,
                received_at: datetime | None = None, net: Any = None, since: float | None = None) -> None:
        pass

    def late(self, player: Any, emoji: str, *, clicked_at: datetime | None, reaction: float,
             received_at: datetime | None = None) -> None:
        pass

    def after_deadline(self, player: Any, emoji: str, *, clicked_at: datetime | None, reaction: float,
                       in_time: bool, received_at: datetime | None = None) -> None:
        pass

    def timed_out(self, *, stall: float = 0.0) -> None:
        pass

    def disrupted(self, *, gateway: bool = False, stall: float = 0.0) -> None:
        pass

    def next_shown(self, at: datetime | None, *, how: str) -> None:
        pass


NO_CLICK = _NoClick()


class ClickRound(_NoClick):
    """The button round being played; ``features/reaper.py`` tells it what happens (never raises, never waits).

    The round's :class:`Round` uses the fields of a typed round where they
    mean the same: ``word`` is the name of what is to be clicked, ``elapsed``
    the reaction (Discord's stamp of the click minus Discord's stamp of the
    layout), ``typed`` the emoji clicked, ``prompt_at`` the layout's stamp.
    A wrong emoji is :attr:`Outcome.WRONG_WORD`; another player's click
    never decides a round (it is acknowledged and counted in
    :attr:`ClickTimes.ignored`).  No late-answer watch (a click has no
    history to look in): a click after the time is known when it came while
    the round still listened (:meth:`late`, ``Late.in_grace``), or - the
    first one only - when it came after the round had ended without a click
    (:meth:`after_deadline`, ``Late.in_grace`` False; review 2026-11-30: made
    in time by Discord's clock, it is trouble on the way to the bot, and the
    lag answer says so).
    """

    def __init__(self, fight: Fight, entry: Round) -> None:
        self.fight = fight
        self.entry = entry

    @property
    def times(self) -> ClickTimes:
        assert self.entry.click is not None
        return self.entry.click

    @_never_raises()
    def shown(self, message_id: Any, at: datetime | None, *, how: str, latency: float = 0.0, grace: float = 0.0,
              send_time: float = 0.0) -> None:
        """The layout is on Discord (``at``: its stamp; ``how`` it was learnt - see :attr:`ClickTimes.shown_by`)."""
        entry = self.entry
        entry.prompt_id = int(message_id or 0)
        entry.prompt_at = at
        entry.latency, entry.grace, entry.send_time = float(latency), float(grace), float(send_time)
        if isinstance(at, datetime):
            entry.prompt_lag = (datetime.now(timezone.utc) - at).total_seconds()
        self.times.shown_at, self.times.shown_by = at, how

    @_never_raises()
    def stretched(self, extra: float) -> None:
        """The layout was shown slowly: its limit grew by ``extra`` s (``challenge.slow_send_bonus``)."""
        self.entry.stretch = float(extra)
        self.entry.limit += float(extra)

    @_never_raises()
    def ignored(self) -> None:
        self.times.ignored += 1

    def _click(self, player: Any, emoji: str, clicked_at: datetime | None, received_at: datetime | None) -> None:
        entry = self.entry
        entry.typed = clip(emoji)
        entry.typed_by_id, entry.typed_by_name = _ident(player)
        times = self.times
        times.clicked, times.clicked_at = clip(emoji), clicked_at
        times.received_at = received_at or datetime.now(timezone.utc)

    @_never_raises()
    def clicked(self, player: Any, emoji: str, *, correct: bool, clicked_at: datetime | None, reaction: float,
                received_at: datetime | None = None, net: Any = None, since: float | None = None) -> None:
        """A click made in time decided the round (the right emoji or not)."""
        entry = self.entry
        self._click(player, emoji, clicked_at, received_at)
        entry.elapsed = float(reaction)
        entry.disturbed = bool(net is not None and since is not None and net.disrupted_since(since))
        if entry.asked_id is not None and entry.typed_by_id != entry.asked_id:
            entry.outcome = Outcome.WRONG_PLAYER
        else:
            entry.outcome = Outcome.CORRECT if correct else Outcome.WRONG_WORD

    @_never_raises()
    def late(self, player: Any, emoji: str, *, clicked_at: datetime | None, reaction: float,
             received_at: datetime | None = None) -> None:
        """A click came while the round still listened, but it was made after the limit: a timeout."""
        entry = self.entry
        self._click(player, emoji, clicked_at, received_at)
        entry.outcome = Outcome.TIMEOUT
        entry.elapsed = None
        entry.late = Late(after=float(reaction), text=clip(emoji), in_grace=True)
        entry.late_state = LateState.FOUND
        log.info("%s", late_line(self.fight, entry))

    @_never_raises()
    def after_deadline(self, player: Any, emoji: str, *, clicked_at: datetime | None, reaction: float,
                       in_time: bool, received_at: datetime | None = None) -> None:
        """The first click on the layout after the round ended without one (the bot no longer listened).

        ``in_time``: Discord took it within the limit (plus the tolerance) - it
        only reached the bot too late.  Kept in :attr:`Round.late` (``in_grace``
        False); the round stays a timeout (it may already be).
        """
        entry = self.entry
        if entry.late is not None:
            return
        self._click(player, emoji, clicked_at, received_at)
        entry.late = Late(after=float(reaction), text=clip(emoji), in_grace=False)
        entry.late_state = LateState.FOUND
        self.times.delivered_late = bool(in_time)
        log.info("%s", late_line(self.fight, entry))

    @_never_raises()
    def timed_out(self, *, stall: float = 0.0) -> None:
        """Nothing in time decided the round (a click that comes after its end is :meth:`after_deadline`)."""
        entry = self.entry
        entry.outcome = Outcome.TIMEOUT
        entry.elapsed = None
        entry.stall = max(float(stall), 0.0)

    @_never_raises()
    def disrupted(self, *, gateway: bool = False, stall: float = 0.0) -> None:
        """The round does not count: the layout could not be shown, the connection dropped, the loop stalled."""
        entry = self.entry
        entry.outcome = Outcome.DISRUPTED
        entry.disturbed = bool(gateway)
        entry.stall = max(float(stall), 0.0)

    @_never_raises()
    def next_shown(self, at: datetime | None, *, how: str) -> None:
        """What the deciding click made the player see next is on Discord (``at``: its stamp)."""
        times = self.times
        if at is not None and times.clicked_at is not None:
            times.next_after = (at - times.clicked_at).total_seconds()
            times.next_by = how


@_never_raises(NO_CLICK)
def open_click_round(channel: Any, *, turn: int, asked: Any, word: str, target: str, limit: float,
                     buttons: int) -> _NoClick:
    """Start recording a button round of the fight open on ``channel`` (:data:`NO_CLICK` without one)."""
    fight = _open.get(int(getattr(channel, "id", channel)))
    if fight is None:
        return NO_CLICK
    asked_id, asked_name = _ident(asked) if asked is not None else (None, "")
    entry = Round(number=int(turn), asked_id=asked_id, asked_name=asked_name, word=str(word), prompt=clip(target),
                  limit=float(limit), click=ClickTimes(target=str(target), buttons=int(buttons)))
    _append(fight, entry)
    return ClickRound(fight, entry)


# -- the answer after the time is up --------------------------------------------------------

def _start_watch(fight: Fight, entry: Round, channel_id: int, players: tuple[int, ...],
                 net: Any = None) -> None:
    if not players:
        return  # (a round anybody may answer: there is nobody to wait for)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no event loop, no timer: a watch must never outlive its bound
    keys = tuple((channel_id, player_id) for player_id in players)
    for key in keys:
        older = _watches.get(key)
        if older is not None:
            _end_watch(older, LateState.NEXT_PROMPT)
    watch = _Watch(fight, entry, keys, time.monotonic(), net=net)
    watch.handle = loop.call_later(LATE_WATCH, _expire, watch)
    for key in keys:
        _watches[key] = watch
    entry.late_state = LateState.WATCHING


def _forget_watch(watch: _Watch, late: Late | None = None) -> None:
    for key in watch.keys:
        if _watches.get(key) is watch:
            del _watches[key]
    if watch.handle is not None:
        watch.handle.cancel()
        watch.handle = None
    waiters, watch.waiters = watch.waiters, []
    for waiter in waiters:  # (:func:`late_answer`: how the watch ended)
        try:
            if not waiter.done():
                waiter.set_result(late)
        except RuntimeError:  # (its event loop is gone - nobody waits any more)
            pass


def _watch_of(entry: Round) -> _Watch | None:
    return next((watch for watch in _watches.values() if watch.entry is entry), None)


def _drop_watch(entry: Round) -> None:
    """Stop listening for ``entry`` without a word (the round turned out not to be a timeout)."""
    if entry.late_state is LateState.WATCHING:
        watch = _watch_of(entry)
        if watch is not None:
            _forget_watch(watch)


def _end_watch(watch: _Watch, state: LateState, late: Late | None = None) -> None:
    _forget_watch(watch, late)
    entry = watch.entry
    entry.watched = time.monotonic() - watch.started
    entry.late = late
    entry.late_state = state
    if late is None and watch.net is not None:
        entry.watch_disturbed = bool(watch.net.disrupted_since(watch.started))
    if state is not LateState.STOPPED:
        log.info("%s", late_line(watch.fight, entry))
    if late is not None:
        _report_in_time(watch.fight, entry)
    _settle(watch.fight)  # (an ended fight waited for this answer to be archived)


def written_in_time(entry: Round) -> bool:
    """True when the late answer of ``entry`` was created within its limit (+ :data:`IN_TIME_TOLERANCE`).

    Only for an answer that came after the round had stopped listening (not one
    heard inside the round: that one was judged by the round itself).
    """
    late = entry.late
    return (late is not None and not late.in_grace and entry.click is None
            and late.after <= entry.limit + IN_TIME_TOLERANCE)


#: The owner's alert (Polish, his log channel) about an answer written in time that came after the verdict.
LOG_IN_TIME_LATE = ("⏱️ Odpowiedź napisana NA CZAS dotarła do bota dopiero po końcu nasłuchu rundy "
                    "(werdykt: „nie zdążyłeś”): "
                    "{kind} | {who} | runda {turn}, słowo `{word}`, wpisano `{typed}` ({right}). Napisana "
                    "{after:.2f} s po pokazaniu słowa przy limicie {limit:.2f} s (+{tolerance:.2f} s tolerancji); "
                    "bot dostał ją {heard}.{grace}")
#: ... its end when the removed extra second of listening (until 2026-12-04) would have caught the answer.
LOG_IN_TIME_GRACE = " Dawna dodatkowa sekunda nasłuchu by ją złapała."
#: That extra second (``challenge.MIN_GRACE`` as it was for the typed rounds).
OLD_GRACE = 1.0


def _report_in_time(fight: Fight, entry: Round) -> None:
    """A timed-out round's late answer was written in time: WARNING + the owner is told (:data:`owner_hook`).

    The removed second of listening after the limit (``challenge.MIN_GRACE``,
    owner 2026-12-04) would have caught it - the owner wants to know whether
    that ever happens.  Only for a round that ended as a timeout (an answer
    the round still found in the channel's history made it answered); once
    per round.  Never raises.
    """
    try:
        if entry.outcome is not Outcome.TIMEOUT or not written_in_time(entry) or entry.in_time_reported:
            return
        entry.in_time_reported = True
        late = entry.late
        assert late is not None
        if late.heard_after is None:
            heard = "dopiero po pokazaniu następnego słowa"
        else:
            # (timed from the end of the round's own listening - not from the loss message, posted later)
            heard = f"{late.heard_after:.2f} s po końcu nasłuchu rundy, " + (
                "jeszcze przed ogłoszeniem wyniku (runda czytała wtedy historię kanału)" if late.before_verdict
                else "już po werdykcie")
        caught = late.heard_after is not None and late.heard_after <= OLD_GRACE
        log.warning("In-time answer after the round stopped listening: %s; received %s%s.",
                    late_line(fight, entry),
                    (f"{late.heard_after:.2f} s after the round stopped listening, "
                     + ("before the verdict" if late.before_verdict else "after the verdict"))
                    if late.heard_after is not None else "only after the next prompt",
                    " (the old second of grace would have caught it)" if caught else "")
        hook = owner_hook
        if hook is None:
            return
        hook(LOG_IN_TIME_LATE.format(
            kind=kind_text(fight), who=f"{entry.asked_name or fighters_text(fight)} ({entry.asked_id})",
            turn=entry.number, word=entry.word, typed=late.text,
            right="dobre słowo" if answer_matches(entry, late.text) else "inne słowo",
            after=late.after, limit=entry.limit, tolerance=IN_TIME_TOLERANCE, heard=heard,
            grace=LOG_IN_TIME_GRACE if caught else ""))
    except Exception:  # noqa: BLE001 - a by-product, see _never_raises
        log.exception("Fight journal: the alert about an answer written in time failed (the fight is not affected).")


def _expire(watch: _Watch) -> None:
    """The timer of a watch: nothing came within :data:`LATE_WATCH`."""
    try:
        watch.handle = None
        if any(_watches.get(key) is watch for key in watch.keys):
            _end_watch(watch, LateState.NOTHING)
    except Exception:  # noqa: BLE001 - a timer callback has nobody to raise to
        log.exception("Fight journal: closing a late-answer watch failed.")


def heard(message: Any) -> None:
    """Every message the bot receives passes here: is it the answer somebody is still owed?

    The first message the asked player writes on the fight's channel after
    the prompt ends the watch of that round.  Commands and complaints about
    lag are not answers and are skipped.  Nothing is consumed: the message
    goes on to the commands and to every listener as before.  An answer that
    was written in time (by Discord's stamps) but came only now - after the
    verdict - is a WARNING and a line for the owner (:func:`_report_in_time`,
    owner 2026-12-04: the round no longer listens a second past its limit).
    Never raises.
    """
    if not _watches:
        return
    try:
        author = message.author
        if getattr(author, "bot", False):
            return
        watch = _watches.get((message.channel.id, author.id))
        if watch is None or message.id <= watch.entry.prompt_id or watch.entry.prompt_at is None:
            return
        text = str(message.content or "")
        if is_command_text(text) or is_lag_complaint(text):
            return
        after = (message.created_at - watch.entry.prompt_at).total_seconds()
        _end_watch(watch, LateState.FOUND, Late(after=after, text=_typed(watch.entry, text),
                                                arrival=arrival_of(message),
                                                heard_after=time.monotonic() - watch.started,
                                                before_verdict=watch.entry.outcome is None, message=message))
    except Exception:  # noqa: BLE001 - see the docstring
        log.exception("Fight journal: looking at a message failed.")


# -- a loss retracted: typed in time, stuck on the way to Discord (owner, 2026-12-06) -------------
#
# Owner: sometimes a player presses Enter in time, but his message hangs about 2.2-2.4 s between his device
# and Discord, arrives after the round's limit and he loses a fight he had won.  The archive (2026-11-26 ..
# 12-05) has 3 such cases among 19 timeouts - eglerio_ (boss 12-03 16:06, tower 12-05 23:24), okamishii
# (boss 11-26 21:02): each pressed at ~1.5 s against a 2-2.8 s limit, the message 2.2-2.4 s slower than his
# best of the fight.  The player's app stamps the message (its nonce) when Enter is pressed, so Discord's
# stamp minus the nonce (``Arrival.upload``) is the trip up plus the device clock's offset; the excess over
# the same player's best in the same fight is the trip's delay alone.  ``features/lossmsg.py`` holds a
# timed-out loss for a moment and retracts it when such an answer comes.

#: The answer took at least this much longer than the player's best to reach Discord (seconds) ...
STUCK_MIN_EXCESS = 0.75
#: ... and at most this much: a longer "lag" is not believed - the nonce is set by the player's app.
STUCK_MAX_EXCESS = 3.0
#: His answers with a send time (a nonce) earlier in the same fight: without as many his best is not known.
STUCK_MIN_SAMPLES = 3
#: Retractions one player may get in one fight: a device clock stepping back mid-fight would make every
#: later answer look "stuck" - the lag must also be sudden (:func:`judge_stuck`: the answer before was normal).
STUCK_MAX_PER_FIGHT = 1


def judge_stuck(upload: float | None, uploads: Iterable[float | None], after: float,
                limit: float) -> Retraction | None:
    """The maths: an answer created ``after`` s after the prompt was typed in time, but stuck on its way?

    ``upload``: its nonce -> Discord time; ``uploads``: those of the player's earlier answers in the fight,
    oldest first; ``limit``: the round's (stretched) limit.  Enter was pressed at ``after - excess`` where
    ``excess`` is ``upload`` minus the best of ``uploads``.  A :class:`Retraction` when every one holds: at
    least :data:`STUCK_MIN_SAMPLES` earlier send times, the newest of them normal (less than
    :data:`STUCK_MIN_EXCESS` over the best: the lag is sudden, not a device clock that stepped back), an
    excess from :data:`STUCK_MIN_EXCESS` to :data:`STUCK_MAX_EXCESS`, Enter pressed after the prompt and no
    later than ``limit`` + :data:`IN_TIME_TOLERANCE`; else None.  Never raises.
    """
    try:
        if upload is None:
            return None
        samples = [float(value) for value in uploads if value is not None]
        if len(samples) < STUCK_MIN_SAMPLES:
            return None
        best = min(samples)
        if samples[-1] - best >= STUCK_MIN_EXCESS:  # (the answer before was "stuck" too: not a sudden lag)
            return None
        excess = float(upload) - best
        press = float(after) - excess
        if not STUCK_MIN_EXCESS <= excess <= STUCK_MAX_EXCESS:
            return None
        if press <= 0 or press > float(limit) + IN_TIME_TOLERANCE:  # (pressed before the word existed: no)
            return None
        return Retraction(upload=float(upload), best=best, samples=len(samples), excess=excess, after=float(after),
                          press=press, limit=float(limit))
    except (TypeError, ValueError):
        return None


def send_times(fight: Fight, player_id: int | None, *, besides: Round | None = None) -> list[float]:
    """The send times (``Arrival.upload``) of ``player_id``'s answers in ``fight`` - once per message, oldest first.

    The answers given in time (a retracted round's late answer is not one), ``besides`` excluded.
    """
    seen: set[int] = set()
    found: list[float] = []
    for entry in fight.rounds:
        arrival = entry.arrival
        if entry is besides or arrival is None or entry.typed_by_id != player_id or arrival.upload is None:
            continue
        if arrival.message_id in seen:
            continue
        seen.add(arrival.message_id)
        found.append(arrival.upload)
    return found


def last_round(channel: Any) -> tuple[Fight, Round] | None:
    """``(fight, round)``: the newest round somebody was asked in the fight open on ``channel`` (None: none)."""
    fight = open_fight(channel)
    entry = _last_asked(fight) if fight is not None else None
    return None if entry is None else (fight, entry)  # type: ignore[return-value]


def may_be_stuck(fight: Fight, entry: Round) -> bool:
    """True when an answer of ``entry`` coming now could still retract its timeout (:func:`stuck_in_time`).

    A typed round asked of one player that timed out, not retracted yet, the player with at least
    :data:`STUCK_MIN_SAMPLES` send times in the fight and fewer than :data:`STUCK_MAX_PER_FIGHT`
    retractions in it.  Never raises.
    """
    try:
        if entry.outcome is not Outcome.TIMEOUT or entry.click is not None or entry.asked_id is None:
            return False
        if entry.retracted is not None:
            return False
        retracted = sum(1 for other in fight.rounds if other.retracted is not None and other.asked_id == entry.asked_id)
        return (retracted < STUCK_MAX_PER_FIGHT
                and len(send_times(fight, entry.asked_id, besides=entry)) >= STUCK_MIN_SAMPLES)
    except Exception:  # noqa: BLE001 - see _never_raises
        log.exception("Fight journal: judging a timeout failed (the fight is not affected).")
        return False


def stuck_in_time(fight: Fight, entry: Round, late: Late | None) -> Retraction | None:
    """``late`` - the answer after the time of the timed-out ``entry`` - was typed in time (:func:`judge_stuck`)?

    Only the asked player's RIGHT answer counts (a party's other members never do, a wrong word never does).
    Never raises.
    """
    try:
        if late is None or not may_be_stuck(fight, entry):
            return None
        message = late.message
        if message is not None and getattr(getattr(message, "author", None), "id", None) != entry.asked_id:
            return None
        if not answer_matches(entry, message.content if message is not None else late.text):
            return None
        upload = late.arrival.upload if late.arrival is not None else None
        return judge_stuck(upload, send_times(fight, entry.asked_id, besides=entry), late.after, entry.limit)
    except Exception:  # noqa: BLE001 - see _never_raises
        log.exception("Fight journal: judging a late answer failed (the fight is not affected).")
        return None


def late_answer(entry: Round) -> asyncio.Future | None:
    """What comes after the time of ``entry``: a future of its :class:`Late` (None: the watch ended without one).

    Done at once when the answer is already known; resolved when the late-answer watch hears it or
    ends.  None when nothing is awaited (no watch, no answer) or there is no event loop.  Never raises.
    """
    try:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        if entry.late is not None:
            future.set_result(entry.late)
            return future
        watch = _watch_of(entry) if entry.late_state is LateState.WATCHING else None
        if watch is None:
            return None
        watch.waiters.append(future)
        return future
    except Exception:  # noqa: BLE001 - see _never_raises
        log.exception("Fight journal: waiting for a late answer failed (the fight is not affected).")
        return None


@_never_raises()
def retract(fight: Fight, entry: Round, retraction: Retraction) -> None:
    """The timeout of ``entry`` is retracted: its late answer counts as given in time - the right one.

    The round becomes CORRECT, answered by the asked player with the late answer - which stays in
    :attr:`Round.late` only (it did come late; :attr:`Round.arrival` is for an answer given in time, so the
    message is counted once: :func:`send_times`, the archive's readers) - and says so
    (:attr:`Round.retracted`, archived).  The fight goes on in the same journal.
    """
    late = entry.late
    entry.outcome = Outcome.CORRECT
    entry.retracted = retraction
    entry.elapsed = retraction.after
    entry.typed_by_id, entry.typed_by_name = entry.asked_id, entry.asked_name
    if late is not None:
        entry.typed = late.text
    log.warning("Loss retracted (typed in time, stuck on the way to Discord): %s | %s | %s",
                kind_text(fight), fighters_text(fight), _round_text(fight, entry) + ": " + _outcome_text(entry))


# -- look-ups -------------------------------------------------------------------------------

def last_fight(player_id: int) -> Fight | None:
    """The last fight ``player_id`` took part in (None when it is forgotten)."""
    try:
        _prune()
        return _last.get(int(player_id))
    except Exception:  # noqa: BLE001
        log.exception("Fight journal: look-up failed.")
        return None


def find_fight(who: str) -> tuple[Fight, int] | None:
    """``(fight, player id)`` for an id, a mention or a name of a fighter; the newest fight wins."""
    try:
        _prune()
        wanted = str(who or "").strip()
        match = re.fullmatch(r"<@!?(\d{5,20})>|(\d{5,20})", wanted)
        if match is not None:
            player_id = int(match.group(1) or match.group(2))
            fight = _last.get(player_id)
            return (fight, player_id) if fight is not None else None
        wanted = wanted.lstrip("@").casefold()
        found = [(fight, player_id) for fight in _last.values() for player_id, name in fight.fighters
                 if name.casefold() == wanted and _last.get(player_id) is fight]
        return max(found, key=lambda pair: pair[0].serial) if found else None
    except Exception:  # noqa: BLE001
        log.exception("Fight journal: look-up failed.")
        return None


def recent() -> list[Fight]:
    """The fights of the ring, oldest first."""
    return list(_recent)


# -- the lines for logs/altermmo.log ---------------------------------------------------------

def kind_text(fight: Fight) -> str:
    if fight.kind == KIND_TOWER:
        return f"tower floor {fight.detail}"
    if fight.kind == KIND_GROUP:
        return "group boss"
    if fight.kind == KIND_DUEL:
        return "duel"
    if fight.kind == KIND_REAPER:  # (the detail is the class of the sacrificed pet: M / U / S)
        return f"reaper (pet class {fight.detail})" if fight.detail else "reaper"
    if fight.kind == KIND_DEITY:  # (the detail is the deity's id)
        return f"deity {fight.detail}" if fight.detail else "deity"
    return f"{fight.kind} (rarity {fight.detail})" if fight.detail is not None else fight.kind


def fighters_text(fight: Fight) -> str:
    return ", ".join(f"{name} ({player_id})" for player_id, name in fight.fighters)


def _round_text(fight: Fight, entry: Round) -> str:
    whom = f" for {entry.asked_name}" if fight.party and entry.asked_name else ""
    return f"round {entry.number}{whom}, word {entry.word!r}, limit {entry.limit:.2f} s"


def _late_text(entry: Round) -> str:
    late = entry.late
    if late is not None and entry.click is not None:
        when = "" if late.in_grace else (" - made IN TIME, it reached the bot only after the round had ended"
                                         if entry.click.delivered_late
                                         else " - it reached the bot after the round had ended")
        return (f"click {late.after:.2f} s after the layout, {late.after - entry.limit:.2f} s "
                f"over the limit: {late.text!r}{when}")
    if late is not None:
        when = ""
        if written_in_time(entry):
            when = (" - written IN TIME, it reached the bot after the round stopped listening, before the verdict"
                    if late.before_verdict else " - written IN TIME, it reached the bot only after the verdict")
        return (f"first message {late.after:.2f} s after the prompt, {late.after - entry.limit:.2f} s "
                f"over the limit: {late.text!r}{when}")
    if entry.click is not None:
        return "no click in time"
    if entry.late_state is LateState.WATCHING:
        return f"no answer in time (listening {LATE_WATCH:.0f} s more for a late one)"
    dropped = " (the connection DROPPED while listening)" if entry.watch_disturbed else ""
    if entry.late_state is LateState.NOTHING:
        return f"no answer, none within {entry.watched:.0f} s after the round either{dropped}"
    if entry.late_state is LateState.NEXT_PROMPT:
        return f"no answer, none before the next prompt {entry.watched:.1f} s later either{dropped}"
    return "no answer in time"


def _outcome_text(entry: Round) -> str:
    if entry.outcome is Outcome.TIMEOUT:
        return _late_text(entry)
    if entry.outcome is Outcome.WRONG_WORD:
        stale = f" (the word of round {entry.stale_of}, late)" if entry.stale_of is not None else ""
        return f"wrong word {entry.typed!r} after {entry.elapsed or 0.0:.2f} s{stale}"
    if entry.outcome is Outcome.WRONG_PLAYER:
        return (f"answered by {entry.typed_by_name} instead of {entry.asked_name} after "
                f"{entry.elapsed or 0.0:.2f} s: {entry.typed!r}")
    if entry.retracted is not None:
        return f"correct - a timeout retracted: {retraction_text(entry.retracted)}"
    return entry.outcome.value if entry.outcome is not None else "unfinished"


def retraction_text(retraction: Retraction) -> str:
    """The numbers of a retracted loss, for the log."""
    return (f"created {retraction.after:.2f} s after the prompt, Enter pressed at {retraction.press:.2f} s "
            f"(limit {retraction.limit:.2f} s + {IN_TIME_TOLERANCE:.2f} s): client send {retraction.upload:+.2f} s, "
            f"{retraction.excess:+.2f} s over the player's best {retraction.best:+.2f} s of {retraction.samples}")


def _health_text(fight: Fight, entry: Round) -> str:
    stall = f", event loop late by {entry.stall:.2f} s" if entry.stall >= 0.05 else ""
    fanout = (f", prompt fan-out {entry.fanout_excess:+.2f} s against the usual"
              if getattr(entry, "fanout_excess", None) is not None else "")
    if getattr(entry, "echo_loop", 0.0) > 0.1:  # (challenge.LOOP_LAG_LIMIT: the fan-out was not judged)
        fanout += f", prompt echo heard with the event loop {entry.echo_loop:.2f} s late"
    return (f"latency {entry.latency * 1000:.0f} ms, grace {entry.grace:.2f} s, connection "
            f"{'DISTURBED' if entry.disturbed else 'steady'}{stall}{fanout}, "
            f"{len(fight.disrupted_rounds())} disrupted round(s)")


def arrivals_of(fight: Fight, player_id: int | None) -> list[Arrival]:
    """Every recorded arrival of ``player_id``'s messages in the fight (answers in time and late ones)."""
    found: list[Arrival] = []
    for entry in fight.rounds:
        if entry.arrival is not None and entry.typed_by_id == player_id:
            found.append(entry.arrival)
        if entry.late is not None and entry.late.arrival is not None and entry.asked_id == player_id:
            found.append(entry.late.arrival)
    return found


def answer_arrival(entry: Round) -> Arrival | None:
    """The arrival of what decided ``entry``: the answer in time, else the late one."""
    if entry.arrival is not None:
        return entry.arrival
    return entry.late.arrival if entry.late is not None else None


def arrival_text(fight: Fight, entry: Round) -> str:
    """The times of the answer of ``entry`` (" | ..." for a log line; '' when it had no answer).

    "send +0.31 s (+0.12 s over this fight's best of 7)" - nonce -> Discord;
    only the excess means something (the device's clock offset is in both).
    A message without a nonce adds nothing to the line (the archive has it).
    """
    arrival = answer_arrival(entry)
    if arrival is None or arrival.nonce is None:
        return ""
    parts = []
    upload = arrival.upload
    if upload is None:
        parts.append(f"no client send time (nonce {arrival.nonce!r} is not a time)")
    else:
        player_id = entry.typed_by_id if entry.arrival is arrival else entry.asked_id
        uploads = [item.upload for item in arrivals_of(fight, player_id) if item.upload is not None]
        best = min(uploads) if uploads else upload
        parts.append(f"client send {upload:+.2f} s ({upload - best:+.2f} s over this fight's best of "
                     f"{len(uploads)})")
    if arrival.delivery is not None:
        parts.append(f"Discord->bot {arrival.delivery:.2f} s")
    return " | " + ", ".join(parts)


def lost_line(fight: Fight) -> str:
    """The one INFO line of a lost fight (the owner analyses fights from the log file)."""
    entry = fight.decisive
    if fight.kind == KIND_DUEL:
        loser = fight.losers[0] if fight.losers else None
        mine = fight.rounds_of(loser) if loser is not None else []
        tally = (f"{len(mine)} round(s) asked, "
                 f"{sum(1 for item in mine if item.outcome is Outcome.TIMEOUT)} without an answer in time, "
                 f"{sum(1 for item in mine if item.outcome is Outcome.WRONG_WORD)} with a wrong word")
        who = f"{fight.name_of(loser)} ({loser}) lost to {', '.join(fight.name_of(w) for w in fight.winners)}"
        if entry is None:
            return f"Fight lost: duel | {who} | {tally}; no failed round"
        return (f"Fight lost: duel | {who} | {tally}; last failed {_round_text(fight, entry)}: "
                f"{_outcome_text(entry)} | {_health_text(fight, entry)}{arrival_text(fight, entry)}")
    if entry is None:
        return (f"Fight lost: {kind_text(fight)} | {fighters_text(fight)} | no round recorded "
                f"({fight.reason or 'unknown reason'})")
    return (f"Fight lost: {kind_text(fight)} | {fighters_text(fight)} | {_round_text(fight, entry)}: "
            f"{_outcome_text(entry)} | {_health_text(fight, entry)}{arrival_text(fight, entry)}")


def late_line(fight: Fight, entry: Round) -> str:
    """The INFO line written when the watch of a timed-out round ends."""
    return (f"Late answer: {kind_text(fight)} | {entry.asked_name or fighters_text(fight)} "
            f"({entry.asked_id}) | {_round_text(fight, entry)}: {_late_text(entry)}{arrival_text(fight, entry)}")


def summary_line(fight: Fight) -> str:
    """The INFO line of an archived fight: how it ended and how its answers travelled."""
    asked = [entry for entry in fight.rounds if entry.outcome not in (None, Outcome.PET_ATTACK)]
    arrivals = [(entry, answer_arrival(entry)) for entry in asked]
    answered = [(entry, arrival) for entry, arrival in arrivals if arrival is not None]
    timed = [(entry, arrival) for entry, arrival in answered if arrival.upload is not None]
    end = fight.end.value if fight.end is not None else "never ended"
    text = (f"Fight archived: {kind_text(fight)} | {fighters_text(fight)} | {end}, {len(asked)} round(s), "
            f"client send time in {len(timed)}/{len(answered)} answer(s)")
    worst: tuple[float, Round] | None = None
    for entry, arrival in timed:
        player_id = entry.typed_by_id if entry.arrival is arrival else entry.asked_id
        best = min(item.upload for item in arrivals_of(fight, player_id) if item.upload is not None)
        excess = arrival.upload - best  # type: ignore[operator]
        if worst is None or excess > worst[0]:
            worst = (excess, entry)
    if worst is not None:
        text += f", slowest send {worst[0]:+.2f} s over the player's best (round {worst[1].number})"
    deliveries = [arrival.delivery for _, arrival in answered if arrival.delivery is not None]
    if deliveries:
        text += f", Discord->bot at most {max(deliveries):.2f} s"
    turnarounds = sorted(entry.click.next_after for entry in fight.rounds
                         if entry.click is not None and entry.click.next_after is not None)
    if turnarounds:
        text += (f", click->next layout (Discord's clock) median {statistics.median(turnarounds):.2f} s, "
                 f"at most {turnarounds[-1]:.2f} s")
    return text


# -- "lag" ----------------------------------------------------------------------------------

#: A complaint is a short remark, not a story that happens to contain the word.
COMPLAINT_MAX_LENGTH = 120
_WORDS = re.compile(r"[a-z]+")
_STRETCHED = re.compile(r"(.)\1+")
#: The word "lag" in the forms players use, after :func:`_fold` (no diacritics, no doubled
#: letters): the Polish noun in its cases ("lag", "lagi", "laga", "lagu", "lagów", "lagiem"...),
#: the verb with its prefixes ("laguje", "lagowało", "zlagowało", "przylagowało", "lagnęło"...),
#: and the English forms ("lags", "laggy", "lagging", "lagged").  Words that merely contain
#: the letters ("flaga", "plaga", "blaga", "szlag", "lagier", "laguna") do not match.
_LAG = re.compile(
    r"lag(?:i|a|u|ow|om|ami|ach|iem|s|y|ing|ed)?"
    r"|(?:z|za|przy|prze|wy|po|s)?lag(?:uje|uja|ujesz|ujemy|owac|owal[aoyi]?|owalem|owalam"
    r"|nal|nela|nelo|owanie|owany|owana|owane|ujacy|ujaca|ujace)")


def _fold(text: str) -> str:
    """Lower case, Polish letters to their base letters, stretched letters to one ("laaag" -> "lag")."""
    text = unicodedata.normalize("NFD", text.lower().replace("ł", "l"))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return _STRETCHED.sub(r"\1", text)


def is_lag_complaint(text: Any) -> bool:
    """True when ``text`` is a short message that complains about lag.

    "lag", "lagi", "ale lag", "LAG!!!", "laaag", "lagg", "co za lagi", "przez
    laga", "zlagowało mnie" - any form of the word "lag" as a word of its own,
    in a message of at most :data:`COMPLAINT_MAX_LENGTH` characters that is
    not a command.  Near-synonyms ("ping", "zacięło", "zwiecha") are left out
    on purpose: they are said about many other things.
    """
    text = str(text or "").strip()
    if not text or len(text) > COMPLAINT_MAX_LENGTH or is_command_text(text):
        return False
    folded = _fold(text)
    if "lag" not in folded:  # (every message of the server passes here: the common case ends early)
        return False
    return any(_LAG.fullmatch(word) for word in _WORDS.findall(folded))


# -- the archive ------------------------------------------------------------------------------

def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def _seconds(value: float | None) -> float | None:
    return None if value is None else round(float(value), 3)


def arrival_record(arrival: Arrival | None) -> dict[str, Any] | None:
    if arrival is None:
        return None
    return {"message_id": arrival.message_id, "created_at": _iso(arrival.created_at),
            "received_at": _iso(arrival.received_at), "nonce": arrival.nonce,
            "nonce_at": _iso(arrival.nonce_at), "upload": _seconds(arrival.upload),
            "delivery": _seconds(arrival.delivery)}


def click_record(times: ClickTimes | None) -> dict[str, Any] | None:
    if times is None:
        return None
    return {"target": times.target, "buttons": times.buttons, "shown_at": _iso(times.shown_at),
            "shown_by": times.shown_by, "clicked_at": _iso(times.clicked_at), "received_at": _iso(times.received_at),
            "clicked": times.clicked, "next_after": _seconds(times.next_after), "next_by": times.next_by,
            "ignored": times.ignored, "delivered_late": times.delivered_late}


def retraction_record(retraction: Retraction) -> dict[str, Any]:
    return {"upload": _seconds(retraction.upload), "best": _seconds(retraction.best), "samples": retraction.samples,
            "excess": _seconds(retraction.excess), "after": _seconds(retraction.after),
            "press": _seconds(retraction.press), "limit": _seconds(retraction.limit)}


def round_record(entry: Round) -> dict[str, Any]:
    late = entry.late
    return {
        "number": entry.number, "asked_id": entry.asked_id, "asked_name": entry.asked_name,
        "word": entry.word, "limit": _seconds(entry.limit),
        "outcome": entry.outcome.value if entry.outcome is not None else None,
        "elapsed": _seconds(entry.elapsed), "typed": entry.typed, "typed_by_id": entry.typed_by_id,
        "saved": entry.saved, "stale_of": entry.stale_of,
        "prompt_id": entry.prompt_id or None, "prompt_at": _iso(entry.prompt_at),
        "prompt_lag": _seconds(entry.prompt_lag), "send_time": _seconds(entry.send_time),
        "stretch": _seconds(entry.stretch),
        "echo_at": _iso(entry.echo_at), "fanout": _seconds(entry.fanout), "fanout_base": _seconds(entry.fanout_base),
        "fanout_excess": _seconds(entry.fanout_excess), "fanout_extra": _seconds(entry.fanout_extra),
        "echo_loop": _seconds(entry.echo_loop),
        **({"coach_extra": _seconds(entry.coach_extra)} if entry.coach_extra else {}),
        # (only in a retracted round - an older reader never sees it: read it with ``.get``)
        **({"retracted": retraction_record(entry.retracted)} if entry.retracted is not None else {}),
        "latency": _seconds(entry.latency), "grace": _seconds(entry.grace),
        "disturbed": entry.disturbed, "stall": _seconds(entry.stall),
        "arrival": arrival_record(entry.arrival),
        "late": None if late is None else {
            "after": _seconds(late.after), "over": _seconds(late.after - entry.limit), "text": late.text,
            "in_grace": late.in_grace, "arrival": arrival_record(late.arrival)},
        "late_state": entry.late_state.value, "watched": _seconds(entry.watched),
        "watch_disturbed": entry.watch_disturbed,
        "click": click_record(entry.click),
    }


def fight_record(fight: Fight) -> dict[str, Any]:
    """One line of the archive: the whole fight, round by round (plain JSON values)."""
    duration = None if fight.ended is None else fight.ended - fight.started
    detail = fight.detail if isinstance(fight.detail, (int, float, str, type(None))) else str(fight.detail)
    return {
        "v": ARCHIVE_VERSION, "serial": fight.serial, "kind": fight.kind, "detail": detail,
        "channel_id": fight.channel_id, "started_at": _iso(fight.started_at),
        "duration": _seconds(duration), "end": fight.end.value if fight.end is not None else None,
        "reason": fight.reason,
        "fighters": [{"id": player_id, "name": name} for player_id, name in fight.fighters],
        "winners": list(fight.winners), "losers": list(fight.losers),
        "decisive_round": fight.decisive.number if fight.decisive is not None else None,
        "rounds": [round_record(entry) for entry in fight.rounds],
    }


class _Writer:
    """The archive's thread: appends the lines it is handed to the file of their day.

    The event loop only puts a ready line on a queue (never blocks); a full
    disk or a locked file costs the line and one ERROR, never a fight.
    """

    def __init__(self, directory: Path, keep_days: int) -> None:
        self.directory = directory
        self.keep_days = keep_days
        self.queue: queue.SimpleQueue = queue.SimpleQueue()
        self.pruned_on: str | None = None
        self.thread = threading.Thread(target=self._run, name="fight-archive", daemon=True)
        self.thread.start()

    def put(self, day: str, line: str) -> None:
        self.queue.put((day, line))

    def flush(self, timeout: float = 5.0) -> bool:
        """Block until every line handed in so far is written (False on timeout)."""
        done = threading.Event()
        self.queue.put(done)
        return done.wait(timeout)

    def close(self, timeout: float = 5.0) -> None:
        self.queue.put(None)
        self.thread.join(timeout)

    def _run(self) -> None:
        while True:
            item = self.queue.get()
            if item is None:
                return
            if isinstance(item, threading.Event):
                item.set()
                continue
            day, line = item
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                with open(self.directory / f"{ARCHIVE_PREFIX}{day}{ARCHIVE_SUFFIX}", "a", encoding="utf-8",
                          newline="\n") as file:
                    file.write(line + "\n")
            except Exception:  # noqa: BLE001 - the archive is a by-product
                log.exception("Fight archive: writing a fight to %s failed.", self.directory)
            if self.pruned_on != day:
                self.pruned_on = day
                self.prune(day)

    def prune(self, today: str) -> None:
        """Delete the day files older than :attr:`keep_days` (by the date in their names)."""
        try:
            limit = (datetime.fromisoformat(today) - timedelta(days=self.keep_days)).date().isoformat()
            for path in self.directory.glob(f"{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}"):
                day = path.name[len(ARCHIVE_PREFIX):-len(ARCHIVE_SUFFIX)]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and day < limit:
                    path.unlink()
                    log.info("Fight archive: %s deleted (older than %s days).", path.name, self.keep_days)
        except Exception:  # noqa: BLE001
            log.exception("Fight archive: deleting old files failed.")


_writer: _Writer | None = None


def configure_archive(directory: Path | None, *, keep_days: int = ARCHIVE_KEEP_DAYS) -> None:
    """Archive every fight from now on into ``directory`` (None: stop archiving).  Never raises."""
    global _writer
    try:
        if _writer is not None:
            if directory is not None and Path(directory) == _writer.directory:
                _writer.keep_days = keep_days
                return
            _writer.close()
            _writer = None
        if directory is not None:
            _writer = _Writer(Path(directory), keep_days)
            log.info("Fight archive: every fight is written to %s (kept %s days).", directory, keep_days)
    except Exception:  # noqa: BLE001
        log.exception("Fight archive: could not be set up; fights are kept in memory only.")


def archive_directory() -> Path | None:
    return None if _writer is None else _writer.directory


def flush_archive(timeout: float = 5.0) -> bool:
    """Block until the archive has written everything handed to it (tests, shutdown)."""
    return True if _writer is None else _writer.flush(timeout)


def _settle(fight: Fight) -> None:
    """Archive ``fight`` if it has ended and no late answer of it is still awaited.  Never raises."""
    try:
        if fight.end is None or fight.archived:
            return
        if any(watch.fight is fight for watch in _watches.values()):
            return  # (the watch's end settles it again)
        _archive(fight)
    except Exception:  # noqa: BLE001
        log.exception("Fight archive: settling a fight failed (the fight is not affected).")


def _archive(fight: Fight) -> None:
    """Hand ``fight`` to the archive (once).  Never raises, never waits for the disk."""
    try:
        if _writer is None or fight.archived:
            return
        fight.archived = True
        line = json.dumps(fight_record(fight), ensure_ascii=False, separators=(",", ":"))
        _writer.put(fight.started_at.astimezone(timezone.utc).date().isoformat(), line)
        log.info("%s", summary_line(fight))
    except Exception:  # noqa: BLE001
        log.exception("Fight archive: archiving a fight failed (the fight is not affected).")


# -- background work that must not leak ------------------------------------------------------

def spawn(coroutine: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task | None:
    """Run ``coroutine`` in the background; :func:`stop` cancels it at shutdown.  Never raises."""
    try:
        task = asyncio.get_running_loop().create_task(coroutine, name=name)
    except Exception:  # noqa: BLE001 - e.g. no running loop
        coroutine.close()
        log.exception("Fight journal: could not start a background task.")
        return None
    _tasks.add(task)
    task.add_done_callback(_task_done)
    return task


def _task_done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("Fight journal: a background task failed.", exc_info=task.exception())


def pending() -> tuple[int, int]:
    """``(watches, background tasks)`` that are still alive - for diagnostics and tests."""
    return len({id(watch) for watch in _watches.values()}), len(_tasks)


def _stop_watches() -> None:
    for watch in {id(watch): watch for watch in _watches.values()}.values():
        try:
            _end_watch(watch, LateState.STOPPED)
        except Exception:  # noqa: BLE001
            log.exception("Fight journal: stopping a watch failed.")
    _watches.clear()


async def stop() -> None:
    """Shutdown: end every watch and cancel every background task.  Never raises.

    The fights still running are archived as they are (without an end) and
    the archive writes out what it holds.
    """
    _stop_watches()
    for fight in list(_open.values()):
        _archive(fight)
    tasks = [task for task in _tasks if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
    if _writer is not None:
        try:
            if not await asyncio.to_thread(_writer.flush, 5.0):
                log.warning("Fight archive: not everything was written before the shutdown.")
        except Exception:  # noqa: BLE001
            log.exception("Fight archive: flushing at shutdown failed.")


def reset() -> None:
    """Forget everything (tests; no event loop needed).  The archive is switched off."""
    global _serial
    configure_archive(None)
    _stop_watches()
    for task in list(_tasks):
        try:
            task.cancel()
        except Exception:  # noqa: BLE001 - a task of a loop that is closed already
            pass
    _tasks.clear()
    _open.clear()
    _last.clear()
    _recent.clear()
    _serial = 0
