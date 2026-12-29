"""The deities a Cząstka Boga calls (``!czastka``) and the first of them: the Kronikarz Wszechświata.

Owner's request (2026-12-01): "Aktywacja Cząstki Boga przyzywa jedno z kilku
potężnych bóstw.  Pierwszym jest Kronikarz Wszechświata: walka z nim polega na
wpisywaniu CAŁYCH ZDAŃ, najlepiej cytatów wielkich filozofów, z odpowiednio
dłuższym czasem.  [...] Bóstwa mają 25% szansy na mitycznego towarzysza (NIE
Void): Pani martwych wód."  And: a command to test the fight on a private
channel.

* **The registry** is ``config/deities.json`` (read live, the owner may edit
  it): id, name, the kind of fight (only ``"sentences"`` exists), the words of
  its embed.  Its picture is ``assets/boss/deities/<id>.gif`` (or ``.png`` /
  ``.webp``) - it comes later; without it the deity is shown without a
  picture.  The Kronikarz's sentences are ``config/deityQuotes.json`` (well
  known, correctly attributed quotes in Polish).
* **Calling one** (:func:`use_particle`, ``!czastka``) follows the Martwa
  Gałązka (``features/branch.py``): counted, refused while it could not come
  (something on the channel, a boss there or coming, an open event, spawning
  off), asked, checked again, taken atomically (never retried: an unknown
  outcome pings the owner), then the deity - drawn from the registry - comes
  through ``BossCycle.summon(origin="deity")``; the Cząstka goes back when
  it did not come.  On the channel the deity lives by the scroll boss's rules
  (``features/boss_cycle.py``): anybody may claim it (the single lobby), half
  an hour, then it leaves and the Cząstka is lost.
* **The fight** (:func:`fight`), modelled on ``boss.single_fight``: one
  fighter, :data:`HP` sentences (fewer with the pet's LOWHP, at least
  :data:`MIN_HP`), the pet's crit / protection / attack, the Nieuchwytny pył
  and the wine as in a boss fight, and the Martwe wody of Pani martwych wód
  (``petpowers.dead_waters_extra`` per asked sentence).  The Wymiar Pustki
  does not come here.  Each round shows a quote (no repeats within a fight)
  with an invisible character inside every word: a copy-paste carries them
  along, and an answer holding any of them is wrong
  (``challenge.matches_sentence``).  Case, Polish letters, punctuation and
  spaces do not matter; every word does.  The time grows with the sentence
  (:func:`sentence_limit`).  Nothing is posted into the fight: the rules go
  before the countdown, in an easy-to-read embed (owner, 2026-12-01).
* **Won**: like a mythic boss - its ranking points, the mythic loot table,
  and :data:`PET_CHANCE` % for the mythic egg of Pani martwych wód (an own
  roll, :func:`roll_pet`; ``tests/conftest.py`` switches it off).  No
  Fragment Boga, no mythic-slayer role, no boss kill counted.  **Lost**: the
  hunter falls (the dead-hunter role), and he is shown the sentence he
  should have written.  Either way the last message of the fight carries
  "Wróć do Panelu gry" (``shortcuts.with_panel``).
* **The owner's test** (:func:`test_fight`, ``!TestBoga``) runs the whole fight
  on a private channel with NO side effects: nothing is taken, given, banned
  or written, the boss cycle is not touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Sequence

import discord

from ..core import challenge, clock, fightlog, timing, ui
from ..core.challenge import Outcome
from ..core.scene import Scene
from ..core.state import BossInfo, EventType, OPEN_SIGN_UP_EVENTS
from ..settings import ASSETS_DIR, CONFIG_DIR
from . import (bond, boss, daily, database, feedback, fight_types, items, lossmsg, modifiers, petpowers, pets,
               shortcuts, shrineperks, wine)

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

# -- the registry ---------------------------------------------------------------------------------

CONFIG_FILE = CONFIG_DIR / "deities.json"
QUOTES_FILE = CONFIG_DIR / "deityQuotes.json"
#: Where a deity's picture is looked for (``<id>`` with one of :data:`PICTURE_SUFFIXES`).
PICTURES_DIR = ASSETS_DIR / "boss" / "deities"
PICTURE_SUFFIXES: tuple[str, ...] = (".gif", ".png", ".webp")
#: The kinds of fight a deity may have (``"fight"`` in the registry); a deity of another kind never comes.
FIGHT_SENTENCES = "sentences"
FIGHTS: tuple[str, ...] = (FIGHT_SENTENCES,)
#: The name of a deity the registry does not know (any more).
UNKNOWN_NAME = "Nieznane bóstwo"
#: The colour of a deity's embeds (the black and violet of the void between the stars).
COLOUR = 0x2B0A3D
#: The rarity a deity stands on the channel with (``BossInfo.rarity``): what a mythic boss would be.
DEITY_RARITY = 4


@dataclass(frozen=True)
class Deity:
    """One deity of ``config/deities.json``."""

    id: str
    name: str
    fight: str = FIGHT_SENTENCES
    description: str = ""


#: Who comes when the registry cannot be read in the middle of a fight that is already on.
KRONIKARZ = Deity("kronikarz", "Kronikarz Wszechświata")


@dataclass(frozen=True)
class Quote:
    """One sentence of the Kronikarz: the quote and its author."""

    text: str
    author: str


#: When ``config/deityQuotes.json`` cannot be read: the fight still has something to ask.
FALLBACK_QUOTES: tuple[Quote, ...] = (Quote("Wiem, że nic nie wiem.", "Sokrates"),
                                      Quote("Myślę, więc jestem.", "Kartezjusz"))

#: The deities' own generator (which deity comes, which sentence, the egg): the global ``random`` is left alone.
_rng = random.Random()


def deities() -> tuple[Deity, ...]:
    """Every deity of the registry with a fight that exists (read now; () when it cannot be read).  Never raises.

    The owner edits the file live: any shape that is not ``{"deities": [...]}``
    (``null``, a number, a broken entry) is logged and read as no deity, so
    a leaving deity or a fight never fails on it; a BOM is allowed.
    """
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        log.exception("The deities could not be read from %s.", CONFIG_FILE)
        return ()
    entries = raw.get("deities") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        log.warning("%s: \"deities\" is no list (%s) - no deity can come.", CONFIG_FILE, type(entries).__name__)
        return ()
    found: list[Deity] = []
    for entry in entries:
        try:
            deity = Deity(str(entry["id"]).strip().lower(), str(entry["name"]).strip(),
                          str(entry.get("fight") or FIGHT_SENTENCES), str(entry.get("description") or "").strip())
        except (KeyError, TypeError, AttributeError, IndexError, ValueError):
            log.warning("A deity of %s cannot be read: %r", CONFIG_FILE, entry)
            continue
        if deity.id and deity.name and deity.fight in FIGHTS:
            found.append(deity)
    return tuple(found)


def find(deity_id: Any) -> Deity | None:
    """The deity ``deity_id`` (case does not matter), or None."""
    wanted = str(deity_id or "").strip().lower()
    return next((deity for deity in deities() if deity.id == wanted), None) if wanted else None


def name_of(deity_id: Any) -> str:
    """The name of the deity ``deity_id`` (:data:`UNKNOWN_NAME` when the registry does not know it)."""
    deity = find(deity_id)
    return deity.name if deity is not None else UNKNOWN_NAME


def draw_deity() -> Deity | None:
    """Who answers a Cząstka Boga: one deity of the registry at random (None when it is empty)."""
    pool = deities()
    return _rng.choice(pool) if pool else None


def picture_of(deity_id: Any) -> Path | None:
    """The deity's picture file, or None (it comes later - the deity is then shown without one)."""
    stem = str(deity_id or "").strip().lower()
    if not stem or "/" in stem or "\\" in stem or "." in stem:
        return None
    for suffix in PICTURE_SUFFIXES:
        path = PICTURES_DIR / f"{stem}{suffix}"
        if path.is_file():
            return path
    return None


