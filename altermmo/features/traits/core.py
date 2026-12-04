"""Charakter towarzysza - the core: the registry, the config, the roll, the stores and the hook points.

The owner's decisions of 2026-12-04 (final):

* A companion gets ONE character trait when its egg hatches (``pets._grow_in`` at level 0, where the
  auras are rolled): :data:`DEFAULTS` ``chance_percent`` (50) that it has one of the 16 traits of
  :data:`TRAITS` - every trait equally likely - otherwise it is "Neutralny" (stored as :data:`NEUTRAL`).
  Only new hatchings: a pet that hatched before has an empty ``PETS.TRAIT`` and stays as it was (no line
  in its window).  The trait is fixed for life (no item changes it, for now).
* It works ONLY while the pet is the player's present active pet - at his side, not in the stable, not on
  a mission, not injured or resting (:func:`active_traits`, the rule of ``pets._present_pet``).  The
  traits of the missions read the sent pet's own ``PETS`` row instead (:mod:`.static`: the send and the
  board must compute the same chance).
* Everybody can see it: ``!towarzysz`` (also ``!towarzysz @gracz``), the legendary lobby's roster.
* Every number is in ``config/petTraits.json`` (:func:`config`: read on use, the code's
  :data:`DEFAULTS` for whatever is missing or wrong).
* All the slow a trait changes goes through :func:`clamp_slow`: a fighter's total slow is never below
  ``min_slow`` (-10).  Flat trait numbers are never multiplied by the bond (they are added after
  ``pets.get_pet_skills``).

How a fight uses this module (the call sites are wired already - a trait group writes only its behaviour):

1. :func:`fight_start` once before the countdown, right after the 100-letnie wino and the potions are
   poured (``boss.single_fight`` / ``boss.group_fight``, ``daily.hunt_mobs``, ``tower.tower_fight``,
   ``deity._fight``).  It reads the fighters' traits (one statement), runs the ``before`` hooks
   (:func:`register_before`), applies the "next fight notes" (:func:`add_note`), clamps every fighter's
   ``SLOW_PERC`` and posts the trait lines (one message, before the countdown).  It returns the
   :class:`TraitFight` of this fight.
2. In the rounds: :meth:`TraitFight.pick` instead of ``random.choice(players)`` (the prompt weights,
   :func:`register_prompt_weight`) and :meth:`TraitFight.first_round_seconds` for the boss's first word
   (:func:`register_first_round`).
3. Once the fight is decided: :meth:`TraitFight.finish` runs the ``after`` hooks (:func:`register_after`);
   their lines go INSIDE the closing message - appended to the loss message
   (:meth:`TraitFight.closing_text`) or into each fighter's drop embed (:func:`rewards` around the drops:
   ``rand_loot`` asks :func:`lines_for_drop`).  :meth:`TraitFight.close` at the very end (deferred effects).
4. Shared rewards (:func:`rewards` around the drops of several players: :func:`settle_shared_loot` runs
   before the last drop embed - its lines go into that embed): :func:`register_shared_loot`.
5. The boss's contest window (``boss.single_init``): :func:`contest_seconds` (:func:`register_contest`).

Nothing of this ever raises into a fight: a hook that fails is logged and skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import math
import random
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence

import discord

from ...settings import CONFIG_DIR

if TYPE_CHECKING:  # pragma: no cover
    from ...bot import AlterBot
    from ...core.scene import Scene

log = logging.getLogger(__name__)

# -- the registry ----------------------------------------------------------------------------------

#: The ``PETS`` column (and the album's copy): '' = never rolled (hatched before 2026-12-04), :data:`NEUTRAL`
#: = rolled without a trait, else an id of :data:`TRAITS`.
TRAIT_COLUMN = "trait"
TRAIT_COLUMNS: tuple[str, ...] = (TRAIT_COLUMN,)
TRAIT_DEFINITION = "VARCHAR(16) NOT NULL DEFAULT ''"
#: What a pet rolled without a trait stores (shown as "Neutralny"; no effect at all).
NEUTRAL = "neutralny"


@dataclass(frozen=True)
class Trait:
    #: The stored id (lower-case ASCII, at most 16 characters).
    id: str
    #: The Polish name, as the players read it.
    name: str
    emoji: str
    #: One line - the upside and the drawback, in the third person (other players read it too:
    #: ``!towarzysz @gracz``); ``{key}`` fields are the trait's numbers of the config (:func:`describe`,
    #: Polish number format), ``{s_key}`` the same number signed once with its percent ("+10%" / "-10%").
    description: str


#: The 16 traits (owner, 2026-12-04; "Łakomczuch" and "Samotnik" were turned down).  Equal chances.
TRAITS: dict[str, Trait] = {trait.id: trait for trait in (
    Trait("podroznik", "Podróżnik", "🧭",
          "{s_mission_bonus} szansy powodzenia zleceń, ale w walce spowolnienie ×{slow_factor}."),
    Trait("narwany", "Narwany", "💢",
          "Gdy jego właściciel atakuje bossa, rywale mają tylko {contest_seconds} s na zgłoszenie - ale pierwsze "
          "słowo walki z bossem trzeba wpisać w {first_word_seconds} s."),
    Trait("miksturoholik", "Miksturoholik", "🍾",
          "Przed walką potrafi sam wypić miksturę albo wino z sakwy właściciela ({chance_percent}% szans)."),
    Trait("prowodyr", "Prowodyr", "📣",
          "W walkach drużynowych słowa trafiają do jego właściciela częściej (×{weight})."),
    Trait("niesmialy", "Nieśmiały", "🙈",
          "W walkach drużynowych słowa trafiają do jego właściciela rzadziej (×{weight})."),
    Trait("atencjusz", "Atencjusz", "🎈",
          "Raz dziennie domaga się zabawy: zabawa daje jego właścicielowi {s_played_slow} spowolnienia w "
          "następnej walce, zignorowanie {s_ignored_slow}."),
    Trait("len", "Leń", "💤",
          "Po walce czasem zasypia na {rest_hours} h ({rest_chance_percent}% szans), ale wyspany daje "
          "{s_rested_slow} spowolnienia w pierwszej walce."),
    Trait("kleptoman", "Kleptoman", "🦝",
          "Przy wspólnych nagrodach potrafi komuś podwędzić przedmiot ({steal_chance_percent}% szans) - "
          "ale bywa przyłapany."),
    Trait("hojny", "Hojny", "🎁",
          "Przy wspólnych nagrodach czasem odda komuś przedmiot ({give_chance_percent}% szans), ale w walkach "
          "drużynowych {s_drop_boost} rzadszego dropu."),
    Trait("towarzyski", "Towarzyski", "🤝",
          "W walce drużynowej {s_group_slow} spowolnienia dla każdego, w pojedynkę {s_solo_slow}."),
    Trait("pamietliwy", "Pamiętliwy", "🐘",
          "Po przegranej {s_lost_slow} spowolnienia w następnej walce, po wygranej {s_won_slow}."),
    Trait("hazardzista", "Hazardzista", "🎲",
          "Wielki sukces w zleceniach ×{great_factor} częściej, ale {s_mission_bonus} szansy powodzenia."),
    Trait("szperacz", "Szperacz", "🔍",
          "{s_drop_boost} rzadszego dropu w każdej walce, ale {s_slow} spowolnienia."),
    Trait("alchemik", "Alchemik", "⚗️",
          "Wypita mikstura zostaje na następną walkę w {keep_chance_percent}% przypadków, ale daje "
          "{s_potion_bonus} zamiast +10%."),
    Trait("sknera", "Sknera", "💰",
          "Wędrowny kupiec sprzedaje jego właścicielowi {merchant_discount_percent}% taniej, ale zwoje ze zleceń "
          "×{mission_scroll_factor}."),
    Trait("gadula", "Gaduła", "🗣️",
          "Po walce raz dziennie rzuci jakimś tekstem. Lepiej nie słuchać."),
)}
NEUTRAL_TRAIT = Trait(NEUTRAL, "Neutralny", "😐", "Zwyczajny, spokojny towarzysz - bez zalet i bez wad.")
#: Every id a pet can store (with :data:`NEUTRAL`), for ``!DajCeche`` and the checks.
ALL_TRAITS: dict[str, Trait] = {**TRAITS, NEUTRAL: NEUTRAL_TRAIT}

#: The items Kleptoman / Hojny may move between the participants of one reward (owner, 2026-12-04): the
#: potions, the rest kit, Przynęta, Zwój wskrzeszenia, Lina, Klucz - NEVER eggs, levels, the Pióro
#: Żar-ptaka, the Nieuchwytny pył, the Zwój przywołania, god fragments or scrolls.
SAFE_ITEMS: frozenset[str] = frozenset({
    "potion_slow", "potion_crit", "potion_block", "potion_replace", "rest_kit", "bait", "revive_scroll", "rope",
    "tower_key"})

# -- the config ------------------------------------------------------------------------------------

CONFIG_FILE = "petTraits.json"
#: Where :data:`CONFIG_FILE` is read from (the tests point it at a folder of their own).
CONFIG_DIR_PATH = CONFIG_DIR

#: The code's numbers - what the config overrides key by key (a missing or wrong value keeps these).
DEFAULTS: dict[str, Any] = {
    "chance_percent": 50,
    "min_slow": -10,
    "podroznik": {"mission_bonus": 10, "slow_factor": 0.8},
    "narwany": {"contest_seconds": 30, "first_word_seconds": 5},
    "miksturoholik": {"chance_percent": 25},
    "prowodyr": {"weight": 2},
    "niesmialy": {"weight": 0.5},
    "atencjusz": {"per_day": 1, "click_minutes": 15, "played_slow": 10, "ignored_slow": -10, "active_minutes": 30,
                  "mean_minutes": 45},
    "len": {"rest_chance_percent": 15, "rest_hours": 24, "rested_slow": 10},
    "kleptoman": {"steal_chance_percent": 20, "caught_percent": 30},
    "hojny": {"give_chance_percent": 20, "drop_boost": 10},
    "towarzyski": {"group_slow": 5, "solo_slow": -5},
    "pamietliwy": {"lost_slow": 10, "won_slow": -5},
    "hazardzista": {"great_factor": 2, "mission_bonus": -8},
    "szperacz": {"drop_boost": 10, "slow": -6},
    "alchemik": {"potion_bonus": 7, "keep_chance_percent": 20},
    "sknera": {"merchant_discount_percent": 10, "min_discount": 1, "min_price_for_discount": 5,
               "mission_scroll_factor": 0.8},
    "gadula": {"per_day": 1},
}

_cached: tuple[str, float, dict[str, Any]] | None = None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def parse(raw: Any) -> dict[str, Any]:
    """:data:`DEFAULTS` with what ``raw`` (a decoded file) sets; whatever is wrong is logged and left out."""
    result: dict[str, Any] = {key: (dict(value) if isinstance(value, dict) else value)
                              for key, value in DEFAULTS.items()}
    if not isinstance(raw, dict):
        log.warning("%s: the file must hold an object, not %s; the code's numbers.", CONFIG_FILE,
                    type(raw).__name__)
        return result
    for key, value in raw.items():
        if str(key).startswith("_"):
            continue
        if key not in DEFAULTS:
            log.warning("%s: unknown key %r; left out.", CONFIG_FILE, key)
            continue
        if isinstance(DEFAULTS[key], dict):
            if not isinstance(value, dict):
                log.warning("%s: %r must be an object; the code's numbers.", CONFIG_FILE, key)
                continue
            for name, number in value.items():
                if str(name).startswith("_"):
                    continue
                if _number(number) is None:
                    log.warning("%s: %s.%s %r is not a number; left out.", CONFIG_FILE, key, name, number)
                    continue
                result[key][str(name)] = number
        elif _number(value) is None:
            log.warning("%s: %r %r is not a number; the code's number.", CONFIG_FILE, key, value)
        else:
            result[key] = value
    chance = float(result["chance_percent"])
    if not 0 <= chance <= 100:
        log.warning("%s: chance_percent %r is outside 0-100; using the nearest end.", CONFIG_FILE, chance)
        result["chance_percent"] = min(max(chance, 0.0), 100.0)
    return result


def config() -> dict[str, Any]:
    """``config/petTraits.json`` as it is on the disk now (cached while the file is unchanged).  Never raises.

    A missing, unreadable or broken file means the code's :data:`DEFAULTS` (logged).
    """
    global _cached
    path = CONFIG_DIR_PATH / CONFIG_FILE
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = -1.0
    if _cached is not None and _cached[0] == str(path) and _cached[1] == stamp:
        return _cached[2]
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        log.warning("%s is missing; the code's numbers of the traits.", path)
        raw = {}
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("%s cannot be read (%s: %s); the code's numbers of the traits.", path, type(exc).__name__, exc)
        raw = {}
    try:
        parsed = parse(raw)
    except Exception:  # noqa: BLE001 - whatever the file holds, the game goes on
        log.exception("%s could not be understood; the code's numbers.", path)
        parsed = parse({})
    _cached = (str(path), stamp, parsed)
    return parsed


def number(trait_id: str, key: str, default: float | None = None, *, cfg: Mapping[str, Any] | None = None) -> float:
    """The number ``key`` of the trait ``trait_id`` (``config()[trait_id][key]``), else the code's default."""
    cfg = config() if cfg is None else cfg
    section = cfg.get(trait_id)
    value = section.get(key) if isinstance(section, dict) else None
    if _number(value) is None:
        fallback = DEFAULTS.get(trait_id, {}).get(key) if isinstance(DEFAULTS.get(trait_id), dict) else None
        value = fallback if default is None else default
    return float(value) if _number(value) is not None else 0.0


