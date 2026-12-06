"""The message of a lost typed fight: posted the moment the fight is lost, completed afterwards.

Owner, 2026-12-04: "very often someone sends a command, the right command, and
only then the message 'nie zdążyłeś' appears ... send that message with the
highest priority, and only then do everything else."  Until then a lost hunt,
boss fight, tower floor or deity fight first settled its bookkeeping (the dust,
the shared day of the bond, the companions' traits, the shrine's loss perks,
the bans) and only then posted the loss - with the traits' lines and the
"Wróć do Panelu gry" link under it - about a second after the verdict.

Now every such fight calls :func:`announce` right after its verdict
(``fightlog.lost`` / ``challenge.fight_over``): the plain loss text goes out
at once.  Then the bookkeeping runs, and :meth:`LossMessage.close` EDITS that
same message to carry what it always carried: the shrine's and the traits'
closing lines (``traits.core.fit``: within Discord's 2000 characters, whole
lines) and the closing view (``boss._closing``).

The old order's guarantees stay:

* nothing of the bot's comes after "Wróć do Panelu gry": when the bookkeeping
  posted a notice after the loss message (an Obol's, a player-monster's
  scrolls - seen through ``io.last_sent_id``), the link goes under a short
  message of its own after them (:data:`MSG_CLOSING`) instead of under the
  loss message;
* a bond's stage embed still carries the link instead (``boss._closing``
  gives no view then, ``bond.after_fight`` posts it later);
* the link is never lost: an edit that fails is logged and what it should have
  added is posted (the lines, the link); a loss message that could not be posted
  at all is posted whole at :meth:`~LossMessage.close` (the old single message).

Nothing here raises: a lost fight stays lost whatever Discord answers.

"Jednak zdążyłeś" (owner, 2026-12-06): a player pressed Enter in time, but
his message hung for about 2.3 s on its way to Discord and came after the
limit - he lost a fight he had won (3 of 19 timeouts in the archive).  A loss
by a TIMEOUT is therefore taken through :func:`lose`: the loss message is
posted at once as before, but its consequences - the "decided" mark, the
journal's verdict, the freed channel and every bit of the fight's bookkeeping
after :func:`lose` returns - wait up to :data:`RETRACT_WINDOW` s after the
verdict for that stuck answer (``fightlog.stuck_in_time``: the asked
player's right word, Enter pressed in time by his app's own stamp).  When it
comes, :data:`MSG_RETRACTED` follows the loss message, the owner is told the
numbers (:data:`LOG_RETRACTED` - the stamp is the player's app's, it could be
faked), and the fight goes on from the round answered in time
(:attr:`LossMessage.retracted`) - after :data:`RESUME_PAUSE` s, so that what
the players write about the loss meanwhile ("lag", "nieee") comes before the
next prompt and is no answer to it.  A wrong word is never retracted.

A missed word that a save would undo (the pet's protection, the party's spare
chance, a Nieuchwytny pył) is judged first, silently (:func:`in_time_after_all`):
typed in time, it costs no save - :data:`MSG_IN_TIME` and the fight goes on.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord

from ..core import challenge, fightlog, io, timing

if TYPE_CHECKING:
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: The text of the message that carries "Wróć do Panelu gry" when a notice came after the loss message.
MSG_CLOSING = "Koniec walki."
#: How long after a timed-out round's verdict its loss waits for an answer typed in time that got stuck on the
#: way (seconds; :func:`lose`).  ``fightlog.STUCK_MAX_EXCESS`` (3 s) is the most such a message may be late:
#: created by Discord at most 3 s after the limit (+ tolerance), i.e. at most about 3 s after the verdict.
RETRACT_WINDOW = 3.0
#: Posted after the loss message when the loss is retracted (the owner's words); the fight goes on.
MSG_RETRACTED = "<@{player_id}> ✅ Jednak zdążyłeś! Wykryto lag po stronie Discorda. Walka trwa dalej!"
#: Posted when a missed word that a save would have undone turns out typed in time (:func:`in_time_after_all`):
#: no loss message came before it, no save is spent.
MSG_IN_TIME = "<@{player_id}> ✅ Zdążyłeś! Wykryto lag po stronie Discorda."
#: After either line the fight waits this long (seconds, ``timing.pause``) before its next prompt: what the
#: players write meanwhile is older than that prompt and is no answer to it (``challenge.ask``).
RESUME_PAUSE = 3.0
#: The owner's line (his log channel, no ping) about every retraction - the nonce is set by the player's app.
LOG_RETRACTED = ("✅ {what} - „Jednak zdążyłeś” (lag po stronie Discorda): {kind} | {who} | runda {turn}, "
                 "słowo `{word}`, wpisano `{typed}`. Enter wciśnięty {press:.2f} s po pokazaniu słowa (limit "
                 "{limit:.2f} s + {tolerance:.2f} s tolerancji), Discord dostał wiadomość po {after:.2f} s: wysyłka "
                 "trwała {excess:.2f} s dłużej niż najlepsza tego gracza w tej walce ({upload:+.2f} s wobec "
                 "{best:+.2f} s, {samples} odpowiedzi). Czas wciśnięcia Entera podaje aplikacja gracza (nonce) - "
                 "gdyby to się często powtarzało u jednej osoby, warto się przyjrzeć.")
#: ... its ``what``: a loss retracted / a save not spent.
LOG_WHAT_LOSS = "Cofnięto przegraną"
LOG_WHAT_SAVE = "Runda uznana bez zużycia ochrony"
#: A retraction mentions the player without pinging him.
_NO_PINGS = discord.AllowedMentions.none()


def _fit(text: str) -> str:
    from .traits import core  # (lazily: traits builds on pets, pets on the fights)

    return core.fit(text)


class LossMessage:
    """The loss message of one fight (:func:`announce`); :meth:`close` completes it."""

    def __init__(self, scene: "Scene", text: str, *, mentions: Any = None,
                 what: str = "Could not announce the lost fight.", logger: logging.Logger | None = None) -> None:
        self.scene = scene
        self.text = str(text)
        self.mentions = mentions
        #: The log line when a message of it cannot be sent - written to ``logger`` (the fight's module).
        self.what = what
        self.log = logger or log
        #: The message on Discord (None: it could not be posted).
        self.message: Any = None
        #: The text it shows now.
        self.shown = ""
        self.closed = False
        #: :func:`lose`: the loss was retracted - the round answered in time after all (the fight goes on).
        self.retracted: "challenge.RoundResult | None" = None

    def _kwargs(self, view: Any = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if self.mentions is not None:
            kwargs["allowed_mentions"] = self.mentions
        if view is not None:
            kwargs["view"] = view
        return kwargs

    async def _send(self, text: str, view: Any = None) -> Any:
        """Post ``text`` (with ``view``) on the fight's channel; None when it cannot be sent (logged)."""
        try:
            return await self.scene.send(_fit(text), **self._kwargs(view))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the fight stays lost
            self.log.exception("%s", self.what)
            return None

    async def post(self, view: Any = None) -> "LossMessage":
        """Post the plain loss text now (``view``: the whole closing at once - nothing to add later)."""
        self.message = await self._send(self.text, view)
        if self.message is not None:
            self.shown = _fit(self.text)
            self.closed = view is not None
        return self

    async def close(self, extra: str = "", *, view: Any = None) -> None:
        """The bookkeeping is done: ``extra`` lines appended to the loss message, ``view`` under it.  Never raises.

        ``extra``: ``"\\n" + lines`` (``traits.TraitFight.closing_text``, the
        shrine's loss perks) or ''; ``view``: the closing view (``boss._closing``;
        None: no link - e.g. a bond's stage embed will carry it).  Once only.
        """
        if self.closed:
            return
        self.closed = True
        extra = str(extra or "")
        try:
            full = _fit(self.text + extra)
            if self.message is None:  # (the first post failed: the whole message now, as it always was)
                self.message = await self._send(self.text + extra, view)
                return
            newest = io.last_sent_id(self.scene.channel)
            later = newest is not None and newest > int(self.message.id)  # (a notice of the bookkeeping came after)
            changes: dict[str, Any] = {}
            if full != self.shown:
                changes["content"] = full
            if view is not None and not later:
                changes["view"] = view
            edited = True
            if changes:
                try:
                    await self.message.edit(**changes, **({"allowed_mentions": self.mentions}
                                                          if self.mentions is not None else {}))
                    if "content" in changes:
                        self.shown = full
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - what the edit should have added is posted instead
                    self.log.warning("Could not complete the loss message by an edit (%s); posting what is missing.",
                                sorted(changes), exc_info=True)
                    edited = False
            lines = "" if edited or "content" not in changes else extra.lstrip("\n")
            link = view if view is not None and (later or not edited) else None
            if lines or link is not None:
                await self._send(lines or MSG_CLOSING, link)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never in the way of the rest of the fight's end
            self.log.exception("Could not complete the loss message.")


