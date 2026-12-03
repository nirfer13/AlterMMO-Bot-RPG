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
#: A server's own emoji (``<:name:id>``, animated ``<a:name:id>``) - anything else must be a short Unicode emoji:
#: Discord refuses the whole panel for a button with a bad one, at every draw (review 2026-12-03).
CUSTOM_EMOJI = re.compile(r"<a?:\w{2,32}:\d{15,21}>")
MAX_EMOJI = 12

LOG_BROKEN = ("Warianty wyprawy (`config/expeditions.json`): {error} - ten wariant się nie losuje, dopóki plik nie "
              "zostanie poprawiony (Mroczny las działa jak zawsze).")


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

    @property
    def is_forest(self) -> bool:
        return self.id == FOREST_ID

    def picture(self, number: int) -> Path | None:
        """Its picture ``number`` (``0``: the entry, ``1``: nobody went in), None when there is none."""
        try:
            found = sorted(path for path in self.folder.iterdir()
                           if path.stem == str(number) and path.suffix.lower() in PICTURE_SUFFIXES
                           and path.is_file() and path.stat().st_size > 0)
        except OSError:  # no such folder (yet)
            return None
        return found[0] if found else None


def forest(weight: float = 3.0) -> Place:
    """The Mroczny las itself (its texts live in ``features/events.py``, as they always did)."""
    from . import events

    return Place(id=FOREST_ID, title=events.HUNTING_TITLE, description=events.HUNTING_DESCR,
                 button=events.HUNTING_BUTTON, emoji=events.TREE, entered=events.MSG_FOREST_ENTERED,
                 nobody=events.MSG_HUNTING_NOBODY, color=0x003616, weight=weight, folder=FOREST_PICTURES)


def _variant(raw: Any, index: int, seen: set[str]) -> Place:
    """One variant of the file, checked strictly (ValueError with a Polish reason)."""
    where = f"wariant nr {index}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} musi być obiektem")
    unknown = sorted(set(raw) - KEYS - {key for key in raw if str(key).startswith("_")})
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
    return Place(id=place_id, weight=float(weight), color=value, folder=PICTURES_DIR / place_id, **texts)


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
            place = _variant(item, index, seen)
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
