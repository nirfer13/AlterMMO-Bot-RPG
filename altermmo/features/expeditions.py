"""Variants of the Mroczny las event: the same free hunt, entered somewhere else (owner, 2026-12-03).

Owner: "Przygotuj też inne warianty czegoś takiego jak wejście do lasu, czyli
na przykład wejście do jakiegoś lochu, do jakiejś twierdzy itd.  Może 5
różnych wariantów i prompty do generowania obrazków pod nie."

* The event type stays ``EventType.HUNTING`` (its weights in the events cog);
  when it is drawn, :func:`choose` picks WHERE it happens: the Mroczny las
  itself (:data:`FOREST_ID`, weight ``forest_weight`` of the file) or one of
  the variants of ``config/expeditions.json`` (their ``weight``).  The file is
  read every time (no restart needed) and checked strictly: a broken variant
  is left out and the owner is told once (:func:`report_broken`); a broken
  file leaves only the forest.
* A variant is drawn only once the owner has supplied its entry picture
  (``assets/events/expeditions/<id>/0.png`` - or ``.jpg`` ...; ``1.png`` is
  the optional "nobody went in" picture).  The folder is looked at every time,
  so the first picture switches a variant on without a restart - like the
  companion training.  The forest is always there.
* The mechanics are the forest's: the first player who clicks gets a free hunt
  against an ordinary monster (others may join), 4 % a rare one.  Only the
  loot differs: the Martwa Gałązka keeps dropping ONLY in the forest (owner,
  2026-11-29: "tylko i wyłącznie z potworów, które się pojawiają podczas
  eksploracji lasu"), a variant's monsters drop the ordinary world loot.
  ``forest_weight`` 3 against five variants of weight 1 keeps the forest - and
  the Gałązka - about as frequent as before the owner's change of 2026-12-03
  (the forest weighed 1 of 12 then; the hunting slot weighs 3 of 14 now and the
  forest is 3/8 of it).
* ``!SpawnEvent hunting <id>`` calls one place (``las`` the forest).
* **The special monster of a place** (owner, 2026-12-03: "Do każdej lokacji jest też jeden wyjątkowy
  potwór"): a variant's optional ``monster`` (:class:`SpecialMonster`: name, line, ``chance_percent``,
  ``rarity``).  It comes only once its picture ``assets/events/expeditions/<id>/2.png`` is there; then, in
  that place's hunt, one draw with its chance replaces the ordinary monster (its picture, name and line;
  its rarity - by default 2, unikalny); its loot is drawn from ``items.special_source(<id>)``, so drops of
  its own can be added later (a part of "world").  A broken ``monster`` leaves only the monster out.
  ``!SpawnEvent hunting <id>!`` (a trailing "!") brings it for sure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from ..settings import ASSETS_DIR, CONFIG_DIR

if TYPE_CHECKING:
    from ..bot import AlterBot

log = logging.getLogger(__name__)

CONFIG_FILE = CONFIG_DIR / "expeditions.json"
PICTURES_DIR = ASSETS_DIR / "events" / "expeditions"
FOREST_PICTURES = ASSETS_DIR / "events" / "hunting"
PICTURE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
#: The forest's id (``!SpawnEvent hunting las``); no variant may take it.
FOREST_ID = "las"
#: Discord: a button label has at most 80 characters, an embed title 256; ours stay short.
MAX_BUTTON = 40
MAX_TITLE = 200
MAX_TEXT = 1000
KEYS = frozenset({"id", "weight", "title", "description", "button", "emoji", "entered", "nobody", "color"})
#: Keys a variant may have (:class:`SpecialMonster`).
OPTIONAL_KEYS = frozenset({"monster"})
MONSTER_KEYS = frozenset({"name", "line", "chance_percent", "rarity"})
#: The special monster's defaults: 15 % of its place's hunts, rarity 2 (unikalny: 9-12 words, the epic loot).
MONSTER_CHANCE = 15.0
MONSTER_RARITY = 2
MONSTER_RARITIES = (0, 1, 2)
MAX_MONSTER_NAME = 60
#: The special monster's picture: ``2.*`` in its place's folder (0 the entry, 1 nobody went in).
MONSTER_PICTURE = 2
#: A server's own emoji (``<:name:id>``, animated ``<a:name:id>``) - anything else must be a short Unicode emoji:
#: Discord refuses the whole panel for a button with a bad one, at every draw (review 2026-12-03).
CUSTOM_EMOJI = re.compile(r"<a?:\w{2,32}:\d{15,21}>")
MAX_EMOJI = 12

LOG_BROKEN = ("Warianty wyprawy (`config/expeditions.json`): {error} - ten wariant się nie losuje, dopóki plik nie "
              "zostanie poprawiony (Mroczny las działa jak zawsze).")


def _picture_in(folder: Path, number: int) -> Path | None:
    """The picture ``number`` (``0.png``, ``1.jpg`` ...) of ``folder``, None when there is none."""
    try:
        found = sorted(path for path in folder.iterdir()
                       if path.stem == str(number) and path.suffix.lower() in PICTURE_SUFFIXES
                       and path.is_file() and path.stat().st_size > 0)
    except OSError:  # no such folder (yet)
        return None
    return found[0] if found else None


@dataclass(frozen=True)
class SpecialMonster:
    """The special monster of an expedition place (``monster`` of its variant)."""
    place_id: str
    name: str
    line: str
    #: Percent of its place's hunts it comes in (one draw), 0-100.
    chance: float
    #: The rarity it is fought as (0-2: words, time, loot table).
    rarity: int
    #: Its place's folder; its picture is ``2.*`` there.
    folder: Path

    def picture(self) -> Path | None:
        """Its picture (None: not supplied yet - then it never comes)."""
        return _picture_in(self.folder, MONSTER_PICTURE)

    @property
    def active(self) -> bool:
        return self.chance > 0 and self.picture() is not None


@dataclass(frozen=True)
class Place:
    """Where a hunting event happens: the forest or a variant."""
    id: str
    title: str
    description: str
    button: str
    emoji: str
    entered: str
    nobody: str
    color: int
    weight: float
    #: The folder of its pictures: ``0.*`` the entry (required), ``1.*`` nobody went in (optional).
    folder: Path
    #: Its special monster (None: none - the forest, a variant without one or with a broken one).
    monster: SpecialMonster | None = None

    @property
    def is_forest(self) -> bool:
        return self.id == FOREST_ID

    def picture(self, number: int) -> Path | None:
        """Its picture ``number`` (``0``: the entry, ``1``: nobody went in, ``2``: its monster), None when there is none."""
        return _picture_in(self.folder, number)

    @property
    def active_monster(self) -> SpecialMonster | None:
        """Its special monster when it can come now (its picture is there), else None."""
        return self.monster if self.monster is not None and self.monster.active else None


def forest(weight: float = 3.0) -> Place:
    """The Mroczny las itself (its texts live in ``features/events.py``, as they always did)."""
    from . import events

    return Place(id=FOREST_ID, title=events.HUNTING_TITLE, description=events.HUNTING_DESCR,
                 button=events.HUNTING_BUTTON, emoji=events.TREE, entered=events.MSG_FOREST_ENTERED,
                 nobody=events.MSG_HUNTING_NOBODY, color=0x003616, weight=weight, folder=FOREST_PICTURES)


def _monster(raw: Any, place_id: str, folder: Path) -> SpecialMonster:
    """The ``monster`` of the variant ``place_id``, checked strictly (ValueError with a Polish reason)."""
    where = f"potwór wariantu `{place_id}`"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} musi być obiektem")
    unknown = sorted(map(str, set(raw) - MONSTER_KEYS - {key for key in raw if str(key).startswith("_")}))
    if unknown:
        raise ValueError(f"{where}: nieznane pola {', '.join(unknown)}")
    missing = sorted(MONSTER_KEYS - {"chance_percent", "rarity"} - set(raw))
    if missing:
        raise ValueError(f"{where}: brak pól {', '.join(missing)}")
    name, line = raw["name"], raw["line"]
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_MONSTER_NAME:
        raise ValueError(f"{where}: `name` musi być niepustym tekstem (do {MAX_MONSTER_NAME} znaków)")
    if not isinstance(line, str) or not line.strip() or len(line) > MAX_TEXT:
        raise ValueError(f"{where}: `line` musi być niepustym tekstem (do {MAX_TEXT} znaków)")
    chance = raw.get("chance_percent", MONSTER_CHANCE)
    if isinstance(chance, bool) or not isinstance(chance, (int, float)) or not 0 <= chance <= 100:
        raise ValueError(f"{where}: `chance_percent` to liczba od 0 do 100")
    rarity = raw.get("rarity", MONSTER_RARITY)
    if isinstance(rarity, bool) or rarity not in MONSTER_RARITIES:
        raise ValueError(f"{where}: `rarity` to 0, 1 albo 2")
    return SpecialMonster(place_id=place_id, name=name.strip(), line=line.strip(), chance=float(chance),
                          rarity=int(rarity), folder=folder)


def _variant(raw: Any, index: int, seen: set[str], problems: list[str] | None = None) -> Place:
    """One variant of the file, checked strictly (ValueError with a Polish reason).

    A broken ``monster`` is no reason to leave the place out: its problem goes to ``problems`` and the
    place comes without its monster.
    """
    where = f"wariant nr {index}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} musi być obiektem")
    unknown = sorted(map(str, set(raw) - KEYS - OPTIONAL_KEYS - {key for key in raw if str(key).startswith("_")}))
    if unknown:
        raise ValueError(f"{where}: nieznane pola {', '.join(map(str, unknown))}")
    missing = sorted(KEYS - set(raw))
    if missing:
        raise ValueError(f"{where}: brak pól {', '.join(missing)}")
    place_id = raw["id"]
    if not isinstance(place_id, str) or not place_id.isascii() or not place_id.isalnum() or place_id != place_id.lower():
        raise ValueError(f"{where}: `id` to małe litery i cyfry bez polskich znaków")
    where = f"wariant `{place_id}`"
    if place_id == FOREST_ID or place_id in seen:
        raise ValueError(f"{where}: to `id` jest już zajęte")
    texts = {}
    for key, limit in (("title", MAX_TITLE), ("description", MAX_TEXT), ("button", MAX_BUTTON), ("emoji", 40),
                       ("entered", MAX_TEXT), ("nobody", MAX_TEXT)):
        value = raw[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"{where}: `{key}` musi być niepustym tekstem (do {limit} znaków)")
        texts[key] = value
    if not is_emoji(texts["emoji"]):
        raise ValueError(f"{where}: `emoji` to jedno emoji (np. ⛓️) albo emotka serwera <:nazwa:id>")
    rest = texts["entered"].replace("{mention}", "")
    if texts["entered"].count("{mention}") != 1 or "{" in rest or "}" in rest:
        raise ValueError(f"{where}: `entered` musi zawierać dokładnie jedno {{mention}} (i żadnych innych klamer)")
    weight = raw["weight"]
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 <= weight <= 100:
        raise ValueError(f"{where}: `weight` to liczba od 0 do 100")
    color = raw["color"]
    try:
        value = int(color, 16) if isinstance(color, str) else None
    except ValueError:
        value = None
    if value is None or not 0 <= value <= 0xFFFFFF:
        raise ValueError(f"{where}: `color` to kolor jak \"0x7a3a12\"")
    folder = PICTURES_DIR / place_id
    monster = None
    if "monster" in raw:
        try:
            monster = _monster(raw["monster"], place_id, folder)
        except ValueError as exc:
            if problems is not None:
                problems.append(str(exc))
    return Place(id=place_id, weight=float(weight), color=value, folder=folder, monster=monster, **texts)


def is_emoji(text: str) -> bool:
    """A server's emoji (:data:`CUSTOM_EMOJI`) or a short Unicode one: no ASCII letters, digits, spaces or punctuation."""
    if CUSTOM_EMOJI.fullmatch(text):
        return True
    return 0 < len(text) <= MAX_EMOJI and all(ord(char) > 0x7F for char in text) and not any(
        char.isspace() or char.isalnum() for char in text)


