"""The traits that ask for attention (owner, 2026-12-04) - TO BE FILLED by the attention group.

Atencjusz: at most ``atencjusz.per_day`` a day its card pops up with a "Pobaw się" button (only the owner
may click, ``click_minutes`` to click); played: ``core.add_note(bot, player, "atencjusz", played_slow,
label)``, ignored: ``ignored_slow``; a card removed by something else: no note.  Gaduła: one cringe line
after a fight, inside the closing message (``core.register_after``: ``outcome.lines[player id]``), at most
``gadula.per_day`` a game day (``core.use_daily(bot, "gadula", player, per_day)``).

Import ``pets`` lazily.  Draw with ``core.RNG``.
"""

from __future__ import annotations

import logging

from . import core  # noqa: F401 - the registration point

log = logging.getLogger(__name__)