def chance_percent(cfg: Mapping[str, Any] | None = None) -> float:
    """The chance (percent) that a hatching pet gets a trait (else it is Neutralny)."""
    cfg = config() if cfg is None else cfg
    return float(cfg.get("chance_percent", DEFAULTS["chance_percent"]) or 0)


def polish_number(value: float) -> str:
    """``0.8`` -> ``0,8``, ``10.0`` -> ``10``, ``-5`` -> ``-5``."""
    value = float(value)
    text = f"{value:g}" if not value.is_integer() else str(int(value))
    return text.replace(".", ",")


def describe(trait_id: str, cfg: Mapping[str, Any] | None = None) -> str:
    """The trait's one line with the config's numbers (Polish format); '' for an unknown id."""
    trait = ALL_TRAITS.get(trait_id)
    if trait is None:
        return ""
    cfg = config() if cfg is None else cfg
    section = cfg.get(trait_id) if isinstance(cfg.get(trait_id), dict) else DEFAULTS.get(trait_id, {})
    numbers = {key: float(value) for key, value in dict(section or {}).items() if _number(value) is not None}
    values = {key: polish_number(value) for key, value in numbers.items()}
    values.update({f"s_{key}": _signed(value) for key, value in numbers.items()})
    try:
        return trait.description.format(**values)
    except (KeyError, IndexError, ValueError):
        return trait.description


# -- the roll (at hatching) ------------------------------------------------------------------------

#: The traits' own dice (owner's rule for new draws): the tests' rigged ``random`` and every existing
#: sequence of draws stay as they were.
RNG = random.Random()


def roll_trait(rng: random.Random | None = None, *, cfg: Mapping[str, Any] | None = None) -> str:
    """The trait of a pet that hatches now: an id of :data:`TRAITS`, :data:`NEUTRAL`, or '' (nothing rolled).

    '' only while ``chance_percent`` is 0 (the tests' default): then no die is cast at all and nothing is
    stored, exactly as before the traits existed.  Otherwise one die decides "a trait or Neutralny", a
    second one which trait (all equally likely).
    """
    rng = RNG if rng is None else rng
    chance = chance_percent(cfg)
    if chance <= 0:
        return ""
    if rng.random() * 100 >= chance:
        return NEUTRAL
    return rng.choice(list(TRAITS))


# -- a pet's trait ---------------------------------------------------------------------------------