def load(path: Path | None = None) -> tuple[float, list[Place], list[str]]:
    """``(forest_weight, variants, problems)`` of the file; never raises (a broken file: only the forest)."""
    path = path or CONFIG_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))  # (a BOM of a Windows editor is fine)
    except FileNotFoundError:
        return 3.0, [], []
    except (OSError, ValueError, RecursionError) as exc:
        return 3.0, [], [f"plik nie daje się odczytać ({type(exc).__name__}: {exc})"]
    if not isinstance(raw, dict) or not isinstance(raw.get("variants"), list):
        return 3.0, [], ["plik musi być obiektem z listą `variants`"]
    forest_weight = raw.get("forest_weight", 3)
    problems: list[str] = []
    if isinstance(forest_weight, bool) or not isinstance(forest_weight, (int, float)) or not 0 < forest_weight <= 100:
        problems.append("`forest_weight` to liczba większa od 0, najwyżej 100 (na razie przyjmuję 3)")
        forest_weight = 3
    variants: list[Place] = []
    seen: set[str] = set()
    for index, item in enumerate(raw["variants"], start=1):
        try:
            place = _variant(item, index, seen, problems)
        except ValueError as exc:
            problems.append(str(exc))
            continue
        seen.add(place.id)
        variants.append(place)
    return float(forest_weight), variants, problems


