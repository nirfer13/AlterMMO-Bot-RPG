"""The traits of shared rewards (owner, 2026-12-04): Kleptoman and Hojny.

Both act when SEVERAL players are rewarded at once in one fight or event, and only with the items THIS reward
gave (``core.SharedLoot.safe_items``: the SAFE keys of :data:`core.SAFE_ITEMS` - the potions, the Zestaw do
odpoczynku, the Przynęta, the Zwój wskrzeszenia, the Lina, the Klucz; NEVER an egg, a level, the Pióro
Żar-ptaka, the Nieuchwytny pył, the Zwój przywołania, a Fragment Boga or the scrolls):

* **Kleptoman** - ``kleptoman.steal_chance_percent`` (20) that he tries to steal ONE random safe item from the
  loot of another participant who got one (a random such victim).  ``caught_percent`` (30) of the tries are a
  "wpadka" (owner: "Tak, zrób również wpadkę przy kleptomanie"): nothing is stolen and he hands the victim one
  of HIS OWN safe items of the same loot; with none he only gets a shameful line.  No victim with a safe item:
  no try (and no die).
* **Hojny** - ``hojny.give_chance_percent`` (20) that he gives one of his safe items of the same loot to a
  random co-participant (a public line names the giver).  His compensation: ``hojny.drop_boost`` (+10) to the
  drop of every GROUP fight (2+ fighters: the legendary party, a hunt of two or three) - a ``before`` hook.

Where (``core.rewards`` around the reward loop; ``rand_loot`` asks ``core.lines_for_drop`` before each drop
embed and the LAST player's settles - the lines go into that embed): the legendary party
(``boss.group_fight``), a hunt of 2+ (``daily.hunt_mobs``), the invasion (``events._invasion_result``), the
raid (``chaos._finish``) and the companions' training (``training._hand_out``: every companion that fought is
rewarded; the winner's drop is the last embed).  The Echa rozmów grant their items themselves in one
transaction: :func:`settle_items` (its lines go into the event's summary).  One-player rewards (the party's
winner, a single boss, the tower, a deity, the Żniwiarz, the quizzes) are no shared reward.

The working trait is the present active pet's (a fight's: read at its start; an event's: at the reward).  An
item moves in ONE transaction (:func:`move_item`: taken from one, given to the other - all or nothing; a
victim who no longer has it keeps everything).  Draws: ``core.RNG`` only.  Flat numbers, never ×bond.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Iterable, Mapping, MutableMapping

import discord

from . import core

if TYPE_CHECKING:  # pragma: no cover
    from ...bot import AlterBot

log = logging.getLogger(__name__)

KLEPTOMAN, HOJNY = "kleptoman", "hojny"

#: The order of the shared-loot hooks: the Kleptoman's hand first, then the Hojny's gift.
ORDER_KLEPTOMAN = 50
ORDER_HOJNY = 60

#: A stolen item (``thief`` / ``victim``: the players, ``item``: "🪤 **Przynęta**").
MSG_STOLEN = "🦝 **Kleptoman** gracza **{thief}** po cichu podwędził z łupu gracza **{victim}**: {item}!"
#: A wpadka: he pays the victim with one of his own items of the same loot.
MSG_CAUGHT_PAID = ("🦝 **Wpadka!** Kleptoman gracza **{thief}** dał się przyłapać na grzebaniu w łupie gracza "
                   "**{victim}** - za karę oddaje mu {item}.")
#: A wpadka of a Kleptoman with nothing to give.
MSG_CAUGHT_SHAME = ("🦝 **Wpadka!** Kleptoman gracza **{thief}** dał się przyłapać na grzebaniu w łupie gracza "
                    "**{victim}**... Nie ma nic na przeprosiny, więc tylko chowa pyszczek ze wstydu. 🙈")
#: A Hojny's gift (``giver`` / ``receiver``: the players).
MSG_GIVEN = "🎁 **Hojny** towarzysz gracza **{giver}** podarował graczowi **{receiver}**: {item}!"
#: An item text of the lines above.
ITEM_TEXT = "{emoji} **{name}**"

#: To the owner (with a ping): a move failed in a way that leaves it unknown whether it happened.
LOG_MOVE_UNSURE = ("Charakter towarzysza ({why}): nie udało się przenieść przedmiotu **{name}** od <@{giver}> do "
                   "<@{receiver}> (`{error}`) - baza danych nie odpowiedziała, nie wiadomo, czy przedmiot zmienił "
                   "właściciela. Sprawdź PLAYER_ITEMS (`!DajPrzedmiot`).")


class _Gone(Exception):
    """The giver no longer holds the item: the transaction is rolled back (nothing moves)."""


def _display(player: Any) -> str:
    return discord.utils.escape_markdown(str(getattr(player, "name", player)))


def item_text(key: str) -> str:
    """``🪤 **Przynęta**`` of an item key."""
    from .. import items  # (lazily)

    item = items.BY_KEY.get(key)
    return ITEM_TEXT.format(emoji=item.emoji, name=item.name) if item is not None else f"**{key}**"


def _config(shared: core.SharedLoot) -> dict[str, Any]:
    """The config of this reward: the fight's (read at its start), else read once now."""
    cfg = shared.data.get("loot.config")
    if cfg is None:
        cfg = (shared.fight.config if shared.fight is not None and shared.fight.config else None) or core.config()
        shared.data["loot.config"] = cfg
    return cfg