#: The restart-safe "decided" mark of a fight (:func:`lose`): its local part now; what it hands back (a database
#: write, or None) is awaited before the bookkeeping.
Decide = Callable[[], "Awaitable[Any] | None"]


async def lose(scene: "Scene", post: Callable[[], Awaitable[LossMessage]], *, timed_out: bool,
               decide: Decide | None = None) -> LossMessage:
    """The fight is lost: the journal's verdict, the freed channel, the "decided" mark and the loss message.

    ``post``: posts the loss message (``announce`` with the fight's text).  ``decide``: the fight's
    restart-safe mark (``boss._decide``, the hunt's ``progress["decided"]``) - its local part runs
    synchronously, the awaitable it returns (a database write) runs during the post and is awaited before
    this returns, i.e. before any bookkeeping.

    A mistake (``timed_out`` False): exactly as it always was - the journal's verdict and the free
    channel, the mark, the message.  A TIMEOUT: the message first, while the channel stays in the
    fight; then up to :data:`RETRACT_WINDOW` s after the verdict for the answer typed in time that got
    stuck (:func:`second_chance`).  When it comes the loss is retracted: the returned message has
    :attr:`LossMessage.retracted` (the round, answered in time) and NOTHING else happened - no verdict,
    no mark, the channel still the fight's; the caller goes on with the fight as after a right answer.
    Otherwise the verdict, the freed channel and the mark follow and the caller settles the loss.  The
    mark of a timeout thus comes after its message: a restart within those seconds leaves the fight
    undecided (a boss stays - the trade-off is told at boss._decide).
    """
    channel = scene.channel
    if timed_out:
        with challenge.round_running(channel):  # (nothing else starts on the channel while the loss may be undone)
            loss = await post()
            loss.retracted = await second_chance(scene, MSG_RETRACTED, LOG_WHAT_LOSS)
        if loss.retracted is not None:
            return loss
    fightlog.lost(channel, timed_out=timed_out)
    challenge.fight_over(channel)  # (decided: the channel is free at once)
    write = _decide(decide)
    if timed_out:
        if write is not None:
            await write
        return loss
    writing = asyncio.ensure_future(write) if write is not None else None
    try:
        return await post()
    finally:
        if writing is not None:
            await writing  # (the fight's own: never raises - BossCycle._guarded)


