"""The Proch poświęcenia (``!proch``): five more perks for the boss on the channel, or for the next boss.

Owner's request (2026-11-30): only the Żniwiarz - who sometimes comes after a
sacrifice (``features/reaper.py``) - drops it (``items.REAPER_PRIZES``: no loot
row, never sold).  "Użycie prochu poświęcenia powoduje, że aktualnie już
pokazany mob lub boss, jeśli takiego nie ma, to następny boss lub potwór, który
się pojawi, będzie miał 5 dodatkowych perków, takich jak w trakcie losowania
przy modlitwie, przy kapliczce albo przy poświęceniu.  Po prostu narzucamy 5
dodatkowych perków."  What it does is told only to whoever holds one (owner,
2026-11-29, as for the Martwa Gałązka and the wine): its line in
``!przedmioty`` explains it, ``!proch`` is not in ``!pomoc``.

When it works - the Karta Dovy's window (``dova.window(bot, card=True)``; the
architect's choice, 2026-11-30):

* **the boss on the channel** (VISIBLE: shown, nobody attacked it yet) - the
  scheduled one or a summoned one, a player posing as the boss included.  It
  is shown again with the very same picture and its new "Dodatkowe
  statystyki" (``BossCycle.show_again``);
* **the next boss and the monsters until then** (IDLE / SCHEDULED / WAITING):
  the modifiers file is read by the next boss AND by every hunt until that
  boss's encounter ends (``boss.reset_end`` zeroes it) - that is the owner's
  "następny boss lub potwór, który się pojawi".  A monster already shown in a
  hunt's lobby cannot be reached: the hunt holds the channel busy, so
  ``!proch`` gets the busy notice (the hunt reads the file when its fight
  starts);
* never while the boss is arriving (PRE_SPAWN) or being fought (ENGAGED /
  FIGHTING): the player is told so (nothing during a typed fight) and nothing
  is taken.

**The draw** (:func:`draw_perks`): exactly :data:`PERKS` NEW outcomes ADDED to
the modifiers already on, each from the prayer's pool with the prayer's
values (``modifiers.draw_modifier``), five DIFFERENT outcomes (each one drawn
leaves the pool, and so does its opposite - more life / less life, more time /
less time - while anything else is left: :data:`OPPOSITES`), never the
hunters' rest (``modifiers.RESET_CD`` - a rest is no perk of the boss); on
the boss on the channel also neither the rarity boost nor the player-boss
(``dova.LEFT_OUT_ON_VISIBLE``: they could not change it any more).  A
one-off already on (the ban, the changed commands, a player-boss) is not
drawn again; an additive perk already on adds up (the boss embed shows the
sum).  A drawn player-boss makes the user of the ash the next boss and the
monsters - as a prayer would.  The pool never runs dry (tests/test_ash.py).

**The order of a use** is the Karta Dovy's (``features/dova.py``, "The order
of a use"): the gate of a gameplay command (``cogs/items.py``), the window, the
channel held busy as ``boss_cycle.BOSS_CHANGING`` (two uses never interleave;
an attack on the boss on the channel gets the busy notice meanwhile), the ash
taken (conditional, never retried), the window checked again WITHOUT an
``await``, the draw and the write - still without one - and only then the
messages and the boss shown again.  When the window moved during the take the
ash goes back and nothing changes; once the write is done nothing is given
back.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING

import discord

from ..core import guards, ui
from . import boss, dova, items, modifiers

if TYPE_CHECKING:  # pragma: no cover
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: How many new perks one Proch poświęcenia gives (owner, 2026-11-30: "5 dodatkowych perków").
PERKS = 5
#: Who holds the busy flag during a use (the Karta Dovy's owner: ``BossCycle.attack`` waits for it).
BUSY_OWNER = dova.BUSY_OWNER
#: Never drawn by the ash: the hunters' rest is no perk of the boss.
LEFT_OUT: tuple[str, ...] = (modifiers.RESET_CD,)
#: Perks that undo each other: one use never draws both of a pair while the pool has anything else
#: (the owner's screenshots, 2026-11-30: "+14 % life" and "-9 % life" in one use made five perks feel
#: like three).  Should only such perks be left, the opposite is drawn rather than fewer than five.
OPPOSITES: dict[str, str] = {
    "hp_reduced_perc": "hp_boost_perc", "hp_boost_perc": "hp_reduced_perc",
    "time_reduced_perc": "time_increased_perc", "time_increased_perc": "time_reduced_perc",
}
#: The colour of the ash's embed - the Żniwiarz's dark red (default, 2026-11-30).
ASH_COLOUR = 0x8B1A1A

MSG_ARRIVING = dova.MSG_ARRIVING
MSG_FIGHT = "Walka z bossem już trwa, <@{player_id}> - proch musi poczekać."
#: A deity on the channel (``dova.DEITY``): the ash does not touch it.
MSG_DEITY = "Na kanale stoi bóstwo, <@{player_id}> - proch nie ima się istot takich jak ono."
MSG_NO_ASH = ("Nie masz **Prochu poświęcenia**, <@{player_id}>. Podobno zostaje po kimś, kto przychodzi po "
              "dusze.")
TITLE = "⚱️ Proch poświęcenia!"
#: The embed's first line (``{player_id}``), then one line per drawn perk with its drawn value.
HEAD_VISIBLE = ("<@{player_id}> rozsypuje **Proch poświęcenia**... Szary pył osiada na bossie, który zyskuje "
                "pięć nowych perków:")
HEAD_NEXT = ("<@{player_id}> rozsypuje **Proch poświęcenia**... Szary pył rozwiewa wiatr - następny boss i "
             "potwory, które pojawią się przed nim, zyskują pięć nowych perków:")
#: Appended when a drawn perk adds to one that was already on.
STACKED_LINE = "\n\n*Perki, które już były, sumują się z nowymi.*"
#: To the owner (with a ping) - the item is masculine, Dova's words are not.
LOG_TAKE_UNSURE = ("Nie wiadomo, czy {name} gracza <@{player_id}> został zabrany - baza danych nie odpowiedziała "
                   "(`{error}`), nic się nie zmieniło. Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj go: "
                   "`!DajPrzedmiot @gracz {key} 1`")
LOG_NOT_REFUNDED = ("{name} gracza <@{player_id}> NIE wrócił do niego (`{error}`), choć nie zadziałał - oddaj go: "
                    "`!DajPrzedmiot @gracz {key} 1`")
#: The perks could not be written (the modifiers file): nothing changed, the ash went back.
MSG_NOT_WRITTEN = ("Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Proch poświęcenia wraca do "
                   "Twojej sakwy.")
LOG_NOT_WRITTEN = ("Proch poświęcenia gracza <@{player_id}> nie zadziałał: nie udało się zapisać perków bossa "
                   "(bossModifier.json, szczegóły w logu bota). Nic się nie zmieniło, a proch wrócił do gracza "
                   "(chyba że osobna wiadomość mówi inaczej).")


def _refusal(where: str) -> str | None:
    """The refusal for the ash used outside its window (``{player_id}`` to fill), None inside it.

    (The window of ``card=True`` is never ``dova.CLOSED``: without a boss on its way the next one reads
    the modifiers whenever it comes.)
    """
    if where == dova.ARRIVING:
        return MSG_ARRIVING
    if where == dova.FIGHT:
        return MSG_FIGHT
    if where == dova.DEITY:
        return MSG_DEITY
    return None


async def use_ash(scene: "Scene") -> bool:
    """``!proch``: the acting player scatters one Proch poświęcenia; True when the five perks were added.

    In the order of the module docstring.  Never raises for the player's
    sake: every failure is told (the item store's, the owner's pings).
    """
    bot, player_id = scene.bot, int(scene.author.id)
    item = items.BY_KEY[items.ASH]
    where = dova.window(bot, card=True)
    refusal = _refusal(where)
    if refusal is not None:
        await dova.say(scene, refusal.format(player_id=player_id))
        return False
    state = bot.state
    if state.busy:  # (taken since the command's check: the usual notice)
        await guards.notify_busy(scene)  # type: ignore[arg-type] - needs only ``.channel``
        return False
    cycle = bot.boss_cycle
    with state.hold_busy(BUSY_OWNER):
        token = cycle.boss_token()
        if await dova.take_one(scene, item, missing=MSG_NO_ASH, unsure=LOG_TAKE_UNSURE) is None:
            return False
        # -- no await from here until the write is done ----------------------------------------
        now = dova.window(bot, card=True)
        if now != where or (where == dova.VISIBLE and cycle.boss_token() != token):
            log.info("Ash: the Proch poświęcenia of %s goes back - the window moved from %s to %s.", player_id,
                     where, now)
            await dova.give_back(bot, player_id, item, failed=LOG_NOT_REFUNDED)
            # (Only an attack is "somebody was faster": a summoned boss leaving passes through ENGAGED too.)
            text = dova.MSG_TOO_LATE if cycle.claimed_since(token) else dova.MSG_MOVED
            await dova.say(scene, text.format(player_id=player_id, name=item.name))
            return False
        # (Awaiting a coroutine runs it at once, up to its first own await: the draw and the write come
        # first, synchronously, and only then is anything waited for.)
        return await _scatter(scene, visible=where == dova.VISIBLE, token=token)


def draw_perks(scene: "Scene", *, visible: bool) -> tuple[list[tuple[str, int]], bool]:
    """The ash's draw and write: ``(the drawn (name, value) pairs, whether one added to a perk already on)``.

    Synchronous - no ``await`` anywhere in here.  :data:`PERKS` different
    outcomes, each added to the current set (``modifiers.add_modifier``: an
    additive perk adds up, the player-boss is set) and the whole set written in
    one go.  ``visible``: the boss is already on the channel - the rarity boost
    and the player-boss are left out of the pool as well.  The opposite of a
    perk drawn in this use (:data:`OPPOSITES`) is left out too, unless nothing
    else could be drawn.
    """
    bot = scene.bot
    current = modifiers.current_modifiers(bot)
    left_out = [*LEFT_OUT, *(dova.LEFT_OUT_ON_VISIBLE if visible else ())]
    drawn: list[tuple[str, int]] = []
    stacked = False
    for _ in range(PERKS):
        avoided = [*left_out, *(OPPOSITES[name] for name, _value in drawn if name in OPPOSITES)]
        if not modifiers._eligible(scene, current, avoided):
            avoided = left_out  # (only opposites are left: one of them rather than fewer than five perks)
        try:
            name, value = modifiers.draw_modifier(scene, current, leave_out=avoided)
        except IndexError:  # (cannot happen - tests/test_ash.py proves the pool never runs dry)
            log.error("Ash: the pool ran dry after %s perks (%s).", len(drawn), current)
            break
        stacked = stacked or (name != "player_id" and int(current.get(name, 0) or 0) > 0)
        modifiers.add_modifier(current, name, value)
        left_out.append(name)
        drawn.append((name, value))
    modifiers.replace_modifiers(bot, current)
    return drawn, stacked


async def _scatter(scene: "Scene", *, visible: bool, token: int) -> bool:
    """The ash's effect (the window was just checked; the draw and the write come before any await).

    True when the perks were added.  The modifiers file is written atomically,
    so a write that failed changed nothing: the ash then goes back (the owner
    is told - pinged only should the refund fail too).
    """
    bot, player_id = scene.bot, int(scene.author.id)
    cycle = bot.boss_cycle
    try:
        drawn, stacked = draw_perks(scene, visible=visible)
    except Exception:  # noqa: BLE001 - nothing was written (see above)
        log.exception("Ash: the perks of the Proch poświęcenia of %s could not be written.", player_id)
        drawn, stacked = None, False
    picture = variant = None
    if drawn is not None and visible:
        # The very same face (the rarity does not change), shown anew with the sums of the perks.
        info = bot.state.boss
        if not info.is_player_boss:
            picture, variant = boss.picture_like(info.rarity, variant=info.variant, same=cycle.shown_picture)
        cycle.change_visible_boss(info.rarity, variant=variant.id if variant is not None else "")
    # -- the write is done -------------------------------------------------------------------------
    if drawn is None:
        back = await dova.give_back(bot, player_id, items.BY_KEY[items.ASH], failed=LOG_NOT_REFUNDED)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_NOT_WRITTEN.format(player_id=player_id))
        await dova.say(scene, (MSG_NOT_WRITTEN if back else ui.MSG_FAILED).format(player_id=player_id))
        return False
    log.info("Ash: %s scattered the Proch poświęcenia (%s): %s -> %s.", player_id,
             "the boss on the channel" if visible else "the next boss and the monsters", drawn,
             modifiers.current_modifiers(bot))
    await dova.say(scene, embed=discord.Embed(title=TITLE, description=ash_text(player_id, drawn, stacked,
                                                                                visible=visible),
                                              color=ASH_COLOUR))
    if visible:
        await cycle.show_again(scene, token=token, picture=picture, variant=variant)
    return True


def ash_text(player_id: int, drawn: list[tuple[str, int]], stacked: bool, *, visible: bool) -> str:
    """The ash's embed: who gets the perks, one line per drawn perk with its drawn value (the boss embed's style)."""
    head = (HEAD_VISIBLE if visible else HEAD_NEXT).format(player_id=int(player_id))
    lines = "".join(line for name, value in drawn for line in modifiers.describe_modifiers({name: value}))
    return head + lines + (STACKED_LINE if stacked else "")
