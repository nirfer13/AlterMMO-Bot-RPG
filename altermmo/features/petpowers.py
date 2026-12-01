"""The powers of the mythic companions in a fight (owner, 2026-12-01).

* ``VOID`` - the mythic Istota pustki: now and then a fight happens in the
  "Wymiar Pustki" (other words, more time; the fights roll it, see
  ``features/voiddim.py``).  Its window says so only enigmatically;
* ``DEAD_WATERS`` - Pani martwych wód: every fight starts with an extra slow
  of :data:`DEAD_WATERS_START` percent that falls by :data:`DEAD_WATERS_STEP`
  with every prompt asked of her owner, down to 0 (:func:`dead_waters_extra`).

Which power a player brings is decided by his pet (``pets.fight_ability``:
the active, hatched, mythic pet at his side - not one on a mission).
:func:`abilities` reads it for every fighter once, before the countdown.
This module holds only the names and the arithmetic; it imports ``pets``
lazily (``pets`` imports the names from here).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

#: The mythic Void's power: the fight may happen in the Wymiar Pustki.
VOID = "void"
#: Pani martwych wód's power: Martwe wody, a slow at the start of every fight.
DEAD_WATERS = "dead_waters"

#: Martwe wody: the extra slow (percent, added to ``SLOW_PERC``) of the first prompt of a fight ...
DEAD_WATERS_START = 30
#: ... and how much less of it every next prompt gets (30, 25, ... 5, then 0 for good).
DEAD_WATERS_STEP = 5


def dead_waters_extra(prompt_number: int) -> int:
    """The extra slow percent of the ``prompt_number``-th prompt (1-based) asked in the fight.

    ``max(0, 30 - 5 * (n - 1))``: 30, 25, 20, 15, 10, 5, 0, 0 ...  A number
    below 1 counts as the first prompt.
    """
    step = max(int(prompt_number), 1) - 1
    return max(0, DEAD_WATERS_START - DEAD_WATERS_STEP * step)


async def abilities(bot: "AlterBot", player_ids: Iterable[Any]) -> dict[int, str]:
    """``{player id: power}`` of the fighters (``VOID`` / ``DEAD_WATERS`` / ``""``).  Never raises.

    Every id is asked once (``pets.fight_ability``, which never raises
    itself); whatever goes wrong here anyway means no power for that player.
    ``player_ids`` may hold members or bare ids.
    """
    from . import pets  # (lazily: pets imports this module's names)

    result: dict[int, str] = {}
    for player in player_ids:
        try:
            player_id = int(getattr(player, "id", player))
        except (TypeError, ValueError):
            continue
        if player_id in result:
            continue
        try:
            result[player_id] = str(await pets.fight_ability(bot, player_id) or "")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a fight never fails for a pet's power
            log.exception("The pet power of player %s could not be read.", player_id)
            result[player_id] = ""
    return result