def quotes() -> tuple[Quote, ...]:
    """The Kronikarz's sentences (read now; :data:`FALLBACK_QUOTES` when none can be read).  Never raises."""
    try:
        raw = json.loads(QUOTES_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        log.exception("The Kronikarz's sentences could not be read from %s.", QUOTES_FILE)
        return FALLBACK_QUOTES
    found = []
    for entry in raw if isinstance(raw, list) else []:
        try:
            quote = Quote(" ".join(str(entry["text"]).split()), " ".join(str(entry["author"]).split()))
        except (KeyError, TypeError, IndexError, ValueError):
            continue
        if challenge.sentence_key(quote.text) and not challenge.has_invisible(quote.text) and quote.author:
            found.append(quote)
    return tuple(found) or FALLBACK_QUOTES


def draw_quote(pool: Sequence[Quote], used: set[Quote]) -> Quote:
    """A sentence of ``pool`` not in ``used`` (all used: they may come again); it is added to ``used``."""
    fresh = [quote for quote in pool if quote not in used]
    if not fresh:
        used.clear()
        fresh = list(pool)
    quote = _rng.choice(fresh)
    used.add(quote)
    return quote


# -- the Kronikarz's rounds -----------------------------------------------------------------------

#: The sentences to write (the deity's life), fewer by the pet's LOWHP (and the shrine's), never below MIN_HP.
HP = 6
MIN_HP = 3
#: The time of a sentence: BASE_TIME + PER_CHARACTER per character of the sentence (seconds), then the
#: usual percent sum of the shrine's time and the pet's slow (:func:`sentence_limit`).
BASE_TIME = 4.0
PER_CHARACTER = 0.3
#: The invisible character put inside every word of a shown sentence (U+2060 WORD JOINER): a copy-paste
#: carries it along, and an answer with it is wrong (``challenge.matches_sentence``).
INVISIBLE = "⁠"
#: Seconds to read the rules before the countdown.
RULES_PAUSE = 12
#: Percent chance of the mythic egg of Pani martwych wód after a won deity fight (owner, 2026-12-01).
PET_CHANCE = 25.0
#: The species of that egg.
PET_SPECIES = pets.PetType.NERETH
#: The journal's detail of the owner's test fight (after the deity's id).
TEST_MARK = " (test)"


def disguised(text: str) -> str:
    """``text`` with :data:`INVISIBLE` inside every word of two or more characters (after its first one)."""
    return " ".join(word[:1] + INVISIBLE + word[1:] if len(word) > 1 else word for word in str(text).split(" "))


def prompt_text(number: int, quote: Quote) -> str:
    """The prompt of a round: ``{n}. *„{the disguised sentence}”* - {author}``."""
    return f"{number}. *„{disguised(quote.text)}”* - {quote.author}"


def sentence_limit(text: str, percent: float = 100.0) -> float:
    """Seconds for ``text`` (its length without the invisible characters), at ``percent`` % of the base time."""
    length = len("".join(char for char in str(text) if not challenge.has_invisible(char)))
    return (BASE_TIME + PER_CHARACTER * length) * float(percent) / 100


def time_percent(mods: dict[str, Any], pet: dict[str, Any], extra: float = 0.0) -> float:
    """The percent sum of a sentence's time: the shrine's time, the pet's slow, the Martwe wody (``extra``)."""
    return (100 - float(mods.get("time_reduced_perc", 0) or 0) + float(mods.get("time_increased_perc", 0) or 0)
            + float(pet.get("SLOW_PERC", 0) or 0) + float(extra))


def roll_pet(chance_percent: float = PET_CHANCE) -> bool:
    """True with ``chance_percent`` % (tests replace this; ``tests/conftest.py`` makes it never hit)."""
    return chance_percent > 0 and _rng.random() * 100.0 < chance_percent


# -- a deity's fight is on (feedback.py keeps nothing of it) -----------------------------------------

#: channel id -> deity fights (and owner's tests) running there now.
_running: dict[int, int] = {}
#: channel id -> when the last one there ended (``time.monotonic``).
_ended: dict[int, float] = {}


@contextlib.contextmanager
def _answering(channel: Any) -> Iterator[None]:
    channel_id = int(getattr(channel, "id", channel))
    _running[channel_id] = _running.get(channel_id, 0) + 1
    try:
        yield
    finally:
        _running[channel_id] -= 1
        if _running[channel_id] <= 0:
            del _running[channel_id]
        _ended[channel_id] = time.monotonic()


def answering(channel: Any) -> bool:
    """True while a deity's fight is on ``channel`` (and :data:`challenge.FIGHT_LINGER` s after it).

    Its answers are whole sentences: ``features/feedback.py`` must not take
    them for the players' feedback.
    """
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return False
    channel_id = int(channel_id)
    if _running.get(channel_id, 0) > 0:
        return True
    ended = _ended.get(channel_id)
    return ended is not None and time.monotonic() - ended < challenge.FIGHT_LINGER


def reset() -> None:
    """Forget the fights on (tests)."""
    _running.clear()
    _ended.clear()


@dataclass(frozen=True)
class _Tracked(Scene):
    """The fight's scene that remembers what it sent: the last message gets "Wróć do Panelu gry"."""

    sent: list = field(default_factory=list, compare=False, repr=False)

    async def send(self, content: str | None = None, **kwargs: Any) -> discord.Message:
        message = await super().send(content, **kwargs)
        if message is not None:
            self.sent.append((message, kwargs.get("view")))
        return message


async def _with_panel(scene: _Tracked) -> None:
    """The last message the fight posted gets "Wróć do Panelu gry" (``shortcuts.with_panel``).  Never raises."""
    if not scene.sent or shortcuts.panel_button(scene.bot, scene.channel) is None:
        return
    message, view = scene.sent[-1]
    try:
        view = shortcuts.with_panel(scene.bot, scene.channel, view)
        if view is not None:
            await message.edit(view=view)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - only a shortcut
        log.exception("Deity: the panel link could not be put under the last message.")


# -- texts ----------------------------------------------------------------------------------------

def _mentions(member: Any) -> discord.AllowedMentions:
    return discord.AllowedMentions(everyone=False, roles=False, users=[member] if member is not None else False)


#: The rules, before the countdown (owner, 2026-12-01: easy to read - a flavour line, then one rule a line:
#: a "- " bullet, the whole rule bold, no emoji in front - the owner's evening corrections).
RULES_TITLE = "📜 {name} otwiera księgę"
RULES = ("*„Wszystko, co kiedykolwiek pomyślano, zapisałem. Udowodnij, że pamiętasz.”*\n\n"
         "- **Przepisz każde zdanie, które pokaże Kronikarz**\n"
         "- **Autora nie przepisuj - tylko samo zdanie**\n"
         "- **Wielkość liter nie ma znaczenia**\n"
         "- **Polskie znaki nie są wymagane (ą = a, ł = l)**\n"
         "- **Przecinki, kropki i cudzysłowy możesz pominąć**\n"
         "- **Każde słowo musi się zgadzać**\n"
         "- **Kopiuj-wklej nie działa - Kronikarz to wyczuje**\n"
         "- **Im dłuższe zdanie, tym więcej czasu**")
RULES_FOOTER = "Zdań do przepisania: {hp}"
RULES_HEAD = "<@{player_id}>"
#: The pet "recites" the sentence instead of its owner (its attack).
MSG_PET_RECITES = "Twój towarzysz recytuje to zdanie za Ciebie!"
MSG_WON = "🌌 **{name}** zamyka księgę. „Zapisano: <@{player_id}> pamiętał.”"
MSG_LOST = "📜 {name} zapisuje imię <@{player_id}> na marginesie... i odchodzi. „Nie pamiętał.”"
#: Under the loss: the sentence he should have written (the clean one, so that he learns it).
MSG_LOST_WRONG = "W księdze zapisano: *„{text}”* - {author}"
MSG_LOST_SLOW = "Czas minął. W księdze zapisano: *„{text}”* - {author}"
#: Pani martwych wód: the reveal comes first, then the egg (its own announcement), then - without room - the last.
MSG_PET = "🌊 Z kart księgi wypływa czarna woda... <@{player_id}> - **Pani martwych wód** wybrała Ciebie."
MSG_PET_NO_ROOM = ("Nie ma jednak dla niej miejsca, <@{player_id}>: ani przy Tobie, ani w sakwie, ani w stajni. "
                   "Administracja już wie i odda Ci ją, gdy zrobisz miejsce.")
LOG_PET_NO_ROOM = ("Pani martwych wód (mityczne jajko Nereth) wybrała gracza <@{player_id}> po walce z bóstwem, ale "
                   "nie trafiła do niego (brak miejsca albo błąd bazy) - daj mu ją, gdy zrobi miejsce: "
                   "`!DajMitycznegoTowarzysza @gracz Nereth`")
#: For the owner's log after a decided fight.
LOG_WON = "{name} pokonał bóstwo {deity} i otrzymał: \n{drop}"
LOG_LOST = "{name} przegrał z bóstwem {deity}."
#: The end of the owner's test.
MSG_TEST_NOTE = "*(Test - bez nagród i bez skutków.)*"


async def _send_rules(scene: Scene, hunter: Any, deity: Deity, hp: int) -> None:
    embed = discord.Embed(title=RULES_TITLE.format(name=deity.name), description=RULES, color=COLOUR)
    embed.set_footer(text=RULES_FOOTER.format(hp=hp))
    await scene.send(RULES_HEAD.format(player_id=int(hunter.id)), embed=embed, allowed_mentions=_mentions(hunter))


# -- the fight ------------------------------------------------------------------------------------

async def fight(scene: Scene, hunter: Any, info: Any = None, *, test: bool = False) -> fight_types.FightResult:
    """``hunter`` faces the deity of ``info`` (``BossInfo.deity``): the Kronikarz's sentences, in time.

    One wrong or missed sentence loses - unless the pet protects or the
    Nieuchwytny pył undoes it.  A technical failure before the decision
    propagates (``FightInterrupted``: the boss cycle keeps the deity there);
    after it the result stands whatever happens.  ``test``: the owner's
    ``!TestBoga`` (:func:`test_fight`) - the same fight, no side effects.
    """
    deity = find(getattr(info, "deity", "")) or KRONIKARZ
    tracked = _Tracked(bot=scene.bot, channel=scene.channel, author=scene.author, message=scene.message)
    with _answering(scene.channel):
        return await _fight(tracked, hunter, deity, test=test)


async def _fight(scene: _Tracked, hunter: Any, deity: Deity, *, test: bool) -> fight_types.FightResult:
    bot, channel = scene.bot, scene.channel
    mods = await modifiers.load_modifiers(bot)
    pet = await boss._pet_skills(bot, hunter.id)
    if test:  # (the glass waits for his next real opponent: it only shows here)
        drank = wine.waiting(bot, hunter.id)
        if drank:
            pet = {**pet, "SLOW_PERC": float(pet.get("SLOW_PERC", 0) or 0) + wine.EXTRA_SLOW}
    else:
        pet, drank = wine.pour_one(bot, hunter.id, pet)  # (a 100-letnie wino: more time - features/wine.py)
    await wine.say_felt(scene, [hunter], [hunter.id] if drank else [])
    from . import potions

    # (A test fight only shows the potions: they wait for his real fight, as the glass does.)
    pet, quaffed = potions.pour_one(bot, hunter.id, pet, consume=not test)
    await potions.say_felt(scene, [hunter], quaffed)
    from . import traits

    # (the companion's character trait, its notes, the slow clamp - features/traits; a test only shows them)
    pet, trait_fight = await traits.fight_start_one(scene, hunter, pet, kind=traits.KIND_DEITY, poured=quaffed,
                                                    consume=not test)
    power = (await petpowers.abilities(bot, [hunter])).get(int(hunter.id), "")
    dust = await items.reserve_dust(bot, [hunter])  # (read now: nothing waits for the database in a round)
    hp = max(MIN_HP, boss._scaled_hp(HP, float(mods.get("hp_boost_perc", 0) or 0)
                                     - float(mods.get("hp_reduced_perc", 0) or 0) - pet["LOWHP_PERC"]))
    pool = quotes()  # (read now: nothing waits for a file once the rounds run)
    used: set[Quote] = set()
    await _send_rules(scene, hunter, deity, hp)
    await timing.pause(RULES_PAUSE)
    await challenge.countdown(channel)

    log.info("Deity fight%s: %s (%s) vs %s, %s sentences, pet power %r.", " (test)" if test else "", hunter,
             hunter.id, deity.id, hp, power or "-")
    fightlog.begin(channel, fightlog.KIND_DEITY, [hunter], detail=deity.id + (TEST_MARK if test else ""))
    turn = asked = 0
    while True:
        turn += 1
        quote = draw_quote(pool, used)
        if not boss._roll(pet["REPLACE_PERC"]):
            asked += 1  # (the Martwe wody fall with every sentence asked; a crit or the pet skips no step)
            extra = petpowers.dead_waters_extra(asked) if power == petpowers.DEAD_WATERS else 0
            limit = sentence_limit(quote.text, time_percent(mods, pet, extra))
            result = await boss._boss_round(bot, channel, prompt_text(turn, quote), players=[hunter], limit=limit,
                                            word=quote.text, asked=hunter, turn=turn, loose=True)
            timed_out = result.outcome is Outcome.TIMEOUT
            correct = result.is_correct(quote.text, loose=True)
        else:
            fightlog.pet_attack(channel, turn, hunter, quote.text)
            await scene.send(f"~~{turn}. *„{quote.text}”* - {quote.author}~~. {MSG_PET_RECITES}")
            timed_out, correct = False, True

        if not correct:
            protected = boss._roll(pet["DEF_PERC"])
            if timed_out and (protected or items.dust_ready(dust, hunter)):
                # (a save would be spent on a missed word: first, was it typed in time after all? - owner, 2026-12-06)
                correct = await lossmsg.in_time_after_all(scene)
        if not correct:
            if protected:
                fightlog.saved(channel)
                await scene.send(boss.MSG_TOO_SLOW_PROTECTED if timed_out else boss.MSG_MISTAKE_PROTECTED)
                continue
            if await items.dust_saves(scene, dust, hunter, timed_out=timed_out):
                hp += 1  # the sentence counts for nothing: one more to write
                continue
            lost = await _lost(scene, hunter, deity, quote, dust, timed_out=timed_out, test=test, mods=mods,
                               trait_fight=trait_fight)
            if lost is not None:
                return lost
            # (retracted: the sentence was typed in time after all - on as after a right answer)

        if boss._roll(pet["CRIT_PERC"]):
            turn += 1
        if turn >= hp:
            break
    return await _won(scene, hunter, deity, mods, pet, dust, test=test, trait_fight=trait_fight)


async def _lost(scene: _Tracked, hunter: Any, deity: Deity, quote: Quote, dust: Any, *, timed_out: bool,
                test: bool, mods: dict[str, Any] | None = None,
                trait_fight: Any = None) -> fight_types.FightResult | None:
    """The deity fight is lost - None when a timeout's loss was retracted (``lossmsg.lose``: the fight goes on)."""
    bot = scene.bot
    lost = fight_types.FightResult(won=False, losers_to_ban=[] if test else [hunter])
    # The loss at once, before any bookkeeping (owner, 2026-12-04: "nie zdążyłeś" came after the answer), with
    # the restart-safe mark ("fought once", boss._decide): a mistake's made before it - its database write runs
    # during the send -, a timeout's after its retraction window (owner, 2026-12-06: a sentence typed in time
    # but stuck on its way retracts the loss - lossmsg.lose); the shrine's and the traits' lines are put on it
    # by an edit below (lossmsg), the panel at the end.
    scene.sent.clear()  # (the panel goes under what is said from here on)
    lines = [MSG_LOST.format(name=deity.name, player_id=int(hunter.id)),
             (MSG_LOST_SLOW if timed_out else MSG_LOST_WRONG).format(text=quote.text, author=quote.author)]
    if test:
        lines.append(MSG_TEST_NOTE)
    loss = await lossmsg.lose(
        scene, lambda: lossmsg.announce(scene, "\n".join(lines), mentions=_mentions(hunter),
                                        what="Deity: the lost fight could not be announced.", logger=log),
        timed_out=timed_out, decide=None if test else lambda: boss._decide(bot, lost))
    if loss.retracted is not None:
        return None
    shrine = ""  # (the shrine's loss perks: a deity is the "next boss" too - features/shrineperks.py)
    if not test:
        await items.settle_dust(bot, dust)
        # (the shared day first: an injury of the loss perks must not take the day of this fight)
        await bond.credit_fighters(scene, [hunter])
        shrine = await shrineperks.after_loss(bot, [hunter], mods or {})
    if trait_fight is not None:  # (the traits' lines go into the loss message; nothing in a test)
        await trait_fight.finish(False)
        shrine += trait_fight.closing_text()
    await loss.close(shrine)  # (no view: _with_panel puts the link under the fight's last message)
    log.info("Deity fight%s lost by %s (%s).", " (test)" if test else "", hunter, "timeout" if timed_out
             else "mistake")
    if not test:
        await bot.log_to_owner(LOG_LOST.format(name=hunter.name, deity=deity.name))
        await bond.after_fight(scene, [hunter], credited=True)
    if trait_fight is not None:
        await trait_fight.close()
    await _with_panel(scene)
    return lost


async def _won(scene: _Tracked, hunter: Any, deity: Deity, mods: dict[str, Any], pet: dict[str, Any], dust: Any, *,
               test: bool, trait_fight: Any = None) -> fight_types.FightResult:
    """The deity is beaten: from here on nothing may turn the victory into a failure."""
    bot, channel = scene.bot, scene.channel
    fightlog.won(channel)
    challenge.fight_over(channel)  # (decided: the channel is free at once)
    won = fight_types.FightResult(won=True)
    if not test:
        await boss._decided(bot, won)
        await items.settle_dust(bot, dust)
    log.info("Deity fight%s won by %s (%s).", " (test)" if test else "", hunter, hunter.id)
    scene.sent.clear()  # (the panel goes under what is said from here on)
    text = MSG_WON.format(name=deity.name, player_id=int(hunter.id))
    if test:  # (not boss._guarded: a failing line of the owner's test pings nobody)
        try:
            await scene.send(text + "\n" + MSG_TEST_NOTE, allowed_mentions=_mentions(hunter))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - only the owner's test
            log.exception("Deity: the end of the owner's test could not be announced.")
        await _with_panel(scene)
        return won
    await boss._guarded(bot, "ogłoszenie zwycięstwa", scene.send(text, allowed_mentions=_mentions(hunter)))
    await boss._guarded(bot, "punkty rankingowe", database.update_ranking_table(
        bot, hunter.id, DEITY_RARITY, mods.get("points_boost", 0)))
    from . import traits

    if trait_fight is not None:  # (the traits' lines go into the drop embed: traits.rewards)
        await trait_fight.finish(True)
    # Every companion of this win brings the Kaligrafia skryby (owner, 2026-12-03: "dostępna tylko po
    # wypadnięciu towarzysza z kronikarza"; pets.egg_effect) - the loot's egg and Pani martwych wód.
    with pets.egg_effect("kaligrafia"), traits.rewards(scene, [hunter], trait_fight):
        drop = await boss._guarded(bot, "łup", boss.rand_loot(
            scene, DEITY_RARITY, hunter, float(mods.get("drop_boost_perc", 0) or 0) + pet["DROP_PERC"],
            **boss.shrine_loot(mods)), default="")
        if roll_pet():
            await _gift(scene, hunter)
    await bot.log_to_owner(LOG_WON.format(name=hunter.name, deity=deity.name, drop=drop or ""), ping=True)
    await bond.after_fight(scene, [hunter])
    if trait_fight is not None:
        await trait_fight.close()
    await _with_panel(scene)
    return won


async def _gift(scene: Scene, hunter: Any) -> bool:
    """Pani martwych wód chose ``hunter``: her mythic egg (``pets.give_mythic_egg``), or the owner is told.  Never raises.

    The reveal (:data:`MSG_PET`) comes first, before the egg's own announcement.
    """
    bot, player_id = scene.bot, int(hunter.id)
    with contextlib.suppress(Exception):
        await scene.send(MSG_PET.format(player_id=player_id), allowed_mentions=_mentions(hunter))
    placed = False
    try:
        placed = await pets.give_mythic_egg(scene, hunter, PET_SPECIES)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - nothing was placed: the owner gives it
        log.exception("Deity: the egg of Pani martwych wód for %s failed.", player_id)
    if not placed:
        with contextlib.suppress(Exception):
            await scene.send(MSG_PET_NO_ROOM.format(player_id=player_id), allowed_mentions=_mentions(hunter))
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_PET_NO_ROOM.format(player_id=player_id), ping=True)
    log.info("Deity: Pani martwych wód chose %s (egg placed: %s).", player_id, placed)
    return placed


