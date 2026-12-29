"""The "type the word in time" round used by every fight.

Legacy implementation and why players saw "the bot does not respond in a fight"::

    await channel.send(prompt)            # (1) HTTP round trip
    msg = await bot.wait_for("message")   # (2) only now does the bot start listening

Discord shows the prompt to players *before* the HTTP call (1) returns.  A fast
player (or a slow API response) means the answer arrives over the gateway while
nobody is listening yet - it is lost, the bot then sits out the whole timeout
and finally declares "you were too slow".  The measured time also included the
bot's own network latency, which matters a lot when a mythic boss allows 1.5 s.

:func:`ask` fixes both problems:

* it starts listening **before** the prompt is sent, so no answer can be missed;
* it judges the answer by Discord's own timestamps (``answer.created_at -
  prompt.created_at``), i.e. the player's real reaction time, independent of
  the bot's lag;
* when the gateway connection dropped or the event loop stalled during the
  round, the outcome is ``DISRUPTED`` and the caller must not punish the player;
* when Discord answered the bot's send of the prompt slowly, the prompt most
  likely reached the players late as well - Discord stamps it on arrival, so the
  round's limit grows by the excess (:func:`slow_send_bonus`; owner, 2026-11-30);
* when Discord handed the prompt on to the players' apps later than usual - the
  bot hears its own prompt come back over the gateway, the same fan-out the
  players' apps get - the limit grows by that delay (:func:`fanout_excess`,
  owner, 2026-12-04), never by less than the slow-send rule gives;
* the timeout is declared at the round's nominal end - :data:`TOLERANCE` after
  its limit, counted from the moment the send of the prompt returned - with no
  extra second of listening (owner, 2026-12-04: "nie zdążyłeś" came after the
  player's answer); only a missing echo of the prompt (:data:`ECHO_WAIT`) holds
  it back.  An answer written in time that comes after the verdict is reported
  to the owner by the fight journal (``fightlog.heard``).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import math
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Sequence

import discord

from . import fightlog, io
from .timing import pause as _pause
from .timing import timeout as _scaled

log = logging.getLogger(__name__)

#: A fight "is on" on a channel from its countdown / first prompt until this many seconds
#: after its last round: nothing else should be posted between its prompts (see :func:`fight_on`).
#: A fight that knows it is over says so (:func:`fight_over`) and the channel is free at once.
FIGHT_LINGER = 15.0
#: channel id -> rounds running right now.
_rounds_running: dict[int, int] = {}
#: channel id -> when the fight there was last seen (``time.monotonic``).
_fight_seen: dict[int, float] = {}
#: The same, but never dropped by :func:`fight_over` (see :func:`answers_heard`).
_fight_heard: dict[int, float] = {}


def _mark_fight(channel: Any) -> None:
    channel_id = getattr(channel, "id", None)
    if channel_id is not None:
        _fight_seen[int(channel_id)] = _fight_heard[int(channel_id)] = time.monotonic()


def answers_heard(channel: Any) -> bool:
    """True while a word written on ``channel`` may still be the answer of a fight's round.

    :func:`fight_on`, but :func:`fight_over` does not end it: a hunter's word
    that comes a moment after his last round (too late, or after the winner's)
    is still a fight's word - not chatter for the players' feedback log
    (``features/feedback.py``) or for Echa rozmów (``features/echoes.py``).
    It ends :data:`FIGHT_LINGER` after the last round, as it always did
    (second review, 2026-12-02).
    """
    if fight_on(channel):
        return True
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return False
    seen = _fight_heard.get(int(channel_id))
    return seen is not None and time.monotonic() - seen < FIGHT_LINGER


def fight_on(channel: Any) -> bool:
    """True while players are typing a fight on ``channel`` (or were, moments ago).

    Owner's rule: nothing may make a fight stutter.  While this is true no
    answer to a button click is posted on that channel: notices are swallowed
    (:func:`altermmo.core.ui.reply`), buttons that would show or start
    something are refused silently.  (Every extra message also uses up
    Discord's budget of 5 messages per 5 seconds on the channel, which delays
    the fight's own prompts.)  Typed commands say nothing either: their busy
    notice (``guards.notify_busy``) is not posted, and the newer commands are
    refused silently (``guards.not_during_fight``).
    """
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return False
    channel_id = int(channel_id)
    if _rounds_running.get(channel_id, 0) > 0:
        return True
    seen = _fight_seen.get(channel_id)
    return seen is not None and time.monotonic() - seen < FIGHT_LINGER


def fight_over(channel: Any) -> None:
    """The fight on ``channel`` is decided: :func:`fight_on` is False from now on (no :data:`FIGHT_LINGER`).

    The linger only bridges the gaps between a fight's rounds.  After the last
    one it kept the channel "in a fight" for 15 more seconds - exactly while
    the drop, with its "Pokaż towarzysza" button, was on the channel: the
    clicks and typed commands of those seconds were swallowed silently, and
    the same click worked a moment later (owner's report 2026-12-02; the log:
    a drop at 16:48:01, clicks at :06 and :13 swallowed, the one at :17 shown).
    Every fight calls this once it is won, lost or given up.  A round still
    running on the channel (another contest) keeps it on, and so does a
    :func:`series` of fights (the next floor of the tower comes in seconds):
    the series frees the channel when it ends.  Never raises.
    """
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return
    channel_id = int(channel_id)
    _coached.pop(channel_id, None)  # (the fight's newcomers: the next fight names its own - :func:`coach`)
    if _rounds_running.get(channel_id, 0) <= 0 and _series_running.get(channel_id, 0) <= 0:
        _fight_seen.pop(channel_id, None)


# -- newcomers who type the word with spaces (owner, 2026-12-02) ---------------------------------
#
# Owner: "jak jest nowy gracz [...] jest to jego pierwsza walka [...] a on wpisze jednak ze spacją
# w trakcie walki, to niech bot go upomni, że powinien to wpisywać bez spacji, a nie, że od razu
# przegrywa tą walkę.  Chodzi o wprowadzenie po prostu nowych do gry i instruowanie."
#
# The words are shown spread out ("U N I K"); a newcomer who types them so ("u n i k") is told to
# type them without spaces and the round goes on - the time grows by :data:`COACH_EXTRA` seconds
# (and by what sending the hint took).  Who is a newcomer the fight says at its start
# (:func:`coach`, called by ``features/veterans.py``); each one gets at most :data:`COACH_HINTS`
# hints in a fight, the next spread-out word is a mistake as before.  Only the asked player's
# answer, only the very word with spaces (anything else is judged as always).

#: How many hints one newcomer gets in one fight.
COACH_HINTS = 3
#: Seconds added to the round after a hint (scaled like every round's time: ``timing.timeout``).
COACH_EXTRA = 4.0
MSG_NO_SPACES = ("**{name}**, słowa wpisuj **bez spacji** - wszystkie litery razem, czyli **{word}**, "
                 "a nie **{spread}**. Spróbuj jeszcze raz, masz chwilę więcej!")
#: channel id -> {newcomer's id: hints left in this fight}.
_coached: dict[int, dict[int, int]] = {}


def coach(channel: Any, player_ids: Iterable[Any]) -> None:
    """The fight starting on ``channel`` has these newcomers (none: forget the channel's).  Never raises."""
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return
    ids: dict[int, int] = {}
    for player in player_ids:
        try:
            ids[int(getattr(player, "id", player))] = COACH_HINTS
        except (TypeError, ValueError):
            continue
    if ids:
        _coached[int(channel_id)] = ids
    else:
        _coached.pop(int(channel_id), None)


def coach_extra() -> float:
    """The seconds a hint adds to the round (:data:`COACH_EXTRA`, scaled like the rounds' times)."""
    return _scaled(COACH_EXTRA)


def spread_out(answer: Any, word: Any) -> bool:
    """True when ``answer`` is ``word`` typed with spaces between its letters ("u n i k", "un ik")."""
    typed = str(answer or "").strip().lower()
    expected = str(word or "").strip().lower()
    return bool(expected) and any(char.isspace() for char in typed) and "".join(typed.split()) == expected


def _take_hint(channel_id: int, message: Any, word: str | None, asked: Any) -> bool:
    """True (and one hint used up) when ``message`` is a newcomer's spread-out ``word`` to be forgiven."""
    hints = _coached.get(channel_id)
    if not hints or not word:
        return False
    author_id = getattr(getattr(message, "author", None), "id", None)
    if author_id is None or hints.get(int(author_id), 0) <= 0:
        return False
    if asked is None or int(getattr(asked, "id", asked)) != int(author_id):
        return False  # (a round open to everybody - a race - is never coached)
    if not spread_out(getattr(message, "content", ""), word):
        return False
    hints[int(author_id)] -= 1
    return True


async def _hint(channel: Any, message: Any, word: str) -> None:
    """Tell the newcomer to type ``word`` without spaces.  Never raises."""
    name = str(message.author)  # (as the fight's prompts name him)
    text = MSG_NO_SPACES.format(name=name, word=word.upper(), spread=" ".join(word.upper()))
    try:
        await io.send(channel, text)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the round goes on all the same
        log.warning("Could not post the no-spaces hint.", exc_info=True)


#: channel id -> series of fights running there now (see :func:`series`).
_series_running: dict[int, int] = {}


@contextlib.contextmanager
def series(channel: Any) -> Iterator[None]:
    """Several fights in a row on ``channel`` (the floors of a tower run, the duels of a tournament).

    Between two of them the linger keeps the channel "in a fight", as it
    always did - nothing is posted into the seconds before the next countdown
    (review 2026-12-02: a ``!mikstury`` window between two floors).  The
    single fights' :func:`fight_over` waits for the end of the series; when
    the block ends - however - the channel is free at once.
    """
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        yield
        return
    channel_id = int(channel_id)
    _series_running[channel_id] = _series_running.get(channel_id, 0) + 1
    try:
        yield
    finally:
        _series_running[channel_id] = _series_running.get(channel_id, 1) - 1
        if _series_running[channel_id] <= 0:
            del _series_running[channel_id]
        fight_over(channel)


@contextlib.contextmanager
def round_running(channel: Any) -> Iterator[None]:
    """Mark a typed round as running on ``channel`` for the duration of the block.

    :func:`ask` does it itself; contests that listen on their own (the
    toast of a party, the spell for a boss) wrap their waiting in it, so
    that :func:`fight_on` is true for them as well.
    """
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        yield
        return
    channel_id = int(channel_id)
    _rounds_running[channel_id] = _rounds_running.get(channel_id, 0) + 1
    _mark_fight(channel)
    try:
        yield
    finally:
        _rounds_running[channel_id] = _rounds_running.get(channel_id, 1) - 1
        if _rounds_running[channel_id] <= 0:
            del _rounds_running[channel_id]
        _mark_fight(channel)


#: Extra reaction time granted on top of the timeout, to absorb the tiny clock
#: differences between Discord's servers stamping the prompt and the answer.
#: :func:`ask` also declares a timeout this long after the limit (counted from the
#: moment the send of the prompt returned) - and not a moment later (owner, 2026-12-04).
TOLERANCE = 0.25
#: How long the raid (``features/chaos.py``), the scribe's quiz and the Żniwiarz's clicks keep listening
#: after the limit, so that a valid answer merely *delivered* late still counts.  :func:`ask` used it too
#: until 2026-12-04: the owner's report - "someone sends the right command and only then 'nie zdążyłeś'
#: appears" - and the archive (in 700 answered rounds not one answer came after the send's return + the
#: limit + :data:`TOLERANCE`; in 11 of 15 timeouts the player's late answer came inside that extra second,
#: which only delayed the verdict).  A typed round now ends at its limit; an answer written in time that
#: still comes after the verdict is reported to the owner by the fight journal (``fightlog.heard``).
MIN_GRACE = 1.0
MAX_GRACE = 3.0
#: Event-loop stall (seconds) above which a timeout is not trusted.
STALL_LIMIT = 0.5
#: Owner, 2026-11-30 (cheriso's hunt: the prompt "paruj" took 4.3 s to send instead of the usual half
#: second and he was 0.29 s over a 5.7 s limit; his own reaction was the usual 2 s): Discord stamps a
#: prompt when it arrives, but a slow answer to the bot's send means Discord was slow to hand it on -
#: the players most likely saw it late too.  A send that took longer than this (seconds; the p90 of
#: 333 archived prompts was 1.23 s, the median 0.53 s) adds the excess to the round's limit...
NORMAL_SEND = 1.0
#: ... by at most this much (seconds).  Players cannot make the bot's send slow, so it cannot be abused.
MAX_SLOW_SEND_BONUS = 10.0

# -- when the prompt really reached the players' apps (owner, 2026-12-04) -------------------------
#
# afrus's hunt (2026-12-04 13:05, round 9): sending "czaruj" took 1.17 s - only 0.17 s over
# NORMAL_SEND - but most of it came AFTER Discord had created the message (about 0.75-1.0 s against
# the usual 0.1-0.4 s), i.e. the players' apps got the word late; he answered 3.90 s after its
# creation (usually 2.0-2.5 s) and lost by 0.72 s.  The send time cannot tell "Discord was slow to
# take the message" (harmless: the stamp is later too) from "Discord was slow to hand it on".
#
# So the round listens for the bot's own prompt coming back over the gateway (MESSAGE_CREATE - the
# fan-out the players' apps get as well).  Its arrival by the bot's clock minus Discord's stamp of
# the prompt is the fan-out delay plus the (unknown, but steady) offset between the two clocks;
# compared with a low percentile of the same value for the bot's recent prompts the offset cancels
# out: :func:`fanout_excess` is how much later than usual the prompt reached the apps.  The round's
# limit grows by it (minus :data:`FANOUT_TOLERANCE`) when that is more than the slow-send rule gives.
# The bot's clock is the monotonic one anchored to the wall clock once (:func:`steady_now`), so a
# correction of the wall clock does not look like a late fan-out.

#: The percentile of the recent raw fan-outs taken as "usual" (0.2: the 20th).
FANOUT_PERCENTILE = 0.2
#: How many recent prompts make the baseline ...
FANOUT_SAMPLES = 30
#: ... and how old they may be (seconds): the clocks' offset drifts slowly.
FANOUT_WINDOW = 30 * 60.0
#: With fewer samples in the window the fan-out is not judged (the slow-send rule alone applies).
FANOUT_MIN_SAMPLES = 5
#: This much of the excess is normal jitter and is not added (seconds).  The gateway's own jitter is small:
#: the players' messages it brought in the archive (2026-11-26..12-04, the same path as the echo: Discord's
#: stamp -> the bot's on_message) measured against this very baseline exceed it by more than 0.1 s in about
#: 6% of the rounds (median 0.01 s, p90 0.07 s) - the send's acknowledgement (``prompt_lag``) is far noisier.
FANOUT_TOLERANCE = 0.1
#: A round whose time ran out before its prompt's echo came listens this much longer for the echo
#: (seconds; scaled like the rounds' times) - only while echoes are known to come (a baseline exists).
ECHO_WAIT = 2.0
#: The echo is stamped when its listener runs: a bot busy elsewhere (its event loop held up) would make a
#: prompt handed on in time look late.  A small timer (:class:`_LoopProbe`) wakes this often (seconds) ...
LOOP_PROBE_STEP = 0.05
#: ... and an echo heard while the loop ran later than this (seconds) is not judged - the delay may be the
#: bot's own: the slow-send rule alone applies, and the echo does not join the baseline.
LOOP_LAG_LIMIT = 0.1
#: The probe's wake-ups this far back (seconds) still tell how late the loop was when an echo is heard.
LOOP_LOOKBACK = 0.5
#: ``time.time() - time.monotonic()`` when the module was loaded (see :func:`steady_now`).
_ANCHOR = time.time() - time.monotonic()
#: ``(monotonic time of the echo, raw fan-out)`` of the bot's recent prompts (:func:`note_fanout`).
_fanouts: deque[tuple[float, float]] = deque(maxlen=FANOUT_SAMPLES)

#: After this many disrupted rounds in a row a fight should give up
#: (raise ``FightInterrupted`` / end the activity without punishing the player).
MAX_CONSECUTIVE_DISRUPTIONS = 3

MSG_DISRUPTED = ("Wykryto laga po stronie Discorda <:AlterOMG:1587134856951767160> "
                 "Ta tura się nie liczy - graj dalej!")


class Outcome(enum.Enum):
    ANSWERED = "answered"    # a player wrote something in time (may still be the wrong word)
    TIMEOUT = "timeout"      # nobody answered in time
    DISRUPTED = "disrupted"  # connection/lag problem - do not punish, repeat the round


@dataclass
class RoundResult:
    outcome: Outcome
    #: The prompt message sent by the bot (None when sending failed).
    prompt: discord.Message | None = None
    #: The player's message for ``ANSWERED``.
    message: discord.Message | None = None
    #: Player's reaction time in seconds (server-side clock); for TIMEOUT the full timeout.
    elapsed: float = 0.0

    @property
    def answered(self) -> bool:
        return self.outcome is Outcome.ANSWERED

    @property
    def author(self) -> Any:
        return self.message.author if self.message is not None else None

    @property
    def text(self) -> str:
        """The answer, lower-cased and stripped (empty when there is none)."""
        return self.message.content.strip().lower() if self.message is not None else ""

    def is_correct(self, expected: str, *, by: Any = None, loose: bool = False) -> bool:
        """True when the answer equals ``expected`` (and was written by ``by`` if given).

        ``loose``: a whole sentence (the Kronikarz Wszechświata's rounds) - judged
        by :func:`matches_sentence`, not by the exact word.
        """
        if not self.answered:
            return False
        if by is not None and getattr(self.author, "id", None) != getattr(by, "id", by):
            return False
        if loose:
            return matches_sentence(self.message.content if self.message is not None else "", expected)
        return self.text == expected.strip().lower()


#: Polish letters that Unicode does not decompose into a base letter and a mark (``ł``); the others
#: (ą, ć, ę, ń, ó, ś, ź, ż) lose their marks in :func:`sentence_key`.
_UNMARKED_FOLDS = str.maketrans({"ł": "l", "Ł": "l", "đ": "d", "ø": "o"})


def sentence_key(text: Any) -> str:
    """The form two sentences are compared in (owner, 2026-12-01: the Kronikarz Wszechświata).

    NFKC, case folded, Polish letters without their marks (ą = a, ł = l), every
    character that is not a letter or a digit (punctuation, quotes, dashes,
    invisible characters) a space, the spaces collapsed.  So "Myślę, więc
    jestem." and "mysle wiec  jestem" have the same key; a different word never.
    """
    flat = unicodedata.normalize("NFKC", str(text or "")).casefold().translate(_UNMARKED_FOLDS)
    bare = "".join(char for char in unicodedata.normalize("NFD", flat) if not unicodedata.combining(char))
    return " ".join("".join(char if char.isalnum() else " " for char in bare).split())


def has_invisible(text: Any) -> bool:
    """True when ``text`` holds a format character (Unicode category Cf: zero-width spaces, joiners...)."""
    return any(unicodedata.category(char) == "Cf" for char in str(text or ""))


def matches_sentence(answer: Any, expected: Any) -> bool:
    """A typed ``answer`` is the sentence ``expected`` (:func:`sentence_key`) - and was really typed.

    The sentences are shown with invisible characters inside their words (a
    copy-paste carries them along); an answer holding any format character
    (:func:`has_invisible`) is wrong whatever it says.
    """
    if has_invisible(answer):
        return False
    key = sentence_key(answer)
    return bool(key) and key == sentence_key(expected)


#: Put on a round's queue when one of the bot's own messages came back on the channel (see :class:`_Echoes`).
_ECHO = object()
#: The most own messages a listener remembers (a round needs its prompt's, the raid each word message's).
_ECHOES_KEPT = 20


class _LoopProbe:
    """How late the bot's event loop has been running lately (a timer re-armed every :data:`LOOP_PROBE_STEP` s).

    A timer callback, not a task: no Discord call, nothing to await, nothing a
    round could wait on.  Uses the loop's own clock.  Never raises.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handle: asyncio.TimerHandle | None = None
        self._due: float | None = None
        #: ``(loop time of a wake-up, how late it was)`` - only the late ones that matter (over half the limit).
        self._late: deque[tuple[float, float]] = deque(maxlen=32)

    def start(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
            self._arm()
        except Exception:  # noqa: BLE001 - no probe: every echo then counts as heard in time
            log.debug("Could not start the event loop probe.", exc_info=True)
            self._loop = None

    def stop(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        self._loop = None

    def _arm(self) -> None:
        if self._loop is None:
            return
        self._due = self._loop.time() + LOOP_PROBE_STEP
        self._handle = self._loop.call_later(LOOP_PROBE_STEP, self._tick)

    def _tick(self) -> None:
        try:
            if self._loop is None or self._due is None:
                return
            now = self._loop.time()
            if now - self._due > LOOP_LAG_LIMIT / 2:
                self._late.append((now, now - self._due))
            self._arm()
        except Exception:  # noqa: BLE001
            log.debug("The event loop probe stopped.", exc_info=True)

    def lateness(self) -> float:
        """How late the loop ran just now (seconds): the worst recent wake-up, or the overdue one still pending."""
        if self._loop is None:
            return 0.0
        now = self._loop.time()
        worst = max((late for at, late in self._late if now - at <= LOOP_LOOKBACK), default=0.0)
        if self._due is not None:
            worst = max(worst, now - self._due)  # (held up right now: the timer has not even run yet)
        return max(0.0, worst)


class _Echoes:
    """The bot's own messages that came back over the gateway on the round's channel, while it listened.

    ``heard``: message id -> ``(monotonic time, wall clock, how late the event loop ran then)`` of the
    arrival (the newest :data:`_ECHOES_KEPT`; :meth:`take` removes one).  ``probe``: started and stopped
    by :func:`_collect_messages`.
    """

    def __init__(self, user_id: Any, *, probe: bool = True) -> None:
        self.user_id = user_id
        self.heard: dict[int, tuple[float, datetime, float]] = {}
        self.probe = _LoopProbe() if probe else None

    def hear(self, message: Any) -> bool:
        """True (and its arrival noted) when ``message`` is the bot's own.  Never raises."""
        try:
            if self.user_id is None or getattr(message.author, "id", None) != self.user_id:
                return False
            lag = self.probe.lateness() if self.probe is not None else 0.0
            self.heard[int(message.id)] = (time.monotonic(), datetime.now(timezone.utc), lag)
            while len(self.heard) > _ECHOES_KEPT:
                del self.heard[next(iter(self.heard))]  # (the oldest)
            return True
        except Exception:  # noqa: BLE001 - the round must go on whatever an odd message holds
            log.debug("Could not note the echo of a message.", exc_info=True)
            return False

    def take(self, message_id: Any) -> tuple[float, datetime, float] | None:
        """The arrival of the echo of ``message_id`` (None: not heard), forgotten from now on."""
        try:
            return self.heard.pop(int(message_id), None)
        except (TypeError, ValueError):
            return None


@contextlib.contextmanager
def _collect_messages(bot: discord.Client, channel_id: int,
                      author_ids: set[int] | None, echoes: _Echoes | None = None) -> Iterator[asyncio.Queue]:
    """Queue every matching message for the duration of the block.

    ``echoes``: the bot's own messages on the channel are noted there and a
    :data:`_ECHO` is queued instead (they are never an answer).
    """
    queue: asyncio.Queue = asyncio.Queue()

    async def on_message(message: discord.Message) -> None:
        if message.channel.id != channel_id:
            return
        if echoes is not None and echoes.hear(message):
            queue.put_nowait(_ECHO)
            return
        if message.author.bot:
            return
        if author_ids is not None and message.author.id not in author_ids:
            return
        queue.put_nowait(message)

    bot.add_listener(on_message, "on_message")
    if echoes is not None and echoes.probe is not None:
        echoes.probe.start()
    try:
        yield queue
    finally:
        if echoes is not None and echoes.probe is not None:
            echoes.probe.stop()
        bot.remove_listener(on_message, "on_message")


def slow_send_bonus(send_time: float) -> float:
    """Seconds added to a round's limit because sending its prompt took ``send_time`` s (0 for a normal send)."""
    return min(MAX_SLOW_SEND_BONUS, max(0.0, float(send_time) - NORMAL_SEND))


def steady_now() -> float:
    """The bot's clock for the fan-out (epoch seconds): monotonic, so a wall-clock correction is no jump."""
    return _ANCHOR + time.monotonic()


def fanout_raw(created_at: Any, echo_monotonic: float) -> float | None:
    """Echo arrival (:func:`steady_now` at ``echo_monotonic``) minus Discord's stamp of the prompt (seconds).

    The fan-out delay plus the offset between the bot's clock and Discord's;
    None when ``created_at`` is not a time.
    """
    if not isinstance(created_at, datetime):
        return None
    stamp = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    return _ANCHOR + float(echo_monotonic) - stamp.timestamp()


def _percentile(values: Sequence[float], share: float) -> float:
    """The ``share`` percentile of sorted ``values``, interpolated linearly (``statistics.quantiles`` inclusive)."""
    position = max(0.0, min(1.0, share)) * (len(values) - 1)
    low = math.floor(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def fanout_baseline(now: float | None = None) -> float | None:
    """The usual raw fan-out of the bot's recent prompts (None: fewer than :data:`FANOUT_MIN_SAMPLES` of them).

    The :data:`FANOUT_PERCENTILE` of the last :data:`FANOUT_SAMPLES` within
    :data:`FANOUT_WINDOW` s (``now``: ``time.monotonic()``).  A low percentile:
    a late fan-out is the exception, the fastest ones show the clocks' offset.
    """
    now = time.monotonic() if now is None else now
    values = sorted(raw for at, raw in _fanouts if now - at <= FANOUT_WINDOW)
    if len(values) < max(1, FANOUT_MIN_SAMPLES):
        return None
    return _percentile(values, FANOUT_PERCENTILE)


def note_fanout(raw: float, at: float | None = None) -> None:
    """Add a prompt's raw fan-out (heard at ``at``, ``time.monotonic()``) to the baseline."""
    _fanouts.append((time.monotonic() if at is None else float(at), float(raw)))


def fanout_excess(raw: float | None, baseline: float | None) -> float | None:
    """How much later than usual the prompt reached the players' apps (None: not known)."""
    if raw is None or baseline is None:
        return None
    return float(raw) - float(baseline)


def round_bonus(send_time: float, excess: float | None) -> float:
    """Seconds a round's limit grows by: the slow-send rule, or the late fan-out when that gives more.

    Never less than :func:`slow_send_bonus` (no player loses time compared
    with that rule), at most :data:`MAX_SLOW_SEND_BONUS`.
    """
    bonus = slow_send_bonus(send_time)
    if excess is not None:
        bonus = max(bonus, min(MAX_SLOW_SEND_BONUS, float(excess) - FANOUT_TOLERANCE))
    return bonus


def judge_echo(prompt: Any, arrival: tuple[float, datetime, float], send_time: float, granted: float,
               timeout: float, entry: Any = fightlog.NO_ROUND) -> float:
    """The prompt's echo came: judge the fan-out, record it, return the seconds the round grows by now.

    ``arrival``: from :meth:`_Echoes.take`; ``granted``: what the slow-send
    rule already added (:func:`slow_send_bonus`).  An echo heard while the
    bot's event loop ran late (:data:`LOOP_LAG_LIMIT`) is noted but not
    judged: the delay may be the bot's own, not Discord's.  Every typed round
    with a prompt of its own uses it (:func:`ask`, the raid's words).  Never
    raises (0 on any trouble).
    """
    try:
        echo_mono, echo_at, loop_lag = arrival
        raw = fanout_raw(getattr(prompt, "created_at", None), echo_mono)
        if loop_lag > LOOP_LAG_LIMIT:
            log.info("The prompt's echo came while the event loop ran %.2f s late: its fan-out is not judged.",
                     loop_lag)
            entry.fanned_out(echo_at, raw=raw, baseline=None, excess=None, loop_lag=loop_lag)
            return 0.0
        baseline = fanout_baseline(echo_mono)
        excess = fanout_excess(raw, baseline)
        if raw is not None:
            note_fanout(raw, echo_mono)
        extra = max(0.0, round_bonus(send_time, excess) - granted)
        entry.fanned_out(echo_at, raw=raw, baseline=baseline, excess=excess, extra=extra, loop_lag=loop_lag)
        if extra > 0:
            log.info("Late fan-out: Discord handed the prompt on %.2f s later than usual (its echo over the gateway, "
                     "the event loop on time), the limit of %.2f s grows by %.2f s.", excess, timeout, extra)
        return extra
    except Exception:  # noqa: BLE001 - the round goes on with the slow-send rule
        log.warning("Could not judge the fan-out of a prompt.", exc_info=True)
        return 0.0


def _reaction_time(prompt: discord.Message, answer: discord.Message) -> float:
    return (answer.created_at - prompt.created_at).total_seconds()


async def ask(
    bot: discord.Client,
    channel: discord.abc.Messageable,
    prompt_text: str,
    *,
    players: Iterable[Any] | None,
    timeout: float,
    word: str | None = None,
    asked: Any = None,
    turn: int | None = None,
    loose: bool = False,
    **send_kwargs: Any,
) -> RoundResult:
    """Send ``prompt_text`` and wait up to ``timeout`` s for a message from ``players``.

    ``players`` - members (or ids) whose messages end the round; ``None`` means
    anybody (except bots).  The first such message written after the prompt is
    returned, whatever its content: the caller decides whether it is the right
    word (:meth:`RoundResult.is_correct`) or the right person.

    ``word`` / ``asked`` / ``turn`` - for the fight journal only
    (:mod:`altermmo.core.fightlog`): the expected word, the player the prompt
    is addressed to and the number of the round.  A fight that began a journal
    on this channel passes them and the round is recorded there (with the
    answer that comes after the time is up); they change nothing in the round.
    ``loose``: ``word`` is a whole sentence - the journal judges the answer by
    :func:`matches_sentence`, as the fight does (``is_correct(loose=True)``).

    Never raises ``asyncio.TimeoutError``; sending the prompt may raise when
    Discord is unreachable for several attempts (callers treat that as a
    disrupted fight).
    """
    author_ids = None if players is None else {int(getattr(p, "id", p)) for p in players}
    net = getattr(bot, "net", None)
    channel_id = channel.id  # type: ignore[attr-defined]
    entry = fightlog.open_round(channel_id, turn=turn, asked=asked, word=word, prompt=prompt_text,
                                limit=timeout, players=author_ids, **({"loose": True} if loose else {}))

    with round_running(channel):
        return await _ask(bot, channel, prompt_text, author_ids, net, channel_id, timeout, send_kwargs, entry,
                          word=None if loose else word, asked=asked)


async def _ask(bot: discord.Client, channel: discord.abc.Messageable, prompt_text: str,
               author_ids: set[int] | None, net: Any, channel_id: int, timeout: float,
               send_kwargs: dict[str, Any], entry: Any = fightlog.NO_ROUND, *,
               word: str | None = None, asked: Any = None) -> RoundResult:
    """The round itself (see :func:`ask`, which also marks the fight as running).

    ``entry`` is the round's record in the fight journal; telling it what
    happens never raises and never waits (``fightlog.NO_ROUND`` does nothing).
    ``word`` / ``asked``: a newcomer's spread-out word is forgiven with a hint
    (:func:`coach`); the round then listens on, longer.
    """
    forgiven: set[int] = set()  # (the hinted messages: not an answer, also not from the history)
    echoes = _Echoes(getattr(getattr(bot, "user", None), "id", None))
    with _collect_messages(bot, channel_id, author_ids, echoes) as queue:
        started = time.monotonic()
        prompt = await io.send(channel, prompt_text, **send_kwargs)
        latency = getattr(bot, "latency", 0.0) or 0.0
        if latency != latency:  # NaN before the first heartbeat
            latency = 0.0
        send_time = time.monotonic() - started
        # (the journal's "grace": how long the round listens after its limit - only the TOLERANCE now)
        entry.sent(prompt, latency=latency, grace=TOLERANCE, send_time=send_time)
        # A slow send: the prompt probably reached the players late - their time grows by the excess.
        bonus = slow_send_bonus(send_time)
        if bonus > 0:
            log.info("Slow prompt: sending took %.2f s, the limit of %.2f s grows by %.2f s.", send_time, timeout,
                     bonus)
            entry.stretched(bonus)
            timeout += bonus
        # The verdict comes at the nominal end of the round (owner, 2026-12-04): no extra second of listening
        # - it only made "nie zdążyłeś" come after the player's (late) answer.  A late echo still adds
        # ECHO_WAIT below; the journal listens on after the verdict (``entry.silent``).
        deadline = time.monotonic() + timeout + TOLERANCE
        echo_judged = False   # (the prompt's echo came and its fan-out was judged - once)
        echo_waited = False   # (the round's time ran out before the echo: listened ECHO_WAIT s more - once)
        echo_slack = 0.0      # (that ECHO_WAIT, on the deadline until the echo comes)

        def take_echo() -> float:
            """The seconds the round grows by now that its prompt's echo is here (0: not here / judged)."""
            nonlocal echo_judged
            arrival = None if echo_judged else echoes.take(getattr(prompt, "id", None))
            if arrival is None:
                return 0.0
            echo_judged = True
            return judge_echo(prompt, arrival, send_time, bonus, timeout, entry)

        # A late fan-out: the players' apps got the prompt late - their time grows by the delay.
        extra = take_echo()  # (the echo often comes before Discord answers the send)
        timeout += extra
        deadline += extra

        while True:
            remaining = deadline - time.monotonic()
            if (remaining <= 0 and not echo_judged and not echo_waited
                    and fanout_baseline() is not None):  # (echoes do come: this one is late)
                echo_waited = True
                echo_slack = _scaled(ECHO_WAIT)
                deadline += echo_slack
                remaining = deadline - time.monotonic()
            if remaining <= 0:
                if queue.empty():
                    break
                # (delivered in the same turn of the event loop as the timer's end: still looked at - an
                # answer written in time is taken, a late echo can still stretch the round)
                message = queue.get_nowait()
            else:
                try:
                    message = await asyncio.wait_for(queue.get(), remaining)
                except asyncio.TimeoutError:
                    continue  # (the top of the loop ends it - or listens on for a late echo)
            extra = take_echo()
            if extra > 0:
                timeout += extra
                deadline += extra
            if echo_judged and echo_slack:
                # The awaited echo is here: the round lasts what its fan-out justifies, not ECHO_WAIT more
                # (a deadline already passed ends it now - not counted as a stall of the bot).
                deadline = max(deadline - echo_slack, time.monotonic())
                echo_slack = 0.0
            if message is _ECHO:
                continue
            if message.id <= prompt.id:
                continue  # written before the prompt existed - not an answer to it
            elapsed = _reaction_time(prompt, message)
            if elapsed <= timeout + TOLERANCE and _take_hint(channel_id, message, word, asked):
                hinted = time.monotonic()
                await _hint(channel, message, str(word))
                extra = coach_extra() + (time.monotonic() - hinted)
                log.info("Newcomer %s typed %r with spaces: told so, the round grows by %.2f s.",
                         getattr(message.author, "id", "?"), message.content, extra)
                entry.coached(message, extra)
                forgiven.add(message.id)
                timeout += extra
                deadline += extra
                continue
            if elapsed <= timeout + TOLERANCE:
                entry.answered(message, max(elapsed, 0.0), net=net, since=started)
                return RoundResult(Outcome.ANSWERED, prompt, message, max(elapsed, 0.0))
            log.debug("Answer arrived %.2fs after the prompt (limit %.2fs).", elapsed, timeout)
            if asked is not None and getattr(message.author, "id", None) != int(getattr(asked, "id", asked)):
                # (another fighter's late word: the asked player's own may be queued behind it - the journal
                # must see it, a loss may still be retracted by it - lossmsg; the round is judged on)
                continue
            entry.late_in_grace(message, elapsed)
            break
        overshoot = time.monotonic() - deadline
        # The round's own listening ends here; the journal listens on for the answer that comes after
        # the time (without a gap: no await since the last look at the queue).
        entry.silent(net)
        disrupted = net is not None and net.disrupted_since(started)
        late = None
        if not disrupted and overshoot <= STALL_LIMIT:
            # Safety net: an answer the gateway never delivered may still be in history.  The last
            # few messages are looked at, not only the newest one: a message of the bot (or of
            # somebody who is not fighting) written after the answer must not hide it.
            late = await _undelivered_answer(channel, prompt, author_ids, timeout, skip=forgiven)
            if late is not None:
                log.info("Recovered an undelivered answer from channel history.")
            # The queue stays open through that read: an answer written in time that the gateway delivered
            # while the history was read (the read missed it - Discord slow, the history failed, more than
            # HISTORY_DEPTH messages after it) still counts - the verdict was not given yet.
            heard = _heard_in_time(queue, prompt, timeout, forgiven)
            if heard is not None and (late is None or heard.id < late.id):
                log.info("An answer written in time came while the history was read: taken.")
                late = heard

    # Nobody answered in time - make sure it was not our fault.
    if disrupted:
        log.warning("Round disrupted: the gateway connection dropped while waiting.")
        entry.disrupted(gateway=True, stall=overshoot)
        await net.wait_connected(timeout=120)
        return RoundResult(Outcome.DISRUPTED, prompt, None, timeout)
    if overshoot > STALL_LIMIT:
        log.warning("Round disrupted: the event loop stalled for %.2fs.", overshoot)
        entry.disrupted(stall=overshoot)
        return RoundResult(Outcome.DISRUPTED, prompt, None, timeout)

    if late is not None:
        entry.answered(late, max(_reaction_time(prompt, late), 0.0))
        return RoundResult(Outcome.ANSWERED, prompt, late, max(_reaction_time(prompt, late), 0.0))

    entry.timed_out(stall=overshoot)
    return RoundResult(Outcome.TIMEOUT, prompt, None, timeout)


#: How many of the newest messages the safety net of :func:`ask` reads.
HISTORY_DEPTH = 8


def _heard_in_time(queue: asyncio.Queue, prompt: Any, timeout: float, skip: set[int]) -> Any:
    """The FIRST fighter's message the round's queue still holds - when it was written in time (else None).

    What the gateway delivered after the round's own listening ended, while it
    read the channel's history (:func:`_undelivered_answer`).  Empties the queue.
    ``skip``: the newcomer's forgiven messages (:func:`coach`).  Never raises.
    """
    answers = []
    while not queue.empty():
        message = queue.get_nowait()
        if message is _ECHO or message.id <= prompt.id or message.id in skip:
            continue
        answers.append(message)
    if not answers:
        return None
    first = min(answers, key=lambda message: message.id)
    return first if _reaction_time(prompt, first) <= timeout + TOLERANCE else None


async def _undelivered_answer(channel: Any, prompt: Any, author_ids: set[int] | None,
                              timeout: float, *, skip: set[int] | frozenset[int] = frozenset()) -> Any:
    """The FIRST message a fighter wrote after ``prompt`` in time, as found in the history.

    None when there is none (or the history cannot be read).  The first one,
    because that is the message the round would have taken had it been delivered.
    ``skip``: ids of messages the round already heard and forgave (a newcomer's
    spread-out word, :func:`coach`) - they were delivered, they are no answer.
    """
    try:
        recent = [message async for message in channel.history(limit=HISTORY_DEPTH)]
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.debug("Could not read channel history.", exc_info=True)
        return None
    answers = [
        message for message in recent
        if message.id > prompt.id and message.id not in skip
        and not getattr(message.author, "bot", False)
        and (author_ids is None or message.author.id in author_ids)
    ]
    if not answers:
        return None
    first = min(answers, key=lambda message: message.id)
    return first if _reaction_time(prompt, first) <= timeout + TOLERANCE else None


async def notify_disrupted(channel: discord.abc.Messageable) -> None:
    """Tell the players that the last round did not count (never raises)."""
    await io.send_patient(channel, MSG_DISRUPTED, give_up_after=120)


async def count_in_line(channel: discord.abc.Messageable, steps: Sequence[tuple[str, float]]) -> Any:
    """Count down in ONE line: a single message that grows by a step, then waits that step's pause.

    ``steps``: ``(text, seconds)`` pairs, e.g. ``("Uwaga!!! 3...", 1), ("2...", 1), ("1...", 1)``
    shows "Uwaga!!! 3...", then "Uwaga!!! 3... 2...", then "Uwaga!!! 3... 2... 1...".
    Owner's rule: every countdown of the game looks like this.  (Separate
    messages also ate Discord's 5-messages-per-5-seconds channel budget right
    before the first fight prompts, which then stalled for seconds.)
    Returns the message.  Sending the first step may raise, like :func:`io.send`;
    a step that cannot be added is skipped - the count goes on.
    """
    message: Any = None
    line = ""
    for text, seconds in steps:
        line = f"{line} {text}" if line else text
        if message is None:
            message = await io.send(channel, line)
        else:
            try:
                await message.edit(content=line)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - cosmetic; the count goes on
                log.debug("Could not edit the countdown message.", exc_info=True)
        await _pause(seconds)
    return message


async def countdown(channel: discord.abc.Messageable, *, pause: float = 1.0) -> None:
    """The classic "Uwaga!!! 3... 2... 1..." before a fight starts (one line, see :func:`count_in_line`)."""
    _mark_fight(channel)  # from here on nothing else is posted on the channel (see fight_on)
    await count_in_line(channel, (("Uwaga!!! 3...", pause), ("2...", pause), ("1...", pause)))