def _decide(decide: Decide | None) -> "Awaitable[Any] | None":
    """Run the local part of the fight's mark; what it hands back.  Never raises."""
    if decide is None:
        return None
    try:
        return decide()
    except Exception:  # noqa: BLE001 - the fight stays lost
        log.exception("Marking a lost fight as decided failed.")
        return None


async def in_time_after_all(scene: "Scene") -> bool:
    """A missed word that a save would undo: was it typed in time after all?  Asked BEFORE the save is spent.

    The pet's protection, the party's spare chance and a Nieuchwytny pył used to be spent on a word typed
    in time that got stuck on its way - and the stuck word then came as the answer to the next prompt (a
    mistake).  So, when such a word could still come (``fightlog.may_be_stuck``), the fight waits for it
    silently - nothing is posted - up to :data:`RETRACT_WINDOW` s after the verdict (:func:`second_chance`).
    True: it came - the round is answered in time, :data:`MSG_IN_TIME` was posted, no save is spent, the
    fight goes on after :data:`RESUME_PAUSE`.  False at once when no such word can come.  Never raises.
    """
    found = fightlog.last_round(scene.channel)
    if found is None or not fightlog.may_be_stuck(*found):
        return False
    with challenge.round_running(scene.channel):  # (the channel stays the fight's while it waits)
        return await second_chance(scene, MSG_IN_TIME, LOG_WHAT_SAVE) is not None


