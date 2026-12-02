"""The scribe's quizzes: the right spelling, the meaning of an old word - click before you can look it up.

Owner's request of 2026-12-02:

* "trzeba bardzo szybko wybrać poprawną pisownię słowa. Masz na przykład na pewno osobno pisane, na
  pewno razem pisane, naprawdę razem, naprawdę osobno, jakieś błędy ortograficzne i tak dalej. [...]
  Jedna z 2 lub z 3 możliwości [...] na wybór jest na tyle mało czasu, że ktoś nie jest w stanie
  sprawdzić tego w internecie" - :data:`SPELLING`, the picture of the scribe with "rz" and "ż";
* "baza słów. Chciałbym, żeby to była duża baza słów i trzeba wybrać poprawne znaczenie słowa [...]
  polskie, dość wyjątkowe słowa, których znaczenie nie jest takie oczywiste i proponuj kilka opcji do
  wyboru, na przykład 3" - :data:`MEANINGS`, the picture of the scribe puzzling over his book.

Both play the same way - for ONE player (owner, 2026-12-02, after the screenshots: "Chciałbym, żeby
wydarzenia z skryby były tylko dla jednego gracza"):

* **The helper**: the scribe's panel has a "Pomóż skrybie" button; whoever clicks it first plays (as
  Sanczo's memory game; the others are told somebody was faster).  While nobody has clicked, the channel
  stays FREE (``OPEN_SIGN_UP_EVENTS``); it is held for the opening and for the questions
  (``events._channel_held``).  Nobody within the time: the scribe copes alone.
* **The questions**: :data:`QUESTIONS` of them, drawn from the bank (no question twice in one quiz, and
  the recently asked ones are avoided).  One message per question with a button per answer (the right
  one and one or two wrong, shuffled); only the helper may click, ONE click - it ends the question.  The
  time is short (``Kind.seconds``) and judged by Discord's stamps: the question's message against the
  click (+ ``challenge.TOLERANCE``; a slow send of the question adds to it, as in every fight).  Then the
  message shows the right answer (green), his wrong pick (red) and his time.  A question spoiled by
  Discord's lag does not count and another one is asked (at most ``challenge.MAX_CONSECUTIVE_DISRUPTIONS``
  in a row).  While a question runs, a fight is marked as on (``challenge.round_running``).
* **The end**: his score; with at least :data:`LOOT_FROM` points loot - table 2 for a perfect score,
  table 1 otherwise.  The last message carries "Wróć do Panelu gry".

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
import math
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

QUESTIONS = 8
#: Points from which a player gets loot (table 2 for all of them right).
LOOT_FROM = 5
#: How long the scribe waits for a helper (seconds): (production, debug mode) - as Sanczo does.
VOLUNTEER_WAIT = events.VOLUNTEER_WAIT
#: After the time is up a click is still awaited this long: its delivery may be late, and a click - unlike a
#: typed answer - cannot be found in the channel's history afterwards (review 2026-12-02; as the Żniwiarz).
GRACE = challenge.MAX_GRACE
BETWEEN_QUESTIONS = 3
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
MSG_START = "Skryba rozkłada pergaminy przed {mention}. Za chwilę pierwsze słowo..."
#: The line under a question once it is over, by the helper's answer (``Answer.outcome``).
OUTCOMES = {
    "hit": "✅ Dobrze! **{answer}** ({seconds} s)",
    "miss": "❌ Pudło - poprawnie: **{answer}**",
    "late": "⏱️ Za późno ({seconds} s) - poprawnie: **{answer}**",
    "none": "⏱️ Czas minął - poprawnie: **{answer}**",
}
MSG_DISRUPTED = "⚠️ Discord zalagował - to słowo się nie liczy, skryba pokaże inne."
MSG_INTERRUPTED = "Discord laguje tak, że nie da się dokończyć - liczą się dotychczasowe punkty."
RESULT_TITLE = "📜 Wynik"
MSG_SCORE = "{mention}: **{points}/{total}**"
MSG_NO_LOOT = "Za mało punktów - nagroda jest od {need}. Skryba i tak dziękuje za pomoc. Może następnym razem!"
MSG_LOOT = "Skryba dziękuje za pomoc i wręcza nagrodę!"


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

    def question_text(self, question: Question, number: int) -> str:
        text = self.ask.format(number=number, total=QUESTIONS, word=question.word,
                               seconds=f"{timing.timeout(self.seconds):g}")
        if question.context:
            text += f"\n*{question.context}*"
        return text


SPELLING = Kind(
    name="spelling", file="spelling.json", pictures="spelling", seconds=5.0, emoji="✍️", colour=0xB5651D,
    title="✍️ Skryba myli rz z ż! ✍️",
    descr=("Młody skryba przepisuje kronikę Wordianu, ale w pośpiechu pomylił herbatę z atramentem... "
           "a teraz myli mu się też pisownia!\n\n"
           f"Pomóż mu: pokaże Ci kolejno **{QUESTIONS} słów** w kilku wersjach - kliknij poprawną pisownię. "
           "Na każde słowo jest tylko **{seconds} s**, więc nie ma czasu na zaglądanie do słownika. "
           "Liczy się pierwsze kliknięcie.\n\n"
           f"Pomóc może jedna osoba - kto pierwszy kliknie. Za co najmniej **{LOOT_FROM}** punktów jest nagroda."),
    ask="✍️ **Słowo {number}/{total}** - jak to się pisze? (⏱️ {seconds} s)",
)
MEANINGS = Kind(
    name="meanings", file="meanings.json", pictures="meanings", seconds=7.0, emoji="📖", colour=0x6B4F2A,
    title="📖 Skryba nie rozumie starej księgi! 📖",
    descr=("W starej księdze skryba trafił na słowa, których od dawna nikt nie używa, i drapie się po głowie.\n\n"
           f"Pomóż mu: pokaże Ci kolejno **{QUESTIONS} słów** - kliknij, co znaczy każde z nich. "
           "Na każde słowo jest tylko **{seconds} s**. Liczy się pierwsze kliknięcie.\n\n"
           f"Pomóc może jedna osoba - kto pierwszy kliknie. Za co najmniej **{LOOT_FROM}** punktów jest nagroda."),
    ask="📖 **Słowo {number}/{total}** - co znaczy **{word}**? (⏱️ {seconds} s)",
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
    """The questions for ``player`` (None: nobody came; the channel is held by the caller)."""
    if player is None:
        await scene.send(MSG_NOBODY, **events._closing(scene))
        return
    await scene.send(MSG_START.format(mention=player.mention), allowed_mentions=discord.AllowedMentions.none())
    await timing.pause(4)
    await challenge.countdown(scene.channel)
    questions = draw(kind, QUESTIONS + challenge.MAX_CONSECUTIVE_DISRUPTIONS)
    used = {question.key for question in questions}
    asked = points = 0
    disrupted = 0
    interrupted = False
    while asked < QUESTIONS:
        if not questions:
            # (Spoiled questions used the drawn ones up: more, never one of this quiz again - review 2026-12-02.)
            questions = draw(kind, QUESTIONS - asked, exclude=frozenset(used))
            used.update(question.key for question in questions)
            if not questions:
                interrupted = True
                break
        question = questions.pop(0)
        answer = await ask(scene, kind, question, asked + 1, player)
        if answer is None:
            disrupted += 1
            if disrupted >= challenge.MAX_CONSECUTIVE_DISRUPTIONS:
                interrupted = True
                break
            continue
        disrupted = 0
        asked += 1
        points += answer.right
        if asked < QUESTIONS:
            await timing.pause(BETWEEN_QUESTIONS)
    if interrupted:
        await scene.send(MSG_INTERRUPTED)
    await _finish(scene, player, points, total=asked)


async def ask(scene: "Scene", kind: Kind, question: Question, number: int, player: Any) -> Answer | None:
    """Ask one question; how ``player`` answered, or None when Discord's lag spoiled it."""
    bot = scene.bot
    options = [question.correct, *question.wrong]
    random.shuffle(options)
    keys = {f"opt{index}": option for index, option in enumerate(options)}
    right_key = next(key for key, option in keys.items() if option == question.correct)
    # (auto_ack off: a click is queued AT ONCE and acknowledged by the flow without waiting for it - with
    # the acknowledgement first, a click of the last moment could miss the question; review 2026-12-02.)
    view = ui.ClickView([ui.Choice(key, option[:LABEL_MAX]) for key, option in keys.items()],
                        only=[player], auto_ack=False)
    acks: list[asyncio.Task] = []
    net = getattr(bot, "net", None)
    text = kind.question_text(question, number)
    answer = Answer("none")
    try:
        with challenge.round_running(scene.channel):
            started = time.monotonic()
            message = await view.send(scene.channel, text)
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
            await view.close(keep_buttons=True, content=f"{text}\n{MSG_DISRUPTED}")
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


