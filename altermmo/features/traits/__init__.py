"""Charakter towarzysza (owner, 2026-12-04): a trait a companion hatches with.

:mod:`.core` holds the registry, the config (``config/petTraits.json``), the roll, the stores (the "next
fight notes", a Leń's sleep, once-a-day counters) and the hook points every typed fight calls.  Each
group of traits lives in a module of its own and only registers its behaviour with the ``core.register_*``
decorators:

* :mod:`.static` - Podróżnik, Hazardzista, Szperacz, Alchemik, Sknera (fixed numbers);
* :mod:`.fights` - Narwany, Prowodyr, Nieśmiały, Towarzyski;
* :mod:`.loot` - Kleptoman, Hojny (shared rewards);
* :mod:`.attention` - Atencjusz;
* :mod:`.edges` - Pamiętliwy, Leń, Miksturoholik, Gaduła (before the countdown / once the fight is decided).

Importing this package imports them all (the registrations happen at import).  The rest of the bot uses
the names re-exported here (``from . import traits`` - ``traits.fight_start(...)`` ...).
"""

from __future__ import annotations

from . import core
from .core import (ALL_TRAITS, BOSS_KINDS, KIND_BOSS, KIND_DEITY, KIND_GROUP, KIND_HUNT, KIND_TOWER, NEUTRAL,
                   SAFE_ITEMS, TRAIT_COLUMN, TRAIT_COLUMNS, TRAIT_DEFINITION, TRAITS, FightOutcome, SharedLoot,
                   Trait, TraitFight, active_trait, active_traits, add_note, add_slow, add_stat, clamp_slow,
                   columns_available, config, contest_seconds, describe, fight_start, fight_start_one, forget_rest,
                   hatched_note, is_resting, lines_for_drop, name_of, note_granted, notes_of, restore_tracked,
                   rewards, roll_trait, roster_tag, set_trait, settle_shared_loot, shared_loot, shown_injury,
                   start_rest, stored_trait, trait_of, tracking, window_line)
from . import static  # noqa: E402 - registers its hooks
from . import fights  # noqa: E402,F401 - registers its hooks
from . import loot  # noqa: E402,F401 - registers its hooks
from . import attention  # noqa: E402,F401 - registers its hooks
from . import edges  # noqa: E402,F401 - registers its hooks
from .static import great_factor, merchant_price, mission_chance_delta, mission_scroll_factor  # noqa: E402

__all__ = [
    "ALL_TRAITS", "BOSS_KINDS", "KIND_BOSS", "KIND_DEITY", "KIND_GROUP", "KIND_HUNT", "KIND_TOWER", "NEUTRAL",
    "SAFE_ITEMS", "TRAIT_COLUMN", "TRAIT_COLUMNS", "TRAIT_DEFINITION", "TRAITS", "FightOutcome", "SharedLoot",
    "Trait", "TraitFight", "active_trait", "active_traits", "add_note", "add_slow", "add_stat", "clamp_slow",
    "columns_available", "config", "contest_seconds", "core", "describe", "fight_start", "fight_start_one",
    "forget_rest",
    "great_factor", "hatched_note", "is_resting", "lines_for_drop", "merchant_price", "mission_chance_delta",
    "mission_scroll_factor", "name_of", "note_granted", "notes_of", "restore_tracked", "roll_trait",
    "rewards", "roster_tag", "set_trait", "settle_shared_loot", "shared_loot", "shown_injury", "start_rest", "static",
    "stored_trait", "trait_of", "tracking", "window_line",
]
