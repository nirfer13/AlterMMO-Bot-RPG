"""The special missions of the companion missions' board (owner, 2026-12-01, evening).

Owner: "Chcę też, żebyś od razu wprowadził nowe zlecenia, które będą się
losowały i będą się pojawiały czasami w puli."  Four of them:

* **Zasadzka** (:data:`AMBUSH`, PvP): the pet attacks the pet of a random
  OTHER player active within the last days (``PLAYER_ACTIVITY`` of the event
  pace and its memory) whose pet is hatched, at his side and in play.  The
  fight is the companion training's (``training.simulate``), played at the
  send with both pets' stats snapshotted and a stored seed - so it can be
  replayed blow by blow later ("Odtwórz walkę", :func:`replay`).  At the
  claim, in its one transaction: the winner takes from the loser a part of
  his Zwoje odrodzenia and of his season ranking points (``RANKING``).  The
  other player is told by a direct message, never pinged on the channel;
* **Zwiady** (:data:`SCOUT`): only a pet with the boss detection may go.  The
  report - the hour and the rarity of the next SCHEDULED boss as the cycle
  knows it at the claim - goes to the player by a direct message only; the
  public result only says it was sent ("Wyślij raport" tries again);
* **Rozbudowa stajni** (:data:`STABLE`): a series - every success counts, the
  last of the series (5 by default) adds a stable place.  Once the series is
  done (or the stable is full) it is never offered again;
* **Zebranie informacji** (:data:`TIPS`): one tip of ``config/missionTips.json``
  (hidden numbers, drop sources, item effects), the ones the player has not
  seen yet first.

When the board is rolled (and at a reroll) one of them replaces the board's
zwykłe offer (slot 1 - the pity of slot 3 and the rarer offers stay) with the
chance of the config (:func:`roll`: its own random, switched off in the tests
by default), drawn by weight among those the player can take.  Everything is
decided at the send and stored in the mission's ``OUTCOME`` (restart-safe), and
paid at the claim in the claim's one transaction (``missions.claim``).  Where a
player is in a series and which tips he has seen is read from his missions'
history (``PET_MISSIONS`` keeps every row), so nothing else has to be stored.

The numbers live in ``config/missionsSpecial.json`` - a file of its own, so that
a broken special section never stops the ordinary missions (and the bot of the
code before, which re-reads ``missionsConfig.json`` and refuses unknown keys,
keeps working until its restart).  Both files are checked strictly; a broken
one switches the special missions off (the owner is told once in a while), a
broken tips file gives a short generic line instead of a tip.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

import discord

from ..core import challenge, clock, io, timing, ui
from ..settings import CONFIG_DIR
from . import pace, pets, shrineperks, training

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

CONFIG_FILE = CONFIG_DIR / "missionsSpecial.json"
TIPS_FILE = CONFIG_DIR / "missionTips.json"

#: The kinds (``offer["special"]``, ``OUTCOME["special"]``), in the order the config lists them.
AMBUSH, SCOUT, STABLE, TIPS = "ambush", "scout", "stable", "tips"
KINDS: tuple[str, ...] = (AMBUSH, SCOUT, STABLE, TIPS)
#: The ``RESULT`` lines a special mission adds (beside the ordinary ones, e.g. the failure's shards).
LINE_KINDS: tuple[str, ...] = ("ambush", "scout", "stable", "tip")
#: The marker of a special offer on the board (instead of the tier's square) and its "tier" word.
MARK = "✦"
WORD = "zlecenie specjalne"

#: The tiers of the missions' config (an offer stores the index; kept equal to ``missions.TIERS``).
TIERS: tuple[str, ...] = ("zwykle", "rzadkie", "epickie")
DETECTION = "DETECTION"
NUMERIC_STATS: tuple[str, ...] = ("CRIT_PERC", "REPLACE_PERC", "DEF_PERC", "DROP_PERC", "LOWHP_PERC", "SLOW_PERC")
_KEY = re.compile(r"[a-z0-9_]{1,24}")
_TIP_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
TIP_ID_MAX, TIP_TEXT_MAX = 60, 600
NAME_MAX, TEXT_MAX = 60, 200
#: Words no text of the special missions may use ("wyprawa" is the mine's and the tower's, "$" the old
#: prefix); a tip never says "lobby" (owner's standing rule).
FORBIDDEN_WORDS: tuple[str, ...] = ("wyprawa", "$")
TIP_FORBIDDEN: tuple[str, ...] = ("lobby",)
#: How often (seconds) the owner hears about a broken file at most.
REPORT_GAP = 600.0


class SpecialConfigError(ValueError):
    """``config/missionsSpecial.json`` (or the tips file) cannot be used."""


@dataclass(frozen=True)
class Special:
    """One special mission of the config (``missions.<kind>``)."""

    kind: str
    key: str
    weight: int
    tier: int
    hours: int
    needs: tuple[str, ...]
    emoji: str
    name: str
    flavour: str
    success: str


@dataclass(frozen=True)
class AmbushRules:
    """``ambush``: who may be attacked and what moves."""

    active_days: int
    scrolls_percent_min: int
    scrolls_percent_max: int
    scrolls_max: int
    points_percent: int
    points_max: int


#: What a claim (or a send) uses when the config broke after the board was rolled: the shipped numbers.
DEFAULT_AMBUSH = AmbushRules(active_days=7, scrolls_percent_min=10, scrolls_percent_max=20, scrolls_max=15,
                             points_percent=10, points_max=10)
DEFAULT_SERIES = 5
#: ... and the line of a success then.
MSG_SUCCESS_FALLBACK = "Zlecenie wykonane!"


@dataclass(frozen=True)
class SpecialConfig:
    #: The chance that a new board gets one special mission.
    chance: Fraction
    missions: Mapping[str, Special]
    ambush: AmbushRules
    #: Successes of the Rozbudowa stajni for one stable place.
    stable_series: int

    def by_key(self, key: Any) -> Special | None:
        return next((special for special in self.missions.values() if special.key == key), None)


@dataclass(frozen=True)
class Tip:
    id: str
    text: str


_TOP_KEYS = ("chance", "missions", "ambush", "stable")
_MISSION_KEYS = ("key", "weight", "tier", "hours", "needs", "emoji", "name", "flavour", "success")
_AMBUSH_KEYS = ("active_days", "scrolls_percent_min", "scrolls_percent_max", "scrolls_max", "points_percent",
                "points_max")
_AMBUSH_RANGES: dict[str, tuple[int, int]] = {"active_days": (1, 60), "scrolls_percent_min": (0, 100),
                                             "scrolls_percent_max": (0, 100), "scrolls_max": (0, 1000),
                                             "points_percent": (0, 100), "points_max": (0, 1000)}


def load_config(path: Path | None = None) -> SpecialConfig:
    """Read and check ``config/missionsSpecial.json``; :class:`SpecialConfigError` when it is unusable.

    Strict like the missions' config: every key, nothing unknown (``_opis`` is
    the owner's note), every number in its range, no text with "wyprawa" or
    "$"; the Zasadzka needs no stat (the fight decides), the Zwiady need the
    boss detection, the others 1-3 different stats.
    """
    path = CONFIG_FILE if path is None else path
    try:
        return _parse(json.loads(path.read_text(encoding="utf-8")))
    except SpecialConfigError as exc:
        raise SpecialConfigError(f"{path.name}: {exc}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise SpecialConfigError(f"{path.name}: {type(exc).__name__}: {exc}") from exc


def _keys(raw: Any, wanted: Sequence[str], what: str, *, optional: Sequence[str] = ("_opis",)) -> None:
    if not isinstance(raw, dict):
        raise SpecialConfigError(f"{what} must be an object")
    missing = [key for key in wanted if key not in raw]
    unknown = [key for key in raw if key not in wanted and key not in optional]
    if missing:
        raise SpecialConfigError(f"{what}: missing {', '.join(missing)}")
    if unknown:
        raise SpecialConfigError(f"{what}: unknown {', '.join(map(str, unknown))}")


def _whole(value: Any, what: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SpecialConfigError(f"{what} must be a whole number from {low} to {high} ({value!r})")
    return value


def _text(value: Any, what: str, limit: int, forbidden: Sequence[str] = FORBIDDEN_WORDS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecialConfigError(f"{what} must be a text")
    if len(value) > limit:
        raise SpecialConfigError(f"{what} is longer than {limit} characters")
    lowered = value.lower()
    for word in forbidden:
        if word in lowered:
            raise SpecialConfigError(f"{what} contains {word!r}")
    return value


def _parse(raw: Any) -> SpecialConfig:
    _keys(raw, _TOP_KEYS, "the file")
    chance = raw["chance"]
    if isinstance(chance, bool) or not isinstance(chance, (int, float)) or not math.isfinite(chance) \
            or not 0 <= chance <= 1:
        raise SpecialConfigError(f"chance must be a number from 0 to 1 ({chance!r})")
    missions_raw = raw["missions"]
    _keys(missions_raw, KINDS, "missions")
    specials = {kind: _special(kind, missions_raw[kind]) for kind in KINDS}
    if len({special.key for special in specials.values()}) != len(specials):
        raise SpecialConfigError("a key of the special missions is used twice")
    ambush_raw = raw["ambush"]
    _keys(ambush_raw, _AMBUSH_KEYS, "ambush")
    ambush = AmbushRules(*(_whole(ambush_raw[key], f"ambush.{key}", *_AMBUSH_RANGES[key]) for key in _AMBUSH_KEYS))
    if ambush.scrolls_percent_min > ambush.scrolls_percent_max:
        raise SpecialConfigError("ambush: scrolls_percent_min is above scrolls_percent_max")
    stable_raw = raw["stable"]
    _keys(stable_raw, ("series",), "stable")
    return SpecialConfig(Fraction(repr(chance)) if isinstance(chance, float) else Fraction(chance), specials,
                         ambush, _whole(stable_raw["series"], "stable.series", 1, 50))


def _special(kind: str, raw: Any) -> Special:
    what = f"missions.{kind}"
    _keys(raw, _MISSION_KEYS, what)
    key = raw["key"]
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise SpecialConfigError(f"{what}.key must be 1-24 of a-z, 0-9, _ ({key!r})")
    if raw["tier"] not in TIERS:
        raise SpecialConfigError(f"{what}.tier must be one of {', '.join(TIERS)}")
    needs = raw["needs"]
    stats = (*NUMERIC_STATS, DETECTION)
    if not isinstance(needs, list) or len(set(map(str, needs))) != len(needs) \
            or any(need not in stats for need in needs):
        raise SpecialConfigError(f"{what}.needs must be a list of different stats of {', '.join(stats)}")
    if kind == AMBUSH and needs:
        raise SpecialConfigError(f"{what}.needs must be empty (the fight decides)")
    if kind != AMBUSH and not 1 <= len(needs) <= 3:
        raise SpecialConfigError(f"{what}.needs must be 1-3 stats")
    if kind == SCOUT and DETECTION not in needs:
        raise SpecialConfigError(f"{what}.needs must have {DETECTION} (only a pet that detects bosses may go)")
    return Special(kind, key, _whole(raw["weight"], f"{what}.weight", 0, 1000), TIERS.index(raw["tier"]),
                   _whole(raw["hours"], f"{what}.hours", 1, 48), tuple(needs),
                   _text(raw["emoji"], f"{what}.emoji", 16), _text(raw["name"], f"{what}.name", NAME_MAX),
                   _text(raw["flavour"], f"{what}.flavour", TEXT_MAX), _text(raw["success"], f"{what}.success",
                                                                            TEXT_MAX))


def load_tips(path: Path | None = None) -> tuple[Tip, ...]:
    """Read and check ``config/missionTips.json``: ``[{"id": "short-kebab-id", "text": "..."}, ...]``.

    Strict: a list that is not empty, every entry exactly ``id`` and ``text``,
    the ids short kebab-case and different, every text 1-600 characters with
    no "lobby".  :class:`SpecialConfigError` otherwise.
    """
    path = TIPS_FILE if path is None else path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SpecialConfigError(f"{path.name}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise SpecialConfigError(f"{path.name}: must be a list that is not empty")
    tips: list[Tip] = []
    for number, entry in enumerate(raw):
        what = f"{path.name}[{number}]"
        if not isinstance(entry, dict) or set(entry) != {"id", "text"}:
            raise SpecialConfigError(f"{what} must be an object with exactly id and text")
        tip_id = entry["id"]
        if not isinstance(tip_id, str) or len(tip_id) > TIP_ID_MAX or not _TIP_ID.fullmatch(tip_id):
            raise SpecialConfigError(f"{what}.id must be a short kebab-case id ({tip_id!r})")
        tips.append(Tip(tip_id, _text(entry["text"], f"{what}.text", TIP_TEXT_MAX, TIP_FORBIDDEN).strip()))
    if len({tip.id for tip in tips}) != len(tips):
        raise SpecialConfigError(f"{path.name}: an id is used twice")
    return tuple(tips)


async def _report(bot: Any, attribute: str, text: str) -> None:
    """The owner hears ``text`` at most once per :data:`REPORT_GAP` (per ``attribute``).  Never raises."""
    now = time.monotonic()
    last = getattr(bot, attribute, None)
    if last is not None and now - last < REPORT_GAP:
        return
    try:
        setattr(bot, attribute, now)
        report = getattr(bot, "log_to_owner", None)
        if report is not None:
            await report(text)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - only a report
        log.exception("Special missions: the owner could not be told.")


MSG_OWNER_CONFIG = ("Zlecenia specjalne są wyłączone: plik `config/missionsSpecial.json` jest błędny (`{error}`). "
                    "Zwykłe zlecenia działają dalej; bot wczyta poprawiony plik sam, bez restartu.")
MSG_OWNER_TIPS = ("Zlecenie „Zebranie informacji” nie ma ciekawostek: plik `config/missionTips.json` jest błędny "
                  "(`{error}`). Do czasu poprawki towarzysze przynoszą ogólnikową plotkę.")


async def config_or_none(bot: Any) -> SpecialConfig | None:
    """The special config, or None when it is broken (the owner is told).  Never raises."""
    try:
        return load_config()
    except SpecialConfigError as exc:
        log.error("Special missions: %s", exc)
        await _report(bot, "_special_missions_told", MSG_OWNER_CONFIG.format(error=exc))
        return None


def config_quietly() -> SpecialConfig | None:
    """The special config for a text (None when it is broken).  Never raises."""
    try:
        return load_config()
    except Exception:  # noqa: BLE001 - a text: the key is enough
        return None


async def tips_or_none(bot: Any) -> tuple[Tip, ...] | None:
    """The tips, or None when the file is broken or empty (the owner is told).  Never raises."""
    try:
        return load_tips()
    except SpecialConfigError as exc:
        log.error("Special missions: %s", exc)
        await _report(bot, "_special_tips_told", MSG_OWNER_TIPS.format(error=exc))
        return None


# -- the roll of the board -----------------------------------------------------------------

#: Every random draw of the special missions (which one, the target, the fight's seed, the share, the tip):
#: their own, so that the tests that rig the global ``random`` stay as they were.
_rng = random.Random()


def roll(chance: Fraction) -> bool:
    """Does a new board get a special mission (``chance``)?  ``tests/conftest.py`` switches it off."""
    return _rng.random() < chance


def kind_of(offer_or_outcome: Any) -> str | None:
    """The special kind of an offer / outcome (a mapping), or None for an ordinary one."""
    try:
        kind = offer_or_outcome.get("special")
    except AttributeError:
        return None
    return kind if kind in KINDS else None


def special_offer(missions_config: Any, special: Special) -> dict[str, Any]:
    """The snapshot of ``special`` as an offer of the board (like ``missions._offer``; no ★, multiplier 1)."""
    tier = missions_config.tier(special.tier)
    return {"key": special.key, "special": special.kind, "tier": special.tier, "hours": special.hours, "mult": 1,
            "star": None,
            "needs": [[need, 1 if need == DETECTION else tier.targets[need]] for need in special.needs],
            "base": tier.base, "talent": tier.talent, "span": tier.span, "min": tier.min, "max": tier.max}


async def with_special(con: Any, bot: "AlterBot", player_id: int, missions_config: Any,
                       offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``offers`` (a new board), slot 1 replaced by a special mission now and then.  Never raises a statement
    error into the caller's transaction: every table it reads is asked for first (``to_regclass``)."""
    special_config = await config_or_none(bot)
    if special_config is None or not offers or not roll(special_config.chance):
        return offers
    weighted = []
    for kind in KINDS:
        special = special_config.missions[kind]
        if special.weight > 0 and await eligible(con, bot, player_id, kind, special_config):
            weighted.append(special)
    if not weighted:
        log.info("Special missions: player %s could take none of them now.", player_id)
        return offers
    special = _rng.choices(weighted, weights=[special.weight for special in weighted])[0]
    log.info("Special missions: player %s gets %s on his board.", player_id, special.key)
    return [special_offer(missions_config, special), *offers[1:]]