# -- !czastka -------------------------------------------------------------------------------------

#: One Cząstka at a time, whoever uses it (the question included).
_releasing = asyncio.Lock()

MSG_NONE = "Nie masz Cząstki Boga, <@{player_id}>."
MSG_OFF = "Cząstki Boga są chwilowo niedostępne, <@{player_id}>."
MSG_QUESTION = ("Czy na pewno chcesz uwolnić moc **Cząstki Boga**, <@{player_id}>? Przybędzie jedno z bóstw - a ono "
                "nie wybacza. " + pets.CONFIRM_HINT)
MSG_BOSS_THERE = ("Boss już jest na kanale albo właśnie nadciąga, <@{player_id}> - Cząstka Boga poczeka "
                  "<a:AlterKolejka:1587501634261487709>")
MSG_BUSY = ("Na kanale bossa coś się teraz dzieje, <@{player_id}> - Cząstka Boga poczeka, aż się skończy "
            "<a:AlterKolejka:1587501634261487709>")
MSG_ASLEEP = ("Bóstwa śpią, <@{player_id}> - bossowie chwilowo się nie pojawiają, więc Cząstka Boga musi poczekać "
              "<:AlterSpi:1587514113863716944>")
#: Public, right before the deity comes (the channel is cleared for it).
MSG_RELEASED = ("🌟 <@{player_id}> unosi **Cząstkę Boga**. Niebo pęka, a przez szczelinę spogląda coś, co pamięta "
                "początek świata...")
