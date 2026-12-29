"""The bandits' raid ("chaos"): every defender fights his own bandits at his own pace - the fight runs apart.

Owner's request of 2026-12-02: "jednym z tych wydarzeń jest chaos. Inwazja na wioskę się zaczyna i
trzeba ją bronić. Minimum 2 graczy. Wszystkie walki toczą się jednocześnie. Dużo czasu stosunkowo na
wpisanie, ale trudnością jest dostrzeżenie, która komenda w ogóle tyczy się nas".  After the first
screenshots (the same day): "czy jest opcja, żeby [...] ta cała walka toczyła się niesynchronicznie, czyli
[...] pierwsza wiadomość może rozdysponować słowa, a później w zależności kto pierwszy wpisze, ten dostaje
kolejne słowo i kolejne i w pewnym momencie cała walka się desynchronizuje."  His picture: bandits
attacking a supply wagon by the forest (``assets/events/chaos/``).

* **Sign-up** like the invasion's (``events._SignUp``, at most :data:`MAX_PLAYERS`): the channel stays
  FREE meanwhile (the event is in ``state.OPEN_SIGN_UP_EVENTS``), it is held only while the opening is
  posted and while the fight runs (``events._channel_held``).  Fewer than :data:`MIN_PLAYERS`: the
  bandits get away.
* **The fight** (:class:`_Fight`): the first message gives every defender his own word - a bandit attacks
  HIM (his name in bold, never a ping).  A defender's FIRST message after his line is his answer: his word
  in time (:data:`WORD_TIME`, Discord's clock as in every fight, + ``challenge.TOLERANCE``) beats that
  bandit and at once earns him the next one; anything else - somebody else's word, the word of a villager
  who does not fight (:data:`DECOY_NAMES`, one such line in every message), a late answer - costs a heart
  (:data:`HEARTS`) and brings the next bandit too; no answer in time the same.  So the quick ones run
  ahead and the lines of the messages drift apart.  New lines are gathered and posted together, at most
  one message per :data:`TICK` seconds (Discord allows 5 per 5 seconds on a channel); every word on the
  channel at a time is different.  Who beats :data:`WORDS_TO_WIN` bandits has defended his part; without
  hearts a defender falls.  The fight ends when nobody is left fighting (or after a generous cap).
  Discord's lag punishes nobody: a word whose time ran out while the gateway was down or the bot stalled
  is simply replaced, and an answer the gateway never delivered is looked for in the channel's history
  before a timeout is punished.  A word's time grows like every typed round's (``challenge.round_bonus``):
  by a slow send, or by a late fan-out - the raid hears each of its messages come back over the gateway
  (``challenge.judge_echo``, owner 2026-12-04) and waits a little for an echo that is late.
* **The end**: every defender still standing gets loot (``daily.rand_loot``: table 2 without a lost
  heart, else table 1; the boost grows with the number who signed up, like the invasion's).  Nobody
  standing: the bandits get away with the wagon.  The last message carries "Wróć do Panelu gry".
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge, io, timing
from . import daily, events

if TYPE_CHECKING:  # pragma: no cover
    from ..core.scene import Scene

log = logging.getLogger(__name__)

# -- rules ---------------------------------------------------------------------------------------

MIN_PLAYERS = 2
#: At most this many defenders (the sign-up is full then): a message must stay under Discord's 2000
#: characters and every word on the channel must be different (review 2026-12-02).
MAX_PLAYERS = 12
#: Bandits a defender must beat to have defended his part.
WORDS_TO_WIN = 6
HEARTS = 3
#: Seconds for one word (from the message that shows it).
WORD_TIME = 10.0
#: New lines are posted together, at most one message per this many seconds.
TICK = 1.2
#: The whole fight ends after this many seconds at the latest (nobody types: every word times out).
FIGHT_CAP = (WORDS_TO_WIN + HEARTS) * (WORD_TIME + challenge.MAX_GRACE + TICK) + 30
#: Sign-up (seconds): (production, debug mode).
SIGN_UP = (300, 10)
#: The loot boost per defender who signed up (percent), as the invasion's.
BOOST_PER_DEFENDER = 10
#: Who holds the busy flag while the raid posts.
BUSY = "event:CHAOS"
#: A message longer than this is split (Discord's limit is 2000).
MESSAGE_MAX = 1900
#: The tag of a status line in :meth:`_Fight.post` (a word line carries its defender, a villager's None).
NOTE = "note"

#: The words to type (all different on the channel at a time).
WORDS: tuple[str, ...] = (
    "unik", "blok", "cios", "skok", "kontra", "osłona", "sztych", "parada", "odwrót", "zasłona",
    "pchnięcie", "kopniak", "przewrót", "garda", "riposta", "szarża", "rzut", "pięść", "łokieć", "tarcza",
    "zamach", "fint", "przysiad", "podcięcie", "rozbrojenie", "chwyt", "taran", "okrzyk", "uderzenie", "obrót",
)
#: What attacks a defender: (emoji, text) - the line says "🗡️ **Ala**, zbój z nożem ...! Wpisz **W O R D**".
#: (The name first: a line read from its start tells at once whom it is for - the chaos is in the number of lines.)
THREATS: tuple[tuple[str, str], ...] = (
    ("🗡️", "zbój z nożem zachodzi Cię od tyłu"),
    ("🏹", "łucznik z krzaków bierze Cię na cel"),
    ("🪓", "herszt bandy szarżuje na Ciebie z toporem"),
    ("💰", "rzezimieszek sięga po Twoją sakiewkę"),
    ("🪨", "ktoś ciska w Ciebie kamieniem"),
    ("🔥", "bandyta podpala wóz tuż obok Ciebie"),
    ("⛓️", "zbir zarzuca na Ciebie łańcuch"),
    ("🐎", "jeździec wpada prosto na Ciebie"),
    ("🩸", "ranny zbój łapie Cię za nogę"),
    ("🪵", "dwóch drabów wali w Ciebie pałkami"),
    ("🕸️", "ktoś zarzuca na Ciebie sieć"),
    ("🍺", "pijany bandyta toczy na Ciebie beczkę"),
)
#: Lines for somebody who is NOT fighting: whoever types their word loses a heart.
DECOY_NAMES: tuple[str, ...] = ("Woźnica", "Kupiec", "Sołtys", "Młynarz", "Kowal", "Stara Zielarka")

# -- texts ---------------------------------------------------------------------------------------

TITLE = "⚔️ Napad na wioskę! ⚔️"
DESCR = ("Banda zbójów wpadła do wioski i plądruje wóz z zapasami! Potrzeba co najmniej **{min} obrońców** "
         "(zmieści się najwyżej {max}).\n\n"
         "Walka będzie chaotyczna: każdy dostaje **własne słowo** i ma na nie **{seconds} s**. Kto wpisze je "
         "dobrze, od razu dostaje następnego zbója - szybsi pędzą do przodu, więc szukaj w zamieszaniu "
         "swojego imienia. Liczy się tylko pierwsza wiadomość; cudze słowo albo spóźnienie kosztuje serce "
         "(masz ich {hearts}).\n\n"
         "Kto pokona **{win} zbójów**, obronił swoją część wioski i dostanie łup.")
COLOUR = 0x8B4513
JOIN_EMOJI = "⚔️"
MSG_TOO_FEW = ("Nikt nie stanął do obrony... Zbóje odjechali z całym wozem zapasów. "
               "<:AlterSad:1587514085233402047>")
MSG_TOO_FEW_SOME = ("Obrońców jest za mało ({count}/{min}) - w pojedynkę nie da się powstrzymać całej bandy. "
                    "Zbóje odjechali z wozem zapasów. <:AlterSad:1587514085233402047>")
MSG_START = ("Do obrony wioski stają: {names}!\nKażdy walczy w swoim tempie - po dobrym słowie od razu "
             "przychodzi następny zbój. Szukajcie swoich imion! <:AlterAtak:1587134807391871087>")
MSG_FIRST = "**Zbóje atakują!** Na każde słowo masz **{seconds} s**."
LINE = "{emoji} **{name}**, {threat}! Wpisz **{word}**"
LINE_HIT = "💥 **{name}** obrywa {hearts}"
LINE_OUT = "☠️ **{name}** pada!"
LINE_DONE = "🛡️ **{name}** odparł(a) wszystkich swoich zbójów!"
MSG_WON = ("Zbóje uciekają w las, gubiąc po drodze łupy! Wioska ocalona dzięki: {names}. "
           "<a:AlterHype:1587501588577001603>")
MSG_LOST = ("Obrońcy padli jeden po drugim... Zbóje odjeżdżają z wozem pełnym zapasów, "
            "a wioska liczy straty. <:AlterRIP:1587509896394576004>")
MSG_CAP = "⌛ Zbóje rozpierzchają się - walka dobiegła końca."
MSG_FIGHT_BROKEN = "Walka została przerwana przez kłopoty z Discordem - kto stoi na nogach, ten obronił wioskę."
HEART, LOST_HEART = "❤️", "🤍"  # (a black heart is invisible on Discord's dark theme)


@dataclass
class Defender:
    member: Any
    name: str = ""
    hearts: int = HEARTS
    #: Bandits beaten.
    beaten: int = 0
    #: His word now (None: none shown yet - he waits for the next message).
    word: str | None = None
    #: His last word (never given to him again at once: "osłona" twice in a row reads like a repeated line).
    previous: str | None = None
    #: The message that shows his word, and when the bot started sending it (``time.monotonic``).
    shown_in: Any = None
    sent_at: float = 0.0
    #: The seconds he has for his word (``WORD_TIME`` scaled, + a slow send's bonus) and the local
    #: moment after which no answer can come any more (+ the grace for a late delivery).
    limit: float = 0.0
    deadline: float = 0.0
    #: Seconds on :attr:`deadline` only while the echo of his word's message is awaited
    #: (``challenge.ECHO_WAIT``; taken off when the echo comes).
    slack: float = 0.0

    @property
    def standing(self) -> bool:
        return self.hearts > 0

    @property
    def finished(self) -> bool:
        return self.beaten >= WORDS_TO_WIN

    @property
    def fighting(self) -> bool:
        return self.standing and not self.finished

    @property
    def unhurt(self) -> bool:
        return self.hearts == HEARTS


def spaced(word: str) -> str:
    """``"unik"`` -> ``"U N I K"`` (as every fight shows its words)."""
    return " ".join(word.upper())


def hearts_text(hearts: int) -> str:
    return HEART * max(0, hearts) + LOST_HEART * max(0, HEARTS - hearts)


def names_of(defenders: list[Defender]) -> list[str]:
    """The names the fight shows, one per defender - made unique when two display names are the same."""
    names: list[str] = []
    seen: set[str] = set()  # (the raw names: "a_b" twice must be told apart, escaped or not - review 2026-12-02)
    for defender in defenders:
        name = str(getattr(defender.member, "display_name", None) or defender.member.name)
        if name in seen or name in DECOY_NAMES:
            name = f"{name} ({defender.member.name})"
        seen.add(name)
        names.append(discord.utils.escape_markdown(name))
    return names


def chunks(lines: list[tuple[str, Any]], limit: int = MESSAGE_MAX) -> list[list[tuple[str, Any]]]:
    """``(text, tag)`` lines in groups whose joined text stays within ``limit`` characters (a line is never split)."""
    groups: list[list[tuple[str, Any]]] = [[]]
    size = 0
    for line in lines:
        if groups[-1] and size + len(line[0]) + 1 > limit:
            groups.append([])
            size = 0
        groups[-1].append(line)
        size += len(line[0]) + 1
    return [group for group in groups if group]


class _Fight:
    """One raid's fight: who has which word, what to post next, the answers as they come."""

    def __init__(self, scene: "Scene", defenders: list[Defender]) -> None:
        self.scene = scene
        self.bot = scene.bot
        self.net = getattr(self.bot, "net", None)
        self.defenders = defenders
        self.by_id = {int(defender.member.id): defender for defender in defenders}
        #: Status lines (hits, falls, the finished) for the next message.
        self.notes: list[str] = []
        self.word_time = timing.timeout(WORD_TIME)
        #: The villagers' last words: kept off the defenders' next ones (no word on the channel twice).
        self.decoys: list[str] = []
        #: The bot's own messages coming back over the gateway (``challenge.judge_echo``; owner 2026-12-04) ...
        self.echoes = challenge._Echoes(getattr(getattr(self.bot, "user", None), "id", None))
        #: ... and the word messages whose echo is not judged yet: message id -> (message, send time).
        self.awaiting: dict[int, tuple[Any, float]] = {}

    # -- the words ----------------------------------------------------------------------------

    def _lines(self) -> list[tuple[str, Defender | None]]:
        """New word lines for everybody fighting without a word, plus one villager's line (shuffled), each with
        the defender it is for (None: the villager).  Every word differs from those on the channel now and from
        the last villagers' words."""
        waiting = [defender for defender in self.defenders if defender.fighting and defender.word is None]
        if not waiting:
            return []
        taken = ({defender.word for defender in self.defenders if defender.word is not None} | set(self.decoys)
                 | {defender.previous for defender in waiting if defender.previous is not None})
        words = random.sample([word for word in WORDS if word not in taken], len(waiting) + 1)
        threats = (random.sample(THREATS, len(words)) if len(words) <= len(THREATS)
                   else random.choices(THREATS, k=len(words)))
        lines: list[tuple[str, Defender | None]] = []
        for defender, word, threat in zip(waiting, words, threats):
            defender.word = word
            lines.append((LINE.format(emoji=threat[0], name=defender.name, threat=threat[1], word=spaced(word)),
                          defender))
        self.decoys = (self.decoys + [words[-1]])[-2:]
        lines.append((LINE.format(emoji=threats[-1][0], name=random.choice(DECOY_NAMES), threat=threats[-1][1],
                                  word=spaced(words[-1])), None))
        random.shuffle(lines)
        return lines

    async def post(self, header: str | None = None, *, words: bool = True) -> None:
        """Post the waiting notes and (``words``) the new words, split when too long; a word's time starts with
        its message.  A message that cannot be sent ends nothing (review 2026-12-02): its notes wait for the next
        message and its defenders get new words then - nobody is punished for it."""
        notes, self.notes = self.notes, []
        body: list[tuple[str, Any]] = ([(header, None)] if header else []) + [(note, NOTE) for note in notes]
        if words:
            body += self._lines()
        for group in chunks(body):
            started = time.monotonic()
            try:
                message = await io.send(self.scene.channel, "\n".join(text for text, _ in group))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the fight goes on; the lines come with the next message
                log.warning("Chaos: a message of the fight could not be sent; its lines come again.", exc_info=True)
                self.notes[:0] = [text for text, tag in group if tag == NOTE]
                for _text, tag in group:
                    if isinstance(tag, Defender):
                        tag.word = None  # (not "previous": he never saw it)
                continue
            send_time = time.monotonic() - started
            latency = getattr(self.bot, "latency", 0.0) or 0.0
            latency = latency if latency == latency else 0.0  # (NaN before the first heartbeat)
            grace = min(challenge.MAX_GRACE, max(challenge.MIN_GRACE, 3 * latency))
            shown = False
            for _text, defender in group:
                if isinstance(defender, Defender):
                    shown = True
                    defender.shown_in, defender.sent_at, defender.slack = message, started, 0.0
                    defender.limit = self.word_time + challenge.slow_send_bonus(send_time)
                    defender.deadline = time.monotonic() + defender.limit + grace
            if shown:
                self.awaiting[int(message.id)] = (message, send_time)
                while len(self.awaiting) > challenge._ECHOES_KEPT:  # (echoes that never came: forgotten)
                    del self.awaiting[next(iter(self.awaiting))]
                self.echoed()  # (the echo often comes before Discord answers the send)

    def echoed(self) -> None:
        """Judge the fan-out of every word message whose echo is here: a late one lengthens its words' time."""
        try:
            for message_id in list(self.awaiting):
                arrival = self.echoes.take(message_id)
                if arrival is None:
                    continue
                message, send_time = self.awaiting.pop(message_id)
                granted = challenge.slow_send_bonus(send_time)
                extra = challenge.judge_echo(message, arrival, send_time, granted, self.word_time)
                now = time.monotonic()
                for defender in self.defenders:
                    if defender.shown_in is not message:
                        continue
                    defender.limit += extra
                    defender.deadline += extra
                    if defender.slack:  # (it waited for this echo: no longer than the fan-out justifies)
                        defender.deadline = max(defender.deadline - defender.slack, now)
                        defender.slack = 0.0
        except Exception:  # noqa: BLE001 - the raid goes on with the slow-send rule
            log.warning("Chaos: could not judge the fan-out of a message.", exc_info=True)

    def take(self, item: Any) -> None:
        """One thing from the inbox: the echo of the bot's own message, or a defender's answer."""
        if item is challenge._ECHO:
            self.echoed()
        else:
            self.answer(item)

    # -- the answers ----------------------------------------------------------------------------

    def answer(self, message: Any) -> bool:
        """Judge ``message`` (a defender's); True when it changed something (a new line or a note to post)."""
        defender = self.by_id.get(int(message.author.id))
        if defender is None or not defender.fighting or defender.word is None or defender.shown_in is None:
            return False  # (no word on the channel for him right now: an echo of his last answer)
        if message.id <= defender.shown_in.id:
            return False  # written before his line existed
        elapsed = (message.created_at - defender.shown_in.created_at).total_seconds()
        right = message.content.strip().lower() == defender.word and elapsed <= defender.limit + challenge.TOLERANCE
        if not right and self.net is not None and self.net.disrupted_since(defender.sent_at):
            # The gateway dropped since his line: his real first answer may be lost - this one may be his second.
            log.info("Chaos: a wrong answer of %s after a gateway drop - replaced, not punished.", defender.member.id)
            defender.previous, defender.word, defender.shown_in = defender.word, None, None
            return True
        self._settle(defender, right)
        return True

    def _settle(self, defender: Defender, beaten: bool) -> None:
        defender.previous, defender.word, defender.shown_in = defender.word, None, None
        if beaten:
            defender.beaten += 1
            if defender.finished:
                self.notes.append(LINE_DONE.format(name=defender.name))
            return
        defender.hearts -= 1
        self.notes.append(LINE_HIT.format(name=defender.name, hearts=hearts_text(defender.hearts))
                          if defender.standing else LINE_OUT.format(name=defender.name))

    async def timeouts(self, *, stalled: bool) -> bool:
        """Settle the words whose time is over; True when one was.  Lag (the gateway down since the word was
        shown, a stalled bot) punishes nobody - the word is replaced; an answer the gateway never delivered is
        looked for in the history first."""
        now = time.monotonic()
        over = [defender for defender in self.defenders
                if defender.fighting and defender.shown_in is not None and now > defender.deadline]
        waiting = [defender for defender in over if self._awaits_echo(defender)]
        for defender in waiting:  # (his word's message came back late, if at all: listen a little longer)
            defender.slack = challenge._scaled(challenge.ECHO_WAIT)
            defender.deadline = now + defender.slack
        over = [defender for defender in over if defender not in waiting]
        if not over:
            return False
        recovered = await self._undelivered(over)
        for defender in over:
            message = recovered.get(int(defender.member.id))
            if message is not None and self.answer(message):
                continue
            if stalled or (self.net is not None and self.net.disrupted_since(defender.sent_at)):
                log.info("Chaos: the word of %s timed out during lag - replaced, nobody punished.", defender.member.id)
                defender.previous, defender.word, defender.shown_in = defender.word, None, None
                continue
            self._settle(defender, False)
        return True

    def _awaits_echo(self, defender: Defender) -> bool:
        """His time ran out, but his word's message has not come back yet while echoes do come (once)."""
        return (not defender.slack and defender.shown_in is not None
                and int(defender.shown_in.id) in self.awaiting and challenge.fanout_baseline() is not None)

    async def _undelivered(self, over: list[Defender]) -> dict[int, Any]:
        """The first message of each defender of ``over`` after his line, as the channel's history has it."""
        wanted = {int(defender.member.id): defender for defender in over}
        try:
            recent = [message async for message in self.scene.channel.history(
                limit=min(100, challenge.HISTORY_DEPTH + 3 * len(self.defenders)))]
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.debug("Could not read channel history.", exc_info=True)
            return {}
        found: dict[int, Any] = {}
        for message in sorted(recent, key=lambda message: message.id):
            author = int(getattr(message.author, "id", 0))
            defender = wanted.get(author)
            if defender is None or author in found or message.id <= defender.shown_in.id:
                continue
            found[author] = message
        return found

    # -- the whole fight ----------------------------------------------------------------------------

    async def run(self) -> None:
        channel = self.scene.channel
        ids = set(self.by_id)
        with challenge.round_running(channel),                 challenge._collect_messages(self.bot, channel.id, ids, self.echoes) as inbox:
            ends_at = time.monotonic() + timing.timeout(FIGHT_CAP)
            await self.post(MSG_FIRST.format(seconds=f"{WORD_TIME:g}"))
            next_post = time.monotonic() + TICK
            while any(defender.fighting for defender in self.defenders) and time.monotonic() < ends_at:
                deadlines = [defender.deadline for defender in self.defenders
                             if defender.fighting and defender.shown_in is not None]
                wake = min([*deadlines, ends_at] + ([next_post] if self._has_news() else []))
                before = time.monotonic()
                wait = max(0.0, wake - before)
                stalled = False
                if wait > 0 and inbox.empty():
                    try:
                        self.take(await asyncio.wait_for(inbox.get(), wait))
                    except asyncio.TimeoutError:
                        # (Over the wait alone: the bot's own sends and reads are no stall - review 2026-12-02.)
                        stalled = time.monotonic() - max(wake, before) > challenge.STALL_LIMIT
                # Every answer already here is judged BEFORE any time runs out (review 2026-12-02).
                while not inbox.empty():
                    self.take(inbox.get_nowait())
                await self.timeouts(stalled=stalled)
                if self._has_news() and time.monotonic() >= next_post:
                    await self.post()
                    next_post = time.monotonic() + TICK
            if any(defender.fighting for defender in self.defenders):
                log.warning("Chaos: the fight reached its cap with defenders still fighting.")
                self.notes.append(MSG_CAP)
            if self.notes:
                await self.post(words=False)  # (the last falls / the last finished - no new bandit now)

    def _has_news(self) -> bool:
        return bool(self.notes) or any(defender.fighting and defender.word is None for defender in self.defenders)