async def eligible(con: Any, bot: "AlterBot", player_id: int, kind: str, special_config: SpecialConfig) -> bool:
    """Whether ``kind`` may be offered to the player now."""
    if kind == AMBUSH:
        return bool(await targets(con, bot, player_id, special_config.ambush.active_days, limit=1))
    if kind == SCOUT:
        candidates, _eggs = await pets.mission_pets(bot, player_id)
        return any(_detects(candidate.row) for candidate in candidates)
    if kind == STABLE:
        if not await pets.upgrades_available(bot):
            return False
        if await pets.stable_places(bot, player_id) >= pets.STABLE_MAX_PLACES:
            return False
        return await stable_progress(con, player_id) < special_config.stable_series
    return kind == TIPS


def _detects(pet: Any) -> bool:
    try:
        return bool(pet["detection"])
    except (KeyError, IndexError, TypeError):
        return False


# -- the history: the series and the tips seen ---------------------------------------------

#: The paid missions of a player whose outcome names a special kind (parsed in Python: an old row whose
#: JSON cannot be read must never abort the caller's transaction).  Only the paid ones are needed: no new
#: board is drawn while a pet of the player is away (``missions._SQL_ROLL``) - the one on its way is
#: claimed first, so a series' last success or the last tip is always in the history when the next board
#: is drawn and sent.
_SQL_HISTORY = """SELECT OUTCOME FROM PET_MISSIONS
                  WHERE PLAYER_ID = $1 AND STATUS = 'paid' AND OUTCOME LIKE '%"special"%'"""


