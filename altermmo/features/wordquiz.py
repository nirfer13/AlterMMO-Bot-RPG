"""The scribe's quizzes: the right spelling, the meaning of an old word - click before you can look it up.

Owner's request of 2026-12-02:

* "trzeba bardzo szybko wybrać poprawną pisownię słowa. Masz na przykład na pewno osobno pisane, na
  pewno razem pisane, naprawdę razem, naprawdę osobno, jakieś błędy ortograficzne i tak dalej. [...]
  Jedna z 2 lub z 3 możliwości [...] na wybór jest na tyle mało czasu, że ktoś nie jest w stanie
  sprawdzić tego w internecie" - :data:`SPELLING`, the picture of the scribe with "rz" and "ż";
* "baza słów. Chciałbym, żeby to była duża baza słów i trzeba wybrać poprawne znaczenie słowa [...]
  polskie, dość wyjątkowe słowa, których znaczenie nie jest takie oczywiste i proponuj kilka opcji do
  wyboru, na przykład 3" - :data:`MEANINGS`, the picture of the scribe puzzling over his book.

Both play the same way - for ONE player and ONE word (owner, 2026-12-02, after the screenshots: "Chciałbym,
żeby wydarzenia z skryby były tylko dla jednego gracza", then "niech będzie to tylko po jednym słowie, czyli
jedna runda i tyle"):

* **The helper**: the scribe's panel has a "Pomóż skrybie" button; whoever clicks it first plays (as
  Sanczo's memory game; the others are told somebody was faster).  While nobody has clicked, the channel
  stays FREE (``OPEN_SIGN_UP_EVENTS``); it is held for the opening and for the questions
  (``events._channel_held``).  Nobody within the time: the scribe copes alone.
* **The word**: one question drawn from the bank (the recently asked ones are avoided).  One message with
  a button per answer (the right one and one or two wrong, shuffled), addressed to the helper by name; only
  he may click (anybody else is told privately whose word it is), ONE
  click - it ends the question.  The
  time is short (``Kind.seconds``) and judged by Discord's stamps: the question's message against the
  click (+ ``challenge.TOLERANCE``; a slow send of the question adds to it, as in every fight).  Then the
  message shows the right answer (green), his wrong pick (red) and his time.  A question spoiled by
  Discord's lag does not count and another one is asked (at most ``challenge.MAX_CONSECUTIVE_DISRUPTIONS``
  in a row).  While a question runs, a fight is marked as on (``challenge.round_running``).
* **The end**: the right answer earns loot (table 2 at :data:`RARE_FROM` of ``randint(0, 100)``, as
  Sanczo's memory game; otherwise table 1).  The last message carries "Wróć do Panelu gry".

The banks are ``config/wordQuiz/spelling.json`` (``{"items": [{"correct", "wrong": [...], "context"?}]}``,
``context`` a short sentence with ``___`` where the word goes) and ``config/wordQuiz/meanings.json``
(``{"items": [{"word", "correct", "wrong": [...]}]}``).  They are read when they change; a broken item
is left out (logged); a bank with fewer than :data:`QUESTIONS` usable items is not drawn
(:func:`available`).
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge, io, timing, ui
from ..settings import CONFIG_DIR
from . import daily, events

if TYPE_CHECKING:  # pragma: no cover
    from ..core.scene import Scene

log = logging.getLogger(__name__)

QUIZ_DIR = CONFIG_DIR / "wordQuiz"

# -- rules ---------------------------------------------------------------------------------------

#: Questions a bank must have to be drawn at all (``available``; the quiz itself asks one).
QUESTIONS = 8
#: The right answer's loot is table 2 when ``randint(0, 100)`` reaches this (as Sanczo's), else table 1.
RARE_FROM = 50
#: How long the scribe waits for a helper (seconds): (production, debug mode) - as Sanczo does.
VOLUNTEER_WAIT = events.VOLUNTEER_WAIT
#: After the time is up a click is still awaited this long: its delivery may be late, and a click - unlike a
#: typed answer - cannot be found in the channel's history afterwards (review 2026-12-02; as the Żniwiarz).
GRACE = challenge.MAX_GRACE
#: The loot boost is drawn from 0 .. this (percent), like the memory game's.
MAX_BOOST = 25
#: At most this many recently asked questions are avoided in the next quizzes.
RECENT = 120
#: The longest answer a button can show (Discord's limit).
LABEL_MAX = 80

# -- texts ---------------------------------------------------------------------------------------

HELP_LABEL = "Pomóż skrybie"
MSG_HELPER = "{emoji} Skrybie pomaga {mention}."
MSG_NOBODY = "*Nikt nie przyszedł... Skryba wzdycha i sam sięga po słownik.*"
MSG_START = "Skryba rozkłada pergamin przed {mention}. Za chwilę słowo..."
#: The line under a question once it is over, by the helper's answer (``Answer.outcome``).
OUTCOMES = {
    "hit": "✅ Dobrze! **{answer}** ({seconds} s)",
    "miss": "❌ Pudło - poprawnie: **{answer}**",
    "late": "⏱️ Za późno ({seconds} s) - poprawnie: **{answer}**",
    "none": "⏱️ Czas minął - poprawnie: **{answer}**",
}
MSG_DISRUPTED = "⚠️ Discord zalagował - to słowo się nie liczy, skryba pokaże inne."
MSG_DISRUPTED_LAST = "⚠️ Discord zalagował - to słowo się nie liczy."
#: The answer to anybody else who clicks the helper's question (``{player_id}``; only the clicker sees it).
MSG_NOT_YOURS = "To słowo zgaduje <@{player_id}> - poczekaj na następnego skrybę!"
MSG_INTERRUPTED = "Discord laguje tak, że skryba nie da rady - może następnym razem."
MSG_NO_LOOT = "*Skryba wzdycha, ale i tak dziękuje za pomoc.* Może następnym razem!"
MSG_LOOT = "*Skryba odetchnął z ulgą* - dziękuje za pomoc i wręcza nagrodę!"


@dataclass(frozen=True)
class Question:
    correct: str
    wrong: tuple[str, ...]
    #: The old word whose meaning is asked (MEANINGS); '' for a spelling.
    word: str = ""
    #: A sentence with ``___`` where the spelling goes ('' when the word stands alone).
    context: str = ""

    @property
    def key(self) -> str:
        return f"{self.word}|{self.correct}"


@dataclass(frozen=True)
class Kind:
    """One of the quizzes."""

    name: str
    file: str
    pictures: str
    title: str
    descr: str
    seconds: float
    emoji: str
    colour: int
    ask: str
    #: Question keys asked lately (see :data:`RECENT`).
    recent: collections.deque = field(default_factory=lambda: collections.deque(maxlen=RECENT), compare=False)

    @property
    def path(self) -> Path:
        return QUIZ_DIR / self.file

    def question_text(self, question: Question, player: Any = None) -> str:
        """The question, addressed to ``player`` (his mention, never a ping - see :func:`ask`)."""
        mention = getattr(player, "mention", None) or "Pomocniku"
        text = self.ask.format(word=question.word, seconds=f"{timing.timeout(self.seconds):g}", mention=mention)
        if question.context:
            text += f"\n*{question.context}*"
        return text


SPELLING = Kind(
    name="spelling", file="spelling.json", pictures="spelling", seconds=5.0, emoji="<a:AlterPisarz:1587508068827271209>", colour=0xB5651D,
    title="<a:AlterPisarz:1587508068827271209> Skryba myli rz z ż! <a:AlterPisarz:1587508068827271209>",
    descr=("Młody skryba przepisuje kronikę Wordianu, ale w pośpiechu pomylił herbatę z atramentem... "
           "a teraz myli mu się też pisownia!\n\n"
           "Pomóż mu: pokaże Ci **jedno słowo** w kilku wersjach - kliknij poprawną pisownię. "
           "Masz tylko **{seconds} s**, więc nie ma czasu na zaglądanie do słownika. "
           "Liczy się pierwsze kliknięcie.\n\n"
           "Pomóc może jedna osoba - kto pierwszy kliknie. Za dobrą odpowiedź jest nagroda."),
    ask="<a:AlterPisarz:1587508068827271209> {mention}, **jak to się pisze?** (⏱️ {seconds} s)",
)
MEANINGS = Kind(
    name="meanings", file="meanings.json", pictures="meanings", seconds=7.0, emoji="📖", colour=0x6B4F2A,
    title="<a:AlterPisarz:1587508068827271209> Skryba nie rozumie starej księgi! 📖",
    descr=("W starej księdze skryba trafił na słowa, których od dawna nikt nie używa, i drapie się po głowie.\n\n"
           "Pomóż mu: pokaże Ci **jedno słowo** - kliknij, co ono znaczy. "
           "Masz tylko **{seconds} s**. Liczy się pierwsze kliknięcie.\n\n"
           "Pomóc może jedna osoba - kto pierwszy kliknie. Za dobrą odpowiedź jest nagroda."),
    ask="📖 {mention}, **co znaczy słowo {word}?** (⏱️ {seconds} s)",
)
KINDS = (SPELLING, MEANINGS)

# -- the banks -----------------------------------------------------------------------------------

#: path -> (mtime, questions) of the last read.
_cache: dict[Path, tuple[float, list[Question]]] = {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_item(item: Any, *, meaning: bool) -> Question | None:
    """One item of a bank as a :class:`Question`; None when it cannot be asked."""
    if not isinstance(item, dict):
        return None
    correct = _text(item.get("correct"))
    wrong = item.get("wrong")
    if not correct or not isinstance(wrong, list) or not 1 <= len(wrong) <= 4:
        return None
    wrong_texts = tuple(_text(option) for option in wrong)
    options = (correct, *wrong_texts)
    # (Exact: "poniedziałek" and "Poniedziałek" are two answers of a capital-letter question.)
    if not all(options) or len(set(options)) != len(options):
        return None
    if any(len(option) > LABEL_MAX for option in options):
        return None
    word = _text(item.get("word"))
    if meaning and not word:
        return None
    context = _text(item.get("context"))
    if context and "___" not in context:
        return None
    return Question(correct, wrong_texts, word if meaning else "", "" if meaning else context)


def load(kind: Kind) -> list[Question]:
    """The usable questions of ``kind``'s bank (read again when the file changes).  Never raises."""
    path = kind.path
    try:
        mtime = path.stat().st_mtime
    except OSError:
        log.warning("Word quiz bank %s is missing.", path)
        return []
    cached = _cache.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    questions: list[Question] = []
    try:
        items = json.loads(path.read_text(encoding="utf-8")).get("items", [])
        seen: set[str] = set()
        for number, item in enumerate(items, start=1):
            question = parse_item(item, meaning=kind is MEANINGS)
            if question is None or question.key in seen:
                log.warning("Word quiz %s: item %d left out (%r).", kind.name, number, item)
                continue
            seen.add(question.key)
            questions.append(question)
    except Exception:  # noqa: BLE001 - a broken bank is not drawn, nothing else
        log.exception("Word quiz bank %s could not be read.", path)
        questions = []
    _cache[path] = (mtime, questions)
    return questions


