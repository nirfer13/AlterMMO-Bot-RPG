"""The Obol ostatniego kursu: once it turns death away from its holder.

The rarest ending of the story "Przeprawa za jedno imię" (``features/story.py``)
gives it: the toll collector sees the brass disc and steps aside.  The owner
chose on 2026-11-28 (variant "A"): it works by itself, with no command - like
the Nieuchwytny pył - whenever its holder would get the "dead hunter" role (a
lost boss fight with the ban on, a lost hunt, a lost duel, an assassin): ONE
obol is spent instead and he stays in the game.  Every death goes through
``boss._set_dead``, which asks :func:`spare` first.

A boss fight decided just before a restart is replayed at the next start
(``BossCycle._finish_after_restart`` bans its losers again): a player the obol
spared in that fight must not lose a second obol or the ban he escaped, so
the spared are remembered for :data:`REPLAY_WINDOW` seconds
(:func:`spared_recently`, in ``data/runtime.json``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from ..core import io
from . import items

if TYPE_CHECKING:
    from ..bot import AlterBot

log = logging.getLogger(__name__)

#: How long a player the obol spared is not banned again by the replay of the same boss fight
#: (the replay comes at the start after a restart, within minutes).
REPLAY_WINDOW = 30 * 60
_KEY_SPARED = "obol_spared"

MSG_SPARED = ("🪙 Poborca wyciąga rękę po <@{user_id}>, ale dostrzega **Obol ostatniego kursu**. Bierze monetę, "
              "zdejmuje czapkę i ustępuje z drogi - tym razem obywa się bez wygnania z przygód.{left}")
MSG_LEFT = " (Zostało Ci obolów: {left}.)"
LOG_UNSURE = ("Obol ostatniego kursu gracza <@{player_id}> miał go uchronić przed rolą poległego łowcy, ale baza "
              "danych nie odpowiedziała przy jego zabieraniu (`{error}`). Gracz dostał rolę jak zwykle; sprawdź "
              "PLAYER_ITEMS - jeśli obol zniknął, oddaj go: `!DajPrzedmiot @gracz obol 1`")


async def spare(bot: "AlterBot", user_id: int) -> bool:
    """Spend one obol of ``user_id`` instead of his death: True when it was spent (no role then).  Never raises.

    No obol, no item store, a database that does not answer: False (the death
    stands, quietly - nothing was taken).  Only a take whose outcome is
    unknown pings the owner to check.  Whether he holds one is read first
    (a read is retried and changes nothing), so a player without an obol
    never meets a write.
    """
    try:
        if not await items.table_ready(bot) or await items.count(bot, user_id, items.OBOL) <= 0:
            return False
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the death stands
        log.exception("Obol: the item store could not be asked for %s.", user_id)
        return False
    try:
        left = await items.take(bot, user_id, items.OBOL)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Obol: the obol of %s could not be taken.", user_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=user_id, error=type(exc).__name__), ping=True)
        return False
    if left is None:
        return False
    log.info("Obol: %s escaped the dead hunter role (%s left).", user_id, left)
    _remember(bot, user_id)
    try:
        channel = bot.boss_channel
        if channel is not None:
            await io.send(channel, MSG_SPARED.format(user_id=user_id, left=MSG_LEFT.format(left=left) if left else ""))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the notice is cosmetic, the escape is what matters
        log.warning("Obol: the notice for %s could not be posted (%s: %s).", user_id, type(exc).__name__, exc)
    return True


def _remember(bot: "AlterBot", user_id: int) -> None:
    try:
        now = time.time()
        spared = bot.store.runtime_get(_KEY_SPARED) or {}
        spared = {key: at for key, at in spared.items() if now - float(at) < REPLAY_WINDOW}
        spared[str(user_id)] = now
        bot.store.runtime_set(_KEY_SPARED, spared)
    except Exception:  # noqa: BLE001 - only the replay after a restart needs it
        log.exception("Obol: could not remember that %s was spared.", user_id)


def spared_recently(bot: "AlterBot", user_id: Any, within: float = REPLAY_WINDOW) -> bool:
    """True when an obol spared ``user_id`` in the last ``within`` seconds.  Never raises."""
    try:
        at = (bot.store.runtime_get(_KEY_SPARED) or {}).get(str(int(user_id)))
        return at is not None and time.time() - float(at) < within
    except Exception:  # noqa: BLE001 - unknown: the replay bans as before
        log.exception("Obol: could not read who was spared.")
        return False