MSG_GIVEN_BACK = "Bóstwa nie odpowiedziały, <@{player_id}> - Cząstka Boga wraca do Twojej sakwy. Spróbuj później."
MSG_FAILED = "Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Administracja dostała już znać."
LOG_UNSURE = ("Nie wiadomo, czy Cząstka Boga gracza <@{player_id}> została zabrana - baza danych nie odpowiedziała "
              "(`{error}`), żadne bóstwo nie przybyło. Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj ją: "
              "`!DajPrzedmiot @gracz god_particle 1`")
LOG_NOT_RETURNED = ("Cząstka Boga gracza <@{player_id}> nie wróciła, choć żadne bóstwo nie przybyło (`{error}`) - "
                    "oddaj ją: `!DajPrzedmiot @gracz god_particle 1`")
#: ``runtime.json``: a Cząstka was taken and its deity is being called (a crash in between: the owner is told at
#: the next start - :func:`resolve_particle_marker`; as the Zwój przywołania's ``missions.SUMMON_MARKER``).
PARTICLE_MARKER = "deity_summon_pending"
LOG_INTERRUPTED = ("Bot wyłączył się w trakcie uwalniania Cząstki Boga gracza <@{player_id}> ({at}), a żadne bóstwo "
                   "nie zostało zapisane. Jeśli bóstwo się nie pojawiło, oddaj Cząstkę: "
                   "`!DajPrzedmiot @gracz god_particle 1`")