async def _history(q: Any, player_id: int, kind: str) -> list[dict[str, Any]]:
    found = []
    for row in await q.fetch(_SQL_HISTORY, player_id):
        try:
            outcome = json.loads(row["outcome"])
        except (TypeError, ValueError):
            continue
        if isinstance(outcome, dict) and outcome.get("special") == kind:
            found.append(outcome)
    return found


def _won(outcome: Mapping[str, Any]) -> bool:
    return outcome.get("result") in ("success", "great")


async def stable_progress(q: Any, player_id: Any) -> int:
    """How many Rozbudowy stajni of the player succeeded (paid ones)."""
    return sum(1 for outcome in await _history(q, pets._pid(player_id), STABLE) if _won(outcome))


async def tips_seen(q: Any, player_id: int) -> Counter[str]:
    """How many times the player got each tip (paid successful missions)."""
    seen: Counter[str] = Counter()
    for outcome in await _history(q, player_id, TIPS):
        if _won(outcome) and isinstance(outcome.get("tip"), dict):
            seen[str(outcome["tip"].get("id"))] += 1
    return seen


def pick_tip(tips: Sequence[Tip], seen: Mapping[str, int]) -> Tip:
    """A tip the player has seen the fewest times (never seen first; once all are seen, a new round)."""
    fewest = min(seen.get(tip.id, 0) for tip in tips)
    return _rng.choice([tip for tip in tips if seen.get(tip.id, 0) == fewest])


# -- the Zasadzka: who may be attacked --------------------------------------------------------

_SQL_ACTIVE = "SELECT PLAYER_ID FROM PLAYER_ACTIVITY WHERE LAST_SEEN > now() - make_interval(days => $1)"
#: The players' present pets (hatched, at the side, not on a mission, not injured): ``{away}`` / ``{injured}``.
_SQL_TARGETS = """SELECT o.PLAYER_ID AS OWNER_ID, p.* FROM PETOWNER o JOIN PETS p ON p.PET_ID = o.PET_ID
                  WHERE o.PLAYER_ID = ANY($1::numeric[]) AND o.PLAYER_ID <> $2 AND o.PET_ID > 0
                        AND p.PET_LVL >= 1 AND {away} AND {injured}"""
#: At most this many candidates are looked at (each needs a member look-up).
TARGET_LOOK = 25


