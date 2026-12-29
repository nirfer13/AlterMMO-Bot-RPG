"""The 100-letnie wino: drunk with ``!wino``, it slows its drinker's next opponent.

The owner's request of 2026-11-29: "Z popijawy u Staśka - 100-letnie wino,
które po użyciu spowalnia kolejnego przeciwnika o dodatkowe 25% (więcej czasu
na wpisanie komendy).  Ok. 20% szans na wypadnięcie" - and, as for the Martwa
Gałązka, "bez spoilerów": what it does is told only to its holder (its line in
``!przedmioty``); the public lines name the wine, never its effect; ``!wino``
is not in ``!pomoc``.

* It comes only from the party at Stasiek's ("Zdrowie ...!", ``events.spawn_party``):
  its winner gets one with :data:`PARTY_CHANCE`, rolled on its own after his
  loot (like Dova's prizes - no loot table has a row of it);
* ``!wino`` takes one (atomically) and notes in ``runtime.json`` that the
  player drank (:data:`_KEY`).  One at a time: a second glass before the next
  opponent is refused and nothing is taken;
* the next opponent - the first fight of a monster the player starts or joins
  (a hunt, also in the Mroczny las and from a Martwa Gałązka; a boss alone or
  in a party; a floor of the tower) - takes the note away and the drinker's
  rounds get :data:`EXTRA_SLOW` more percent of time, exactly as the pet's
  "spowolnienie przeciwnika" adds (``SLOW_PERC``; the first, short round of a
  boss / a hunt stays as it is, as for the pet).  Not in a duel, the
  tournament or the training: the opponent there is another player.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import random
import time
from typing import TYPE_CHECKING, Any, Iterable, MutableMapping

import discord

from . import items

if TYPE_CHECKING:
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: What a glass adds to the drinker's ``SLOW_PERC`` for his next opponent (percent of the round's time).
EXTRA_SLOW = 25
#: The chance that the party's winner gets a bottle.
PARTY_CHANCE = 0.20
#: ``runtime.json``: ``{"<player id>": unix time}`` - who drank and waits for his next opponent.
_KEY = "wine_drunk"
#: The drinkers whose glass the last :func:`pour` of this task poured (the fight starting now): a Miksturoholik
#: (``features/traits/edges.py``, owner 2026-12-04) never pours a second glass into the same fight.
_POURED_NOW: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar("altermmo_wine_poured_now",
                                                                             default=frozenset())

MSG_NONE = "Nie masz 100-letniego wina, <@{player_id}>."
MSG_OFF = "Wino jest chwilowo niedostępne, <@{player_id}>."
MSG_AGAIN = ("Jeszcze czujesz poprzedni kielich, <@{player_id}> - drugi poczeka, aż zmierzysz się z kolejnym "
             "przeciwnikiem.")
#: Public: the wine, not what it does.
MSG_DRUNK = "🍷 <@{player_id}> powoli sączy **100-letnie wino**. Ktoś się jeszcze zdziwi..."
MSG_FAILED = "Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Wino zostało w butelce."
#: Before the countdown of a fight in which a glass works (``{names}``: the drinkers).
MSG_FELT = "🍷 Od {names} wciąż czuć stuletnie wino..."
MSG_PRIZE = "🍷 Stasiek wciska <@{player_id}> do ręki zakurzoną butelkę - **100-letnie wino**! "
LOG_UNSURE = ("Nie wiadomo, czy 100-letnie wino gracza <@{player_id}> zostało zabrane - baza danych nie odpowiedziała "
              "(`{error}`). Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj je: `!DajPrzedmiot @gracz 100-letnie wino 1`")
LOG_NOT_NOTED = ("Wino gracza <@{player_id}> zostało zabrane, ale nie dało się zapisać, że je wypił (`{error}`), "
                 "i nie wróciło do niego - oddaj je: `!DajPrzedmiot @gracz 100-letnie wino 1`")
LOG_PRIZE_UNSURE = ("Stasiek: nie wiadomo, czy zwycięzca imprezy <@{player_id}> dostał 100-letnie wino (`{error}`) - "
                    "sprawdź PLAYER_ITEMS i w razie potrzeby daj je: `!DajPrzedmiot @gracz 100-letnie wino 1`")


def _drunk(bot: "AlterBot") -> dict[str, Any]:
    value = bot.store.runtime_get(_KEY) or {}
    return dict(value) if isinstance(value, dict) else {}


def waiting(bot: "AlterBot", player_id: Any) -> bool:
    """True when the player drank and his next opponent has not come yet.  Never raises."""
    try:
        return str(int(getattr(player_id, "id", player_id))) in _drunk(bot)
    except Exception:  # noqa: BLE001 - unknown: as if he had not drunk
        log.exception("Wine: could not read who drank.")
        return False


def pour(bot: "AlterBot", pets: MutableMapping[Any, dict[str, Any]], players: Iterable[Any] | None = None) -> list[int]:
    """At the start of a fight: the drinkers among ``pets``' players get their glass now.  Never raises.

    ``pets`` maps a player (id) to his pet's skills, as the fights read them;
    a drinker's entry is replaced by a copy with :data:`EXTRA_SLOW` more
    ``SLOW_PERC`` and his note is taken away (one glass, one opponent).
    Synchronous: nothing waits for the database.  Returns the drinkers' ids.
    """
    _POURED_NOW.set(frozenset())
    try:
        drunk = _drunk(bot)
        if not drunk:
            return []
        poured = [key for key in pets if str(int(getattr(key, "id", key))) in drunk]
        if not poured:
            return []
        for key in poured:
            pet = pets[key]
            pets[key] = {**pet, "SLOW_PERC": float(pet.get("SLOW_PERC", 0) or 0) + EXTRA_SLOW}
            drunk.pop(str(int(getattr(key, "id", key))), None)
        bot.store.runtime_set(_KEY, drunk)
        ids = [int(getattr(key, "id", key)) for key in poured]
        _POURED_NOW.set(frozenset(ids))
        log.info("Wine: %s drink(s) to their next opponent.", ids)
        return ids
    except Exception:  # noqa: BLE001 - the fight goes on without the wine
        log.exception("Wine: could not pour for %s.", list(pets))
        return []


def poured_now(player_id: Any) -> bool:
    """True when the last :func:`pour` of this task (the fight starting now) poured the player's glass.

    Every typed fight pours right before ``traits.fight_start`` in the same task, so the answer is this
    fight's.  Never raises.
    """
    try:
        return int(getattr(player_id, "id", player_id)) in _POURED_NOW.get()
    except Exception:  # noqa: BLE001
        return False


def pour_one(bot: "AlterBot", player_id: Any, pet: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """:func:`pour` for a fight of one player: ``(his pet's skills, whether a glass works)``."""
    one = {int(getattr(player_id, "id", player_id)): pet}
    poured = pour(bot, one)
    return next(iter(one.values())), bool(poured)


async def say_felt(scene: "Scene", players: Iterable[Any], drinkers: Iterable[int]) -> bool:
    """The line before the countdown that names the drinkers (never what the wine does).  Never raises.

    True when the line was posted (``features/veterans.py`` then keeps a short pause to read it).
    """
    wanted = set(drinkers)
    if not wanted:
        return False
    names = [f"**{discord.utils.escape_markdown(str(getattr(player, 'name', player)))}**" for player in players
             if int(getattr(player, "id", player)) in wanted]
    try:
        await scene.send(MSG_FELT.format(names=", ".join(names) or "kogoś"),
                         allowed_mentions=discord.AllowedMentions.none())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - cosmetic
        log.info("Wine: the line before the fight could not be posted.")
        return False
    return True


async def drink(scene: "Scene") -> bool:
    """``!wino`` of ``scene.author``: True when he drank (one wine taken, his next opponent noted)."""
    bot, member = scene.bot, scene.author
    player_id = int(member.id)
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[member])

    async def say(text: str) -> None:
        await scene.send(text.format(player_id=player_id), allowed_mentions=mentions)

    if waiting(bot, player_id):
        await say(MSG_AGAIN)
        return False
    try:
        if not await items.table_ready(bot):
            await say(MSG_OFF)
            return False
        left = await items.take(bot, player_id, items.WINE)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Wine: the wine of %s could not be taken.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=player_id, error=type(exc).__name__), ping=True)
        await say(MSG_FAILED)
        return False
    if left is None:
        await say(MSG_NONE)
        return False
    try:
        drunk = _drunk(bot)
        drunk[str(player_id)] = time.time()
        bot.store.runtime_set(_KEY, drunk)
    except Exception as exc:  # noqa: BLE001 - not noted: the bottle goes back
        log.exception("Wine: could not note that %s drank.", player_id)
        try:
            await items.grant(bot, player_id, items.WINE)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await bot.log_to_owner(LOG_NOT_NOTED.format(player_id=player_id, error=type(exc).__name__),
                                       ping=True)
        await say(MSG_FAILED)
        return False
    log.info("Wine: %s drank a 100-letnie wino (%s left).", player_id, left)
    await say(MSG_DRUNK)
    return True


async def party_prize(bot: "AlterBot", winner: Any) -> str:
    """The party's winner may get a bottle (:data:`PARTY_CHANCE`): the line that says so, '' without.  Never raises."""
    if random.random() >= PARTY_CHANCE:
        return ""
    player_id = int(getattr(winner, "id", winner))
    try:
        if not await items.table_ready(bot):
            log.warning("Wine: the bottle for %s is left out - the item store is not there.", player_id)
            return ""
        left = await items.grant(bot, player_id, items.WINE)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - given or not: unknown, the owner checks
        log.exception("Wine: the bottle of %s could not be stored.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_PRIZE_UNSURE.format(player_id=player_id, error=type(exc).__name__),
                                   ping=True)
        return ""
    log.info("Wine: the party's winner %s got a bottle (has %s now).", player_id, left)
    return MSG_PRIZE.format(player_id=player_id) + items.DROP_HINT
