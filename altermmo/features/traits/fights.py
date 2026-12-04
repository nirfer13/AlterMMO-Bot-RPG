"""The traits that act inside the fights (owner, 2026-12-04) - TO BE FILLED by the fights group.

Narwany (``core.register_contest`` + ``core.register_first_round``: boss fights only, ``core.BOSS_KINDS``),
Prowodyr / Nieśmiały (``core.register_prompt_weight``), Towarzyski (``core.register_before``: party size
``fight.party_size``), Pamiętliwy (``core.register_after`` + ``core.add_note``), Miksturoholik
(``core.register_before(core.ORDER_DRINKS)``: ``items.take`` + ``potions.strengthened`` / ``wine.EXTRA_SLOW``
applied to ``pets`` directly, a line in ``fight.lines``; respect ``fight.consume``), Leń
(``core.register_after`` + ``core.start_rest``; the "wypoczęty" bonus from ``fight.rest_ended`` in a
``core.register_before`` hook).

Import ``pets`` / ``items`` / ``potions`` / ``wine`` lazily, inside the functions (``pets`` imports this
package).  Draw with ``core.RNG``, never the module ``random``.
"""

from __future__ import annotations

import logging

from . import core  # noqa: F401 - the registration point

log = logging.getLogger(__name__)