def loot_needs(total: int) -> int:
    """Points for loot when ``total`` questions were asked: :data:`LOOT_FROM` of :data:`QUESTIONS`, in proportion
    when Discord's lag ended the quiz sooner (at least 1)."""
    return max(1, math.ceil(LOOT_FROM * total / QUESTIONS))


async def _finish(scene: "Scene", player: Any, points: int, *, total: int = QUESTIONS) -> None:
    """The result and - with enough points (:func:`loot_needs` of the ``total`` asked) - the loot."""
    need = loot_needs(total)
    won = total > 0 and points >= need
    lines = [MSG_SCORE.format(mention=player.mention, points=points, total=total), "",
             MSG_LOOT if won else MSG_NO_LOOT.format(need=need)]
    embed = discord.Embed(title=RESULT_TITLE, description="\n".join(lines), color=0xfcba03)
    await scene.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(),
                     **({} if won else events._closing(scene)))
    log.info("Word quiz over: %s scored %d/%d.", player.id, points, total)
    if not won:
        return
    try:
        await daily.rand_loot(scene, 2 if points >= total else 1, player, random.randint(0, MAX_BOOST), panel=True)
    except Exception:  # noqa: BLE001 - reported; the closing line comes all the same
        log.exception("Word quiz: the loot of %s failed.", player.id)
        await scene.bot.log_to_owner(f"Quiz skryby: błąd przy łupie gracza <@{player.id}> - sprawdź log.")
        await scene.send(events.MSG_EVENT_OVER, **events._closing(scene))