async def second_chance(scene: "Scene", text: str = MSG_RETRACTED,
                        what: str = LOG_WHAT_LOSS) -> "challenge.RoundResult | None":
    """Wait for the stuck answer of the timed-out round just played on ``scene``'s channel - retract it?

    Waits until :data:`RETRACT_WINDOW` s after the round's verdict, for the first message the asked
    player writes after the time (the journal's late-answer watch: ``fightlog.late_answer``) - not at all
    when it is already known or when none could do (``fightlog.may_be_stuck``: fewer than
    ``STUCK_MIN_SAMPLES`` send times of his, a retraction of his in this fight already).  When it is his
    right word typed in time (``fightlog.stuck_in_time``) the round is retracted in the journal, ``text``
    posted, the owner told (:data:`LOG_RETRACTED` with ``what``, no ping), :data:`RESUME_PAUSE` s waited
    and the round's result returned as answered in time; else None.  Never raises (but a cancellation).
    """
    try:
        found = fightlog.last_round(scene.channel)
        if found is None:
            return None
        fight, entry = found
        if not fightlog.may_be_stuck(fight, entry):
            return None
        waiting = fightlog.late_answer(entry)
        if waiting is None:
            return None
        if not waiting.done():
            verdict = entry.verdict_at if entry.verdict_at is not None else time.monotonic()
            left = RETRACT_WINDOW - (time.monotonic() - verdict)
            try:
                await asyncio.wait_for(waiting, max(left, 0.0))
            except asyncio.TimeoutError:
                return None
        late = waiting.result()
        retraction = fightlog.stuck_in_time(fight, entry, late)
        if retraction is None or late is None:
            return None
        fightlog.retract(fight, entry, retraction)
        _tell_owner(scene, fight, entry, retraction, what)
        await _say_retracted(scene, entry, text)
        # (the reactions to "nie zdążyłeś" written meanwhile come before the next prompt: no answer to it)
        await timing.pause(RESUME_PAUSE)
        return challenge.RoundResult(challenge.Outcome.ANSWERED, None, late.message, retraction.after)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the loss stands
        log.exception("Could not judge whether a lost round was typed in time.")
        return None


def _tell_owner(scene: "Scene", fight: Any, entry: Any, retraction: Any, what: str) -> None:
    """The owner's line about the retraction (in the background: the fight goes on at once).  Never raises."""
    try:
        text = LOG_RETRACTED.format(
            what=what, kind=fightlog.kind_text(fight), who=f"{entry.asked_name} ({entry.asked_id})", turn=entry.number,
            word=entry.word, typed=entry.typed, press=retraction.press, limit=retraction.limit,
            tolerance=fightlog.IN_TIME_TOLERANCE, after=retraction.after, excess=retraction.excess,
            upload=retraction.upload, best=retraction.best, samples=retraction.samples)
        fightlog.spawn(scene.bot.log_to_owner(text), name="loss-retracted")
    except Exception:  # noqa: BLE001
        log.exception("Could not tell the owner about a retracted loss.")


async def _say_retracted(scene: "Scene", entry: Any, text: str) -> None:
    """Post ``text`` (:data:`MSG_RETRACTED` / :data:`MSG_IN_TIME`).  Never raises (the fight goes on without it)."""
    try:
        await scene.send(text.format(player_id=entry.asked_id), allowed_mentions=_NO_PINGS)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Could not post that the lost round was typed in time after all.")


async def announce(scene: "Scene", text: str, *, mentions: Any = None, view: Any = None,
                   what: str = "Could not announce the lost fight.",
                   logger: logging.Logger | None = None) -> LossMessage:
    """Post the loss text of a fight NOW (owner, 2026-12-04) - complete it later with :meth:`LossMessage.close`.

    ``view``: the closing view right away - the message is then complete.  ``what`` / ``logger``: the line
    logged (with the error) when a message cannot be sent, and where.  Never raises.
    """
    return await LossMessage(scene, text, mentions=mentions, what=what, logger=logger).post(view)
