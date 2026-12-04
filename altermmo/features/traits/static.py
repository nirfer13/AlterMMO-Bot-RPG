"""The traits whose effect is a fixed number (owner, 2026-12-04): Podróżnik, Hazardzista, Szperacz, Alchemik, Sknera.

* **Podróżnik** - the companion missions: ``podroznik.mission_bonus`` (+10) percentage points of success,
  added like "Zaradność w zleceniach" after the offer's cut, the ceiling ``missions.MAX_CHANCE``
  (:func:`mission_chance_delta`); in a fight its fighter's total slow ×``slow_factor`` (0.8, applied after
  every other change - the wine, the potions, the notes - and only to a positive slow).
* **Hazardzista** - the missions' Wielki sukces ``great_factor`` (2) times as likely (``roll < chance *
  factor // great_divisor``: :func:`great_factor`), but ``mission_bonus`` (-8) points of success.
* **Szperacz** - ``drop_boost`` (+10) to the drop of every typed fight and ``slow`` (-6) in every one.
* **Alchemik** - a potion drunk for this fight gives ``potion_bonus`` (+7) instead of ``potions.BONUS``
  (+10), and with ``keep_chance_percent`` (20) it is not used up: it works in this fight AND waits for the
  next one (``potions.note_again``).  The 100-letnie wino is not a potion.
* **Sknera** - the Wędrowny kupiec charges him ``merchant_discount_percent`` (10) less - at least
  ``min_discount`` (1) scroll off a price of ``min_price_for_discount`` (5) or more
  (:func:`merchant_price`) - but the scrolls of his missions ×``mission_scroll_factor`` (0.8,
  :func:`mission_scroll_factor`).

The missions read the trait of the pet that goes - its own ``PETS`` row (``missions.chance_of`` is computed
twice: on the board and again at the send, which refuses a changed chance) - wherever it is sent from.  The
merchant and the fights read the present active pet (:func:`core.active_trait`).
"""

from __future__ import annotations

import logging
import math
from fractions import Fraction
from typing import TYPE_CHECKING, Any, MutableMapping

from . import core

if TYPE_CHECKING:  # pragma: no cover
    from ...bot import AlterBot

log = logging.getLogger(__name__)

PODROZNIK, HAZARDZISTA, SZPERACZ, ALCHEMIK, SKNERA = "podroznik", "hazardzista", "szperacz", "alchemik", "sknera"

#: The pre-fight line when an Alchemik keeps a potion (``who``: the player, ``names``: the potions).
MSG_ALCHEMIST_KEPT = ("⚗️ **{who}**: towarzysz-alchemik coś pomieszał - mikstura ({names}) nie zużyła się i zostaje "
                      "na następną walkę!")
#: Added to the merchant's purchase line of a Sknera (``saved``: "1 zwój odrodzenia").
MSG_STINGY_DEAL = " 💰 *Sknera utargował {saved}.*"


# -- the missions (the sent pet's PETS row) --------------------------------------------------------

def mission_chance_delta(pet: Any) -> int:
    """The percentage points the pet's trait adds to a mission's chance (Podróżnik +, Hazardzista -); 0 for none."""
    trait = core.trait_of(pet)
    if trait not in (PODROZNIK, HAZARDZISTA):
        return 0
    return int(round(core.number(trait, "mission_bonus")))


def great_factor(pet: Any) -> Fraction:
    """How many times as likely the Wielki sukces is for the pet (Hazardzista); 1 for the others."""
    if core.trait_of(pet) != HAZARDZISTA:
        return Fraction(1)
    value = core.number(HAZARDZISTA, "great_factor")
    return Fraction(str(value)) if value > 0 else Fraction(1)


def mission_scroll_factor(pet: Any) -> Fraction:
    """The factor of the Zwoje odrodzenia a mission of the pet pays (Sknera ×0.8); 1 for the others."""
    if core.trait_of(pet) != SKNERA:
        return Fraction(1)
    value = core.number(SKNERA, "mission_scroll_factor")
    return Fraction(str(value)) if value >= 0 else Fraction(1)


# -- the merchant (the present active pet) ---------------------------------------------------------

def stingy_price(price: int, cfg: Any = None) -> int:
    """A Sknera's price of a ware that costs ``price``: ``discount`` percent off (rounded down to whole
    scrolls), at least ``min_discount`` off a price of ``min_price_for_discount`` or more; never below 0."""
    price = int(price)
    if price <= 0:
        return price
    percent = core.number(SKNERA, "merchant_discount_percent", cfg=cfg)
    off = math.floor(Fraction(price) * Fraction(str(percent)) / 100)
    if price >= core.number(SKNERA, "min_price_for_discount", cfg=cfg):
        off = max(off, int(core.number(SKNERA, "min_discount", cfg=cfg)))
    return max(0, price - max(0, off))


async def merchant_price(bot: "AlterBot", player: Any, price: int) -> int:
    """What the Wędrowny kupiec charges the player for a ware listed at ``price`` (a Sknera pays less).  Never raises."""
    if int(price) <= 0:
        return int(price)
    if await core.active_trait(bot, player) != SKNERA:
        return int(price)
    return stingy_price(price)


# -- the fights ------------------------------------------------------------------------------------

@core.register_before(core.ORDER_FLAT)
def _flat(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Szperacz: + drop, - slow; Alchemik: its potions give less, and one may stay."""
    for player in fight.holders(SZPERACZ):
        stats = pets.get(core._pid(player))
        if stats is not None:
            core.add_stat(stats, "DROP_PERC", fight.number(SZPERACZ, "drop_boost"))
            core.add_slow(stats, fight.number(SZPERACZ, "slow"), fight.config)
    for player in fight.holders(ALCHEMIK):
        _alchemist(fight, player, pets)


def _alchemist(fight: core.TraitFight, player: Any, pets: MutableMapping[int, dict[str, Any]]) -> None:
    from .. import potions  # (lazily)

    player_id = core._pid(player)
    kinds = fight.poured.get(player_id) or []
    stats = pets.get(player_id)
    if not kinds or stats is None:
        return
    less = potions.BONUS - fight.number(ALCHEMIK, "potion_bonus")
    for kind in kinds:
        if kind.stat == "SLOW_PERC":
            core.add_slow(stats, -less, fight.config)
        else:
            core.add_stat(stats, kind.stat, -less)
    if not fight.consume:
        return
    chance = fight.number(ALCHEMIK, "keep_chance_percent")
    kept = [kind for kind in kinds if chance > 0 and core.RNG.random() * 100 < chance]
    if kept and potions.note_again(fight.bot, player_id, kept):
        fight.lines.append(MSG_ALCHEMIST_KEPT.format(who=core._display(player),
                                                     names=", ".join(kind.short for kind in kept)))
        log.info("Traits: the Alchemik of %s keeps %s for the next fight.", player_id, [kind.item for kind in kept])


@core.register_before(core.ORDER_FACTOR)
def _factor(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Podróżnik: the fighter's total slow (a positive one) ×``slow_factor`` - after every other change."""
    for player in fight.holders(PODROZNIK):
        stats = pets.get(core._pid(player))
        if stats is None:
            continue
        slow = float(stats.get("SLOW_PERC", 0) or 0)
        if slow > 0:
            stats["SLOW_PERC"] = core.clamp_slow(slow * fight.number(PODROZNIK, "slow_factor"), fight.config)
