"""Story events: a branching story told card by card, one player, one reward at its end.

The owner's package of 2026-11-28 ("Przeprawa za jedno imię": ``scenariusz.md``,
``mechanika.md`` and the pictures) and his message of the same day: "wprowadź
to jako event. W przyszłości takich scenariuszy może być więcej.  Zbalansuj
nagrody i szanse na sukces".  So the engine knows nothing of the ferry: every
story is one file in ``config/stories/`` (texts, buttons, chances, rewards -
read every time the event comes, no restart needed) and one picture folder
``assets/events/stories/<id>/``.  The events cog draws ONE event type for all
stories (``EventType.STORY``, the mine's weight); which story comes is drawn
by the stories' own ``weight``.  ``!SpawnEvent story [id]`` calls one.

How a story plays (``mechanika.md``):

* the announcement is the ``entry`` card with its one button ("Wejdź na
  prom"); the first player who clicks plays - alone (the mine's rule: one
  entrance) - and the hard time limit starts;
* the story is ONE public message edited card by card.  A decision card
  shows the story, what each choice may lead to (never the chances - they are
  for the engine) and the countdown; "Wycofaj się" or the end of the time
  leads to the ``retreat`` card, an ending without a reward;
* a test is one draw: ``random.randrange(denominator) < numerator`` with the
  chance of the test (``mechanika.md``: d100, "wynik równy szansie lub niższy
  daje sukces" - the same odds), the flag-dependent chance when a flag holds
  (the ferry's "dowód");
* a passage card (no buttons) is shown above the next card - the player reads
  it while he decides; a fight card is shown on its own for a few seconds,
  then its draw decides;
* an ending pays its reward once - in this coroutine, which a restart does not
  resume, so nothing can be paid twice.  What is being paid is written to
  ``data/story.json`` first: a restart in the middle of a payment is reported
  to the owner at the next start (what the player got is in the log).

The story holds the channel (``state.running_event``) from the announcement
to the end, like the forest: the boss waits for it, as for every active event.

The rewards of the ferry (``config/stories/przeprawa.json``) were balanced on
2026-11-28 against the other events (the mine pays about 1.1-1.4 reroll
scrolls a time, the party's and the training's winners 2.5-3): about two
scrolls' worth per story whatever the player chooses, the risky ways (the
bell, the hold) a little more than the safe ones, the rarest ending (the
Obol ostatniego kursu, ``features/obol.py``) about one story in fifteen of the
players who try for it.  "Wyrwij mu kwit" got 65% instead of the package's 55%:
at 55% it was never worth the risk.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import discord

from ..core import io, timing, ui
from ..settings import CONFIG_DIR
from . import events, expsum, items, pets

if TYPE_CHECKING:
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

STORIES_DIR = CONFIG_DIR / "stories"
PICTURES_DIR = events.EVENTS_DIR / "stories"
PICTURE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")

#: A click this soon after a card was shown is only acknowledged: it was meant for the card before.
CLICK_GUARD = 0.7
#: A click on a button the page no longer has is acknowledged after this many seconds (if nothing answered it).
ORPHAN_WAIT = 1.5
#: Cards one story may go through before the engine calls it broken (a loop of passages).
MAX_STEPS = 200
#: How many payments ``data/story.json`` remembers.
KEPT_RECORDS = 50

EMBED_TITLE, EMBED_TEXT = 256, 4096
ROW_BUTTONS = 5
#: Limits of one card's texts in a story file (a page must fit Discord's 4096 characters).
TITLE_MAX, TEXT_MAX, LABEL_MAX, HINT_MAX, NOTE_MAX = 120, 2400, 80, 300, 300
#: Caps of one ending's reward.
MAX_XP, MAX_SCROLLS, MAX_SHARDS, MAX_EGGS, MAX_LEVELS, MAX_ITEMS = 5000, 50, 100, 5, 1, 5
COLOUR = 0x2E4A5C
KEY_PREFIX = "story:"
ENTER_KEY = KEY_PREFIX + "enter"

DECISION, PASSAGE, FIGHT, ENDING = "decision", "passage", "fight", "ending"
PAYING, PAID, INTERRUPTED = "paying", "paid", "interrupted"

# -- texts -------------------------------------------------------------------------------

MSG_CHOICE = "**{label}** - {hint}"
MSG_CHOICE_BARE = "**{label}**"
MSG_DECIDE_UNTIL = "⏳ Na decyzję masz czas do {when}."
MSG_PLAYER = "{mention} wkracza do historii!"
MSG_NOBODY = "*Nikt się nie odważył - {title} odpływa bez pasażera.*"
MSG_TOO_LATE = events.MSG_TOO_LATE
MSG_REWARD = "🎁 **Nagroda:**"
MSG_REWARD_BEING_PAID = "🎁 *Nagroda jest właśnie wydawana...*"
MSG_GOT_XP = "✅ {xp} XP"
MSG_GOT_COUNT = "✅ {count}"
MSG_GOT_ITEM = "✅ {emoji} {name}{count}"
MSG_GOT_EGG = "✅ {what} - {where}"
MSG_GOT_LEVEL = "✅ awans Twojego towarzysza"
MSG_NO_ROOM = "➖ {what}: nie masz na nie miejsca (przy sobie, w sakwie ani w stajni) - w zamian {instead}"
MSG_NO_LEVEL = "➖ awans: nie masz przy sobie towarzysza, który może awansować - w zamian {instead}"
MSG_GOT_FAILED = ("⚠️ Nie udało się przyznać: {what} <:AlterOMG:1587134856951767160> Administracja dostała już znać "
                  "i to sprawdzi.")
EGG_NAMES = {"egg": "jajo", "rare_egg": "rzadkie jajo"}
EGG_WHERE = {pets.EGG_ACTIVE: "jest teraz przy Tobie", pets.EGG_IN_POUCH: "trafia do sakwy",
             pets.EGG_IN_STABLE: "trafia do stajni (miejsce {place})"}

LOG_BROKEN = "Historia z pliku `config/stories/{file}` nie zostanie pokazana - plik ma błąd: {error}"
LOG_NOT_SAVED = ("Historia „{story}”: nie udało się zapisać w `data/story.json` (`{error}`), że gracz <@{player_id}> "
                 "dostaje nagrodę zakończenia {ending}. Nagroda zostaje wydana mimo to; zapis służy tylko temu, "
                 "żeby po restarcie wiedzieć o przerwanej wypłacie.")
LOG_REWARD_FAILED = ("Historia „{story}”: gracz <@{player_id}> doszedł do zakończenia {ending}, ale nie udało się "
                     "przyznać: {what}. Szczegóły są w logu bota - w razie potrzeby daj to ręcznie.")
LOG_PAYMENT_INTERRUPTED = ("Historia „{story}”: restart bota przerwał wydawanie nagrody zakończenia {ending} graczowi "
                           "<@{player_id}> ({reward}). Sprawdź w logu, co już dostał, i w razie potrzeby daj resztę "
                           "ręcznie.")


def _plural(count: int, one: str, few: str, many: str) -> str:
    """Polish noun form for ``count``: 1 zwój, 2 zwoje, 5 zwojów (12-14 take the "many" form)."""
    if count == 1:
        return one
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return few
    return many


def scrolls_text(count: int) -> str:
    return f"{count} {_plural(count, 'zwój odrodzenia', 'zwoje odrodzenia', 'zwojów odrodzenia')}"


def shards_text(count: int) -> str:
    return f"{count} {_plural(count, 'fragment zwoju', 'fragmenty zwoju', 'fragmentów zwoju')}"


def instead_text(scrolls: int, shards: int) -> str:
    """What a compensation pays, in words ("3 fragmenty zwoju")."""
    parts = ([scrolls_text(scrolls)] if scrolls else []) + ([shards_text(shards)] if shards else [])
    return " i ".join(parts) or "nic"


# -- the story files ---------------------------------------------------------------------

class ConfigError(ValueError):
    """A story file that cannot be played (the event leaves it out and the owner is told)."""


@dataclass(frozen=True)
class Outcome:
    """Where a choice (or a card without buttons) leads: a card, a test of luck or a condition.

    ``sets`` is applied first (flags: bools, variables: texts).  Then: ``go``
    (a card id or ``$variable``), or a test (``chance`` / ``chance_if`` the first
    flag that holds -> ``success`` / ``failure``), or a condition (``condition``
    -> ``then`` / ``otherwise``).
    """

    sets: Mapping[str, Any] = field(default_factory=dict)
    go: str | None = None
    chance: Fraction | None = None
    chance_if: tuple[tuple[str, Fraction], ...] = ()
    success: "Outcome | None" = None
    failure: "Outcome | None" = None
    condition: str | None = None
    then: "Outcome | None" = None
    otherwise: "Outcome | None" = None

    def targets(self) -> list[str]:
        """Every card (or ``$variable``) this outcome may lead to."""
        found = [self.go] if self.go is not None else []
        for branch in (self.success, self.failure, self.then, self.otherwise):
            if branch is not None:
                found += branch.targets()
        return found

    def all_sets(self) -> list[tuple[str, Any]]:
        found = list(self.sets.items())
        for branch in (self.success, self.failure, self.then, self.otherwise):
            if branch is not None:
                found += branch.all_sets()
        return found


@dataclass(frozen=True)
class Choice:
    label: str
    hint: str
    emoji: str | None
    style: str
    when: str | None
    outcome: Outcome


@dataclass(frozen=True)
class Reward:
    xp: int = 0
    scrolls: int = 0
    shards: int = 0
    eggs: int = 0
    rare_eggs: int = 0
    pet_level: int = 0
    items: tuple[tuple[str, int], ...] = ()

    def text(self) -> str:
        """The reward in a few words (for the owner's notes)."""
        parts = [f"{self.xp} XP"] if self.xp else []
        parts += [scrolls_text(self.scrolls)] if self.scrolls else []
        parts += [shards_text(self.shards)] if self.shards else []
        parts += [f"jaja: {self.eggs}"] if self.eggs else []
        parts += [f"rzadkie jaja: {self.rare_eggs}"] if self.rare_eggs else []
        parts += ["awans towarzysza"] if self.pet_level else []
        parts += [f"{items.BY_KEY[key].name} ×{count}" for key, count in self.items]
        return ", ".join(parts) or "nic"


@dataclass(frozen=True)
class Card:
    id: str
    kind: str
    title: str
    text: str
    picture: str | None = None
    thumbnail: str | None = None
    note: str | None = None
    question: str | None = None
    choices: tuple[Choice, ...] = ()
    retreat: str | None = None
    seconds: float | None = None
    next: Outcome | None = None
    reward: Reward | None = None


@dataclass(frozen=True)
class Story:
    id: str
    title: str
    colour: int
    weight: int
    entry: str
    retreat: str
    retreat_label: str
    flags: Mapping[str, str]
    decision_seconds: float
    limit_seconds: float
    fight_seconds: float
    wait_seconds: tuple[float, float]
    rare_egg_class: int
    compensation: Mapping[str, tuple[int, int]]
    cards: Mapping[str, Card]

    def picture(self, name: str | None) -> Path | None:
        """The picture file ``name`` of this story (any of :data:`PICTURE_SUFFIXES`), None when it is missing."""
        if not name:
            return None
        base = PICTURES_DIR / self.id / name
        for suffix in PICTURE_SUFFIXES:
            path = base.with_suffix(suffix) if not base.suffix else base
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return path
            except OSError:
                return None
        log.warning("Story %s: picture %s is missing.", self.id, name)
        return None


_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
_COMPENSATED = ("egg", "rare_egg", "pet_level")
_STYLES = {"primary": discord.ButtonStyle.primary, "secondary": discord.ButtonStyle.secondary,
           "success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger}


def _chance(raw: Any, what: str) -> Fraction:
    """"70%", "62,5%", "2/3" or a bare number of percent, as an exact fraction in (0, 1]."""
    try:
        text = str(raw).strip().replace(",", ".")
        if "/" in text:
            top, bottom = text.split("/", 1)
            value = Fraction(int(top), int(bottom))
        else:
            value = Fraction(text.removesuffix("%").strip()) / 100
    except (ValueError, ZeroDivisionError) as exc:
        raise ConfigError(f"{what}: zła szansa {raw!r}") from exc
    if not 0 < value <= 1:
        raise ConfigError(f"{what}: szansa {raw!r} musi być większa od 0 i co najwyżej 100%")
    return value


def _text(raw: Any, what: str, limit: int, *, required: bool = True) -> str | None:
    if raw is None and not required:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{what}: brak tekstu")
    if len(raw) > limit:
        raise ConfigError(f"{what}: tekst ma {len(raw)} znaków (najwyżej {limit})")
    return raw.strip()


def _whole(raw: Any, what: str, limit: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= limit:
        raise ConfigError(f"{what}: oczekiwana liczba całkowita od 0 do {limit}, jest {raw!r}")
    return raw


def _seconds(raw: Any, what: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 1 <= raw <= 3600:
        raise ConfigError(f"{what}: oczekiwana liczba sekund od 1 do 3600, jest {raw!r}")
    return float(raw)


def _condition(raw: Any, what: str) -> str:
    if not isinstance(raw, str) or not _ID.match(raw.removeprefix("!")):
        raise ConfigError(f"{what}: zły warunek {raw!r}")
    return raw


def _outcome(raw: Any, what: str) -> Outcome:
    if not isinstance(raw, dict):
        raise ConfigError(f"{what}: oczekiwany obiekt")
    sets = raw.get("set", {})
    if not isinstance(sets, dict) or not all(_ID.match(str(key)) and isinstance(value, (bool, str))
                                             for key, value in sets.items()):
        raise ConfigError(f"{what}: zły 'set'")
    if "test" in raw:
        chance_if = raw.get("test_if", {})
        if not isinstance(chance_if, dict):
            raise ConfigError(f"{what}: zły 'test_if'")
        return Outcome(sets=dict(sets), chance=_chance(raw["test"], what),
                       chance_if=tuple((_condition(flag, what), _chance(value, what))
                                       for flag, value in chance_if.items()),
                       success=_outcome(raw.get("success"), f"{what}/success"),
                       failure=_outcome(raw.get("failure"), f"{what}/failure"))
    if "if" in raw:
        return Outcome(sets=dict(sets), condition=_condition(raw["if"], what),
                       then=_outcome(raw.get("then"), f"{what}/then"),
                       otherwise=_outcome(raw.get("else"), f"{what}/else"))
    go = raw.get("go")
    if not isinstance(go, str) or not go:
        raise ConfigError(f"{what}: brak 'go', 'test' albo 'if'")
    return Outcome(sets=dict(sets), go=go)


def _reward(raw: Any, what: str) -> Reward:
    if not isinstance(raw, dict):
        raise ConfigError(f"{what}: oczekiwany obiekt nagrody")
    unknown = set(raw) - {"xp", "scrolls", "shards", "eggs", "rare_eggs", "pet_level", "items"}
    if unknown:
        raise ConfigError(f"{what}: nieznane pola nagrody {sorted(unknown)}")
    given = raw.get("items", {})
    if not isinstance(given, dict):
        raise ConfigError(f"{what}: 'items' musi być obiektem")
    for key in given:
        if key not in items.BY_KEY or items.BY_KEY[key].in_petowner:
            raise ConfigError(f"{what}: nieznany przedmiot {key!r}")
    return Reward(xp=_whole(raw.get("xp", 0), f"{what}/xp", MAX_XP),
                  scrolls=_whole(raw.get("scrolls", 0), f"{what}/scrolls", MAX_SCROLLS),
                  shards=_whole(raw.get("shards", 0), f"{what}/shards", MAX_SHARDS),
                  eggs=_whole(raw.get("eggs", 0), f"{what}/eggs", MAX_EGGS),
                  rare_eggs=_whole(raw.get("rare_eggs", 0), f"{what}/rare_eggs", MAX_EGGS),
                  pet_level=_whole(raw.get("pet_level", 0), f"{what}/pet_level", MAX_LEVELS),
                  items=tuple((key, _whole(count, f"{what}/items/{key}", MAX_ITEMS))
                              for key, count in given.items() if count))


def _card(card_id: str, raw: Any) -> Card:
    what = f"karta {card_id}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{what}: oczekiwany obiekt")
    common = dict(id=card_id, title=_text(raw.get("title"), f"{what}/title", TITLE_MAX),
                  text=_text(raw.get("text"), f"{what}/text", TEXT_MAX),
                  picture=raw.get("picture"), thumbnail=raw.get("thumbnail"),
                  note=_text(raw.get("note"), f"{what}/note", NOTE_MAX, required=False))
    if raw.get("ending"):
        if "choices" in raw or "next" in raw:
            raise ConfigError(f"{what}: zakończenie nie ma przycisków ani 'next'")
        reward = raw.get("reward")
        return Card(kind=ENDING, reward=None if reward is None else _reward(reward, f"{what}/reward"), **common)
    if "choices" in raw:
        listed = raw["choices"]
        if not isinstance(listed, list) or not listed:
            raise ConfigError(f"{what}: 'choices' musi być niepustą listą")
        choices = []
        for index, entry in enumerate(listed):
            where = f"{what}/przycisk {index + 1}"
            if not isinstance(entry, dict):
                raise ConfigError(f"{where}: oczekiwany obiekt")
            style = entry.get("style", "secondary")
            if not isinstance(style, str) or style not in _STYLES:
                raise ConfigError(f"{where}: zły styl {style!r}")
            emoji = entry.get("emoji")
            if emoji is not None and (not isinstance(emoji, str) or not emoji.strip() or len(emoji) > 64):
                raise ConfigError(f"{where}: złe 'emoji' {emoji!r}")
            when = entry.get("when")
            choices.append(Choice(label=_text(entry.get("label"), f"{where}/label", LABEL_MAX),
                                  hint=_text(entry.get("hint"), f"{where}/hint", HINT_MAX, required=False) or "",
                                  emoji=emoji, style=style,
                                  when=None if when is None else _condition(when, where),
                                  outcome=_outcome(entry, where)))
        retreat = _text(raw.get("retreat"), f"{what}/retreat", HINT_MAX, required=False)
        if len(choices) + (retreat is not None) > ROW_BUTTONS:
            raise ConfigError(f"{what}: za dużo przycisków (najwyżej {ROW_BUTTONS} z „Wycofaj się”)")
        seconds = raw.get("seconds")
        return Card(kind=DECISION, choices=tuple(choices), retreat=retreat,
                    question=_text(raw.get("question"), f"{what}/question", HINT_MAX, required=False),
                    seconds=None if seconds is None else _seconds(seconds, f"{what}/seconds"), **common)
    if "next" not in raw:
        raise ConfigError(f"{what}: karta bez przycisków potrzebuje 'next' albo 'ending'")
    return Card(kind=FIGHT if raw.get("fight") else PASSAGE, next=_outcome(raw["next"], f"{what}/next"), **common)


def parse_story(raw: Any, name: str) -> Story:
    """A story from the parsed JSON of its file; :class:`ConfigError` names what is wrong."""
    if not isinstance(raw, dict):
        raise ConfigError("plik musi zawierać obiekt")
    story_id = raw.get("id")
    if not isinstance(story_id, str) or not _ID.match(story_id):
        raise ConfigError(f"złe 'id' {story_id!r} (małe litery, cyfry, - i _)")
    cards_raw = raw.get("cards")
    if not isinstance(cards_raw, dict) or not cards_raw:
        raise ConfigError("brak kart ('cards')")
    cards = {str(card_id): _card(str(card_id), entry) for card_id, entry in cards_raw.items()}
    retreat_raw = raw.get("retreat") or {}
    if not isinstance(retreat_raw, dict):
        raise ConfigError("'retreat' musi być obiektem")
    times = raw.get("times") or {}
    if not isinstance(times, dict):
        raise ConfigError("'times' musi być obiektem")
    flags = raw.get("flags") or {}
    if not isinstance(flags, dict) or not all(isinstance(text, str) for text in flags.values()):
        raise ConfigError("'flags' musi być obiektem tekstów")
    compensation_raw = raw.get("compensation") or {}
    if not isinstance(compensation_raw, dict):
        raise ConfigError("'compensation' musi być obiektem")
    compensation = {}
    for kind in _COMPENSATED:
        entry = compensation_raw.get(kind, {})
        if not isinstance(entry, dict) or set(entry) - {"scrolls", "shards"}:
            raise ConfigError(f"compensation.{kind}: dozwolone są tylko 'scrolls' i 'shards'")
        compensation[kind] = (_whole(entry.get("scrolls", 0), f"compensation.{kind}", MAX_SCROLLS),
                              _whole(entry.get("shards", 0), f"compensation.{kind}", MAX_SHARDS))
    try:
        colour = int(str(raw.get("colour", f"#{COLOUR:06X}")).lstrip("#"), 16)
    except ValueError as exc:
        raise ConfigError(f"zły kolor {raw.get('colour')!r}") from exc
    story = Story(
        id=story_id, title=_text(raw.get("title"), "title", TITLE_MAX), colour=colour,
        weight=_whole(raw.get("weight", 1), "weight", 100),
        entry=str(raw.get("entry", "")), retreat=str(retreat_raw.get("card", "")),
        retreat_label=_text(retreat_raw.get("label", "Wycofaj się"), "retreat.label", LABEL_MAX),
        flags={str(key): value for key, value in flags.items()},
        decision_seconds=_seconds(times.get("decision", 35), "times.decision"),
        limit_seconds=_seconds(times.get("limit", 150), "times.limit"),
        fight_seconds=_seconds(times.get("fight", 4), "times.fight"),
        wait_seconds=(_seconds(times.get("wait", 600), "times.wait"),
                      _seconds(times.get("wait_debug", 15), "times.wait_debug")),
        rare_egg_class=_whole(raw.get("rare_egg_class", 900), "rare_egg_class", 1000),
        compensation=compensation, cards=cards)
    _check_graph(story)
    return story


def _check_graph(story: Story) -> None:
    """Every link leads to a card, every card can be reached, the ends are what they claim to be."""
    cards = story.cards
    entry = cards.get(story.entry)
    if entry is None or entry.kind != DECISION or len(entry.choices) != 1:
        raise ConfigError(f"'entry' ({story.entry!r}) musi być kartą z jednym przyciskiem")
    retreat = cards.get(story.retreat)
    if retreat is None or retreat.kind != ENDING:
        raise ConfigError(f"'retreat.card' ({story.retreat!r}) musi być zakończeniem")
    outcomes = [(card, outcome) for card in cards.values()
                for outcome in ([choice.outcome for choice in card.choices] + ([card.next] if card.next else []))]
    variables: dict[str, set[str]] = {}
    for _card_, outcome in outcomes:
        for key, value in outcome.all_sets():
            if isinstance(value, str):
                variables.setdefault(key, set()).add(value)
    for card, outcome in outcomes:
        for target in outcome.targets():
            names = variables.get(target[1:], set()) if target.startswith("$") else {target}
            if target.startswith("$") and not names:
                raise ConfigError(f"karta {card.id}: zmienna {target} nigdzie nie jest ustawiana")
            for name in names:
                if name not in cards:
                    raise ConfigError(f"karta {card.id}: prowadzi do nieistniejącej karty {name!r}")
    for card in cards.values():
        for check in [card.picture, card.thumbnail]:
            if check is not None and (not isinstance(check, str) or ".." in check or check.startswith(("/", "\\"))):
                raise ConfigError(f"karta {card.id}: zła nazwa obrazka {check!r}")
    # Reachable from the entry (a test or a condition may go either way; a variable any of its values).
    seen, todo = {story.entry, story.retreat}, [story.entry]
    while todo:
        card = cards[todo.pop()]
        links = [choice.outcome for choice in card.choices] + ([card.next] if card.next else [])
        for outcome in links:
            for target in outcome.targets():
                for name in (variables.get(target[1:], set()) if target.startswith("$") else {target}):
                    if name not in seen:
                        seen.add(name)
                        todo.append(name)
    unreachable = sorted(set(cards) - seen, key=lambda name: (len(name), name))
    if unreachable:
        raise ConfigError(f"karty, do których nie da się dojść: {', '.join(unreachable)}")


def load_story(path: Path) -> Story:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"nie da się odczytać pliku ({type(exc).__name__}: {exc})") from exc
    return parse_story(raw, path.name)


def load_all(directory: Path | None = None) -> tuple[list[Story], list[tuple[str, str]]]:
    """The playable stories (enabled, weight above 0) and the broken files ``(file, error)``."""
    folder = directory or STORIES_DIR
    stories, broken = [], []
    try:
        paths = sorted(folder.glob("*.json"))
    except OSError as exc:
        log.warning("Stories folder %s cannot be read: %s", folder, exc)
        return [], []
    for path in paths:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("enabled", True) is False:
                continue
            story = parse_story(raw, path.name)
        except ConfigError as exc:
            broken.append((path.name, str(exc)))
            continue
        except Exception as exc:  # noqa: BLE001 - a file nobody foresaw is broken, not the event loop
            broken.append((path.name, f"{type(exc).__name__}: {exc}"))
            continue
        if story.weight > 0:
            stories.append(story)
    ids = [story.id for story in stories]
    duplicates = {story_id for story_id in ids if ids.count(story_id) > 1}
    if duplicates:
        broken += [(f"id {story_id}", "dwie historie mają to samo 'id'") for story_id in sorted(duplicates)]
        stories = [story for story in stories if story.id not in duplicates]
    return stories, broken


def available() -> bool:
    """True when at least one story can be played (the events cog leaves the event out otherwise).  Never raises."""
    try:
        return bool(load_all()[0])
    except Exception:  # noqa: BLE001 - no story this time
        log.exception("Stories could not be read.")
        return False


async def report_broken(bot: "AlterBot", broken: Sequence[tuple[str, str]] | None = None) -> None:
    """Tell the owner about each broken story file - once per file and error.  Never raises."""
    try:
        if broken is None:
            broken = load_all()[1]
        told: set[tuple[str, str]] = getattr(bot, "_stories_told", set())
        bot._stories_told = told
        for name, error in broken:
            if (name, error) not in told:
                told.add((name, error))
                await bot.log_to_owner(LOG_BROKEN.format(file=name, error=error))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a note to the owner is never worth the event
        log.exception("Story: broken files could not be reported.")


def choose(stories: Sequence[Story], wanted: str | None = None) -> Story | None:
    """The story ``wanted`` (its id), or one drawn by the stories' weights; None when there is none."""
    if wanted:
        return next((story for story in stories if story.id == wanted.strip().lower()), None)
    if not stories:
        return None
    return random.choices(list(stories), weights=[story.weight for story in stories])[0]


# -- the odds (for balancing: tests and tools/story_odds.py) ---------------------------------

def _holds(values: Mapping[str, Any], condition: str | None) -> bool:
    if condition is None:
        return True
    if condition.startswith("!"):
        return not values.get(condition[1:])
    return bool(values.get(condition))


def ending_odds(story: Story, pick: Any) -> dict[str, Fraction]:
    """The exact chance of every ending when the player chooses with ``pick``.

    ``pick(card, choices, values) -> Choice | None`` (None: "Wycofaj się");
    ``choices`` are the buttons the card shows, ``values`` the flags and
    variables at that moment.  Time never runs out here.
    """
    result: dict[str, Fraction] = {}

    def follow(outcome: Outcome, values: dict[str, Any], chance: Fraction) -> list[tuple[str, dict[str, Any], Fraction]]:
        values = {**values, **outcome.sets}
        if outcome.chance is not None:
            odds = next((value for flag, value in outcome.chance_if if _holds(values, flag)), outcome.chance)
            return (follow(outcome.success, values, chance * odds)  # type: ignore[arg-type]
                    + follow(outcome.failure, values, chance * (1 - odds)))  # type: ignore[arg-type]
        if outcome.condition is not None:
            branch = outcome.then if _holds(values, outcome.condition) else outcome.otherwise
            return follow(branch, values, chance)  # type: ignore[arg-type]
        target = str(outcome.go)
        return [(str(values.get(target[1:], "")) if target.startswith("$") else target, values, chance)]

    def walk(card_id: str, values: dict[str, Any], chance: Fraction, steps: int) -> None:
        if steps > MAX_STEPS:
            raise ConfigError(f"historia {story.id} nie dochodzi do zakończenia")
        card = story.cards[card_id]
        if card.kind == ENDING:
            result[card_id] = result.get(card_id, Fraction(0)) + chance
            return
        if card.kind == DECISION:
            choice = pick(card, [choice for choice in card.choices if _holds(values, choice.when)], values)
            if choice is None:
                walk(story.retreat, values, chance, steps + 1)
                return
            outcome = choice.outcome
        else:
            outcome = card.next  # type: ignore[assignment]
        for target, after, odds in follow(outcome, values, chance):
            if odds:
                walk(target, after, odds, steps + 1)

    for target, values, chance in follow(story.cards[story.entry].choices[0].outcome, {}, Fraction(1)):
        walk(target, values, chance, 0)
    return result


# -- one run ---------------------------------------------------------------------------

def draw(chance: Fraction) -> bool:
    """One test of luck: exactly ``chance`` (``random.randrange(denominator) < numerator``)."""
    return random.randrange(chance.denominator) < chance.numerator


@dataclass
class Run:
    """One player's way through one story (in memory: a restart ends it)."""

    story: Story
    player: Any
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    values: dict[str, Any] = field(default_factory=dict)
    path: list[str] = field(default_factory=list)
    #: Passage cards read on the way, shown above the next card.
    above: list[Card] = field(default_factory=list)
    deadline: float = 0.0
    shown_at: float = 0.0
    #: The choices of the card on the message (key -> choice; :data:`BACK_KEY` -> None).
    offered: dict[str, Choice | None] = field(default_factory=dict)
    shown_pictures: tuple[str, ...] = ()
    message: Any = None

    def holds(self, condition: str | None) -> bool:
        if condition is None:
            return True
        if condition.startswith("!"):
            return not self.values.get(condition[1:])
        return bool(self.values.get(condition))

    def resolve(self, outcome: Outcome) -> str:
        """Follow ``outcome`` (its sets, draws and conditions) to the id of the next card."""
        while True:
            self.values.update(outcome.sets)
            if outcome.chance is not None:
                chance = next((value for flag, value in outcome.chance_if if self.holds(flag)), outcome.chance)
                outcome = outcome.success if draw(chance) else outcome.failure  # type: ignore[assignment]
            elif outcome.condition is not None:
                outcome = outcome.then if self.holds(outcome.condition) else outcome.otherwise  # type: ignore
            else:
                target = str(outcome.go)
                return str(self.values.get(target[1:], "")) if target.startswith("$") else target


def _block(card: Card) -> str:
    return "\n\n".join(part for part in (f"**{card.title}**", card.text, card.note) if part)


def page(story: Story, card: Card, run: Run | None = None, *, choices: Sequence[Choice] = (),
         retreat: bool = False, seconds: float | None = None, lines: Sequence[str] = (),
         picture: Path | None = None, thumbnail: Path | None = None) -> discord.Embed:
    """The embed of ``card``: the passages read on the way, the card, what each choice may lead to, the countdown."""
    parts = [_block(above) for above in (run.above if run is not None else ())]
    parts += ["\n\n".join(part for part in (card.text, card.note) if part)]
    if run is not None and card.kind != ENDING:
        held = [text for flag, text in story.flags.items() if run.values.get(flag)]
        if held:
            parts.append("\n".join(held))
    if choices or retreat:
        listed = [MSG_CHOICE.format(label=choice.label, hint=choice.hint) if choice.hint
                  else MSG_CHOICE_BARE.format(label=choice.label) for choice in choices]
        if retreat and card.retreat:
            listed.append(MSG_CHOICE.format(label=story.retreat_label, hint=card.retreat))
        parts.append("\n".join(([f"**{card.question}**"] if card.question else []) + listed))
    if seconds is not None:
        parts.append(MSG_DECIDE_UNTIL.format(when=ui.when(seconds)))
    if lines:
        parts.append("\n".join(lines))
    description = "\n\n".join(parts)
    while len(description) > EMBED_TEXT and len(parts) > 1:  # (the oldest passage goes first)
        parts.pop(0)
        description = "\n\n".join(parts)
    title = f"{story.title} · {card.title}"
    embed = discord.Embed(title=title[:EMBED_TITLE], description=description[:EMBED_TEXT], color=story.colour)
    if picture is not None:
        embed.set_image(url=f"attachment://{picture.name}")
    if thumbnail is not None:
        embed.set_thumbnail(url=f"attachment://{thumbnail.name}")
    return embed


def _buttons(story: Story, card: Card, choices: Sequence[Choice], step: int
             ) -> tuple[list[ui.Choice], dict[str, Choice | None]]:
    """The buttons of a decision card: a key per choice and card shown (``story:<step>:<n>``), then "Wycofaj się".

    The step is in the key so that a click meant for the card before (a double
    click, a screen that was not redrawn yet) can never be read as a choice of
    this card - discord.py forgets the old keys when the message is edited.
    """
    buttons, offered = [], {}
    for index, choice in enumerate(choices):
        key = f"{KEY_PREFIX}{step}:{index}"
        buttons.append(ui.Choice(key, choice.label, emoji=choice.emoji, style=_STYLES[choice.style]))
        offered[key] = choice
    if card.retreat:
        key = f"{KEY_PREFIX}{step}:back"
        buttons.append(ui.Choice(key, story.retreat_label, emoji="🚪", style=discord.ButtonStyle.danger))
        offered[key] = None
    return buttons, offered


async def answer_orphan(interaction: Any) -> None:
    """Acknowledge a click on a story button that is gone (the card changed meanwhile).  Never raises.

    discord.py drops such a click without a word and the player would read
    "interaction failed"; nothing is done for it.  (A click under a story that
    is over is answered by ``cogs/ui.py``.)
    """
    try:
        if interaction.type is not discord.InteractionType.component:
            return
        custom_id = str((interaction.data or {}).get("custom_id", ""))
        message = interaction.message
        if not custom_id.startswith(ui.FLOW_PREFIX + KEY_PREFIX) or message is None or not ui.is_live(message.id):
            return
        await asyncio.sleep(ORPHAN_WAIT)
        if not interaction.response.is_done():
            await ui.ack(interaction)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - an acknowledgement is never worth an error
        log.debug("Story: could not acknowledge an orphan click.", exc_info=True)


class StoryPage:
    """The ONE message of a run: shown, then edited card by card."""

    def __init__(self, scene: "Scene", run: Run) -> None:
        self.scene = scene
        self.run = run
        self.view = ui.ClickView([], only=[run.player], allow=self._allow)
        self.busy = True
        #: How many cards were shown (part of the buttons' keys, see :func:`_buttons`).
        self.step = 0

    async def _allow(self, interaction: Any, key: str) -> str | None:
        """Clicks meant for the card before (or made while the next one is being shown) are only acknowledged."""
        if self.busy or time.monotonic() < self.run.shown_at + CLICK_GUARD or key not in self.run.offered:
            return ui.DROP
        return None

    async def show(self, card: Card, *, choices: Sequence[Choice] = (), seconds: float | None = None,
                   lines: Sequence[str] = ()) -> None:
        """Put ``card`` on the message (the first call posts it).  A failed edit is logged; the run goes on."""
        run, story = self.run, self.run.story
        self.busy = True
        picture = story.picture(card.picture)
        thumbnail = story.picture(card.thumbnail)
        files = [path for path in (picture, thumbnail) if path is not None]
        self.step += 1
        buttons, offered = _buttons(story, card, choices, self.step) if card.kind == DECISION else ([], {})
        embed = page(story, card, run, choices=choices, retreat=bool(offered), seconds=seconds, lines=lines,
                     picture=picture, thumbnail=thumbnail)
        run.offered = offered
        self.view.pending()  # (clicks queued for the card before are dropped: their keys are gone anyway)
        self.view.replace_choices(buttons)
        names = tuple(path.name for path in files)
        try:
            if run.message is None:
                run.message = await self.view.send(self.scene.channel, embed=embed, file_paths=files or None,
                                                   allowed_mentions=discord.AllowedMentions.none())
            else:
                new_files = names != run.shown_pictures

                def build() -> dict[str, Any]:
                    built: dict[str, Any] = {"embed": embed, "view": self.view}
                    if new_files:  # (a fresh file for every attempt: they are single-use)
                        built["attachments"] = [discord.File(str(path)) for path in files]
                    return built

                await io.retry(lambda: run.message.edit(**build()), what="edit of a story page")
            run.shown_pictures = names
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the story goes on; the player may see the next card
            log.warning("Story %s: card %s could not be shown (%s: %s).", story.id, card.id,
                        type(exc).__name__, exc)
        run.shown_at = time.monotonic()
        self.busy = False

    async def choice(self, deadline: float) -> tuple[bool, Choice | None]:
        """The player's click on the card shown, until ``deadline`` (monotonic).

        ``(True, choice)``, ``(True, None)`` for "Wycofaj się", ``(False, None)``
        when the time ran out.
        """
        while True:
            click = await self.view.next(max(0.0, deadline - time.monotonic()))
            if click is None:
                return False, None
            if click.key in self.run.offered:
                self.busy = True
                return True, self.run.offered[click.key]

    async def close(self, card: Card, lines: Sequence[str]) -> None:
        """The last page: the ending with its reward - no buttons but "Wróć do Panelu gry" (the event's end)."""
        run, story = self.run, self.run.story
        picture, thumbnail = story.picture(card.picture), story.picture(card.thumbnail)
        await self.view.close(embed=page(story, card, run, lines=lines, picture=picture, thumbnail=thumbnail),
                              **events._closing(self.scene))


async def spawn_story(scene: "Scene", wanted: str | None = None) -> bool:
    """One story event: the announcement, the first volunteer's run, its reward.  True when somebody played.

    A broken story file is left out and the owner is told; :class:`ConfigError`
    when no story can be played (the events cog tells the owner).
    """
    bot = scene.bot
    stories, broken = load_all()
    await report_broken(bot, broken)
    story = choose(stories, wanted)
    if story is None:
        raise ConfigError(f"brak historii {wanted!r}" if wanted else "brak historii do pokazania")
    log.info("Story event: %s.", story.id)
    entry = story.cards[story.entry]
    enter = entry.choices[0]
    picture = story.picture(entry.picture)
    embed = page(story, entry, picture=picture)
    seconds = timing.timeout(story.wait_seconds[1] if bot.debug else story.wait_seconds[0])
    async with ui.ClickView([ui.Choice(ENTER_KEY, enter.label, emoji=enter.emoji or None,
                                       style=discord.ButtonStyle.primary)]) as view:
        await view.send(scene.channel, embed=events._with_line(embed, events._until(seconds)), file_path=picture)
        player = await events._volunteer(scene, view, seconds)
        await view.close(embed=embed if player is None
                         else events._with_line(embed, MSG_PLAYER.format(mention=player.mention)))
        await events._answer_late_clicks(view, MSG_TOO_LATE, chosen=player)
    if player is None:
        await scene.send(MSG_NOBODY.format(title=story.title), **events._closing(scene))
        return False
    run = Run(story=story, player=player)
    run.deadline = time.monotonic() + timing.timeout(story.limit_seconds)
    await play(scene.with_author(player), run, enter.outcome)
    return True


async def play(scene: "Scene", run: Run, first: Outcome) -> Card:
    """Lead ``run`` from ``first`` to an ending; pay it.  Returns the ending card."""
    story = run.story
    page_ = StoryPage(scene, run)
    try:
        card_id = run.resolve(first)
        for _step in range(MAX_STEPS):
            card = story.cards.get(card_id)
            if card is None:  # (a variable used before anything set it)
                raise ConfigError(f"historia {story.id}: po kartach {' > '.join(run.path)} nie ma karty {card_id!r}")
            run.path.append(card.id)
            if card.kind == PASSAGE:
                run.above.append(card)
                card_id = run.resolve(card.next)  # type: ignore[arg-type]
                continue
            if card.kind == FIGHT:
                await page_.show(card)
                run.above = []
                await timing.pause(story.fight_seconds)
                card_id = run.resolve(card.next)  # type: ignore[arg-type]
                continue
            if card.kind == DECISION:
                choices = [choice for choice in card.choices if run.holds(choice.when)]
                left = run.deadline - time.monotonic()
                seconds = min(timing.timeout(card.seconds or story.decision_seconds), left)
                if seconds <= 0:
                    log.info("Story %s: %s ran out of time before card %s.", story.id, run.player, card.id)
                    card_id = story.retreat
                    continue
                until = time.monotonic() + seconds  # (the countdown shown and the wait end together)
                await page_.show(card, choices=choices, seconds=seconds)
                run.above = []
                clicked, choice = await page_.choice(until)
                card_id = story.retreat if choice is None else run.resolve(choice.outcome)
                if not clicked:
                    log.info("Story %s: %s did not decide on card %s in time.", story.id, run.player, card.id)
                continue
            # An ending.
            log.info("Story %s: %s reached ending %s (%s).", story.id, run.player, card.id, " > ".join(run.path))
            if card.reward is None:
                await page_.show(card)  # (its picture goes on the message; the close keeps it)
                await page_.close(card, [])
                return card
            await page_.show(card, lines=[MSG_REWARD_BEING_PAID])
            lines = await pay(scene, run, card)
            await page_.close(card, [MSG_REWARD, *lines] if lines else [])
            return card
        raise ConfigError(f"historia {story.id} nie doszła do zakończenia po {MAX_STEPS} kartach")
    finally:
        await page_.view.close()


# -- the reward ------------------------------------------------------------------------

def _records(bot: "AlterBot") -> list[dict[str, Any]]:
    data = bot.store.story.load()
    records = data.get("records") if isinstance(data, dict) else None
    return [record for record in records if isinstance(record, dict)] if isinstance(records, list) else []


def _save_record(bot: "AlterBot", record: dict[str, Any]) -> Exception | None:
    """Write ``record`` (replacing the one with its id) into ``data/story.json``; the error when that failed."""
    try:
        records = [kept for kept in _records(bot) if kept.get("id") != record["id"]]
        records.append(record)
        bot.store.story.save({"records": records[-KEPT_RECORDS:]})
        return None
    except Exception as exc:  # noqa: BLE001 - the payment goes on without the note
        log.exception("Story: the payment record could not be saved.")
        return exc


async def pay(scene: "Scene", run: Run, card: Card) -> list[str]:
    """Pay the reward of the ending ``card`` to the run's player; the lines that say what he got.  Never raises.

    Each part on its own: a part that fails does not stop the others and is
    reported to the owner (with a ping).  An egg with no room anywhere and a
    level nobody can take are paid with the story's ``compensation``.
    """
    bot, story, reward = scene.bot, run.story, card.reward
    assert reward is not None
    player = run.player
    player_id = int(getattr(player, "id", player))
    record = {"id": run.id, "story": story.id, "player": player_id, "ending": card.id, "state": PAYING,
              "reward": reward.text(), "at": int(time.time())}
    error = _save_record(bot, record)
    if error is not None:
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_NOT_SAVED.format(story=story.title, error=type(error).__name__,
                                                        player_id=player_id, ending=card.id))
    lines: list[str] = []
    failed: list[str] = []
    scrolls, shards = reward.scrolls, reward.shards

    async def attempt(what: str, step: Any) -> Any:
        try:
            return await step()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one part must not cost the others
            log.exception("Story %s: %s for %s failed.", story.id, what, player_id)
            failed.append(what)
            return None

    eggs = [("egg", 0)] * reward.eggs + [("rare_egg", story.rare_egg_class)] * reward.rare_eggs
    if eggs:
        state = await attempt("ozdoby jaj", lambda: pets._cosmetic_state(bot))
        cosmetics, frames = state if state is not None else (False, False)
        for kind, min_class in eggs:
            name = EGG_NAMES[kind]

            async def place(min_class: int = min_class) -> Any:
                egg = pets.roll_egg(player, cosmetics=cosmetics, frames=frames, min_class=min_class)
                return await pets.place_egg(scene, player, egg, pets.EGG_ANYWHERE)

            placed = await attempt(name, place)
            if placed is None:
                continue
            if placed.done:
                lines.append(MSG_GOT_EGG.format(what=name.capitalize(),
                                                where=EGG_WHERE.get(placed.status, "jest Twoje").format(
                                                    place=placed.place)))
            else:
                more_scrolls, more_shards = story.compensation[kind]
                scrolls, shards = scrolls + more_scrolls, shards + more_shards
                lines.append(MSG_NO_ROOM.format(what=name.capitalize(),
                                                instead=instead_text(more_scrolls, more_shards)))
    for _level in range(reward.pet_level):
        notes: list[str] = []
        grown = await attempt("awans towarzysza", lambda: pets.level_up_pet(scene, player_id, aura_note=notes))
        if grown:
            lines.append(MSG_GOT_LEVEL)
            lines += notes
        elif grown is not None:
            more_scrolls, more_shards = story.compensation["pet_level"]
            scrolls, shards = scrolls + more_scrolls, shards + more_shards
            lines.append(MSG_NO_LEVEL.format(instead=instead_text(more_scrolls, more_shards)))
    if scrolls and await attempt(scrolls_text(scrolls), lambda: _added(pets.assign_scroll(scene, scrolls, player_id))):
        lines.append(MSG_GOT_COUNT.format(count=scrolls_text(scrolls)))
    if shards and await attempt(shards_text(shards), lambda: _added(pets.assign_shard(scene, shards, player_id))):
        lines.append(MSG_GOT_COUNT.format(count=shards_text(shards)))
    if reward.items:
        ready = await attempt("magazyn przedmiotów", lambda: items.table_ready(bot))
        given = False
        for key, count in reward.items:
            item = items.BY_KEY[key]
            if ready is False:  # (the store is not there: the owner gives it by hand)
                log.warning("Story %s: %s for %s left out - the item store is not there.", story.id, key, player_id)
                failed.append(item.name)
                continue
            if not ready:
                continue
            if await attempt(item.name, lambda item=item, count=count: items.grant(bot, player_id, item, count)) is None:
                continue
            given = True
            lines.append(MSG_GOT_ITEM.format(emoji=item.emoji, name=item.name,
                                             count=f" ×{count}" if count > 1 else ""))
        if given:
            lines.append(items.DROP_HINT)
    if reward.xp:
        if expsum.add_file_exp(bot, player_id, reward.xp):
            lines.append(MSG_GOT_XP.format(xp=reward.xp))
        else:
            failed.append(f"{reward.xp} XP")
    record.update(state=PAID, granted=lines, failed=failed)
    _save_record(bot, record)
    if failed:
        lines.append(MSG_GOT_FAILED.format(what=", ".join(failed)))
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_REWARD_FAILED.format(story=story.title, player_id=player_id, ending=card.id,
                                                            what=", ".join(failed)), ping=True)
    return lines


async def _added(awaitable: Any) -> bool:
    """A counter of ``pets`` given: True, or an error (the counters answer False when nothing was written)."""
    if not await awaitable:
        raise RuntimeError("the counter was not written")
    return True


async def after_restart(bot: "AlterBot") -> None:
    """Tell the owner about a payment a restart interrupted (once).  Never raises."""
    try:
        records = _records(bot)
        cut = [record for record in records if record.get("state") == PAYING]
        for record in cut:
            await bot.log_to_owner(LOG_PAYMENT_INTERRUPTED.format(
                story=record.get("story"), ending=record.get("ending"), player_id=record.get("player"),
                reward=record.get("reward")), ping=True)
            record["state"] = INTERRUPTED
        if cut:
            bot.store.story.save({"records": records})
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a note to the owner is never worth the event loop
        log.exception("Story: the payments left by the previous run could not be checked.")