def stored_trait(pet: Any) -> str:
    """What the ``PETS`` row (or album entry, egg dict ...) stores: '' / :data:`NEUTRAL` / a trait id.  Never raises."""
    if pet is None:
        return ""
    try:
        value = pet[TRAIT_COLUMN]
    except (KeyError, IndexError, TypeError):
        try:
            value = pet[TRAIT_COLUMN.upper()]
        except (KeyError, IndexError, TypeError):
            return ""
    value = str(value or "").strip().lower()
    return value if value in ALL_TRAITS else ""


def trait_of(pet: Any) -> str:
    """The id of the trait that WORKS for this row: one of :data:`TRAITS`, '' for none / Neutralny / unknown."""
    value = stored_trait(pet)
    return value if value in TRAITS else ""


def name_of(trait_id: str) -> str:
    trait = ALL_TRAITS.get(str(trait_id or ""))
    return trait.name if trait is not None else ""


def find(text: Any) -> str:
    """The id a typed name or id means (``Kleptoman``, ``nieśmiały``, ``neutralny`` ...); '' when none."""
    import unicodedata

    def folded(value: Any) -> str:
        value = unicodedata.normalize("NFKD", str(value or "").replace("ł", "l").replace("Ł", "L"))
        return "".join(char for char in value.casefold() if char.isalnum())

    wanted = folded(text)
    if not wanted:
        return ""
    for trait in ALL_TRAITS.values():
        if wanted in (folded(trait.id), folded(trait.name)):
            return trait.id
    return ""


#: The pet's window (``!towarzysz``), after the talent line.
MSG_WINDOW_LINE = "🎭 Charakter: **{name}**\n*{description}*"
#: The note of a hatching (the drop's embed, like the aura's note).
MSG_HATCHED = "🎭 Towarzysz wykluł się z charakterem: **{name}** - {description}"
MSG_HATCHED_NEUTRAL = "🎭 Towarzysz wykluł się z charakterem: **Neutralny**."
#: The legendary lobby's roster: after the player's mention.
MSG_ROSTER_TAG = " - {emoji} {name}"


def window_line(pet: Any, cfg: Mapping[str, Any] | None = None) -> str:
    """``🎭 Charakter: **Kleptoman**`` + its line for the pet's window; '' for a pet that never rolled one."""
    stored = stored_trait(pet)
    if not stored:
        return ""
    return MSG_WINDOW_LINE.format(name=ALL_TRAITS[stored].name, description=describe(stored, cfg))


def hatched_note(trait_id: str) -> str:
    """The note under a drop when an egg hatched with ``trait_id`` ('' for nothing rolled)."""
    if not trait_id:
        return ""
    if trait_id == NEUTRAL:
        return MSG_HATCHED_NEUTRAL
    text = describe(trait_id)
    return MSG_HATCHED.format(name=name_of(trait_id), description=text[:1].lower() + text[1:])


def roster_tag(trait_id: str) -> str:
    trait = TRAITS.get(trait_id)
    return MSG_ROSTER_TAG.format(emoji=trait.emoji, name=trait.name) if trait is not None else ""


# -- the database ----------------------------------------------------------------------------------

_SQL_PRESENT_COLUMNS = """SELECT attname::text FROM pg_attribute
                          WHERE attrelid = to_regclass('pets') AND attname = ANY($1::text[])
                            AND attnum > 0 AND NOT attisdropped"""


async def columns_available(bot: "AlterBot", *, refresh: bool = False) -> bool:
    """Whether ``PETS`` has :data:`TRAIT_COLUMNS` (remembered on ``bot._pet_traits``, like the effect's column).

    Without it nothing is rolled (``pets._grow_in`` asks the row's keys), shown, or read before a fight.
    """
    known = getattr(bot, "_pet_traits", None)
    if known is None or (refresh and not known):
        present = {str(row[0]) for row in await bot.db.fetch(_SQL_PRESENT_COLUMNS, list(TRAIT_COLUMNS))}
        known = present.issuperset(TRAIT_COLUMNS)
        if not known:
            log.warning("PETS has no TRAIT column: no pet hatches with a character trait.")
        bot._pet_traits = known  # type: ignore[attr-defined]
    return bool(known)


#: The present active pets of some players (``$1``: their ids): at their side, hatched, not on a mission
#: (``{away}``), not injured or resting (``{injured}``).  Read-only.
_SQL_PRESENT_TRAITS = """SELECT o.PLAYER_ID, p.PET_ID, p.TRAIT FROM PETOWNER o JOIN PETS p ON p.PET_ID = o.PET_ID
                         WHERE o.PLAYER_ID = ANY($1::numeric[]) AND o.PET_ID > 0 AND p.PET_LVL >= 1
                           AND {away} AND {injured}"""


def _pid(player: Any) -> int:
    return int(getattr(player, "id", player))


async def _read_present(bot: "AlterBot", player_ids: Sequence[int]) -> dict[int, tuple[int, str]]:
    """``{player id: (PET_ID, stored trait)}`` of the players' present hatched pets (one statement).

    (The tests' ``_no_pet_traits`` fixture answers {} for a bot without a database.)
    """
    from .. import pets, shrineperks  # (lazily: pets imports this package)

    if not player_ids or not await columns_available(bot):
        return {}
    away = pets.sql_not_away("p.PET_ID", await pets.missions_table_ready(bot))
    injured = shrineperks.sql_not_injured("p.PET_ID", await shrineperks.table_ready(bot))
    rows = await bot.db.fetch(_SQL_PRESENT_TRAITS.format(away=away, injured=injured), list(player_ids))
    return {int(row["player_id"]): (int(row["pet_id"]), stored_trait(row)) for row in rows}


async def present_pets(bot: "AlterBot", players: Iterable[Any]) -> dict[int, tuple[int, str]]:
    """:func:`_read_present` for these players; {} when it cannot be read (logged).  Never raises."""
    ids = sorted({_pid(player) for player in players})
    try:
        return await _read_present(bot, ids)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a trait never stops a fight
        log.warning("The pet traits of %s could not be read (%s: %s); none this time.", ids, type(exc).__name__, exc)
        return {}


async def active_traits(bot: "AlterBot", players: Iterable[Any]) -> dict[int, str]:
    """``{player id: trait id}`` of those players whose present active pet has a working trait.  Never raises.

    "Present" as in ``pets._present_pet``: at his side, hatched, not on a mission, not injured, not resting
    (a Leń's sleep is an injury row, :func:`start_rest`).  Neutralny and old pets are left out.
    """
    return {player_id: stored for player_id, (_pet_id, stored) in (await present_pets(bot, players)).items()
            if stored in TRAITS}


async def active_trait(bot: "AlterBot", player: Any) -> str:
    """The working trait of the player's present active pet; '' for none.  Never raises."""
    return (await active_traits(bot, [player])).get(_pid(player), "")


#: The player's active pet, locked (``!DajCeche``).
_SQL_LOCK_ACTIVE_PET = """SELECT p.PET_ID, p.PET_LVL FROM PETOWNER o JOIN PETS p ON p.PET_ID = o.PET_ID
                          WHERE o.PLAYER_ID = $1 AND o.PET_ID > 0 LIMIT 1 FOR UPDATE OF p"""


async def set_trait(bot: "AlterBot", player_id: Any, trait: Any) -> tuple[str, dict[str, Any] | None]:
    """Set the trait of the player's active pet (``!DajCeche``; QA and screenshots).

    ``trait``: a name or id of :data:`ALL_TRAITS` (``neutralny`` included) or ``brak`` / ``-`` (the empty
    column: a pet as before the traits).  Returns ``(status, data)``: ``no_trait_column``, ``bad_trait``,
    ``alone`` (no active pet), ``egg`` (an egg has no trait yet) or ``ok`` with ``pet_id`` / ``trait``.
    """
    from .. import pets  # (lazily)

    player_id = _pid(player_id)
    wanted = str(trait or "").strip().lower()
    stored = "" if wanted in ("brak", "nic", "none", "-", "pusty", "zaden", "żaden") else find(wanted)
    if wanted and not stored and wanted not in ("brak", "nic", "none", "-", "pusty", "zaden", "żaden"):
        return "bad_trait", None
    if not await columns_available(bot, refresh=True):
        return "no_trait_column", None
    async with bot.db.transaction() as con:
        pet = await con.fetchrow(_SQL_LOCK_ACTIVE_PET, player_id)
        if pet is None:
            return "alone", None
        if pets._int(pet["pet_lvl"]) < 1:
            return "egg", {"pet_id": pets._int(pet["pet_id"])}
        row = await con.fetchrow("UPDATE PETS SET TRAIT = $2 WHERE PET_ID = $1 RETURNING PET_ID, TRAIT",
                                 pet["pet_id"], stored)
    now = {"pet_id": pets._int(row["pet_id"]), "trait": str(row["trait"] or "")}
    log.info("Trait of pet %s (player %s) set by an administrator: %s", now["pet_id"], player_id, now)
    return "ok", now