async def active_players(q: Any, bot: Any, days: int) -> set[int]:
    """The players seen within the last ``days``: the event pace's table (``PLAYER_ACTIVITY``, asked for
    first: a missing table must not abort the caller's transaction) and its memory (moments not written yet)."""
    since = clock.utcnow().timestamp() - days * 86400
    found = {int(player) for player, moment in pace.activity(bot).seen.items() if moment.timestamp() > since}
    if await q.fetchval(f"SELECT to_regclass('{pace.TABLE.lower()}') IS NOT NULL"):
        found |= {int(row["player_id"]) for row in await q.fetch(_SQL_ACTIVE, days)}
    return found


async def targets(q: Any, bot: "AlterBot", player_id: int, days: int, *, limit: int = TARGET_LOOK) -> list[tuple[Any, Any]]:
    """``(the pet's row, the member)`` of players the Zasadzka may attack - at most ``limit``, shuffled."""
    active = await active_players(q, bot, days)
    active.discard(int(player_id))
    if not active:
        return []
    away = pets.sql_not_away("p.PET_ID", await pets.missions_table_ready(bot))
    injured = shrineperks.sql_not_injured("p.PET_ID", await shrineperks.table_ready(bot))
    rows = list(await q.fetch(_SQL_TARGETS.format(away=away, injured=injured), sorted(active), player_id))
    _rng.shuffle(rows)
    found: list[tuple[Any, Any]] = []
    owners: set[int] = set()
    for row in rows[:TARGET_LOOK * 2]:
        owner = pets._int(row["owner_id"])
        if owner in owners:
            continue
        member = await bot.member(owner)
        if member is None or getattr(member, "bot", False):
            continue
        owners.add(owner)
        found.append((row, member))
        if len(found) >= limit:
            break
    return found


def _fighter_snapshot(pet: Any, member: Any) -> dict[str, Any]:
    """What the fight and its replay need of one side (``training._fighter``'s data)."""
    fighter = training._fighter(member, pet)
    return {"pet": fighter.name, "species": fighter.species, "level": fighter.level, "pet_id": fighter.pet_id,
            "owner": str(getattr(member, "display_name", None) or member), "stats": dict(fighter.stats)}


def ambush_fight(outcome: Mapping[str, Any]) -> tuple[training.Sparring, int]:
    """The stored fight of a Zasadzka: ``(the fight, the winner)`` - 0 the attacker, 1 the attacked pet.

    Played again from the stored seed and stats (``training.simulate``; a draw
    is decided by one more draw of the same seed, as the training does), so the
    replay is exactly the fight that decided the mission.
    """
    rng = random.Random(int(outcome["seed"]))
    sparring = training.simulate(outcome["attacker"]["stats"], outcome["target"]["stats"], rng)
    winner = sparring.winner if sparring.winner is not None else rng.randrange(2)
    return sparring, winner


# -- the send ----------------------------------------------------------------------------------

#: :func:`at_send`'s refusals (``missions.Sent`` statuses).
NO_TARGET, CHANGED = "no_target", "changed"


async def at_send(con: Any, bot: "AlterBot", member: Any, player_id: int, missions_config: Any,
                  offer: Mapping[str, Any], pet: Any, chance: int, *, rng: Any) -> dict[str, Any] | str:
    """The outcome of a special offer, drawn at the send inside its transaction (or a refusal status).

    ``rng``: the missions' ``random`` (the success roll and the failure line, as
    ``missions.roll_outcome`` draws them).  A failure brings the tier's
    ``failure_shards``, as every mission does.
    """
    kind = kind_of(offer)
    special_config = await config_or_none(bot)  # (broken since the roll: the shipped numbers)
    rules = special_config.ambush if special_config is not None else DEFAULT_AMBUSH
    success = special_config.missions[kind].success if special_config is not None else MSG_SUCCESS_FALLBACK
    tier = missions_config.tier(int(offer["tier"]))
    failure = [{"kind": "shards", "n": tier.failure_shards}] if tier.failure_shards > 0 else []
    if kind == AMBUSH:
        found = await targets(con, bot, player_id, rules.active_days, limit=1)
        if not found:
            return NO_TARGET
        target_pet, target = found[0]
        outcome: dict[str, Any] = {
            "special": AMBUSH, "seed": _rng.randrange(2 ** 31),
            "scrolls_percent": _rng.randint(rules.scrolls_percent_min, rules.scrolls_percent_max),
            "attacker": _fighter_snapshot(pet, member),
            "target": {**_fighter_snapshot(target_pet, target), "id": int(target.id)}}
        _sparring, winner = ambush_fight(outcome)
        won = winner == 0
        line = success if won else MSG_AMBUSH_LOST_LINE  # (not a shared failure line: "pogoda pokrzyżowała plany")
        outcome.update(result="success" if won else "fail", roll=0 if won else 99, line=line,
                       rewards=[] if won else failure)
        return outcome
    if kind == SCOUT and not _detects(pet):
        return CHANGED
    roll_value = rng.randrange(100)
    if roll_value >= chance:
        return {"special": kind, "result": "fail", "roll": roll_value,
                "line": missions_config.failure_lines[rng.randrange(len(missions_config.failure_lines))],
                "rewards": failure}
    outcome = {"special": kind, "result": "success", "roll": roll_value, "line": success, "rewards": []}
    if kind == TIPS:
        tips = await tips_or_none(bot)
        tip = pick_tip(tips, await tips_seen(con, player_id)) if tips else None
        outcome["tip"] = {"id": tip.id, "text": tip.text} if tip is not None else {"id": "", "text": TIP_FALLBACK}
    return outcome


def fight_power(pet: Any) -> float:
    """A rough strength of a pet in the training's fight - only to name the strongest one on the board.

    The mean blow (full power with REPLACE_PERC, times SLOW_PERC and the
    critical hits) times how long it lasts (its DEF_PERC) and how much life the
    opponent loses at the start (its LOWHP_PERC).
    """
    def stat(key: str) -> float:
        return min(max(training._stat(pet, key.lower()), 0.0), 90.0)

    replace = stat("REPLACE_PERC") / 100
    blow = ((1 - replace) * (training.BLOW_MIN + training.BLOW_MAX) / 2 + replace * training.BLOW_MAX)
    blow *= (100 + stat("SLOW_PERC")) / 100 * (100 + stat("CRIT_PERC")) / 100
    return blow * 100 / (100 - stat("DEF_PERC")) * 100 / (100 - stat("LOWHP_PERC"))


# -- the claim -----------------------------------------------------------------------------------

async def locks_of(con: Any, mission_id: int, player_id: int) -> tuple[int, ...]:
    """The other players a claim must lock (the attacked one of a Zasadzka), read before the locks.

    The outcome never changes after the send; the claim locks every player in
    the order of their lock keys, so two Zasadzki claimed at once never wait
    for each other in a circle.
    """
    text = await con.fetchval("SELECT OUTCOME FROM PET_MISSIONS WHERE MISSION_ID = $1 AND PLAYER_ID = $2 "
                              "AND STATUS = 'away'", mission_id, player_id)
    try:
        outcome = json.loads(text) if text is not None else None
        if isinstance(outcome, dict) and outcome.get("special") == AMBUSH:
            return (int(outcome["target"]["id"]),)
    except (TypeError, ValueError, KeyError):
        pass
    return ()