async def spawn_chaos(scene: "Scene", *, clear: bool = False) -> None:
    """The raid: the sign-up (channel free), then - held - the fight and its loot."""
    bot = scene.bot
    log.info("Chaos (bandits' raid) spawn.")
    embed = events._embed(TITLE, DESCR.format(min=MIN_PLAYERS, max=MAX_PLAYERS, hearts=HEARTS, win=WORDS_TO_WIN,
                                              seconds=f"{WORD_TIME:g}"), COLOUR)
    async with events._SignUp(scene, embed, emoji=JOIN_EMOJI, roster_name="Obrońcy ({count})",
                              limit=MAX_PLAYERS) as sign_up:
        async with events._channel_held(scene, BUSY):
            if clear:
                await io.clear_channel(scene.channel)
            await events._send_image(scene, "chaos", "0.png")
            await sign_up.open(events._wait(bot, SIGN_UP))
        users = await sign_up.collect()
        if await sign_up.deleted():
            log.info("Chaos interrupted: its message was deleted.")
            return
    async with events._channel_held(scene, BUSY):
        await play(scene, users)


async def play(scene: "Scene", users: list[Any]) -> None:
    """The fight of ``users`` (the channel is held by the caller)."""
    if len(users) < MIN_PLAYERS:
        log.info("Chaos: too few defenders (%d).", len(users))
        text = MSG_TOO_FEW if not users else MSG_TOO_FEW_SOME.format(count=len(users), min=MIN_PLAYERS)
        await scene.send(text, **events._closing(scene))
        return
    defenders = [Defender(user) for user in users[:MAX_PLAYERS]]
    for defender, name in zip(defenders, names_of(defenders)):
        defender.name = name
    await scene.send(MSG_START.format(names=", ".join(f"**{defender.name}**" for defender in defenders)))
    await timing.pause(5)
    await challenge.countdown(scene.channel)
    try:
        await _Fight(scene, defenders).run()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the loot of who stands and the closing still come (review 2026-12-02)
        log.exception("Chaos: the fight broke off.")
        await scene.bot.log_to_owner("Napad na wioskę: walka przerwana przez błąd - sprawdź log.")
        await io.send_patient(scene.channel, MSG_FIGHT_BROKEN, give_up_after=120)
    challenge.fight_over(scene.channel)  # (the drops' buttons work at once - challenge.fight_over)
    await _finish(scene, defenders, signed_up=len(users))


