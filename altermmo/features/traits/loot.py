"""The traits of shared rewards (owner, 2026-12-04) - TO BE FILLED by the loot group.

Kleptoman and Hojny act when several players are rewarded in one fight or event:
``core.register_shared_loot`` hooks get a ``core.SharedLoot`` (``shared.players``, ``shared.traits``,
``shared.granted`` / ``shared.safe_items(player)`` - the SAFE item keys (``core.SAFE_ITEMS``) the loot of
THIS reward gave each player - and ``shared.lines``, which end up inside the last drop embed).  Move items
with ``items.take`` / ``items.grant`` (lazily imported).  Hojny's drop boost in group fights is a
``core.register_before`` hook (``fight.party_size >= 2``: ``core.add_stat(pets[id], "DROP_PERC", ...)``).

Where the hook runs: ``core.rewards`` around the reward loop - ``rand_loot`` asks ``core.lines_for_drop``
before each drop embed and the LAST player's settles the shared reward: ``boss.group_fight``,
``daily.hunt_mobs`` (2+ hunters), the invasion (``events._invasion_result``) and the raid (``chaos._finish``).
(One-player rewards are wrapped too - nothing is settled for them.)  Draw with ``core.RNG``.
"""

from __future__ import annotations

import logging

from . import core  # noqa: F401 - the registration point

log = logging.getLogger(__name__)