def _share(have: int, percent: int, cap: int) -> int:
    """``percent`` % of ``have`` rounded half up, at most ``cap``, never below 0."""
    if have <= 0 or percent <= 0 or cap <= 0:
        return 0
    return max(0, min(cap, math.floor(Fraction(have * percent, 100) + Fraction(1, 2))))


async def _scrolls_of(con: Any, player_id: int) -> int:
    return pets._int(await con.fetchval(
        "SELECT MAX(COALESCE(REROLL_SCROLL, 0)) FROM PETOWNER WHERE PLAYER_ID = $1", player_id))


async def _points_of(con: Any, player_id: int) -> int:
    value = await con.fetchval("SELECT POINTS FROM RANKING WHERE ID = $1 FOR UPDATE", str(player_id))
    try:
        return max(math.floor(value), 0) if value is not None else 0
    except (TypeError, ValueError):
        return 0


async def grant_in(con: Any, bot: "AlterBot", player_id: int, row: Any, outcome: Mapping[str, Any],
                   missions_config: Any, *, upgrades: bool) -> list[dict[str, Any]]:
    """The ``RESULT`` lines of a special mission, paid inside the claim's transaction (the locks are held).

    * Zasadzka: the winner takes the loser's scrolls and points;
    * Zwiady: the report as the cycle knows it now (kept in the line; only its player sees it, by DM);
    * Rozbudowa stajni: the series' progress, its last success a stable place (or the compensation of a
      place when every place is there already);
    * Zebranie informacji: the tip drawn at the send.
    """
    kind = kind_of(outcome)
    won = _won(outcome)
    if kind == AMBUSH:
        special_config = config_quietly()
        rules = special_config.ambush if special_config is not None else DEFAULT_AMBUSH
        target = outcome.get("target") or {}
        target_id = pets._int(target.get("id"))
        winner, loser = (player_id, target_id) if won else (target_id, player_id)
        scrolls = _share(await _scrolls_of(con, loser), pets._int(outcome.get("scrolls_percent")),
                         rules.scrolls_max)
        if scrolls and await pets.take_scrolls_in(con, loser, scrolls) is not None:
            await pets.add_items_in(con, winner, scrolls=scrolls)
        else:
            scrolls = 0
        points = _share(await _points_of(con, loser), rules.points_percent, rules.points_max)
        if points:
            await con.execute("UPDATE RANKING SET POINTS = POINTS - $2 WHERE ID = $1", str(loser), points)
            member = await bot.member(winner)
            await con.execute("""INSERT INTO RANKING (ID, NICK, POINTS) VALUES ($1, $2, $3)
                                 ON CONFLICT (ID) DO UPDATE SET POINTS = RANKING.POINTS + EXCLUDED.POINTS""",
                              str(winner), member.name if member is not None else str(winner), points)
        log.info("Special missions: ambush of %s on %s %s: %s scrolls, %s points moved.", player_id, target_id,
                 "won" if won else "lost", scrolls, points)
        return [{"kind": "ambush", "won": won, "target_id": target_id, "target": str(target.get("owner") or ""),
                 "target_pet": str(target.get("pet") or ""), "scrolls": scrolls, "points": points}]
    if kind == SCOUT:
        return [{"kind": "scout", "report": await scout_report(bot), "dm": None}] if won else []
    if kind == STABLE:
        special_config = config_quietly()
        series = special_config.stable_series if special_config is not None else DEFAULT_SERIES
        done = await stable_progress(con, player_id)  # (this one counts: its row is paid already)
        if not won:
            return [{"kind": "stable", "progress": min(done, series), "of": series, "failed": True}]
        line: dict[str, Any] = {"kind": "stable", "progress": min(done, series), "of": series}
        if done == series:
            places = await pets.add_stable_place_in(con, player_id, pets.STABLE_MAX_PLACES) if upgrades else 0
            if places:
                line["places"] = places
            else:
                item, count = missions_config.compensation["place"]
                await pets.add_items_in(con, player_id, **{item: count})
                line["comp"] = {item: count}
        return [line]
    if kind == TIPS and won:
        tip = outcome.get("tip") if isinstance(outcome.get("tip"), dict) else {}
        return [{"kind": "tip", "id": str(tip.get("id") or ""), "text": str(tip.get("text") or TIP_FALLBACK)}]
    return []


async def after_claim(bot: "AlterBot", player_id: int, row: Any, lines: list[dict[str, Any]]) -> bool:
    """After the claim's commit: the attacked player's DM, the scout's report by DM.  Whether ``lines``
    changed (the caller keeps them again).  Never raises: the claim is paid already."""
    changed = False
    for line in lines:
        try:
            if line.get("kind") == "ambush":
                await _tell_target(bot, player_id, line)
            elif line.get("kind") == "scout":
                line["dm"] = await send_report(bot, player_id, line.get("report"))
                changed = True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - best effort
            log.exception("Special missions: the messages after mission %s failed.", row["mission_id"])
    return changed


# -- the Zwiady's report --------------------------------------------------------------------

async def scout_report(bot: "AlterBot") -> dict[str, Any]:
    """The next SCHEDULED boss as the cycle knows it now: ``{"at": ISO, "rarity": n}`` or ``{}`` (none known:
    a boss is there already, a summoned one stands, the cycle is off).  The shrine's boost and the hour are
    applied as ``boss_cycle.final_rarity`` will apply them - "jeśli nic się nie zmieni"."""
    from . import boss_cycle, modifiers

    try:
        cycle = bot.boss_cycle
        if not cycle.next_boss_waits() or cycle.arrives_at is None:
            return {}
        boost = 0
        try:
            boost = int((await modifiers.load_modifiers(bot)).get("rarity_boost", 0))
        except Exception:  # noqa: BLE001 - the base rarity is still worth telling
            log.exception("Special missions: the modifiers could not be read for a report.")
        arrives = cycle.arrives_at
        rarity = boss_cycle.final_rarity(cycle.base_rarity, boost, arrives.astimezone(clock.WARSAW),
                                         debug=bool(getattr(bot, "debug", False)))
        return {"at": arrives.isoformat(), "rarity": int(rarity)}
    except Exception:  # noqa: BLE001 - a report that cannot be made says so
        log.exception("Special missions: the scout report could not be made.")
        return {}


MSG_REPORT = ("🔭 **Raport ze zwiadów**\nNastępny boss nadciągnie około **{hour}** ({when_t}, {when_r}) - "
              "będzie to boss {square} **{rarity}**, jeśli nic się nie zmieni.")
MSG_REPORT_NONE = ("🔭 **Raport ze zwiadów**\nTwój towarzysz nie wypatrzył bossa na horyzoncie - któryś stoi już "
                   "na kanale albo nikt jeszcze nie wie, kiedy przyjdzie następny.")