def _refusal(bot: "AlterBot", channel: Any) -> str | None:
    """Why no deity can come now (a text with ``{player_id}``), or None."""
    state = bot.state
    cycle = bot.boss_cycle
    if (state.boss_blocks_activities and not bot.debug) or not cycle.can_summon():
        return MSG_BOSS_THERE
    if (state.busy or daily.is_gathering(channel) or cycle.activity_in_the_way()
            or (state.event_alive and state.event_type in OPEN_SIGN_UP_EVENTS)
            or cycle.open_event_in_the_way() is not None):
        return MSG_BUSY
    if not cycle.enabled:
        return MSG_ASLEEP
    return None


async def use_particle(scene: Scene) -> bool:
    """``!czastka`` of ``scene.author``: True when a deity came."""
    member = scene.author
    player_id = int(member.id)

    async def say(text: str) -> None:
        if challenge.fight_on(scene.channel):  # (owner's rule: nothing between a fight's prompts)
            return
        try:
            await scene.send(text.format(player_id=player_id), allowed_mentions=_mentions(member))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Deity: a line of !czastka could not be posted.")

    if challenge.fight_on(scene.channel):
        return False
    if _releasing.locked():
        await say(MSG_BUSY)
        return False
    async with _releasing:
        return await _release(scene, player_id, say)


