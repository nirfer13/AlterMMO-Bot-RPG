"""The Zestaw do odpoczynku: used with ``!odpoczynek``, it lets its holder hunt once more today.

The owner's request of 2026-12-02: "Dodaj do dropa nowy przedmiot, zestaw do odpoczynku, który pozwala od razu
zapolować jeszcze raz, jeśli się go użyje."

* It drops (``config/lootConfig.json`` / ``config/mobLootConfig.json``, loot id 41 - :mod:`items`).
* ``!odpoczynek`` (or its button under ``!przedmioty``): only for a hunter who has already hunted today - one who
  still may hunt is told so and nothing is taken.  Otherwise one kit is taken (atomically) and the player is taken
  off today's hunting list (``daily.remove_player_daily_file``, as a prayer at the shrine does for everybody): he
  may hunt again at once.  When that cannot be done, the kit goes back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

import discord

from . import daily, items

if TYPE_CHECKING:
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: Players whose kit is being used right now: a double click must not take two (review 2026-12-02).
_resting: set[int] = set()

MSG_BOSS = ("Na kanale jest boss, <@{player_id}> - póki go nie pokonacie, nikt nie poluje. **Zestaw do odpoczynku** "
            "zostaje w sakwie.")
MSG_RESTED = ("Jesteś wypoczęty, <@{player_id}> - dziś jeszcze nie polowałeś, więc **Zestaw do odpoczynku** "
              "zostaje w sakwie. Ruszaj na **Polowanie**!")
MSG_NONE = "Nie masz **Zestawu do odpoczynku**, <@{player_id}>."
MSG_OFF = "Zestaw do odpoczynku jest chwilowo niedostępny, <@{player_id}>."
MSG_USED = ("⛺ <@{player_id}> rozbija obóz przy ognisku, opatruje rany i ostrzy broń... Wypoczęty łowca może "
            "**zapolować jeszcze raz**!")
MSG_FAILED = "Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Zestaw został w sakwie."
LOG_UNSURE = ("Nie wiadomo, czy Zestaw do odpoczynku gracza <@{player_id}> został zabrany - baza danych nie odpowiedziała "
              "(`{error}`). Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj go: `!DajPrzedmiot @gracz Zestaw do "
              "odpoczynku 1`")
LOG_NOT_RESTED = ("Zestaw do odpoczynku gracza <@{player_id}> został zabrany, ale nie udało się zdjąć mu dzisiejszego "
                  "polowania (`{error}`), i zestaw do niego nie wrócił - oddaj go: `!DajPrzedmiot @gracz Zestaw do "
                  "odpoczynku 1`")


async def use_rest_kit(scene: "Scene") -> bool:
    """``!odpoczynek`` of ``scene.author``: True when he may hunt again (one kit taken)."""
    bot, member = scene.bot, scene.author
    player_id = int(member.id)
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[member])

    async def say(text: str) -> None:
        await scene.send(text.format(player_id=player_id), allowed_mentions=mentions)

    if bot.state.boss_blocks_activities and not bot.debug:
        await say(MSG_BOSS)  # (no hunt while a boss is on the channel: the kit would be spent for nothing)
        return False
    if not daily.load_daily_from_file(bot, player_id) or player_id in _resting:
        await say(MSG_RESTED)
        return False
    _resting.add(player_id)  # (no await since the look above)
    try:
        return await _rest(scene, say)
    finally:
        _resting.discard(player_id)


async def _rest(scene: "Scene", say: Any) -> bool:
    bot, player_id = scene.bot, int(scene.author.id)
    try:
        if not await items.table_ready(bot):
            await say(MSG_OFF)
            return False
        left = await items.take(bot, player_id, items.REST_KIT)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Rest kit: the kit of %s could not be taken.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=player_id, error=type(exc).__name__), ping=True)
        await say(MSG_FAILED)
        return False
    if left is None:
        await say(MSG_NONE)
        return False
    try:
        removed = await daily.remove_player_daily_file(bot, [player_id])
        if not removed:  # (the list was cleared meanwhile - the night's reset, a prayer: he may hunt anyway)
            await items.grant(bot, player_id, items.REST_KIT)
            await say(MSG_RESTED)
            return False
    except Exception as exc:  # noqa: BLE001 - not rested: the kit goes back
        log.exception("Rest kit: could not take %s off today's hunting list.", player_id)
        try:
            await items.grant(bot, player_id, items.REST_KIT)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await bot.log_to_owner(LOG_NOT_RESTED.format(player_id=player_id, error=type(exc).__name__),
                                       ping=True)
        await say(MSG_FAILED)
        return False
    log.info("Rest kit: %s may hunt again today (%s kits left).", player_id, left)
    await say(MSG_USED)
    return True