def report_text(report: Any) -> str:
    """The DM of a scout's report (a stored ``report`` of :func:`scout_report`)."""
    from . import boss_cycle

    try:
        moment = datetime.fromisoformat(str(report["at"]))
        rarity = int(report["rarity"])
    except (TypeError, ValueError, KeyError):
        return MSG_REPORT_NONE
    local = moment.astimezone(clock.WARSAW)
    return MSG_REPORT.format(hour=local.strftime("%H:%M"), when_t=ui.when(moment, "t"), when_r=ui.when(moment),
                             square=boss_cycle.rarity_emoji(rarity),
                             rarity=boss_cycle.RARITY_NAMES.get(rarity, boss_cycle.RARITY_NAMES[3]))


async def send_report(bot: "AlterBot", player_id: int, report: Any) -> bool:
    """DM the report to the player; True when Discord took it.  Never raises."""
    try:
        member = await bot.member(player_id)
        if member is None:
            return False
        await io.send(member, report_text(report), attempts=1)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - closed DMs: the button tries again
        log.info("Special missions: the scout report of %s could not be sent (%s: %s).", player_id,
                 type(exc).__name__, exc)
        return False


MSG_TARGET_WON = ("⚔️ Towarzysz gracza **{attacker}** urządził zasadzkę na Twojego towarzysza **{pet}** i wygrał. "
                  "{lost}")
MSG_TARGET_LOST = ("🛡️ Towarzysz gracza **{attacker}** urządził zasadzkę na Twojego towarzysza **{pet}**, ale "
                   "**{pet}** go odparł! {got}")
MSG_TARGET_TOOK = "Zabrał Ci {what}."
MSG_TARGET_GOT = "W nagrodę dostajesz {what}."
MSG_TARGET_NOTHING = "Nic nie zmieniło właściciela."


def _moved(scrolls: int, points: int) -> str:
    """``3 zwoje odrodzenia i 2 pkt rankingu`` (what moved), or ``""``."""
    parts = []
    if scrolls > 0:
        parts.append(pets._scrolls(scrolls) + " odrodzenia")
    if points > 0:
        parts.append(f"{points} pkt rankingu")
    return " i ".join(parts)


async def _tell_target(bot: "AlterBot", player_id: int, line: Mapping[str, Any]) -> None:
    """The attacked player hears of the Zasadzka by DM (best effort; never on the channel)."""
    target = await bot.member(pets._int(line.get("target_id")))
    if target is None:
        return
    attacker = await bot.member(player_id)
    name = training._safe(str(getattr(attacker, "display_name", None) or player_id))
    moved = _moved(pets._int(line.get("scrolls")), pets._int(line.get("points")))
    pet = training._safe(str(line.get("target_pet") or pets.DEFAULT_NAME))
    if line.get("won"):
        text = MSG_TARGET_WON.format(attacker=name, pet=pet,
                                     lost=MSG_TARGET_TOOK.format(what=moved) if moved else MSG_TARGET_NOTHING)
    else:
        text = MSG_TARGET_LOST.format(attacker=name, pet=pet,
                                      got=MSG_TARGET_GOT.format(what=moved) if moved else MSG_TARGET_NOTHING)
    try:
        await io.send(target, text, attempts=1)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - closed DMs: nothing else to do
        log.info("Special missions: the attacked player %s could not be told (%s: %s).", target.id,
                 type(exc).__name__, exc)


# -- the texts -----------------------------------------------------------------------------------

#: The rules of each special mission on the board (owner, 2026-12-01: short, "- **...**" lines).
RULES: dict[str, tuple[str, ...]] = {
    AMBUSH: ("- **Twój towarzysz napadnie na towarzysza innego gracza**",
             "- **Wygrana: zabierze mu część zwojów odrodzenia i punktów rankingu**",
             "- **Przegrana: to Ty oddasz mu ich część**"),
    SCOUT: ("- **Wyruszyć może tylko towarzysz, który wyczuwa bossy**",
            "- **Przyniesie godzinę i rzadkość następnego bossa**",
            "- **Raport dostaniesz w prywatnej wiadomości**"),
    STABLE: ("- **Każde udane zlecenie przybliża rozbudowę stajni**",
             "- **Po {series} udanych dostaniesz nowe miejsce w stajni**"),
    TIPS: ("- **Towarzysz wróci z jedną z tajemnic Wordianu**",),
}
MSG_STABLE_PROGRESS = "Postęp: **{progress}/{series}**"
MSG_AMBUSH_NEEDS = "Liczy się: siła w walce"
MSG_AMBUSH_BEST = "🐾 Najsilniejszy: **{name}** ({where})"
MSG_AMBUSH_PICK = "⚔️ **O wyniku zdecyduje walka z towarzyszem innego gracza.**"
MSG_AMBUSH_PROGRESS = "⚔️ wynik rozstrzygnie walka"
MSG_OPTION_FIGHT = "Walka zdecyduje · {where}"
#: The line of a lost Zasadzka (the shared failure lines of the missions tell of weather and lost tracks).
MSG_AMBUSH_LOST_LINE = "Tym razem silniejszy okazał się cudzy towarzysz."
#: The stats of the fight on the pick (the training's, in its order).
FIGHT_STATS: tuple[tuple[str, str], ...] = (("CRIT_PERC", "💥"), ("REPLACE_PERC", "🔄"), ("DEF_PERC", "🛡️"),
                                            ("LOWHP_PERC", "⚔️"), ("SLOW_PERC", "🐢"))

TIP_FALLBACK = ("W karczmie mówiono tego dnia tylko o pogodzie - tym razem nie usłyszał niczego, czego byś nie "
                "wiedział.")

RESULT_TITLES: dict[str, str] = {"won": "⚔️ {name} wygrał walkę w zasadzce!",
                                 "lost": "❌ {name} przegrał walkę w zasadzce"}
MSG_RESULT_SUCCESS = "<@{player_id}>, Twój towarzysz wykonał zlecenie specjalne {mark} **{mission}** (szansa była {chance}%)."
MSG_RESULT_FAIL = ("<@{player_id}>, zlecenie specjalne {mark} **{mission}** się nie powiodło "
                   "<:Sadge:936907659142111273> (szansa była {chance}%).")
MSG_RESULT_AMBUSH = ("<@{player_id}>, zlecenie specjalne {mark} **{mission}**: Twój towarzysz napadł na towarzysza "
                     "**{pet}** gracza **{target}**.")
MSG_LINE_AMBUSH_WON = "⚔️ **Wygrana!** Zabiera mu {what}."
MSG_LINE_AMBUSH_LOST = "💔 **Przegrana.** Gracz **{target}** zabiera Ci {what}."
MSG_LINE_AMBUSH_NOTHING_WON = "⚔️ **Wygrana!** Tym razem nie było czego zabrać."
MSG_LINE_AMBUSH_NOTHING_LOST = "💔 **Przegrana** - na szczęście nie było czego Ci zabrać."
MSG_LINE_SCOUT = "📨 Raport ze zwiadów wysłałem Ci w prywatnej wiadomości."
MSG_LINE_SCOUT_FAILED = ("📪 Nie mogę wysłać Ci prywatnej wiadomości z raportem - włącz wiadomości od członków "
                         "serwera i kliknij **Wyślij raport**.")