async def _release(scene: Scene, player_id: int, say: Any) -> bool:
    bot, member = scene.bot, scene.author
    try:
        if not await items.table_ready(bot):
            await say(MSG_OFF)
            return False
        held = await items.count(bot, player_id, items.GOD_PARTICLE)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - nothing was taken
        log.exception("Deity: the item store could not be asked for %s.", player_id)
        await say(MSG_FAILED)
        return False
    if held <= 0:
        await say(MSG_NONE)
        return False
    refusal = _refusal(bot, scene.channel)
    if refusal is not None:
        await say(refusal)
        return False
    with pets._confirmation_slot(player_id) as free:
        if not free:
            await scene.send(pets.MSG_ALREADY_WAITING)
            return False
        answer = await pets._confirm(scene, member, MSG_QUESTION.format(player_id=player_id),
                                     allowed_mentions=_mentions(member))
    if not answer or challenge.fight_on(scene.channel):
        return False
    refusal = _refusal(bot, scene.channel)  # (the channel may have changed during the question)
    if refusal is not None:
        await say(refusal)
        return False
    chosen = draw_deity()
    if chosen is None:
        await say(MSG_OFF)
        return False
    if not await _take(bot, player_id, say):
        return False
    summoned = cancelled = False
    try:
        _mark(bot, {"player": player_id, "at": clock.utcnow().isoformat(), "deity": chosen.id})
        await say(MSG_RELEASED)
        summoned = bool(await bot.boss_cycle.summon(scene, DEITY_RARITY, origin="deity", deity=chosen.id))
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        # (a shutdown after the deity was noted: the next start brings it back - the Cząstka is spent)
        if not summoned and not (cancelled and _noted(bot, chosen.id)):
            if await _give_back(bot, player_id):
                with contextlib.suppress(Exception):
                    await say(MSG_GIVEN_BACK)
        _mark(bot, None)
    if summoned:
        log.info("Deity: %s used a Cząstka Boga - %s came.", player_id, chosen.id)
    return summoned