# -- the slow clamp --------------------------------------------------------------------------------

def min_slow(cfg: Mapping[str, Any] | None = None) -> float:
    cfg = config() if cfg is None else cfg
    value = _number(cfg.get("min_slow"))
    return float(DEFAULTS["min_slow"]) if value is None else value


def clamp_slow(value: Any, cfg: Mapping[str, Any] | None = None) -> float:
    """A fighter's total slow, never below ``min_slow`` (-10): every slow a trait changes ends here."""
    return max(float(value or 0), min_slow(cfg))


def add_slow(pet: MutableMapping[str, Any], delta: float, cfg: Mapping[str, Any] | None = None) -> None:
    """Add ``delta`` to ``pet["SLOW_PERC"]`` (clamped).  Flat: never multiplied by the bond."""
    pet["SLOW_PERC"] = clamp_slow(float(pet.get("SLOW_PERC", 0) or 0) + float(delta), cfg)


def add_stat(pet: MutableMapping[str, Any], stat: str, delta: float) -> None:
    """Add ``delta`` to another stat of the fight (``DROP_PERC`` ...); slow goes through :func:`add_slow`."""
    if stat == "SLOW_PERC":
        add_slow(pet, delta)
        return
    pet[stat] = float(pet.get(stat, 0) or 0) + float(delta)


# -- "next fight notes": slow waiting for the player's next typed fight ---------------------------
#
# A trait may leave a player a slow change for his NEXT typed fight (Atencjusz: played with / ignored;
# Pamiętliwy: the last result).  One note per source - a new one of the same source overwrites it.  They are
# kept in ``runtime.json`` (survive a restart) and taken at the start of his next typed fight
# (:func:`fight_start`: the same sites and the same "given back with the attempt" rule as the potions -
# :func:`tracking` / :func:`restore_tracked` beside ``potions.tracking`` / ``restore_tracked``).
#
# PET-BOUND (the owner's rule "the trait works only for the companion at the player's side", 2026-12-04): a
# note left with ``pet_id`` (the Pamiętliwy's and the Atencjusz's - like the Leń's "wypoczęty") works and is
# taken only in a fight where that very pet is the player's present active pet (:attr:`TraitFight.pet_ids`);
# with another pet at his side - or none, or it is resting, injured, on a mission - it waits.  A note without
# a pet (``pet_id`` 0) is the player's: his next typed fight, whoever is at his side.

#: ``runtime.json``: ``{"<player id>": {"<source>": {"slow": n, "label": "...", "at": unix time, "pet": PET_ID}}}``
#: (``pet`` only in a pet-bound note).
_NOTES_KEY = "trait_notes"
_TRACKED: contextvars.ContextVar[dict[int, dict[str, dict[str, Any]]] | None] = contextvars.ContextVar(
    "altermmo_trait_notes_taken", default=None)