MSG_LINE_STABLE = "🔨 Rozbudowa stajni: postęp **{progress}/{series}**"
MSG_LINE_STABLE_FAILED = "🔨 Rozbudowa stajni: postęp bez zmian - **{progress}/{series}**"
MSG_LINE_STABLE_DONE = "🐴 **Stajnia rozbudowana!** Masz teraz {places} miejsc."
MSG_LINE_STABLE_COMP = "🐴 Stajnia rozbudowana - ale masz już wszystkie miejsca, więc dostajesz {comp}"
MSG_LINE_TIP = "📖 **Czego się dowiedział:**\n{text}"

LABEL_REPLAY = "Odtwórz walkę"
LABEL_REPORT = "Wyślij raport"
MSG_REPLAY = "🎬 Powtórka zasadzki: **{first}** kontra **{second}**"
MSG_REPLAY_RUNNING = "Na kanale trwa już powtórka walki - poczekaj, aż się skończy."
MSG_REPLAY_GONE = "Tej walki nie da się już odtworzyć."
MSG_REPORT_SENT = "📨 Raport ze zwiadów jest już w Twojej prywatnej wiadomości."
MSG_REPORT_FAILED = ("📪 Nadal nie mogę wysłać Ci prywatnej wiadomości - sprawdź, czy masz włączone wiadomości "
                     "od członków serwera.")


def rules_text(kind: str, special_config: SpecialConfig | None, *, progress: int | None = None) -> str:
    """The rule lines of a special offer on the board (with the series' progress of the Rozbudowa stajni)."""
    series = special_config.stable_series if special_config is not None else DEFAULT_SERIES
    lines = [line.format(series=series) for line in RULES.get(kind, ())]
    if kind == STABLE and progress is not None:
        lines.append(MSG_STABLE_PROGRESS.format(progress=min(progress, series), series=series))
    return "\n".join(lines)


def result_line(entry: Mapping[str, Any]) -> str | None:
    """One special line of a result (an entry of ``RESULT.lines``), or None."""
    kind = entry.get("kind")
    if kind == "ambush":
        what = _moved(pets._int(entry.get("scrolls")), pets._int(entry.get("points")))
        target = training._safe(str(entry.get("target") or "?"))
        if entry.get("won"):
            return MSG_LINE_AMBUSH_WON.format(what=what) if what else MSG_LINE_AMBUSH_NOTHING_WON
        return MSG_LINE_AMBUSH_LOST.format(target=target, what=what) if what else MSG_LINE_AMBUSH_NOTHING_LOST
    if kind == "scout":
        return MSG_LINE_SCOUT if entry.get("dm") is True else MSG_LINE_SCOUT_FAILED
    if kind == "stable":
        progress, series = pets._int(entry.get("progress")), pets._int(entry.get("of")) or DEFAULT_SERIES
        text = (MSG_LINE_STABLE_FAILED if entry.get("failed") else MSG_LINE_STABLE).format(progress=progress,
                                                                                         series=series)
        if entry.get("places"):
            text += "\n" + MSG_LINE_STABLE_DONE.format(places=pets._int(entry["places"]))
        elif entry.get("comp"):
            from . import missions

            text += "\n" + MSG_LINE_STABLE_COMP.format(comp=missions._comp_text(entry["comp"]))
        return text
    if kind == "tip":
        return MSG_LINE_TIP.format(text=str(entry.get("text") or TIP_FALLBACK))
    return None


def report_pending(row: Any) -> bool:
    """Whether a paid mission's scout report has not reached its player yet (the "Wyślij raport" button)."""
    return _scout_line(row) is not None


def _scout_line(row: Any) -> dict[str, Any] | None:
    try:
        result = json.loads(row["result"]) if row["result"] is not None else None
    except (TypeError, ValueError, KeyError):
        return None
    for entry in (result or {}).get("lines") or () if isinstance(result, dict) else ():
        if isinstance(entry, dict) and entry.get("kind") == "scout" and entry.get("dm") is not True:
            return entry
    return None


def replayable(row: Any) -> bool:
    """Whether ``row`` is a paid Zasadzka whose fight can be replayed.

    The replay plays the fight again from its seed (:func:`ambush_fight`); a
    later change of the training's fight would play another one - when its
    winner is not the one that was paid, there is no replay rather than a
    replay that contradicts the result.
    """
    try:
        if row["status"] != "paid":
            return False
        outcome = json.loads(row["outcome"])
        if not isinstance(outcome, dict) or outcome.get("special") != AMBUSH or "seed" not in outcome:
            return False
        _sparring, winner = ambush_fight(outcome)
        return (winner == 0) == _won(outcome)
    except (TypeError, ValueError, KeyError, AttributeError, ArithmeticError):
        return False


# -- the replay ("Odtwórz walkę") and the report button ------------------------------------------

#: The channels where a replay is shown right now (one at a time per channel).
_replaying: set[int] = set()


class _Owner:
    """Who a side of a replayed fight belongs to: only a name (nobody is mentioned)."""

    def __init__(self, name: str) -> None:
        self.display_name = name
        self.mention = name

    def __str__(self) -> str:
        return self.display_name


def _side(side: Mapping[str, Any]) -> training.Fighter:
    stats = {key: float(value) for key, value in dict(side.get("stats") or {}).items()}
    return training.Fighter(member=_Owner(str(side.get("owner") or "?")), pet_id=pets._int(side.get("pet_id")),
                            name=str(side.get("pet") or pets.DEFAULT_NAME), species=str(side.get("species") or ""),
                            level=pets._int(side.get("level")), stats=stats)


async def replay(scene: "Scene", outcome: Mapping[str, Any]) -> bool:
    """Show the stored fight of a Zasadzka on the channel, as the training shows its fights.  False when it
    was not shown (another replay runs there, a typed fight runs, the outcome cannot be read)."""
    channel_id = int(getattr(scene.channel, "id", 0) or 0)
    if challenge.fight_on(scene.channel) or channel_id in _replaying:
        return False
    try:
        pair = (_side(outcome["attacker"]), _side(outcome["target"]))
        sparring, winner = ambush_fight(outcome)
    except (TypeError, ValueError, KeyError):
        return False
    _replaying.add(channel_id)
    try:
        quiet = discord.AllowedMentions.none()
        message = await scene.send(MSG_REPLAY.format(first=pair[0].shown, second=pair[1].shown),
                                   embed=training.fight_embed(pair, sparring, 0), allowed_mentions=quiet)
        counts = training.frame_counts(len(sparring.blows))
        gap = training.edit_gap(len(counts))
        shown = False
        for index, count in enumerate(counts):
            await timing.pause(gap)
            if challenge.fight_on(scene.channel):
                # (A replay holds no busy flag: a boss may come while it runs.  Its edits would then be
                # the stutter the owner does not want - the replay stops; it can be watched again.)
                log.info("Special missions: a replay stopped for a fight on the channel.")
                return True
            last = index == len(counts) - 1
            done = await training._edit(message, training.fight_embed(pair, sparring, count,
                                                                      winner=winner if last else None))
            if done == "gone":
                break
            shown = last and done == "ok"
        if not shown and not challenge.fight_on(scene.channel):
            await scene.send(embed=training.fight_embed(pair, sparring, len(sparring.blows), winner=winner),
                             allowed_mentions=quiet)
        return True
    finally:
        _replaying.discard(channel_id)