def _mark(bot: "AlterBot", value: Any) -> None:
    """Keep (or clear) :data:`PARTICLE_MARKER`.  Never raises (the call goes on without it)."""
    try:
        bot.store.runtime_set(PARTICLE_MARKER, value)
    except Exception:  # noqa: BLE001 - only tells the owner about a crash
        log.exception("Deity: the marker of the Cząstka could not be %s.", "kept" if value else "cleared")


def _noted(bot: "AlterBot", deity_id: str) -> bool:
    """True when ``runtime.json`` notes the deity ``deity_id`` on the channel (it comes back after a restart)."""
    from . import boss_cycle

    try:
        info = bot.store.runtime_get(boss_cycle._KEY_SUMMONED_INFO)
    except Exception:  # noqa: BLE001
        log.exception("Deity: the note of the summoned deity could not be read.")
        return False
    return isinstance(info, dict) and info.get("deity") == deity_id


def resolve_particle_marker(bot: "AlterBot") -> bool:
    """At the start: a :data:`PARTICLE_MARKER` left behind means a crash between the Cząstka and its deity.

    Nothing is given back on its own (nothing is ever paid twice).  When
    ``runtime.json`` notes the deity (it comes back - or its Cząstka is owed
    back by the boss cycle) nothing is said; otherwise the owner is told -
    through the start-up notes before the bot is ready, else with a message of
    its own.  The marker is cleared.  True when there was one.  Never raises.
    """
    from . import boss_cycle

    try:
        marker = bot.store.runtime_get(PARTICLE_MARKER)
        if not marker:
            return False
        bot.store.runtime_set(PARTICLE_MARKER, None)
        marker = marker if isinstance(marker, dict) else {"player": marker}
        player_id = marker.get("player")
        due = bot.store.runtime_get(boss_cycle.KEY_REFUND_DUE)
        if _noted(bot, str(marker.get("deity") or "")) or (
                isinstance(due, dict) and due.get("origin") == "deity" and str(due.get("by")) == str(player_id)):
            log.info("Deity: a call of %s was interrupted after its deity was noted - the cycle takes it on.",
                     player_id)
            return True
        try:
            at = ui.when(datetime.fromisoformat(str(marker.get("at"))))
        except (TypeError, ValueError):
            at = str(marker.get("at") or "?")
        note = LOG_INTERRUPTED.format(player_id=player_id, at=at)
        log.warning("Deity: %s", note)
        if bot.is_ready():
            asyncio.get_running_loop().create_task(bot.log_to_owner(note, ping=True))
        else:
            bot._startup_notes.append(note)
        return True
    except Exception:  # noqa: BLE001 - a start must never fail on this
        log.exception("Deity: the marker of the Cząstka could not be resolved.")
        return False