def available(kind: Kind) -> bool:
    """True when ``kind``'s bank has enough questions for a quiz."""
    return len(load(kind)) >= QUESTIONS


def draw(kind: Kind, count: int = QUESTIONS, *, exclude: frozenset[str] = frozenset()) -> list[Question]:
    """``count`` different questions, the recently asked ones avoided while there are others, those of
    ``exclude`` (keys asked in this quiz already) never."""
    bank = [question for question in load(kind) if question.key not in exclude]
    fresh = [question for question in bank if question.key not in kind.recent]
    pool = fresh if len(fresh) >= count else bank
    chosen = random.sample(pool, min(count, len(pool)))
    kind.recent.extend(question.key for question in chosen)
    return chosen


# -- playing -------------------------------------------------------------------------------------

@dataclass
class Answer:
    """How the player answered one question."""

    #: "hit" (right, in time), "miss" (wrong), "late" (right but after the time), "none" (no click).
    outcome: str
    #: His reaction time (seconds, Discord's clock); 0 without a click.
    seconds: float = 0.0
    #: The key of the button he clicked ('' without a click).
    key: str = ""

    @property
    def right(self) -> bool:
        return self.outcome == "hit"


async def spawn_quiz(scene: "Scene", kind: Kind, *, clear: bool = False) -> None:
    """The quiz: the scribe waits for ONE helper (channel free), then - held - the questions and the loot."""
    bot = scene.bot
    log.info("Word quiz %s spawn.", kind.name)
    descr = kind.descr.format(seconds=f"{timing.timeout(kind.seconds):g}")
    embed = events._embed(kind.title, descr, kind.colour)
    seconds = events._wait(bot, VOLUNTEER_WAIT)
    busy = f"event:{kind.name.upper()}"
    async with ui.ClickView([ui.Choice("join", HELP_LABEL, emoji=kind.emoji,
                                       style=discord.ButtonStyle.primary)]) as view:
        async with events._channel_held(scene, busy):
            if clear:
                await io.clear_channel(scene.channel)
            await events._send_image(scene, kind.pictures, "0.png")
            await view.send(scene.channel, embed=events._with_line(embed, events._until(seconds)))
        player = await events._volunteer(scene, view, seconds)
        await view.close(embed=embed if player is None
                         else events._with_line(embed, MSG_HELPER.format(emoji=kind.emoji, mention=player.mention)))
        await events._answer_late_clicks(view, events.MSG_TOO_LATE, chosen=player)
    async with events._channel_held(scene, busy):
        await play(scene, kind, player)


