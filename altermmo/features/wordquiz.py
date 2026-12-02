"""The scribe's quizzes: the right spelling, the meaning of an old word - click before you can look it up.

Owner's request of 2026-12-02:

* "trzeba bardzo szybko wybrać poprawną pisownię słowa. Masz na przykład na pewno osobno pisane, na
  pewno razem pisane, naprawdę razem, naprawdę osobno, jakieś błędy ortograficzne i tak dalej. [...]
  Jedna z 2 lub z 3 możliwości [...] na wybór jest na tyle mało czasu, że ktoś nie jest w stanie
  sprawdzić tego w internecie" - :data:`SPELLING`, the picture of the scribe with "rz" and "ż";
* "baza słów. Chciałbym, żeby to była duża baza słów i trzeba wybrać poprawne znaczenie słowa [...]
  polskie, dość wyjątkowe słowa, których znaczenie nie jest takie oczywiste i proponuj kilka opcji do
  wyboru, na przykład 3" - :data:`MEANINGS`, the picture of the scribe puzzling over his book.

Both play the same way:

* **Sign-up** ("Dołącz", ``events._SignUp``): the channel stays FREE meanwhile (``OPEN_SIGN_UP_EVENTS``),
  it is held for the opening and for the questions (``events._channel_held``).  Nobody: the scribe
  copes alone.
* **The questions**: :data:`QUESTIONS` of them, drawn from the bank (no question twice in one quiz, and
  the recently asked ones are avoided).  One message per question with a button per answer (the right
  one and one or two wrong, shuffled); only who signed up may click, ONE click each - a second is
  ignored.  The time is short (``Kind.seconds``) and judged by Discord's stamps: the question's
  message against the click (+ ``challenge.TOLERANCE``; a slow send of the question adds to it, as in
  every fight).  The question ends when everybody has clicked or the time is up; its message then
  shows the right answer (a green button) and who got it.  A question spoiled by Discord's lag does
  not count and another one is asked (at most ``challenge.MAX_CONSECUTIVE_DISRUPTIONS`` in a row).
  While a question runs, a fight is marked as on (``challenge.round_running``: no notices on the channel).
* **The end**: the ranking (points, then the time of the right answers); everybody with at least
  :data:`LOOT_FROM` points gets loot - table 2 for a perfect score, table 1 otherwise.  The last
  message carries "Wróć do Panelu gry".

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
#: Sign-up (seconds): (production, debug mode).
SIGN_UP = (180, 10)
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

MSG_NOBODY = "*Nikt nie przyszedł... Skryba wzdycha i sam sięga po słownik.*"
MSG_START = "Skryba rozkłada pergaminy. Do zabawy stają: {names}! Za chwilę pierwsze słowo..."
MSG_RIGHT = "✅ Poprawnie: **{answer}**"
MSG_GOT_IT = "Trafili: {names}"
MSG_NOBODY_GOT_IT = "Nikt nie trafił!"
MSG_DISRUPTED = "⚠️ Discord zalagował - to słowo się nie liczy, skryba pokaże inne."
MSG_INTERRUPTED = "Discord laguje tak, że nie da się dokończyć - liczą się dotychczasowe punkty."
RANKING_TITLE = "📜 Wyniki"
RANKING_LINE = "{place}. {mention} - **{points}/{total}**"
MSG_NO_LOOT = "Nikt nie zdobył co najmniej {need} punktów - skryba nie ma czym nagrodzić. Może następnym razem!"
MSG_LOOT = "Nagrodę od skryby dostają wszyscy, którzy zdobyli co najmniej **{need}** punktów."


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
           f"Pomóż mu: pokaże Wam kolejno **{QUESTIONS} słów** w kilku wersjach - kliknij poprawną pisownię. "
           "Na każde słowo jest tylko **{seconds} s**, więc nie ma czasu na zaglądanie do słownika. "
           "Liczy się pierwsze kliknięcie.\n\n"
           f"Kto zdobędzie co najmniej **{LOOT_FROM}** punktów, dostanie nagrodę."),
    ask="✍️ **Słowo {number}/{total}** - jak to się pisze? (⏱️ {seconds} s)",
)
MEANINGS = Kind(
    name="meanings", file="meanings.json", pictures="meanings", seconds=7.0, emoji="📖", colour=0x6B4F2A,
    title="📖 Skryba nie rozumie starej księgi! 📖",
    descr=("W starej księdze skryba trafił na słowa, których od dawna nikt nie używa, i drapie się po głowie.\n\n"
           f"Pomóż mu: pokaże Wam kolejno **{QUESTIONS} słów** - kliknij, co znaczy każde z nich. "
           "Na każde słowo jest tylko **{seconds} s**. Liczy się pierwsze kliknięcie.\n\n"
           f"Kto zdobędzie co najmniej **{LOOT_FROM}** punktów, dostanie nagrodę."),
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
class Score:
    member: Any
    points: int = 0
    #: The seconds of the right answers (the tie-break: quicker is better).
    seconds: float = 0.0


async def spawn_quiz(scene: "Scene", kind: Kind, *, clear: bool = False) -> None:
    """The quiz: the sign-up (channel free), then - held - the questions and the loot."""
    bot = scene.bot
    log.info("Word quiz %s spawn.", kind.name)
    descr = kind.descr.format(seconds=f"{timing.timeout(kind.seconds):g}")
    async with events._SignUp(scene, events._embed(kind.title, descr, kind.colour), emoji=kind.emoji) as sign_up:
        async with events._channel_held(scene, f"event:{kind.name.upper()}"):
            if clear:
                await io.clear_channel(scene.channel)
            await events._send_image(scene, kind.pictures, "0.png")
            await sign_up.open(events._wait(bot, SIGN_UP))
        users = await sign_up.collect()
        if await sign_up.deleted():
            log.info("Word quiz %s interrupted: its message was deleted.", kind.name)
            return
    async with events._channel_held(scene, f"event:{kind.name.upper()}"):
        await play(scene, kind, users)


async def play(scene: "Scene", kind: Kind, users: list[Any]) -> None:
    """The questions for ``users`` (the channel is held by the caller)."""
    if not users:
        await scene.send(MSG_NOBODY, **events._closing(scene))
        return
    scores = {int(user.id): Score(user) for user in users}
    await scene.send(MSG_START.format(names=", ".join(user.mention for user in users)),
                     allowed_mentions=discord.AllowedMentions.none())
    await timing.pause(4)
    await challenge.countdown(scene.channel)
    questions = draw(kind, QUESTIONS + challenge.MAX_CONSECUTIVE_DISRUPTIONS)
    used = {question.key for question in questions}
    asked = 0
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
        right = await ask(scene, kind, question, asked + 1, users)
        if right is None:
            disrupted += 1
            if disrupted >= challenge.MAX_CONSECUTIVE_DISRUPTIONS:
                interrupted = True
                break
            continue
        disrupted = 0
        asked += 1
        for player_id, seconds in right.items():
            scores[player_id].points += 1
            scores[player_id].seconds += seconds
        if asked < QUESTIONS:
            await timing.pause(BETWEEN_QUESTIONS)
    if interrupted:
        await scene.send(MSG_INTERRUPTED)
    await _finish(scene, list(scores.values()), total=asked)


async def ask(scene: "Scene", kind: Kind, question: Question, number: int,
              players: list[Any]) -> dict[int, float] | None:
    """Ask one question; who answered right (player id -> seconds), or None when Discord's lag spoiled it."""
    bot = scene.bot
    options = [question.correct, *question.wrong]
    random.shuffle(options)
    keys = {f"opt{index}": option for index, option in enumerate(options)}
    right_key = next(key for key, option in keys.items() if option == question.correct)
    clicked: set[int] = set()

    async def allow(interaction: Any, key: str) -> str | None:
        # Synchronous check-and-add: one answer per player, a second click is ignored.
        if interaction.user.id in clicked:
            return ui.DROP
        clicked.add(interaction.user.id)
        return None

    # (auto_ack off: a click is queued AT ONCE and acknowledged by the flow without waiting for it - with
    # the acknowledgement first, a click of the last moment could miss the question; review 2026-12-02.)
    view = ui.ClickView([ui.Choice(key, option[:LABEL_MAX]) for key, option in keys.items()],
                        only=players, allow=allow, auto_ack=False)
    acks: list[asyncio.Task] = []
    player_ids = {int(player.id) for player in players}
    right: dict[int, float] = {}
    answered: set[int] = set()
    net = getattr(bot, "net", None)
    text = kind.question_text(question, number)
    try:
        with challenge.round_running(scene.channel):
            started = time.monotonic()
            message = await view.send(scene.channel, text)
            limit = timing.timeout(kind.seconds) + challenge.slow_send_bonus(time.monotonic() - started)
            deadline = time.monotonic() + limit + GRACE
            while answered != player_ids:
                click = await view.next(deadline - time.monotonic())
                if click is None:
                    break
                acks.append(asyncio.ensure_future(ui.ack(click.interaction)))
                player_id = int(click.member.id)
                if player_id in answered:
                    continue
                answered.add(player_id)
                stamp = getattr(click.interaction, "created_at", None)
                elapsed = (stamp - message.created_at).total_seconds() if stamp is not None else 0.0
                if click.key == right_key and elapsed <= limit + challenge.TOLERANCE:
                    right[player_id] = max(elapsed, 0.0)
            overshoot = time.monotonic() - deadline
        acks.extend(asyncio.ensure_future(ui.ack(late.interaction)) for late in view.pending())
        gateway = net is not None and net.disrupted_since(started)
        if answered != player_ids and (gateway or overshoot > challenge.STALL_LIMIT):
            log.warning("Word quiz question disrupted (%s).",
                        "the gateway connection dropped" if gateway else f"the event loop stalled {overshoot:.2f}s")
            await view.close(keep_buttons=True, content=f"{text}\n{MSG_DISRUPTED}")
            if gateway:
                await net.wait_connected(timeout=120)
            return None
        view.relabel(right_key, style=discord.ButtonStyle.success)
        names = [f"{scene_member.mention} ({right[int(scene_member.id)]:.1f} s)"
                 for scene_member in players if int(scene_member.id) in right]
        outcome = MSG_GOT_IT.format(names=", ".join(names)) if names else MSG_NOBODY_GOT_IT
        await view.close(keep_buttons=True,
                         content=f"{text}\n{MSG_RIGHT.format(answer=question.correct)} - {outcome}",
                         allowed_mentions=discord.AllowedMentions.none())
    finally:
        await view.close()
        if acks:
            await asyncio.gather(*acks, return_exceptions=True)
    return right