async def _finish(scene: "Scene", defenders: list[Defender], *, signed_up: int) -> None:
    """The loot of everybody standing, or the lost wagon."""
    winners = [defender for defender in defenders if defender.standing]
    if not winners:
        log.info("Chaos lost: every defender was knocked out.")
        await scene.send(MSG_LOST, **events._closing(scene))
        return
    log.info("Chaos won by %s.", [(defender.member.id, defender.beaten, defender.hearts) for defender in winners])
    await scene.send(MSG_WON.format(names=", ".join(f"**{defender.name}**" for defender in winners)))
    boost = signed_up * BOOST_PER_DEFENDER
    from . import traits

    # (a shared reward: Kleptoman / Hojny settle before the last drop embed - features/traits)
    with traits.rewards(scene, [defender.member for defender in winners]):
        for number, defender in enumerate(winners, start=1):
            last = number == len(winners)
            try:
                await daily.rand_loot(scene, 2 if defender.unhurt else 1, defender.member, boost, panel=last)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one failed drop must not take the others' loot
                log.exception("Chaos: the loot of %s failed.", defender.member.id)
                await scene.bot.log_to_owner(f"Napad na wioskę: błąd przy łupie gracza <@{defender.member.id}> - "
                                             "sprawdź log.")
                if last:  # (the drop that was to close the event: the closing line comes all the same)
                    await scene.send(events.MSG_EVENT_OVER, **events._closing(scene))