async def play(scene: "Scene", kind: Kind, player: Any) -> None:
    """The word for ``player`` (None: nobody came; the channel is held by the caller)."""
    if player is None:
        await scene.send(MSG_NOBODY, **events._closing(scene))
        return
    await scene.send(MSG_START.format(mention=player.mention), allowed_mentions=discord.AllowedMentions.none())
    await timing.pause(3)
    await challenge.countdown(scene.channel)
    # A word spoiled by Discord's lag does not count: another one, at most this many in a row.  Drawn one by one:
    # only a word really shown counts as recently asked (review 2026-12-02).
    used: set[str] = set()
    for attempt in range(1, challenge.MAX_CONSECUTIVE_DISRUPTIONS + 1):
        drawn = draw(kind, 1, exclude=frozenset(used))
        if not drawn:
            break
        used.add(drawn[0].key)
        answer = await ask(scene, kind, drawn[0], player, last=attempt == challenge.MAX_CONSECUTIVE_DISRUPTIONS)
        if answer is not None:
            challenge.fight_over(scene.channel)  # (the drop's buttons work at once - challenge.fight_over)
            await _finish(scene, player, answer)
            return
    challenge.fight_over(scene.channel)
    await scene.send(MSG_INTERRUPTED, **events._closing(scene))


async def ask(scene: "Scene", kind: Kind, question: Question, player: Any, *, last: bool = False) -> Answer | None:
    """Ask one question; how ``player`` answered, or None when Discord's lag spoiled it (``last``: no other word
    comes after a spoiled one - the line does not promise it)."""
    bot = scene.bot
    options = [question.correct, *question.wrong]
    random.shuffle(options)
    keys = {f"opt{index}": option for index, option in enumerate(options)}
    right_key = next(key for key, option in keys.items() if option == question.correct)
    # (auto_ack off: a click is queued AT ONCE and acknowledged by the flow without waiting for it - with
    # the acknowledgement first, a click of the last moment could miss the question; review 2026-12-02.)
    view = ui.ClickView([ui.Choice(key, option[:LABEL_MAX]) for key, option in keys.items()],
                        only=[player], auto_ack=False, not_yours=MSG_NOT_YOURS)
    acks: list[asyncio.Task] = []
    net = getattr(bot, "net", None)
    # (The question names its player - owner's report 2026-12-08: another player clicked the right answer at
    # once and took the silence for a broken button.  His mention pings nobody.)
    text = kind.question_text(question, player)
    answer = Answer("none")
    try:
        with challenge.round_running(scene.channel):
            started = time.monotonic()
            message = await view.send(scene.channel, text, allowed_mentions=discord.AllowedMentions.none())
            limit = timing.timeout(kind.seconds) + challenge.slow_send_bonus(time.monotonic() - started)
            deadline = time.monotonic() + limit + GRACE
            click = await view.next(deadline - time.monotonic())
            overshoot = time.monotonic() - deadline
        if click is not None:
            acks.append(asyncio.ensure_future(ui.ack(click.interaction)))
            stamp = getattr(click.interaction, "created_at", None)
            elapsed = max((stamp - message.created_at).total_seconds() if stamp is not None else 0.0, 0.0)
            in_time = elapsed <= limit + challenge.TOLERANCE
            outcome = "miss" if click.key != right_key else "hit" if in_time else "late"
            answer = Answer(outcome, elapsed, click.key)
        # (A second click, already on its way: acknowledged, never counted.)
        acks.extend(asyncio.ensure_future(ui.ack(late.interaction)) for late in view.pending())
        gateway = net is not None and net.disrupted_since(started)
        if click is None and (gateway or overshoot > challenge.STALL_LIMIT):
            log.warning("Word quiz question disrupted (%s).",
                        "the gateway connection dropped" if gateway else f"the event loop stalled {overshoot:.2f}s")
            await view.close(keep_buttons=True, content=f"{text}\n{MSG_DISRUPTED_LAST if last else MSG_DISRUPTED}")
            if gateway:
                await net.wait_connected(timeout=120)
            return None
        view.relabel(right_key, style=discord.ButtonStyle.success)
        if answer.outcome == "miss":
            view.relabel(answer.key, style=discord.ButtonStyle.danger)
        line = OUTCOMES[answer.outcome].format(answer=question.correct, seconds=f"{answer.seconds:.1f}")
        await view.close(keep_buttons=True, content=f"{text}\n{line}")
    finally:
        await view.close()
        if acks:
            await asyncio.gather(*acks, return_exceptions=True)
    return answer


async def _finish(scene: "Scene", player: Any, answer: Answer) -> None:
    """The right answer earns loot (table 2 at :data:`RARE_FROM`, as Sanczo's); otherwise the scribe sighs."""
    log.info("Word quiz over: %s answered %s.", player.id, answer.outcome)
    if not answer.right:
        await scene.send(MSG_NO_LOOT, **events._closing(scene))
        return
    await scene.send(MSG_LOOT)
    try:
        await daily.rand_loot(scene, events._chest_rarity(RARE_FROM), player, random.randint(0, MAX_BOOST),
                              panel=True)
    except Exception:  # noqa: BLE001 - reported; the closing line comes all the same
        log.exception("Word quiz: the loot of %s failed.", player.id)
        await scene.bot.log_to_owner(f"Quiz skryby: błąd przy łupie gracza <@{player.id}> - sprawdź log.")
        await scene.send(events.MSG_EVENT_OVER, **events._closing(scene))