def places(path: Path | None = None) -> tuple[list[Place], list[str]]:
    """Every place that can be played right now - the forest first, then the variants with an entry picture."""
    forest_weight, variants, problems = load(path)
    return [forest(forest_weight), *(place for place in variants if place.picture(0) is not None)], problems


def choose(candidates: Sequence[Place], wanted: str | None = None) -> Place | None:
    """The place ``wanted`` (its id), or one drawn by the weights; None when ``wanted`` is unknown."""
    if wanted:
        return next((place for place in candidates if place.id == wanted.strip().lower()), None)
    drawable = [place for place in candidates if place.weight > 0]
    if len(drawable) <= 1:
        return drawable[0] if drawable else candidates[0]
    return random.choices(drawable, weights=[place.weight for place in drawable])[0]


def rolls_monster(place: Place, *, forced: bool = False) -> SpecialMonster | None:
    """The special monster that comes to ``place``'s hunt now, or None (the ordinary one).

    One ``random.random()`` only when the place has an active monster (:attr:`Place.active_monster`) - every
    other place draws exactly what it always did.  ``forced``: it comes for sure (``!SpawnEvent hunting <id>!``).
    """
    monster = place.active_monster
    if monster is None:
        return None
    if forced:
        return monster
    return monster if random.random() * 100 < monster.chance else None


async def report_broken(bot: "AlterBot", problems: Sequence[str]) -> None:
    """Tell the owner about each problem of the file - once per problem.  Never raises."""
    try:
        told: set[str] = getattr(bot, "_expeditions_told", set())
        bot._expeditions_told = told
        for problem in problems:
            if problem not in told:
                told.add(problem)
                await bot.log_to_owner(LOG_BROKEN.format(error=problem))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a note to the owner is never worth the event
        log.exception("Expeditions: problems of the file could not be reported.")