def _number(shared: core.SharedLoot, trait_id: str, key: str) -> float:
    return core.number(trait_id, key, cfg=_config(shared))


def _holders(shared: core.SharedLoot, trait_id: str) -> list[Any]:
    return [player for player in shared.players if shared.traits.get(core._pid(player)) == trait_id]


def _happens(percent: float) -> bool:
    """One die of ``core.RNG`` against ``percent`` (none cast for 0 or less)."""
    return percent > 0 and core.RNG.random() * 100 < percent


async def move_item(bot: "AlterBot", giver: Any, receiver: Any, key: str, *, why: str = "") -> bool:
    """Move ONE ``key`` from ``giver`` to ``receiver`` in one transaction; True when it moved.  Never raises.

    Both rows are locked in the order of the player ids first (two moves at once cannot wait for each
    other); a giver who no longer holds the item keeps everything (False).  A database error is logged and
    told to the owner (whether the commit happened is then unknown).
    """
    from .. import items  # (lazily)

    giver_id, receiver_id = core._pid(giver), core._pid(receiver)
    if giver_id == receiver_id or key not in core.SAFE_ITEMS:
        return False
    try:
        if not await items.table_ready(bot):
            log.warning("Traits (%s): the item store is not there - %s stays with %s.", why, key, giver_id)
            return False
        async with bot.db.transaction() as con:
            for player_id in sorted((giver_id, receiver_id)):
                await items.count_in(con, player_id, key, lock=True)
            if await items.take_in(con, giver_id, key) is None:
                raise _Gone
            await items.grant_in(con, receiver_id, key)
    except asyncio.CancelledError:
        raise
    except _Gone:
        log.info("Traits (%s): %s no longer holds %s - nothing moves.", why, giver_id, key)
        return False
    except Exception as exc:  # noqa: BLE001 - the rewards stand; the owner checks
        log.exception("Traits (%s): the %s of %s could not be moved to %s.", why, key, giver_id, receiver_id)
        with contextlib.suppress(Exception):
            item = items.BY_KEY.get(key)
            await bot.log_to_owner(LOG_MOVE_UNSURE.format(why=why or "łup", name=item.name if item else key,
                                                          giver=giver_id, receiver=receiver_id,
                                                          error=type(exc).__name__), ping=True)
        return False
    log.info("Traits (%s): %s moved from %s to %s.", why, key, giver_id, receiver_id)
    return True


async def _move(shared: core.SharedLoot, giver: Any, receiver: Any, key: str, why: str) -> bool:
    """:func:`move_item` - and the reward's notes follow it (the item now counts as the receiver's loot)."""
    if not await move_item(shared.bot, giver, receiver, key, why=why):
        return False
    held = shared.granted.get(core._pid(giver), [])
    with contextlib.suppress(ValueError):
        held.remove(key)
    shared.granted.setdefault(core._pid(receiver), []).append(key)
    return True