async def _take(bot: "AlterBot", player_id: int, say: Any) -> bool:
    """Take one Cząstka Boga (atomically, never retried): True when taken."""
    try:
        left = await items.take(bot, player_id, items.GOD_PARTICLE)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Deity: the Cząstka Boga of %s could not be taken.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=player_id, error=type(exc).__name__), ping=True)
        await say(MSG_FAILED)
        return False
    if left is None:
        await say(MSG_NONE)
        return False
    return True


async def _give_back(bot: "AlterBot", player_id: int) -> bool:
    """The Cząstka of a call that brought nothing goes back.  Never raises (the owner is told)."""
    try:
        await items.grant(bot, player_id, items.GOD_PARTICLE)
        log.info("Deity: the Cząstka Boga of %s was given back.", player_id)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the owner gives it back by hand
        log.exception("Deity: the Cząstka Boga of %s was not given back.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_NOT_RETURNED.format(player_id=player_id, error=type(exc).__name__),
                                   ping=True)
        return False


# -- !TestBoga ------------------------------------------------------------------------------------

MSG_TEST_NOT_PRIVATE = "Komenda **!TestBoga** działa tylko na prywatnym kanale (np. na kanale z logami bota)."
MSG_TEST_UNKNOWN = "Nie znam bóstwa **{given}**. Znane bóstwa: {known}."
MSG_TEST_INTERRUPTED = "Test walki z bóstwem przerwany przez problem techniczny (`{error}`)."
#: The bot lacks Discord permissions on the test channel (owner's report 2026-12-04: a 403 at the deity's picture).
MSG_TEST_PERMISSIONS = ("Na tym kanale brakuje mi uprawnień do walki: {missing}. Dodaj je mojej roli w ustawieniach "
                        "kanału i spróbuj jeszcze raz.")
#: What a fight on a channel needs: the picture, the embeds, the prompts and the history read of a round.
TEST_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("view_channel", "Wyświetlanie kanału"), ("send_messages", "Wysyłanie wiadomości"),
    ("embed_links", "Osadzanie linków"), ("attach_files", "Załączanie plików"),
    ("read_message_history", "Czytanie historii wiadomości"))


def missing_permissions(channel: Any) -> list[str]:
    """The Polish names of the :data:`TEST_PERMISSIONS` the bot lacks on ``channel`` (``[]``: none, or unknown)."""
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None)
    if me is None:
        return []
    try:
        granted = channel.permissions_for(me)
    except Exception:  # noqa: BLE001 - a channel type without permissions: let the fight try
        return []
    return [name for flag, name in TEST_PERMISSIONS if not getattr(granted, flag, True)]


async def test_fight(scene: Scene, deity_id: str = "") -> bool:
    """``!TestBoga [id]``: the owner fights the deity on this private channel - no side effects.

    Refused (a short line) outside a private channel (``feedback.is_private``),
    silently while a fight runs on the channel.  The deity's embed (without
    a button), the rules, the countdown, the whole fight and its end: nothing
    is taken, given, banned or written, the boss cycle is not asked.  True
    when the fight was played to its end.
    """
    bot, channel, member = scene.bot, scene.channel, scene.author
    if not feedback.is_private(bot, channel):
        if not challenge.fight_on(channel):
            await scene.send(MSG_TEST_NOT_PRIVATE)
        return False
    if challenge.fight_on(channel) or answering(channel):
        return False
    wanted = str(deity_id or "").strip()
    chosen = find(wanted) if wanted else next(iter(deities()), None)
    if chosen is None:
        known = ", ".join(f"**{deity.id}** ({deity.name})" for deity in deities()) or "-"
        await scene.send(MSG_TEST_UNKNOWN.format(given=discord.utils.escape_markdown(wanted) or "?", known=known),
                         allowed_mentions=discord.AllowedMentions.none())
        return False
    if missing := missing_permissions(channel):
        log.info("Deity: no test fight on channel %s, the bot lacks %s.", getattr(channel, "id", "?"), missing)
        with contextlib.suppress(discord.HTTPException):  # (without Send Messages not even this line goes out)
            await scene.send(MSG_TEST_PERMISSIONS.format(missing=", ".join(f"**{name}**" for name in missing)))
        return False
    log.info("Deity: %s tests the fight with %s on channel %s.", member, chosen.id, getattr(channel, "id", "?"))
    with _answering(channel):
        await boss.post_deity(scene, chosen.id, summoner=member, register=False)
        try:
            await fight(scene, member, BossInfo(rarity=DEITY_RARITY, origin="deity", deity=chosen.id), test=True)
        except fight_types.FightInterrupted as exc:
            await scene.send(MSG_TEST_INTERRUPTED.format(error=exc))
            return False
    return True