def loot_needs(total: int) -> int:
    """Points for loot when ``total`` questions were asked: :data:`LOOT_FROM` of :data:`QUESTIONS`, in proportion
    when Discord's lag ended the quiz sooner (at least 1)."""
    return max(1, math.ceil(LOOT_FROM * total / QUESTIONS))


async def _finish(scene: "Scene", scores: list[Score], *, total: int = QUESTIONS) -> None:
    """The ranking and the loot of everybody with enough points (:func:`loot_needs` of the ``total`` asked)."""
    need = loot_needs(total)
    ranked = sorted(scores, key=lambda score: (-score.points, score.seconds))
    lines = [RANKING_LINE.format(place=place, mention=score.member.mention, points=score.points, total=total)
             for place, score in enumerate(ranked, start=1)]
    winners = [score for score in ranked if total > 0 and score.points >= need]
    lines.append("")
    lines.append(MSG_LOOT.format(need=need) if winners else MSG_NO_LOOT.format(need=need))
    embed = discord.Embed(title=RANKING_TITLE, description="\n".join(lines), color=0xfcba03)
    await scene.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(),
                     **({} if winners else events._closing(scene)))
    log.info("Word quiz over: %s.", [(score.member.id, score.points) for score in ranked])
    for number, score in enumerate(winners, start=1):
        last = number == len(winners)
        try:
            await daily.rand_loot(scene, 2 if score.points >= total else 1, score.member,
                                  random.randint(0, MAX_BOOST), panel=last)
        except Exception:  # noqa: BLE001 - one failed drop must not take the others' loot
            log.exception("Word quiz: the loot of %s failed.", score.member.id)
            await scene.bot.log_to_owner(f"Quiz skryby: błąd przy łupie gracza <@{score.member.id}> - sprawdź log.")
            if last:  # (the drop that was to close the event: the closing line comes all the same)
                await scene.send(events.MSG_EVENT_OVER, **events._closing(scene))