async def replay_clicked(interaction: Any, mission_id: int, *, gated: bool = False) -> bool:
    """"Odtwórz walkę": the fight of the Zasadzka ``mission_id`` - for its player and the attacked one."""
    from . import hub  # (lazily: the hub imports half of the game)

    if not gated:
        if not await hub.display_gate(interaction, boss_channel=True):
            return False
        if not await ui.ack(interaction):
            return False
    bot = interaction.client
    row = await bot.db.fetchrow("SELECT * FROM PET_MISSIONS WHERE MISSION_ID = $1", int(mission_id))
    if row is None or not replayable(row):
        await ui.reply(interaction, MSG_REPLAY_GONE)
        return False
    outcome = json.loads(row["outcome"])
    allowed = {pets._int(row["player_id"]), pets._int((outcome.get("target") or {}).get("id"))}
    if getattr(interaction.user, "id", None) not in allowed:
        await ui.reply(interaction, ui.MSG_NOT_YOURS_NAMED.format(player_id=pets._int(row["player_id"])))
        return False
    if int(getattr(interaction.channel, "id", 0) or 0) in _replaying:
        await ui.reply(interaction, MSG_REPLAY_RUNNING)
        return False
    if challenge.fight_on(interaction.channel):  # (a fight began after the gate: the busy notice, swallowed)
        await ui.reply(interaction, ui.MSG_BUSY)
        return False
    return await replay(ui.scene_of(interaction), outcome)


_SQL_KEEP_RESULT = "UPDATE PET_MISSIONS SET RESULT = $2 WHERE MISSION_ID = $1"


async def report_clicked(interaction: Any, mission_id: int, *, gated: bool = False) -> bool:
    """"Wyślij raport": the stored scout report of ``mission_id`` to its player by DM, once more."""
    from . import hub

    if not gated:
        if not await hub.display_gate(interaction, boss_channel=True):
            return False
        if not await ui.ack(interaction):
            return False
    bot = interaction.client
    player_id = pets._pid(interaction.user)
    row = await bot.db.fetchrow("SELECT * FROM PET_MISSIONS WHERE MISSION_ID = $1 AND PLAYER_ID = $2",
                                int(mission_id), player_id)
    line = _scout_line(row) if row is not None else None
    if line is None:
        await ui.reply(interaction, MSG_REPORT_SENT)
        return False
    if not await send_report(bot, player_id, line.get("report")):
        await ui.reply(interaction, MSG_REPORT_FAILED, repeat=True)
        return False
    result = json.loads(row["result"])
    for entry in result.get("lines") or ():
        if isinstance(entry, dict) and entry.get("kind") == "scout":
            entry["dm"] = True
    try:
        await bot.db.execute(_SQL_KEEP_RESULT, int(mission_id), json.dumps(result, ensure_ascii=False),
                             idempotent=True)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the report reached him; only the button stays
        log.exception("Special missions: the sent report of mission %s was not noted.", mission_id)
    await ui.reply(interaction, MSG_REPORT_SENT, repeat=True)
    return True


REPLAY_ID = ui.PREFIX + "mission:replay:{mission_id}"
REPORT_ID = ui.PREFIX + "mission:report:{player_id}:{mission_id}"


class ReplayButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"altermmo:mission:replay:(?P<mission>[0-9]{1,20})"):
    """"Odtwórz walkę" under the post of a Zasadzka (works after a restart)."""

    def __init__(self, mission_id: int) -> None:
        self.mission_id = int(mission_id)
        super().__init__(discord.ui.Button(label=LABEL_REPLAY, emoji="🎬", style=discord.ButtonStyle.secondary,
                                           custom_id=REPLAY_ID.format(mission_id=self.mission_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "ReplayButton":
        return cls(int(match["mission"]))

    async def callback(self, interaction: Any) -> None:
        await _guarded(interaction, replay_clicked(interaction, self.mission_id))


class ReportButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"altermmo:mission:report:(?P<player>[0-9]{1,20}):(?P<mission>[0-9]{1,20})"):
    """"Wyślij raport" under the post of a Zwiady whose report did not reach its player."""

    def __init__(self, player_id: int, mission_id: int) -> None:
        self.player_id, self.mission_id = int(player_id), int(mission_id)
        super().__init__(discord.ui.Button(label=LABEL_REPORT, emoji="📨", style=discord.ButtonStyle.primary,
                                           custom_id=REPORT_ID.format(player_id=self.player_id,
                                                                      mission_id=self.mission_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "ReportButton":
        return cls(int(match["player"]), int(match["mission"]))

    async def callback(self, interaction: Any) -> None:
        if getattr(interaction.user, "id", None) != self.player_id:
            await ui.reply(interaction, ui.MSG_NOT_YOURS_NAMED.format(player_id=self.player_id))
            return
        await _guarded(interaction, report_clicked(interaction, self.mission_id))


async def _guarded(interaction: Any, work: Any) -> None:
    """A click's work; a failure is answered and told to the owner (as the shortcut buttons do)."""
    try:
        await work
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - discord.py would only log it
        log.error("Special missions: a click of %s failed.", getattr(interaction.user, "id", "?"), exc_info=exc)
        await ui.reply(interaction, ui.MSG_FAILED)
        report = getattr(interaction.client, "log_to_owner", None)
        if report is not None:
            await report(f"Błąd przycisku zlecenia specjalnego ({interaction.user}): `{type(exc).__name__}: {exc}`")


def post_items(row: Any) -> list[discord.ui.Item]:
    """The buttons a "towarzysz wrócił" post of ``row`` gets beside "Zlecenia" (the replay, the report)."""
    found: list[discord.ui.Item] = []
    if replayable(row):
        found.append(ReplayButton(pets._int(row["mission_id"])))
    if report_pending(row):
        found.append(ReportButton(pets._int(row["player_id"]), pets._int(row["mission_id"])))
    return found


def register(bot: Any) -> bool:
    """Make the buttons of posts from before a restart work.  Call once; never raises."""
    try:
        bot.add_dynamic_items(ReplayButton, ReportButton)
        return True
    except Exception:  # noqa: BLE001 - the buttons of old posts stay dead, nothing else
        log.exception("Could not register the special missions' buttons.")
        return False


def safe(value: Any) -> str:
    """A player's or a pet's name inside a message: no markdown, no mentions (``training._safe``)."""
    return training._safe(str(value or "?"))
