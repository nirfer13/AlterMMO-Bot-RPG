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
  round's limit grows by the excess (:func:`slow_send_bonus`; owner, 2026-11-30).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Sequence

import discord

from . import fightlog, io
from .timing import pause as _pause

log = logging.getLogger(__name__)

#: A fight "is on" on a channel from its countdown / first prompt until this many seconds
#: after its last round: nothing else should be posted between its prompts (see :func:`fight_on`).
FIGHT_LINGER = 15.0
#: channel id -> rounds running right now.
_rounds_running: dict[int, int] = {}
#: channel id -> when the fight there was last seen (``time.monotonic``).
_fight_seen: dict[int, float] = {}


def _mark_fight(channel: Any) -> None:
    channel_id = getattr(channel, "id", None)
    if channel_id is not None:
        _fight_seen[int(channel_id)] = time.monotonic()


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
TOLERANCE = 0.25
#: How long to keep listening locally after the nominal timeout, so that a
#: valid answer that is merely *delivered* late still counts.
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
#: After this many disrupted rounds in a row a fight should give up
#: (raise ``FightInterrupted`` / end the activity without punishing the player).
MAX_CONSECUTIVE_DISRUPTIONS = 3

MSG_DISRUPTED = ("Wykryto laga po stronie Discorda <:Sadge:936907659142111273> "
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


@contextlib.contextmanager
def _collect_messages(bot: discord.Client, channel_id: int,
                      author_ids: set[int] | None) -> Iterator[asyncio.Queue]:
    """Queue every matching message for the duration of the block."""
    queue: asyncio.Queue = asyncio.Queue()

    async def on_message(message: discord.Message) -> None:
        if message.author.bot or message.channel.id != channel_id:
            return
        if author_ids is not None and message.author.id not in author_ids:
            return
        queue.put_nowait(message)

    bot.add_listener(on_message, "on_message")
    try:
        yield queue
    finally:
        bot.remove_listener(on_message, "on_message")


def slow_send_bonus(send_time: float) -> float:
    """Seconds added to a round's limit because sending its prompt took ``send_time`` s (0 for a normal send)."""
    return min(MAX_SLOW_SEND_BONUS, max(0.0, float(send_time) - NORMAL_SEND))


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
        return await _ask(bot, channel, prompt_text, author_ids, net, channel_id, timeout, send_kwargs, entry)


async def _ask(bot: discord.Client, channel: discord.abc.Messageable, prompt_text: str,
               author_ids: set[int] | None, net: Any, channel_id: int, timeout: float,
               send_kwargs: dict[str, Any], entry: Any = fightlog.NO_ROUND) -> RoundResult:
    """The round itself (see :func:`ask`, which also marks the fight as running).

    ``entry`` is the round's record in the fight journal; telling it what
    happens never raises and never waits (``fightlog.NO_ROUND`` does nothing).
    """
    with _collect_messages(bot, channel_id, author_ids) as queue:
        started = time.monotonic()
        prompt = await io.send(channel, prompt_text, **send_kwargs)
        latency = getattr(bot, "latency", 0.0) or 0.0
        if latency != latency:  # NaN before the first heartbeat
            latency = 0.0
        grace = min(MAX_GRACE, max(MIN_GRACE, 3 * latency))
        send_time = time.monotonic() - started
        entry.sent(prompt, latency=latency, grace=grace, send_time=send_time)
        # A slow send: the prompt probably reached the players late - their time grows by the excess.
        bonus = slow_send_bonus(send_time)
        if bonus > 0:
            log.info("Slow prompt: sending took %.2f s, the limit of %.2f s grows by %.2f s.", send_time, timeout,
                     bonus)
            entry.stretched(bonus)
            timeout += bonus
        deadline = time.monotonic() + timeout + grace

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                message = await asyncio.wait_for(queue.get(), remaining)
            except asyncio.TimeoutError:
                break
            if message.id <= prompt.id:
                continue  # written before the prompt existed - not an answer to it
            elapsed = _reaction_time(prompt, message)
            if elapsed <= timeout + TOLERANCE:
                entry.answered(message, max(elapsed, 0.0), net=net, since=started)
                return RoundResult(Outcome.ANSWERED, prompt, message, max(elapsed, 0.0))
            log.debug("Answer arrived %.2fs after the prompt (limit %.2fs).", elapsed, timeout)
            entry.late_in_grace(message, elapsed)
            break
        overshoot = time.monotonic() - deadline
        # From here on this round hears nothing; the journal listens on for the answer that
        # comes after the time (without a gap: no await since the last look at the queue).
        entry.silent(net)

    # Nobody answered in time - make sure it was not our fault.
    if net is not None and net.disrupted_since(started):
        log.warning("Round disrupted: the gateway connection dropped while waiting.")
        entry.disrupted(gateway=True, stall=overshoot)
        await net.wait_connected(timeout=120)
        return RoundResult(Outcome.DISRUPTED, prompt, None, timeout)
    if overshoot > STALL_LIMIT:
        log.warning("Round disrupted: the event loop stalled for %.2fs.", overshoot)
        entry.disrupted(stall=overshoot)
        return RoundResult(Outcome.DISRUPTED, prompt, None, timeout)

    # Safety net: an answer the gateway never delivered may still be in history.  The last
    # few messages are looked at, not only the newest one: a message of the bot (or of
    # somebody who is not fighting) written after the answer must not hide it.
    late = await _undelivered_answer(channel, prompt, author_ids, timeout)
    if late is not None:
        log.info("Recovered an undelivered answer from channel history.")
        entry.answered(late, max(_reaction_time(prompt, late), 0.0))
        return RoundResult(Outcome.ANSWERED, prompt, late, max(_reaction_time(prompt, late), 0.0))

    entry.timed_out(stall=overshoot)
    return RoundResult(Outcome.TIMEOUT, prompt, None, timeout)


#: How many of the newest messages the safety net of :func:`ask` reads.
HISTORY_DEPTH = 8


@dataclass
class GroupRound:
    """The result of :func:`ask_many`: one prompt, every player answering for himself."""

    outcome: Outcome
    #: The prompt message sent by the bot.
    prompt: discord.Message | None = None
    #: player id -> his FIRST message written after the prompt within the limit.
    answers: dict[int, discord.Message] = field(default_factory=dict)
    #: player id -> his reaction time (seconds, Discord's clock) for the answers above.
    elapsed: dict[int, float] = field(default_factory=dict)

    @property
    def disrupted(self) -> bool:
        return self.outcome is Outcome.DISRUPTED

    def text_of(self, player: Any) -> str:
        """``player``'s answer, lower-cased and stripped ('' when he gave none)."""
        message = self.answers.get(int(getattr(player, "id", player)))
        return message.content.strip().lower() if message is not None else ""

    def is_correct(self, player: Any, expected: str) -> bool:
        return self.text_of(player) == expected.strip().lower() != ""


async def ask_many(bot: discord.Client, channel: discord.abc.Messageable, prompt_text: str, *,
                   players: Iterable[Any], timeout: float, **send_kwargs: Any) -> GroupRound:
    """Send ONE prompt that every player of ``players`` answers for himself (the chaos of a raid).

    Each player's first message written after the prompt is his answer - only
    the first, whatever it says (the caller judges it, :meth:`GroupRound.is_correct`);
    one written after his time is up (Discord's clock, as in :func:`ask`, plus
    :data:`TOLERANCE`) is no answer at all.  The round ends as soon as every
    player has answered, otherwise when the time (plus the grace for a late
    delivery) is up.  It listens before the prompt is sent, a slow send adds
    to the limit (:func:`slow_send_bonus`) and a dropped gateway connection or
    a stalled event loop make the round ``DISRUPTED`` - the caller must not
    punish anybody and plays the round again.  Answers the gateway never
    delivered are looked for in the channel's history, as :func:`ask` does.
    Marks a fight as running (:func:`fight_on`).  Sending may raise, like :func:`ask`.
    """
    author_ids = {int(getattr(player, "id", player)) for player in players}
    net = getattr(bot, "net", None)
    channel_id = channel.id  # type: ignore[attr-defined]
    result = GroupRound(Outcome.ANSWERED)
    with round_running(channel), _collect_messages(bot, channel_id, author_ids) as queue:
        started = time.monotonic()
        prompt = await io.send(channel, prompt_text, **send_kwargs)
        result.prompt = prompt
        latency = getattr(bot, "latency", 0.0) or 0.0
        if latency != latency:  # NaN before the first heartbeat
            latency = 0.0
        grace = min(MAX_GRACE, max(MIN_GRACE, 3 * latency))
        timeout += slow_send_bonus(time.monotonic() - started)
        deadline = time.monotonic() + timeout + grace
        heard: set[int] = set()  # (a player's first message decides, in time or not)
        while heard != author_ids:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                message = await asyncio.wait_for(queue.get(), remaining)
            except asyncio.TimeoutError:
                break
            author = int(message.author.id)
            if message.id <= prompt.id or author in heard:
                continue
            heard.add(author)
            elapsed = _reaction_time(prompt, message)
            if elapsed <= timeout + TOLERANCE:
                result.answers[author] = message
                result.elapsed[author] = max(elapsed, 0.0)
        overshoot = time.monotonic() - deadline

    if heard != author_ids:
        if net is not None and net.disrupted_since(started):
            log.warning("Group round disrupted: the gateway connection dropped while waiting.")
            await net.wait_connected(timeout=120)
            result.outcome = Outcome.DISRUPTED
            return result
        if overshoot > STALL_LIMIT:
            log.warning("Group round disrupted: the event loop stalled for %.2fs.", overshoot)
            result.outcome = Outcome.DISRUPTED
            return result
        await _undelivered_answers(channel, prompt, author_ids - heard, timeout, result, everybody=len(author_ids))
    return result


async def _undelivered_answers(channel: Any, prompt: Any, missing: set[int], timeout: float,
                               result: GroupRound, *, everybody: int) -> None:
    """The safety net of :func:`ask_many`: the first message of each ``missing`` player in the history.

    The newest messages are read - as many as ALL ``everybody`` players may have written after the prompt
    (and some chat): the missing answer may lie under every other player's (review 2026-12-02).
    """
    try:
        recent = [message async for message in channel.history(limit=min(100, HISTORY_DEPTH + 3 * everybody))]
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.debug("Could not read channel history.", exc_info=True)
        return
    for message in sorted(recent, key=lambda message: message.id):
        author = int(getattr(message.author, "id", 0))
        if message.id <= prompt.id or author not in missing or getattr(message.author, "bot", False):
            continue
        missing.discard(author)
        elapsed = _reaction_time(prompt, message)
        if elapsed <= timeout + TOLERANCE:
            log.info("Recovered an undelivered group answer from channel history.")
            result.answers[author] = message
            result.elapsed[author] = max(elapsed, 0.0)


async def _undelivered_answer(channel: Any, prompt: Any, author_ids: set[int] | None,
                              timeout: float) -> Any:
    """The FIRST message a fighter wrote after ``prompt`` in time, as found in the history.

    None when there is none (or the history cannot be read).  The first one,
    because that is the message the round would have taken had it been delivered.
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
        if message.id > prompt.id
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