#: The Leń's sleep markers taken inside :func:`tracking` (``{PET_ID: marker}``): a given-back attempt gives
#: the "wypoczęty" back too (:func:`take_ended_rest`, :func:`restore_tracked`).
_TRACKED_RESTS: contextvars.ContextVar[dict[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "altermmo_trait_rests_taken", default=None)


def _notes(bot: "AlterBot") -> dict[str, dict[str, dict[str, Any]]]:
    value = bot.store.runtime_get(_NOTES_KEY) or {}
    if not isinstance(value, dict):
        return {}
    return {str(player): {str(source): dict(note) for source, note in sources.items() if isinstance(note, dict)}
            for player, sources in value.items() if isinstance(sources, dict)}


def note_pet(note: Mapping[str, Any]) -> int:
    """The PET_ID a note is bound to; 0 for a note of the player (any pet).  Never raises."""
    try:
        return max(0, int(note.get("pet", 0) or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def add_note(bot: "AlterBot", player: Any, source: str, slow: float, label: str = "", *, pet_id: Any = 0) -> bool:
    """Leave the player ``slow`` (percentage points, may be negative) for his next typed fight.

    ``source``: who leaves it (``"atencjusz"``, ``"pamietliwy"`` ...) - a new note of the same source replaces
    the old one.  ``label``: the Polish words of the pre-fight line ("zabawa z towarzyszem").  ``pet_id``: the
    pet it is bound to (works only in a fight with that pet at his side; 0: any).  True when it is stored.
    Never raises.
    """
    try:
        notes = _notes(bot)
        note: dict[str, Any] = {"slow": float(slow), "label": str(label), "at": time.time()}
        if int(pet_id or 0) > 0:
            note["pet"] = int(pet_id)
        notes.setdefault(str(_pid(player)), {})[str(source)] = note
        bot.store.runtime_set(_NOTES_KEY, notes)
        log.info("Traits: player %s gets %+g slow for the next fight (%s, pet %s).", _pid(player), float(slow),
                 source, note.get("pet", "any"))
        return True
    except Exception:  # noqa: BLE001 - a note is a bonus
        log.exception("Traits: could not note %s for player %s.", source, player)
        return False


def notes_of(bot: "AlterBot", player: Any) -> dict[str, dict[str, Any]]:
    """The notes waiting for the player's next fight (``{source: note}``).  Never raises."""
    try:
        return _notes(bot).get(str(_pid(player)), {})
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not read the notes of %s.", player)
        return {}


def drop_note(bot: "AlterBot", player: Any, source: str) -> None:
    """Forget the note ``source`` of the player (no effect).  Never raises."""
    try:
        notes = _notes(bot)
        if notes.get(str(_pid(player)), {}).pop(str(source), None) is not None:
            if not notes[str(_pid(player))]:
                notes.pop(str(_pid(player)))
            bot.store.runtime_set(_NOTES_KEY, notes)
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not drop the note %s of %s.", source, player)


def take_notes(bot: "AlterBot", players: Iterable[Any], *, consume: bool = True,
               pet_ids: Mapping[int, int] | None = None) -> dict[int, dict[str, dict[str, Any]]]:
    """The notes of these players for the fight starting now; ``consume``: taken away (one fight).  Never raises.

    ``pet_ids``: ``{player id: PET_ID}`` of the present active pets of this fight - a pet-bound note
    (:func:`note_pet`) is taken only when its pet is the one at his side; the others stay where they are.
    """
    pet_ids = dict(pet_ids or {})
    try:
        notes = _notes(bot)
        taken: dict[int, dict[str, dict[str, Any]]] = {}
        for player in players:
            player_id = _pid(player)
            mine = notes.get(str(player_id))
            if not mine:
                continue
            present = int(pet_ids.get(player_id, 0) or 0)
            usable = {source: note for source, note in mine.items()
                      if note_pet(note) == 0 or (present > 0 and note_pet(note) == present)}
            if not usable:
                continue
            taken[player_id] = dict(usable)
            if consume:
                for source in usable:
                    mine.pop(source, None)
                if not mine:
                    notes.pop(str(player_id), None)
                tracked = _TRACKED.get()
                if tracked is not None:
                    tracked.setdefault(player_id, {}).update(usable)
        if taken and consume:
            bot.store.runtime_set(_NOTES_KEY, notes)
            log.info("Traits: the notes of %s work in this fight.", sorted(taken))
        return taken
    except Exception:  # noqa: BLE001 - the fight goes on without them
        log.exception("Traits: could not take the notes of %s.", list(players))
        return {}


@contextlib.contextmanager
def tracking() -> Iterator[None]:
    """Remember the notes and the Leń's "wypoczęty" taken inside the block (a hunt, a tower run):
    :func:`restore_tracked` gives them back."""
    token = _TRACKED.set({})
    rests_token = _TRACKED_RESTS.set({})
    try:
        yield
    finally:
        _TRACKED_RESTS.reset(rests_token)
        _TRACKED.reset(token)


def restore_tracked(bot: "AlterBot") -> list[int]:
    """The attempt is given back: the notes and the sleep markers taken in it wait again (a newer note of a
    source, a newer marker of a pet, is kept); the players they belong to.  Never raises."""
    players: list[int] = []
    try:
        tracked = _TRACKED.get()
        if tracked:
            notes = _notes(bot)
            for player_id, sources in tracked.items():
                mine = notes.setdefault(str(player_id), {})
                for source, note in sources.items():
                    mine.setdefault(source, note)
            bot.store.runtime_set(_NOTES_KEY, notes)
            players += list(tracked)
            tracked.clear()
            log.info("Traits: the notes given back with the attempt to %s.", players)
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not give the notes back.")
    try:
        taken_rests = _TRACKED_RESTS.get()
        if taken_rests:
            rests = _rests(bot)
            for pet_id, marker in taken_rests.items():
                rests.setdefault(str(pet_id), dict(marker))
                owner = int(marker.get("player", 0) or 0)
                if owner and owner not in players:
                    players.append(owner)
            bot.store.runtime_set(_REST_KEY, rests)
            log.info("Traits: the rested Leń of pets %s given back with the attempt.", sorted(taken_rests))
            taken_rests.clear()
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not give the sleep markers back.")
    return players


# -- a Leń's sleep (out of play like an injured pet) ------------------------------------------------
#
# The sleep IS an injury row of ``features/shrineperks.py`` (``PET_INJURIES``: the database's clock, a
# restart changes nothing, and every "out of play" rule - no stats, no aura, no power, no mission, no
# training, no bond day - is already there).  A marker in ``runtime.json`` tells it from a shrine's injury
# (the window says "śpi", not "ranny") and lets the first fight after it know it ended
# (:attr:`TraitFight.rest_ended`).  The marker is the pet's: a sacrifice forgets it (:func:`forget_rest` - a
# reused PET_ID must not hand a new pet an unearned "wypoczęty"), and an ended one counts only while the pet
# at his side is still a Leń.

#: ``runtime.json``: ``{"<PET_ID>": {"until": unix time, "player": id}}``.
_REST_KEY = "trait_rest"
#: Markers that ended longer ago than this are forgotten (a reused PET_ID must not inherit one).
REST_FORGET_DAYS = 7
#: The pet's window while it sleeps (``when``: Discord's relative time) - instead of the shrine's "Ranny".
MSG_SHOWN_RESTING = "\n\n💤 **Śpi** - wraca do walki {when} (do tego czasu nie pomaga w walkach)."


def _rests(bot: "AlterBot") -> dict[str, dict[str, Any]]:
    value = bot.store.runtime_get(_REST_KEY) or {}
    if not isinstance(value, dict):
        return {}
    return {str(pet): dict(entry) for pet, entry in value.items() if isinstance(entry, dict)}


def rest_marker(bot: "AlterBot", pet_id: Any) -> dict[str, Any] | None:
    """The sleep marker of the pet (``{"until", "player"}``), ended or not; None without one.  Never raises."""
    try:
        return _rests(bot).get(str(int(pet_id)))
    except Exception:  # noqa: BLE001
        return None


def is_resting(bot: "AlterBot", pet_id: Any, *, now: float | None = None) -> bool:
    """True while the pet sleeps (its marker has not ended).  Never raises."""
    marker = rest_marker(bot, pet_id)
    return marker is not None and float(marker.get("until", 0) or 0) > (time.time() if now is None else now)


async def start_rest(bot: "AlterBot", player: Any, pet_id: Any, hours: float) -> float | None:
    """The pet ``pet_id`` of the player sleeps ``hours`` from now (an injury row + the marker): until when.

    None when it could not be done (the table is missing, the database failed - logged) or when the pet is
    out of play already (a shrine's injury of the same lost fight: asked inside the same transaction, the
    injury stays what it is - "Ranny", not "Śpi").  Never raises.
    """
    from .. import shrineperks  # (lazily)

    player_id, pet_id = _pid(player), int(pet_id)
    try:
        if pet_id <= 0 or not await shrineperks.table_ready(bot):
            return None
        whole = max(1, int(math.ceil(float(hours))))
        async with bot.db.transaction() as con:
            if await con.fetchval(shrineperks._SQL_UNTIL + " FOR UPDATE", pet_id) is not None:
                log.info("Traits: pet %s of player %s is out of play already; it does not fall asleep.", pet_id,
                         player_id)
                return None
            await con.fetchval(shrineperks._SQL_INJURE, pet_id, player_id, whole)
        until = time.time() + whole * 3600
        rests = _rests(bot)
        rests[str(pet_id)] = {"until": until, "player": player_id}
        horizon = time.time() - REST_FORGET_DAYS * 86400
        rests = {pet: entry for pet, entry in rests.items() if float(entry.get("until", 0) or 0) > horizon}
        bot.store.runtime_set(_REST_KEY, rests)
        log.info("Traits: pet %s of player %s sleeps for %s h.", pet_id, player_id, whole)
        return until
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("Traits: pet %s could not be put to sleep (%s: %s).", pet_id, type(exc).__name__, exc)
        return None


def take_ended_rest(bot: "AlterBot", player: Any, pet_id: Any, *, consume: bool = True) -> bool:
    """True when the pet's sleep (of this player) has ended and not been told yet; ``consume``: forget it.

    Inside :func:`tracking` the marker taken is remembered: a given-back attempt puts it back
    (:func:`restore_tracked`).
    """
    try:
        rests = _rests(bot)
        marker = rests.get(str(int(pet_id)))
        if marker is None or int(marker.get("player", 0) or 0) != _pid(player):
            return False
        if float(marker.get("until", 0) or 0) > time.time():
            return False
        if consume:
            rests.pop(str(int(pet_id)), None)
            bot.store.runtime_set(_REST_KEY, rests)
            tracked = _TRACKED_RESTS.get()
            if tracked is not None:
                tracked[str(int(pet_id))] = dict(marker)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not read the sleep of pet %s.", pet_id)
        return False


def forget_rest(bot: "AlterBot", pet_id: Any) -> None:
    """The pet ``pet_id`` left ``PETS`` (a committed sacrifice): its sleep marker goes too.  Never raises.

    A new pet takes ``MAX(PET_ID) + 1``: without this a new pet under a sacrificed Leń's id could be told
    "wypoczęty" it never earned (the injury row goes with ``shrineperks.forget_in``).
    """
    try:
        rests = _rests(bot)
        if rests.pop(str(int(pet_id)), None) is not None:
            bot.store.runtime_set(_REST_KEY, rests)
            log.info("Traits: the sleep marker of the sacrificed pet %s is forgotten.", pet_id)
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not forget the sleep of pet %s.", pet_id)


def sleeps_until(bot: "AlterBot", pet_id: Any, until: Any) -> bool:
    """True when the out-of-play ``until`` of the pet is its Leń's sleep (not a longer shrine's injury)."""
    marker = rest_marker(bot, pet_id)
    if marker is None or until is None:
        return False
    try:
        stamp = until.timestamp() if hasattr(until, "timestamp") else float(until)
    except (TypeError, ValueError):
        return False
    return float(marker.get("until", 0) or 0) + 120 >= stamp  # (a longer shrine's injury: that one is shown)


def player_sleeps_until(bot: "AlterBot", player: Any, until: Any) -> bool:
    """True when ``until`` (the latest out-of-play moment of the player's pets, ``shrineperks.injured_of``) is
    the sleep of one of his Leń pets - the refusals then say "śpi", not "ranny".  Never raises."""
    try:
        player_id = _pid(player)
        return any(int(marker.get("player", 0) or 0) == player_id and sleeps_until(bot, pet_id, until)
                   for pet_id, marker in _rests(bot).items())
    except Exception:  # noqa: BLE001 - the injury's words then
        return False


def shown_injury(bot: "AlterBot", pet_id: Any, until: Any) -> str:
    """The window's line of an out-of-play pet: the sleep's words when it sleeps, '' for a shrine's injury."""
    if not sleeps_until(bot, pet_id, until):
        return ""
    from ...core import ui  # (lazily)

    return MSG_SHOWN_RESTING.format(when=ui.when(until))


# -- the hooks -------------------------------------------------------------------------------------

#: The fights the hooks know (:attr:`TraitFight.kind`).
KIND_BOSS = "boss"      # a single boss fight (a summoned one too)
KIND_GROUP = "group"    # the legendary party
KIND_HUNT = "hunt"      # a hunt, alone or up to three (Mroczny las too)
KIND_TOWER = "tower"    # one floor of the tower
KIND_DEITY = "deity"    # a deity
#: The boss fights (Narwany: "boss only").
BOSS_KINDS: frozenset[str] = frozenset({KIND_BOSS, KIND_GROUP})

BeforeHook = Callable[["TraitFight", MutableMapping[int, dict[str, Any]]], Any]
AfterHook = Callable[["TraitFight", "FightOutcome"], Any]
WeightHook = Callable[["TraitFight", int, str], float]
FirstRoundHook = Callable[["TraitFight", int, str, float], float]
ContestHook = Callable[["AlterBot", int, str, float], float]
SharedLootHook = Callable[["SharedLoot"], Any]

_before: list[tuple[int, BeforeHook]] = []
_after: list[tuple[int, AfterHook]] = []
_weights: list[WeightHook] = []
_first_round: list[FirstRoundHook] = []
_contest: list[ContestHook] = []
_shared: list[tuple[int, SharedLootHook]] = []

#: Orders of the ``before`` phase: who drinks first, the flat changes, then the notes, then factors.
ORDER_DRINKS = 10
ORDER_FLAT = 50
ORDER_NOTES = 60
ORDER_FACTOR = 90


def _add(target: list, entry: Any) -> None:
    if entry not in target:
        target.append(entry)
        target.sort(key=lambda item: item[0] if isinstance(item, tuple) else 0)


def register_before(order: int = ORDER_FLAT) -> Callable[[BeforeHook], BeforeHook]:
    """Decorator: ``func(fight, pets)`` (sync or async) runs in :func:`fight_start`, before the countdown.

    ``pets``: ``{player id: the fight's stats}`` of every fighter (``SLOW_PERC``, ``DROP_PERC``, ``CRIT_PERC``,
    ``DEF_PERC``, ``REPLACE_PERC``, ``LOWHP_PERC``) - change them in place (slow through :func:`add_slow`);
    lines for the pre-countdown message go into ``fight.lines``.  ``fight.consume`` False (the owner's test
    of a deity): change nothing that lasts (no item, no note, no store).  Lower ``order`` runs first
    (:data:`ORDER_DRINKS`, :data:`ORDER_FLAT`, the notes at :data:`ORDER_NOTES`, :data:`ORDER_FACTOR`); the
    clamp of every fighter's slow comes after all of them.
    """
    def decorate(func: BeforeHook) -> BeforeHook:
        _add(_before, (order, func))
        return func
    return decorate


def register_after(order: int = ORDER_FLAT) -> Callable[[AfterHook], AfterHook]:
    """Decorator: ``func(fight, outcome)`` (sync or async) runs once the fight is decided (:meth:`TraitFight.finish`).

    ``outcome.won[player id]``: his result; lines go into ``outcome.lines[player id]`` (they end up INSIDE
    the closing message: the loss message, or that player's drop embed).  Not run in the owner's test.
    """
    def decorate(func: AfterHook) -> AfterHook:
        _add(_after, (order, func))
        return func
    return decorate


def register_prompt_weight(func: WeightHook) -> WeightHook:
    """Decorator: ``func(fight, player id, trait) -> factor`` of his weight when a group fight picks whom a
    word is aimed at (:meth:`TraitFight.pick`; all weights 1 = the old ``random.choice``)."""
    if func not in _weights:
        _weights.append(func)
    return func


def register_first_round(func: FirstRoundHook) -> FirstRoundHook:
    """Decorator: ``func(fight, player id, trait, seconds) -> seconds`` of the boss's first word (turn 1)."""
    if func not in _first_round:
        _first_round.append(func)
    return func


def register_contest(func: ContestHook) -> ContestHook:
    """Decorator: ``func(bot, attacker id, trait, seconds) -> seconds`` of the window in which rivals may
    contest a single boss (``boss.single_init``, normally 60 s)."""
    if func not in _contest:
        _contest.append(func)
    return func


def register_shared_loot(order: int = ORDER_FLAT) -> Callable[[SharedLootHook], SharedLootHook]:
    """Decorator: ``func(shared)`` (sync or async) runs in :func:`settle_shared_loot` (2+ rewarded players)."""
    def decorate(func: SharedLootHook) -> SharedLootHook:
        _add(_shared, (order, func))
        return func
    return decorate


async def _call(func: Callable[..., Any], *args: Any) -> Any:
    result = func(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


def _name(func: Any) -> str:
    return f"{getattr(func, '__module__', '?')}.{getattr(func, '__qualname__', func)}"


# -- one fight -------------------------------------------------------------------------------------

@dataclass
class FightOutcome:
    """What :meth:`TraitFight.finish` hands to the ``after`` hooks."""

    #: ``{player id: won}`` of every fighter.
    won: dict[int, bool]
    #: ``{player id: lines}`` - what the hooks say (INSIDE the closing message).
    lines: dict[int, list[str]]


@dataclass
class TraitFight:
    """The traits of one typed fight (:func:`fight_start`)."""

    scene: Any
    kind: str
    players: list[Any]
    #: ``{player id: working trait}`` (present active pets only).
    traits: dict[int, str]
    #: ``{player id: PET_ID}`` of the present hatched pets (with or without a trait).
    pet_ids: dict[int, int] = field(default_factory=dict)
    #: False in the owner's test (nothing lasting may change).
    consume: bool = True
    #: The config read at the start (the rounds read nothing from the disk).
    config: dict[str, Any] = field(default_factory=dict)
    #: ``{player id: [potions.Kind]}`` poured for this fight (the Alchemik, the Miksturoholik).
    poured: dict[int, list[Any]] = field(default_factory=dict)
    #: ``{player id: {source: note}}`` taken for this fight (already added to the slow by the core).
    notes: dict[int, dict[str, dict[str, Any]]] = field(default_factory=dict)
    #: ``{player id: PET_ID}`` whose Leń sleep has ended since his last fight (told once: the Leń's bonus).
    rest_ended: dict[int, int] = field(default_factory=dict)
    #: Lines for the pre-countdown message.
    lines: list[str] = field(default_factory=list)
    #: Scratch space of the trait groups (``data["<group>.<thing>"]``).
    data: dict[str, Any] = field(default_factory=dict)
    #: The pre-countdown message was posted.
    felt: bool = False
    #: What :meth:`finish` returned (None before it ran).
    outcome: FightOutcome | None = None
    #: Lasting effects decided by the ``after`` hooks, done by :meth:`close` at the very end of the fight.
    deferred: list[tuple[Callable[..., Any], tuple[Any, ...]]] = field(default_factory=list)

    @property
    def bot(self) -> Any:
        return self.scene.bot

    @property
    def party_size(self) -> int:
        return len(self.players)

    def trait(self, player: Any) -> str:
        return self.traits.get(_pid(player), "")

    def has(self, player: Any, trait_id: str) -> bool:
        return self.trait(player) == trait_id

    def holders(self, trait_id: str) -> list[Any]:
        """The fighters whose present pet has ``trait_id`` (in the order of :attr:`players`)."""
        return [player for player in self.players if self.trait(player) == trait_id]

    def member(self, player_id: int) -> Any:
        return next((player for player in self.players if _pid(player) == int(player_id)), player_id)

    def number(self, trait_id: str, key: str, default: float | None = None) -> float:
        return number(trait_id, key, default, cfg=self.config or None)

    # -- in the rounds (nothing is awaited) --

    def prompt_weight(self, player: Any) -> float:
        weight = 1.0
        player_id = _pid(player)
        for func in list(_weights):
            try:
                weight *= float(func(self, player_id, self.trait(player)))
            except Exception:  # noqa: BLE001 - weight 1 then
                log.exception("Traits: the prompt weight hook %s failed.", _name(func))
        return max(weight, 0.0)

    def pick(self, candidates: Sequence[Any]) -> Any:
        """Whom the next word is aimed at: ``random.choice`` while every weight is 1 (the same draw as
        before the traits), else a weighted draw with the traits' own dice."""
        candidates = list(candidates)
        weights = [self.prompt_weight(player) for player in candidates]
        if all(weight == 1.0 for weight in weights) or sum(weights) <= 0:
            return random.choice(candidates)
        return RNG.choices(candidates, weights=weights, k=1)[0]

    def first_round_seconds(self, player: Any, seconds: float) -> float:
        """The time of the boss's first word for ``player`` (turn 1); ``seconds`` without a hook."""
        player_id = _pid(player)
        for func in list(_first_round):
            try:
                seconds = float(func(self, player_id, self.trait(player), seconds))
            except Exception:  # noqa: BLE001
                log.exception("Traits: the first round hook %s failed.", _name(func))
        return max(float(seconds), 0.5)

    # -- the end --

    async def finish(self, won: bool | Mapping[Any, bool]) -> dict[int, list[str]]:
        """The fight is decided: run the ``after`` hooks once; ``{player id: lines}``.  Never raises.

        ``won``: one result for everybody, or ``{player: won}``.  Call it after ``bond.credit_fighters``
        (a Leń falling asleep must not take this fight's shared day) and before the closing message.
        """
        if self.outcome is not None:
            return self.outcome.lines
        results = {_pid(player): bool(won.get(player, won.get(_pid(player), False)) if isinstance(won, Mapping)
                                      else won) for player in self.players}
        self.outcome = FightOutcome(results, {player_id: [] for player_id in results})
        if not self.consume:
            return self.outcome.lines
        for _order, func in list(_after):
            try:
                await _call(func, self, self.outcome)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the fight stays decided
                log.exception("Traits: the after-fight hook %s failed.", _name(func))
        return self.outcome.lines

    def defer(self, func: Callable[..., Any], *args: Any) -> None:
        """Do ``func(*args)`` (sync or async) at :meth:`close` - the very end of the fight, after its loot and the
        bond's shared day (a Leń's sleep decided in an ``after`` hook must not take this fight's day)."""
        self.deferred.append((func, args))

    async def close(self) -> None:
        """The fight's last step (after ``bond.after_fight``): the deferred effects, once.  Never raises."""
        deferred, self.deferred = self.deferred, []
        for func, args in deferred:
            try:
                await _call(func, *args)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Traits: the deferred effect %s failed.", _name(func))

    def lines_for(self, player: Any) -> list[str]:
        """The after-fight lines of one fighter (for his drop embed); [] before :meth:`finish`."""
        if self.outcome is None:
            return []
        return list(self.outcome.lines.get(_pid(player), []))

    def closing_text(self, players: Iterable[Any] | None = None) -> str:
        """``"\\n" + every line`` (of ``players``, default all) for a closing message; '' when none."""
        if self.outcome is None:
            return ""
        lines = [line for player in (self.players if players is None else players) for line in self.lines_for(player)]
        return ("\n" + "\n".join(lines)) if lines else ""


#: Discord's limit of one message's text.
MESSAGE_LIMIT = 2000


def fit(text: str, limit: int = MESSAGE_LIMIT) -> str:
    """``text`` cut to ``limit`` characters - at the last whole line that fits (the closing message of a lost
    fight carries the traits' lines of every fighter); a single over-long line is cut hard."""
    text = str(text)
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit + 1)
    return text[:cut] if cut > 0 else text[:limit]


#: The pre-countdown line of the notes (``who``: the player, ``delta``: "+10%" / "-5%", ``why``: the labels).
MSG_NOTES_FELT = "🎭 **{who}**: {delta} spowolnienia ({why})"
#: Why, when a note has no label of its own.
NOTE_LABEL_FALLBACK = "charakter towarzysza"


def _signed(value: float) -> str:
    return ("+" if value > 0 else "") + polish_number(value) + "%"


def _display(player: Any) -> str:
    return discord.utils.escape_markdown(str(getattr(player, "name", player)))


async def _apply_notes(fight: TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    for player in fight.players:
        player_id = _pid(player)
        notes = fight.notes.get(player_id)
        if not notes or player_id not in pets:
            continue
        delta = sum(float(note.get("slow", 0) or 0) for note in notes.values())
        if delta:
            add_slow(pets[player_id], delta, fight.config)
        labels = ", ".join(str(note.get("label") or NOTE_LABEL_FALLBACK) for note in notes.values())
        fight.lines.append(MSG_NOTES_FELT.format(who=_display(player), delta=_signed(delta), why=labels))


register_before(ORDER_NOTES)(_apply_notes)


async def say_lines(scene: "Scene", lines: Sequence[str]) -> bool:
    """Post ``lines`` as ONE message (nobody pinged); True when it was posted.  Never raises."""
    if not lines:
        return False
    try:
        await scene.send("\n".join(lines)[:2000], allowed_mentions=discord.AllowedMentions.none())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - cosmetic
        log.info("Traits: the line before the fight could not be posted.")
        return False
    return True


async def fight_start(scene: "Scene", players: Sequence[Any], pets: MutableMapping[int, dict[str, Any]], *,
                      kind: str, poured: Mapping[int, Sequence[Any]] | None = None,
                      consume: bool = True, say: bool = True) -> TraitFight:
    """Before the countdown of a typed fight, after the wine and the potions: the traits of this fight.

    ``pets``: ``{player id: the fight's stats}`` - changed in place (the ``before`` hooks, the notes, the
    clamp of every fighter's ``SLOW_PERC``).  ``poured``: what ``potions.pour`` returned.  ``consume``
    False: the owner's test of a deity (the notes are only shown, nothing lasting changes).  ``say``: post
    the lines (one message before the countdown; :attr:`TraitFight.felt`).  Never raises.
    """
    bot = scene.bot
    players = list(players)
    cfg = config()
    present = await present_pets(bot, players)
    fight = TraitFight(scene=scene, kind=kind, players=players,
                       traits={player_id: stored for player_id, (_pet, stored) in present.items() if stored in TRAITS},
                       pet_ids={player_id: pet_id for player_id, (pet_id, _stored) in present.items()},
                       consume=consume, config=cfg,
                       poured={int(key): list(value) for key, value in dict(poured or {}).items()})
    try:
        for player_id, pet_id in fight.pet_ids.items():
            # (an ended marker of a pet that is no Leń - a reused PET_ID - is taken without a word)
            if take_ended_rest(bot, player_id, pet_id, consume=consume) and fight.traits.get(player_id) == "len":
                fight.rest_ended[player_id] = pet_id
        fight.notes = take_notes(bot, players, consume=consume, pet_ids=fight.pet_ids)
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not read the stores before the fight.")
    for _order, func in list(_before):
        try:
            await _call(func, fight, pets)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the fight goes on without it
            log.exception("Traits: the before-fight hook %s failed.", _name(func))
    for key, stats in pets.items():
        if isinstance(stats, MutableMapping) and "SLOW_PERC" in stats:
            stats["SLOW_PERC"] = clamp_slow(stats["SLOW_PERC"], cfg)
    if fight.traits or fight.notes:
        log.info("Traits in a %s fight: %s, notes of %s.", kind, fight.traits, sorted(fight.notes))
    if say:
        fight.felt = await say_lines(scene, fight.lines)
    return fight


async def fight_start_one(scene: "Scene", player: Any, pet: dict[str, Any], *, kind: str,
                          poured: Mapping[int, Sequence[Any]] | None = None, consume: bool = True,
                          say: bool = True) -> tuple[dict[str, Any], TraitFight]:
    """:func:`fight_start` for a fight of one player: ``(his stats, the fight)``."""
    one = {_pid(player): pet}
    fight = await fight_start(scene, [player], one, kind=kind, poured=poured, consume=consume, say=say)
    return one[_pid(player)], fight


async def contest_seconds(bot: "AlterBot", attacker: Any, seconds: float) -> float:
    """The window (s) in which rivals may contest the single boss ``attacker`` attacked.  Never raises."""
    hooks = list(_contest)
    if not hooks:
        return float(seconds)
    trait = await active_trait(bot, attacker)
    for func in hooks:
        try:
            seconds = float(func(bot, _pid(attacker), trait, float(seconds)))
        except Exception:  # noqa: BLE001
            log.exception("Traits: the contest hook %s failed.", _name(func))
    return max(float(seconds), 1.0)


# -- shared rewards (Kleptoman, Hojny) -------------------------------------------------------------

@dataclass
class SharedLoot:
    """The rewards of several players in one fight or event (:func:`shared_loot`)."""

    scene: Any
    players: list[Any]
    #: The fight, when the reward is a typed fight's (None for an event).
    fight: TraitFight | None = None
    #: ``{player id: [item keys]}`` granted by the loot inside the block (``items.grant_drop``), in order.
    granted: dict[int, list[str]] = field(default_factory=dict)
    #: Lines for the last drop embed (the hooks append; :func:`settle_shared_loot` returns them).
    lines: list[str] = field(default_factory=list)
    #: ``{player id: working trait}`` (read by :func:`settle_shared_loot`).
    traits: dict[int, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    settled: bool = False

    @property
    def bot(self) -> Any:
        return self.scene.bot

    def safe_items(self, player: Any) -> list[str]:
        """The SAFE item keys (:data:`SAFE_ITEMS`) this reward gave the player (repeats kept)."""
        return [key for key in self.granted.get(_pid(player), []) if key in SAFE_ITEMS]

    def member(self, player_id: int) -> Any:
        return next((player for player in self.players if _pid(player) == int(player_id)), player_id)


_SHARED: contextvars.ContextVar[SharedLoot | None] = contextvars.ContextVar("altermmo_trait_shared_loot",
                                                                            default=None)


@contextlib.contextmanager
def rewards(scene: Any, players: Sequence[Any], fight: TraitFight | None = None, *,
            without: Iterable[str] = ()) -> Iterator[SharedLoot]:
    """Around the rewards (the drops) of a fight or an event: what the traits put INSIDE the drop embeds.

    * each player's after-fight lines (``fight``: after :meth:`TraitFight.finish`) go into HIS drop embed;
    * the items the loot grants the players inside the block are noted (``items.grant_drop`` ->
      :func:`note_granted`), and before the LAST player's drop embed (``players[-1]``) the shared-loot
      hooks run once (:func:`settle_shared_loot`, 2+ players) - their lines go into that embed.

    ``boss.rand_loot`` / ``daily.rand_loot`` ask :func:`lines_for_drop` right before posting their embed, so
    no signature changed.  Wired around the drops of every typed fight (``boss.single_fight`` /
    ``group_fight``, ``daily.hunt_mobs``, ``tower.tower_fight``, ``deity._won``) and of the events where
    several players are rewarded together: the invasion (``events._invasion_result``) and the raid
    (``chaos._finish``).
    """
    shared = SharedLoot(scene=scene, players=list(players), fight=fight)
    # ``without``: traits that sit this reward out (the training: no Kleptoman - owner, 2026-12-04).
    shared.data["without"] = frozenset(without)
    token = _SHARED.set(shared)
    try:
        yield shared
    finally:
        _SHARED.reset(token)


#: The old name of :func:`rewards` (the shared-loot collector is the same object).
shared_loot = rewards


async def lines_for_drop(hunter: Any) -> list[str]:
    """The traits' lines for ``hunter``'s drop embed being posted now (inside :func:`rewards`).  Never raises.

    His own after-fight lines (once), and - for the last player of the block - the shared reward's lines.
    """
    shared = _SHARED.get()
    if shared is None:
        return []
    player_id = _pid(hunter)
    lines: list[str] = []
    try:
        taken = shared.data.setdefault("_dropped", set())
        if player_id not in taken:
            taken.add(player_id)
            if shared.fight is not None:
                lines += shared.fight.lines_for(player_id)
        if shared.players and _pid(shared.players[-1]) == player_id:
            lines += await settle_shared_loot(shared)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the drop is posted without them
        log.exception("Traits: the lines of %s's drop could not be made.", player_id)
    return lines


def note_granted(player: Any, item_key: str) -> None:
    """``items.grant_drop`` gave ``player`` the item ``item_key``: noted for the shared reward around it."""
    shared = _SHARED.get()
    if shared is None or shared.settled:
        return
    player_id = _pid(player)
    if any(_pid(member) == player_id for member in shared.players):
        shared.granted.setdefault(player_id, []).append(str(item_key))


async def settle_shared_loot(shared: SharedLoot | None) -> list[str]:
    """Run the shared-loot hooks once (2+ players); the lines for the last drop embed.  Never raises."""
    if shared is None or shared.settled:
        return []
    shared.settled = True
    if len(shared.players) < 2 or not _shared:
        return []
    try:
        shared.traits = (dict(shared.fight.traits) if shared.fight is not None
                         else await active_traits(shared.bot, shared.players))
        for _order, func in list(_shared):
            try:
                await _call(func, shared)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the rewards stand
                log.exception("Traits: the shared-loot hook %s failed.", _name(func))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Traits: the shared reward could not be settled.")
    return list(shared.lines)




# -- once per game day (Atencjusz, Gaduła ...) -----------------------------------------------------

#: ``runtime.json``: ``{"<name>": {"<player id>": {"day": "<game day ISO>", "count": n}, ...}}`` (only today's
#: entries are kept).
_DAILY_KEY = "trait_daily"


def daily_count(bot: "AlterBot", name: str, player: Any) -> int:
    """How many times ``name`` was used for the player in this game day (``bond.game_day``)."""
    from .. import bond  # (lazily)

    try:
        value = bot.store.runtime_get(_DAILY_KEY) or {}
        entry = (value.get(name) or {}).get(str(_pid(player))) if isinstance(value, dict) else None
        if not isinstance(entry, dict) or entry.get("day") != bond.game_day().isoformat():
            return 0
        return int(entry.get("count", 0) or 0)
    except Exception:  # noqa: BLE001
        return 0


def use_daily(bot: "AlterBot", name: str, player: Any, per_day: int = 1) -> bool:
    """True (and counted) when ``name`` may happen for the player once more this game day.  Never raises."""
    from .. import bond  # (lazily)

    try:
        today = bond.game_day().isoformat()
        value = bot.store.runtime_get(_DAILY_KEY) or {}
        value = dict(value) if isinstance(value, dict) else {}
        section = dict(value.get(name) or {})
        entry = section.get(str(_pid(player)))
        count = int(entry.get("count", 0) or 0) if isinstance(entry, dict) and entry.get("day") == today else 0
        if count >= per_day:
            return False
        section = {player_id: item for player_id, item in section.items()
                   if isinstance(item, dict) and item.get("day") == today}
        section[str(_pid(player))] = {"day": today, "count": count + 1}
        value[name] = section
        bot.store.runtime_set(_DAILY_KEY, value)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not count %s for %s.", name, player)
        return False


def unuse_daily(bot: "AlterBot", name: str, player: Any) -> bool:
    """Give one of today's uses of ``name`` back to the player (:func:`use_daily` undone: the Atencjusz's
    portrait removed before its time).  True when one was given back.  Never raises."""
    from .. import bond  # (lazily)

    try:
        today = bond.game_day().isoformat()
        value = bot.store.runtime_get(_DAILY_KEY) or {}
        value = dict(value) if isinstance(value, dict) else {}
        section = dict(value.get(name) or {})
        entry = section.get(str(_pid(player)))
        if not isinstance(entry, dict) or entry.get("day") != today or int(entry.get("count", 0) or 0) <= 0:
            return False
        count = int(entry.get("count", 0) or 0) - 1
        if count > 0:
            section[str(_pid(player))] = {"day": today, "count": count}
        else:
            section.pop(str(_pid(player)), None)
        value[name] = section
        bot.store.runtime_set(_DAILY_KEY, value)
        return True
    except Exception:  # noqa: BLE001
        log.exception("Traits: could not give %s back to %s.", name, player)
        return False


def reset() -> None:
    """Forget the cached config (tests)."""
    global _cached
    _cached = None
