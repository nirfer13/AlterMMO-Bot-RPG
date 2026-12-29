"""The Martwa Gałązka: broken with ``!galazka``, it calls a random monster - or a boss - of the whole game.

The owner's request of 2026-11-29: "Martwa Gałązka, która będzie leciała tylko
i wyłącznie z potworów, które się pojawiają podczas eksploracji lasu
(wydarzenie).  Po aktywacji martwa gałązka przyzywa losowego moba/bossa z całej
gry.  Oczywiście szansa na bossa jest mniejsza niż potworów.  Rzadkości mogą być
przeróżne."  And, the same day: "Informacje co robi gałązka podawaj tylko w
przedmiotach jeśli ktoś ją już posiada" - so nothing public names what it
does: its loot line is a hint, the line that breaks it names nobody's item,
the boss it calls gets the scheduled boss's notice, the command is not in
``!pomoc``.  Its holder reads it in ``!przedmioty`` and in the question.

* It drops only from the monsters of the Mroczny las event (the rows of
  ``config/mobLootConfig.json`` say ``"sources": ["forest"]``; the event draws
  its loot from ``items.SOURCE_FOREST``) - never from what it calls itself;
* the draw after the confirmation: :data:`BOSS_CHANCE` a boss of a rarity of
  :data:`BOSS_RARITIES`, otherwise a monster of :data:`MONSTER_RARITIES`
  (``random.choices`` over the weights) - the monster is a hunt like
  ``!polowanie`` (others may join it), but outside the daily attempt; the boss
  comes to the channel for everybody, as a summoned boss does (it waits until
  the scheduled boss is due);
* it breaks only while BOTH could come (:func:`_refusal`: nothing on the
  channel, no boss there or coming, no open event, boss spawning on) - so
  waiting for a better moment never draws again for free;
* the order of the Zwój przywołania and the Przynęta: counted, asked,
  checked again, taken atomically (never retried: an unknown outcome pings
  the owner), then the monster / boss.  It comes back when nothing came: the
  boss refused (``summon`` False), a hunt cut short while undecided.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from fractions import Fraction
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge
from ..core.state import EventType, OPEN_SIGN_UP_EVENTS
from . import daily, items, pets

if TYPE_CHECKING:
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: The chance that a boss comes instead of a monster.
BOSS_CHANCE = Fraction(15, 100)
#: The monster's rarity (``daily``: 0 zwykły, 1 rzadki, 2 unikalny) and its weight.
MONSTER_RARITIES: tuple[tuple[int, int], ...] = ((0, 55), (1, 33), (2, 12))
#: The boss's rarity (0 pospolity ... 4 mityczny) and its weight.
BOSS_RARITIES: tuple[tuple[int, int], ...] = ((0, 40), (1, 28), (2, 18), (3, 10), (4, 4))

#: One branch at a time, whoever breaks it (the question included).
_breaking = asyncio.Lock()
#: Branches being given back from a cancelled hunt (kept so the task is not garbage-collected).
_returns: set[asyncio.Future] = set()

MSG_NONE = "Nie masz Martwej Gałązki, <@{player_id}>."
MSG_OFF = "Martwe Gałązki są chwilowo niedostępne, <@{player_id}>."
MSG_QUESTION = ("Czy na pewno chcesz złamać **Martwą Gałązkę**, <@{player_id}>? Z ciemności przyjdzie losowy "
                "potwór - a czasem nawet boss, z którym zmierzyć się może każdy. " + pets.CONFIRM_HINT)
MSG_BOSS_THERE = ("Boss już jest na kanale albo właśnie nadciąga, <@{player_id}> - gałązka poczeka "
                  "<a:AlterKolejka:1587501634261487709>")
MSG_BUSY = ("Na kanale bossa coś się teraz dzieje, <@{player_id}> - gałązka poczeka, aż się skończy "
            "<a:AlterKolejka:1587501634261487709>")
#: Public: it names nobody's item and nothing it does.
MSG_BROKEN = "🪵 W dłoniach <@{player_id}> pęka coś suchego. Z ciemności coś odpowiada..."
MSG_GIVEN_BACK = "Ciemność milczy, <@{player_id}> - Martwa Gałązka wraca do Ciebie. Spróbuj później."
MSG_FAILED = "Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Administracja dostała już znać."
LOG_UNSURE = ("Nie wiadomo, czy Martwa Gałązka gracza <@{player_id}> została zabrana - baza danych nie odpowiedziała "
              "(`{error}`), nic nie przybyło. Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj ją: "
              "`!DajPrzedmiot @gracz martwa gałązka 1`")
LOG_NOT_RETURNED = ("Martwa Gałązka gracza <@{player_id}> nie wróciła, choć nic nie przybyło (`{error}`) - oddaj ją: "
                    "`!DajPrzedmiot @gracz martwa gałązka 1`")
LOG_HUNT_CUT = ("Polowanie z Martwej Gałązki gracza <@{player_id}> przerwał błąd już po rozstrzygnięciu "
                "(`{error}`) - gałązka przepadła zgodnie z zasadą, sprawdź log.")


def _mentions(member: Any) -> discord.AllowedMentions:
    return discord.AllowedMentions(everyone=False, roles=False, users=[member] if member is not None else False)


def _refusal(bot: "AlterBot", channel: Any) -> str | None:
    """Why no branch can break now (a text with ``{player_id}``), or None: both a monster and a boss could come."""
    state = bot.state
    cycle = bot.boss_cycle
    if (state.boss_blocks_activities and not bot.debug) or not cycle.can_summon():
        return MSG_BOSS_THERE
    if (state.busy or daily.is_gathering(channel) or cycle.activity_in_the_way()
            or (state.event_alive and state.event_type in OPEN_SIGN_UP_EVENTS)
            or cycle.open_event_in_the_way() is not None or not cycle.enabled):
        return MSG_BUSY
    return None


def _weighted(rows: tuple[tuple[int, int], ...]) -> int:
    return random.choices([rarity for rarity, _weight in rows], weights=[weight for _rarity, weight in rows])[0]


def draw() -> tuple[bool, int]:
    """What comes: ``(True, boss rarity)`` or ``(False, monster rarity)``."""
    if random.randrange(BOSS_CHANCE.denominator) < BOSS_CHANCE.numerator:
        return True, _weighted(BOSS_RARITIES)
    return False, _weighted(MONSTER_RARITIES)


async def use_branch(scene: "Scene") -> bool:
    """``!galazka`` of ``scene.author``: True when a monster or a boss came."""
    bot, member = scene.bot, scene.author
    player_id = int(member.id)

    async def say(text: str) -> None:
        await scene.send(text.format(player_id=player_id), allowed_mentions=_mentions(member))

    if challenge.fight_on(scene.channel):  # (owner's rule: nothing between a fight's prompts)
        return False
    if _breaking.locked():
        await say(MSG_BUSY)
        return False
    async with _breaking:
        return await _break(scene, player_id, say)


async def _break(scene: "Scene", player_id: int, say: Any) -> bool:
    bot, member = scene.bot, scene.author
    try:
        if not await items.table_ready(bot):
            await say(MSG_OFF)
            return False
        held = await items.count(bot, player_id, items.BRANCH)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - nothing was taken
        log.exception("Branch: the item store could not be asked for %s.", player_id)
        await say(MSG_FAILED)
        return False
    if held <= 0:
        await say(MSG_NONE)
        return False
    refusal = _refusal(bot, scene.channel)
    if refusal is not None:
        await say(refusal)
        return False
    with pets._confirmation_slot(player_id) as free:
        if not free:
            await scene.send(pets.MSG_ALREADY_WAITING)
            return False
        answer = await pets._confirm(scene, member, MSG_QUESTION.format(player_id=player_id),
                                     allowed_mentions=_mentions(member))
    if not answer or challenge.fight_on(scene.channel):
        return False
    refusal = _refusal(bot, scene.channel)  # (the channel may have changed during the question)
    if refusal is not None:
        await say(refusal)
        return False
    boss, rarity = draw()
    if boss:
        if not await _take(bot, player_id, say):
            return False
        return await _call_boss(scene, player_id, rarity, say)
    # A monster: the channel is taken at once (no await since the check), the branch inside the hold.
    with bot.state.hold_busy("hunt"):
        if not await _take(bot, player_id, say):
            return False
        return await _hunt(scene, player_id, rarity, say)


async def _take(bot: "AlterBot", player_id: int, say: Any) -> bool:
    """Take one branch (atomically, never retried): True when taken."""
    try:
        left = await items.take(bot, player_id, items.BRANCH)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Branch: the branch of %s could not be taken.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=player_id, error=type(exc).__name__), ping=True)
        await say(MSG_FAILED)
        return False
    if left is None:
        await say(MSG_NONE)
        return False
    log.info("Branch: %s broke a Martwa Gałązka (%s left).", player_id, left)
    return True


async def _give_back(bot: "AlterBot", player_id: int) -> bool:
    """The branch of a call that brought nothing goes back.  Never raises (the owner is told)."""
    try:
        await items.grant(bot, player_id, items.BRANCH)
        log.info("Branch: the branch of %s was given back.", player_id)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the owner gives it back by hand
        log.exception("Branch: the branch of %s was not given back.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_NOT_RETURNED.format(player_id=player_id, error=type(exc).__name__),
                                   ping=True)
        return False


async def _call_boss(scene: "Scene", player_id: int, rarity: int, say: Any) -> bool:
    """A boss of ``rarity`` for everybody (the scheduled boss's notice: nothing says where it came from)."""
    bot = scene.bot
    summoned = False
    try:
        await say(MSG_BROKEN)
        summoned = bool(await bot.boss_cycle.summon(scene, rarity))
    finally:
        if not summoned:
            if await _give_back(bot, player_id):
                with contextlib.suppress(Exception):
                    await say(MSG_GIVEN_BACK)
    if summoned:
        log.info("Branch: %s called a boss of rarity %s.", player_id, rarity)
    return summoned


async def _hunt(scene: "Scene", player_id: int, rarity: int, say: Any) -> bool:
    """A monster of ``rarity``: the hunt of ``!polowanie`` (inside the caller's busy hold), not the daily one.

    The branch comes back while the hunt is undecided and it ends anyway (a
    technical problem, the bot shutting down); once decided it is spent.
    """
    bot, member = scene.bot, scene.author
    progress: dict[str, Any] = {"decided": False}
    try:
        await say(MSG_BROKEN)
        is_player_boss, boss_player = await daily.send_mob_image(scene, rarity)
        result = await daily.hunt_mobs(scene, rarity, is_player_boss, boss_player, member, progress=progress)
    except asyncio.CancelledError:
        if not progress["decided"]:
            back = asyncio.ensure_future(_give_back(bot, player_id))
            _returns.add(back)
            back.add_done_callback(_returns.discard)
        raise
    except Exception as exc:  # noqa: BLE001
        if not progress["decided"]:
            log.exception("Branch: the hunt of %s failed undecided; the branch goes back.", player_id)
            if await _give_back(bot, player_id):
                with contextlib.suppress(Exception):
                    await say(MSG_GIVEN_BACK)
            raise
        log.exception("Branch: the hunt of %s failed after it was decided.", player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_HUNT_CUT.format(player_id=player_id, error=type(exc).__name__), ping=True)
        return True
    if result is None:  # (undecided: nothing was fought)
        if await _give_back(bot, player_id):
            with contextlib.suppress(Exception):
                await say(MSG_GIVEN_BACK)
        return False
    log.info("Branch: %s called a monster of rarity %s (%s).", player_id, rarity, "won" if result else "lost")
    return True