# -- Kleptoman -------------------------------------------------------------------------------------

@core.register_shared_loot(ORDER_KLEPTOMAN)
async def _kleptoman(shared: core.SharedLoot) -> None:
    """Each Kleptoman (in the order of the players): maybe a theft, maybe a wpadka.

    Not in a reward that leaves him out (``rewards(..., without=)``: the training - owner, 2026-12-04).
    """
    if KLEPTOMAN in shared.data.get("without", ()):
        return
    for thief in _holders(shared, KLEPTOMAN):
        thief_id = core._pid(thief)
        victims = [player for player in shared.players
                   if core._pid(player) != thief_id and shared.safe_items(player)]
        if not victims or not _happens(_number(shared, KLEPTOMAN, "steal_chance_percent")):
            continue
        victim = core.RNG.choice(victims)
        if _happens(_number(shared, KLEPTOMAN, "caught_percent")):
            own = shared.safe_items(thief)
            if not own:
                log.info("Traits: the Kleptoman of %s was caught at %s's loot with nothing to give.", thief_id,
                         core._pid(victim))
                shared.lines.append(MSG_CAUGHT_SHAME.format(thief=_display(thief), victim=_display(victim)))
                continue
            key = core.RNG.choice(own)
            if await _move(shared, thief, victim, key, "Kleptoman - wpadka"):
                log.info("Traits: the Kleptoman of %s was caught and gave %s to %s.", thief_id, key,
                         core._pid(victim))
                shared.lines.append(MSG_CAUGHT_PAID.format(thief=_display(thief), victim=_display(victim),
                                                           item=item_text(key)))
            continue
        key = core.RNG.choice(shared.safe_items(victim))
        if await _move(shared, victim, thief, key, "Kleptoman"):
            log.info("Traits: the Kleptoman of %s stole %s from %s.", thief_id, key, core._pid(victim))
            shared.lines.append(MSG_STOLEN.format(thief=_display(thief), victim=_display(victim),
                                                  item=item_text(key)))


# -- Hojny -----------------------------------------------------------------------------------------

@core.register_shared_loot(ORDER_HOJNY)
async def _hojny(shared: core.SharedLoot) -> None:
    """Each Hojny (in the order of the players): maybe a gift of one of his items to a co-participant."""
    for giver in _holders(shared, HOJNY):
        giver_id = core._pid(giver)
        own = shared.safe_items(giver)
        others = [player for player in shared.players if core._pid(player) != giver_id]
        if not own or not others or not _happens(_number(shared, HOJNY, "give_chance_percent")):
            continue
        receiver = core.RNG.choice(others)
        key = core.RNG.choice(own)
        if await _move(shared, giver, receiver, key, "Hojny"):
            log.info("Traits: the Hojny of %s gave %s to %s.", giver_id, key, core._pid(receiver))
            shared.lines.append(MSG_GIVEN.format(giver=_display(giver), receiver=_display(receiver),
                                                 item=item_text(key)))


@core.register_before(core.ORDER_FLAT)
def _generous_drop(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Hojny: + drop in a group fight (2+ fighters) - his compensation for the gifts."""
    if fight.party_size < 2:
        return
    for player in fight.holders(HOJNY):
        stats = pets.get(core._pid(player))
        if stats is not None:
            core.add_stat(stats, "DROP_PERC", fight.number(HOJNY, "drop_boost"))


# -- an event that grants its items itself -----------------------------------------------------------

async def settle_items(bot: "AlterBot", players: Iterable[Any], granted: Mapping[int, Iterable[str]]) -> list[str]:
    """The shared reward of an event that granted its items itself (not through ``items.grant_drop``): the
    Echa rozmów.  ``granted``: ``{player id: [item keys]}`` (one key per piece); the lines for the event's
    summary.  2+ players only (``core.settle_shared_loot``).  Never raises."""
    try:
        shared = core.SharedLoot(scene=SimpleNamespace(bot=bot), players=list(players))
        for player_id, keys in dict(granted).items():
            shared.granted[int(player_id)] = [str(key) for key in keys]
        return await core.settle_shared_loot(shared)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the rewards stand
        log.exception("Traits: the shared reward of an event could not be settled.")
        return []
