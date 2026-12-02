"""Buttons under ``!przedmioty``: one click uses an item, instead of typing its command.

Owner's request of 2026-12-01: "Gdy ktoś sprawdza przedmioty, to pod okienkiem
zrób przyciski, które aktywują wszystkie z tych przedmiotów, żeby ktoś nie
musiał wpisywać. Jeśli jakiegoś przedmiotu nie ma, to przycisku też."

* Under the items window (the typed ``!przedmioty`` and the panel's
  "Przedmioty" - both are :func:`items.show_items`) there is one button per
  item the viewer HOLDS that is used by a command (:data:`ACTIONS`, in the
  order the window lists them, :func:`actions_for`).  An item he does not have
  gets no button; neither do the passive ones (Lina sztygara, Nieuchwytny pył,
  Obol ostatniego kursu - nothing to use) nor the Fragmenty zwojów (they turn
  into scrolls by themselves).  The Zwoje odrodzenia give two buttons - their
  two commands, ``!odrodzenie`` and ``!mocneodrodzenie``; the three Fragmenty
  Boga give one, "Złącz fragmenty" (``!zloz``), as soon as he holds one of
  them (the command itself tells him what is still missing).  At most 25
  buttons (Discord's limit), 5 in a row.
* A button belongs to the viewer: his id is part of the ``custom_id``
  (``altermmo:item:<action>:<player id>``), so it keeps working after a
  restart without any stored state - discord.py's
  :class:`discord.ui.DynamicItem` rebuilds it from the id (:func:`register`,
  called once at start-up, like :mod:`.shortcuts`).  Anybody else who clicks
  is told whose button it is (``ui.MSG_NOT_YOURS_NAMED``).
* A click does EXACTLY what the typed command does: the command's feature
  function runs with a :class:`Scene` of the click (``ui.scene_of``), after the
  gate of a gameplay click (``ui.gate``: the boss channel only, nothing for a
  dead hunter, the busy notice, nothing posted into a typed fight) - the
  click's counterpart of the command's guards.  The answers are the command's
  own public messages; the questions ("czy na pewno?") are asked as when
  typed.  Where a command's guards differ, so does the click's gate:
  ``!wino`` works while the channel is busy (the glass waits for the next
  fight), ``!przyneta`` while a hunt gathers hunters says why the bait waits
  (``daily.start_hunt`` answers both), ``!klucz`` is the tower's own click
  (``hub.tower_clicked``), ``!mocneodrodzenie`` holds the channel while its
  menu is open.
* ``!wskrzes`` needs a target: the click posts a menu of the fallen hunters
  (the dead-hunter role) only the clicker can use, or says that nobody needs
  a scroll now; the chosen hunter gets exactly ``!wskrzes @gracz``.
* Nothing is counted at the click: an item used up since the window was shown
  is answered by the command's own refusal ("Nie masz ..."), nothing breaks.

A view made of these buttons only is "fully dynamic": discord.py keeps nothing
per message for it, so many item windows do not grow the bot's memory.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Sequence

import discord

from ..core import challenge, io, timing, ui

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: ``custom_id`` of a button: the action and the player it belongs to.
BUTTON_ID = ui.PREFIX + "item:{action}:{player_id}"
#: Discord's limits: 25 components under a message, 5 buttons in a row.
MAX_BUTTONS = 25
PER_ROW = 5
#: Under the items window when it has buttons (the embed's footer).
HINT = "Kliknij przycisk, żeby użyć przedmiotu."

#: The menu of ``!wskrzes`` (how long it waits for the choice, in seconds).
REVIVE_PICK_TIMEOUT = 30.0
MSG_REVIVE_PICK = "Nad kim odczytasz **Zwój wskrzeszenia**, <@{player_id}>? Wybierz poległego łowcę:"
REVIVE_PLACEHOLDER = "Polegli łowcy…"
MSG_NOBODY_DEAD = ("Nikt teraz nie leży na polu bitwy, <@{player_id}> - **Zwój wskrzeszenia** zostaje w sakwie. "
                   "Gdy ktoś polegnie, użyj go: **!wskrzes @gracz**.")


@dataclass(frozen=True)
class Action:
    """One button: what it is labelled with and what it runs."""

    #: Its part of the ``custom_id`` (short, unique).
    key: str
    label: str
    emoji: str
    #: What the player must hold for it: ``PETOWNER`` counters (``pets.owner_counters`` keys) and item keys -
    #: any one of them above 0 shows the button.
    held: tuple[str, ...]
    #: ``async (interaction) -> Any``: the click (after the owner check).
    run: Callable[[Any], Awaitable[Any]]


# -- what a click runs ------------------------------------------------------------------------

async def _guarded(interaction: Any, run: Callable[[], Awaitable[Any]]) -> Any:
    from . import hub  # (lazily: the hub imports half of the game)

    return await hub._guarded(interaction, run)


async def _gameplay(interaction: Any, flow: Callable[["Scene"], Awaitable[Any]], *,
                    hold: str | None = None) -> bool:
    """A gameplay command for the click: its gate, the acknowledgement, then the command's own flow.

    ``hold``: the command holds the channel's busy flag for its whole flow (``!mocneodrodzenie``) -
    taken right after the gate, with no await between them (as the typed command does).
    """
    if not await ui.gate(interaction):
        return False
    if hold is None:
        if not await ui.ack(interaction):
            return False  # Discord gave the click up: the player saw "interaction failed"
        return bool(await _guarded(interaction, lambda: flow(ui.scene_of(interaction))))
    with interaction.client.state.hold_busy(hold):
        if not await ui.ack(interaction):
            return False
        return bool(await _guarded(interaction, lambda: flow(ui.scene_of(interaction))))


async def _not_in_a_fight(interaction: Any) -> bool:
    """The gate of a command that is allowed while the channel is busy, but never posts into a typed fight."""
    if not await ui.gate(interaction, unless_busy=False):
        return False
    if challenge.fight_on(interaction.channel):
        await ui.reply(interaction, ui.MSG_BUSY)  # (only acknowledged: nothing is posted between the prompts)
        return False
    return True


def _feature(module: str, name: str, *args: Any) -> Callable[["Scene"], Awaitable[Any]]:
    """``scene -> module.name(scene, *args)`` - looked up at the click (the game's modules import lazily)."""
    async def flow(scene: "Scene") -> Any:
        import importlib

        function = getattr(importlib.import_module(f"{__package__}.{module}"), name)
        return await function(scene, *args)

    return flow


def _pet_flow(name: str) -> Callable[["Scene"], Awaitable[Any]]:
    """A flow of the pet panel that takes the player too: ``pets.<name>(scene, scene.author)``."""
    async def flow(scene: "Scene") -> Any:
        from . import pets

        return await getattr(pets, name)(scene, scene.author)

    return flow


async def _reroll(interaction: Any) -> bool:
    return await _gameplay(interaction, _pet_flow("reroll_pet"))


async def _adv_reroll(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("pets", "adv_reroll_pet"), hold="adv-reroll")


async def _enlight(interaction: Any) -> bool:
    return await _gameplay(interaction, _pet_flow("enlight_pet"))


async def _transform(interaction: Any) -> bool:
    return await _gameplay(interaction, _pet_flow("transform_pet"))


async def _summon(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("missions", "use_summon_scroll"))


async def _key(interaction: Any) -> bool:
    """``!klucz``: the tower's own click (``hub.tower_clicked``) - never during a typed fight (as the command)."""
    from . import hub

    if not await _not_in_a_fight(interaction):
        return False
    return await hub.tower_clicked(interaction, use_key=True)


async def _bait(interaction: Any) -> bool:
    """``!przyneta``: the busy flag and a gathering hunt are answered by ``daily.start_hunt`` (as for the hub)."""
    from . import daily, hub

    if not await _not_in_a_fight(interaction):
        return False
    if not await ui.ack(interaction):
        return False
    return bool(await _guarded(interaction, lambda: daily.start_hunt(
        ui.scene_of(interaction), refuse=hub._refusal(interaction), bait=True)))


async def _wine(interaction: Any) -> bool:
    """``!wino``: it works while the channel is busy too (``cogs/items.py``)."""
    if not await _not_in_a_fight(interaction):
        return False
    if not await ui.ack(interaction):
        return False
    return bool(await _guarded(interaction, lambda: _feature("wine", "drink")(ui.scene_of(interaction))))


def fallen_hunters(bot: "AlterBot", player: Any = None) -> list[Any]:
    """The members with the dead-hunter role (no bots, not ``player``), by name - at most 25 (a menu's limit)."""
    role = bot.role(bot.ids.dead_hunter_role)
    if role is None:
        return []
    player_id = getattr(player, "id", player)
    dead = [member for member in list(role.members)
            if not getattr(member, "bot", False) and getattr(member, "id", None) != player_id]
    dead.sort(key=lambda member: str(getattr(member, "display_name", "") or "").casefold())
    return dead[:25]


async def _revive(interaction: Any) -> bool:
    """``!wskrzes @gracz`` with the target picked from a menu of the fallen hunters.

    Without a Zwój wskrzeszenia (used up since the window was shown) the
    command's own refusal comes at once - no menu for a scroll he has not got.
    """
    from . import items

    if not await ui.gate(interaction):
        return False
    if not await ui.ack(interaction):
        return False
    bot, member = interaction.client, interaction.user
    player_id = int(member.id)
    held = await _guarded(interaction, lambda: items.count(bot, player_id, items.REVIVE_SCROLL))
    if held is None:  # (the database did not answer: told so)
        return False
    if int(held) <= 0:
        await ui.reply(interaction, items.MSG_NO_REVIVE_SCROLL.format(reviver=player_id))
        return False
    dead = fallen_hunters(bot, member)
    if not dead:
        await ui.reply(interaction, MSG_NOBODY_DEAD.format(player_id=player_id))
        return False
    # The database was asked meanwhile: a fight or an event may have taken the channel - no menu then.
    if not await ui.gate(interaction):
        return False
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[member])
    options = [ui.Option(str(int(one.id)), str(getattr(one, "display_name", None) or one)[:100], emoji="💀")
               for one in dead]
    chosen = await ui.pick(interaction.channel, member, MSG_REVIVE_PICK.format(player_id=player_id),
                           options=options, timeout=timing.timeout(REVIVE_PICK_TIMEOUT),
                           placeholder=REVIVE_PLACEHOLDER, allowed_mentions=mentions)
    await io.safe_delete(chosen.message)
    if chosen.value is None:
        return False
    # The choice came later: the gate of the command once more (a fight or an event may have begun).
    if chosen.interaction is not None and not await ui.gate(chosen.interaction):
        return False
    target = next((one for one in dead if str(int(one.id)) == chosen.value), None)
    if target is None:
        return False
    return bool(await _guarded(interaction, lambda: items.revive(ui.scene_of(interaction), target)))


async def _die(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("dova", "throw_die"))


async def _card(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("dova", "shuffle_card"))


async def _branch(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("branch", "use_branch"))


async def _ash(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("ash", "use_ash"))


async def _combine(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("godshards", "combine"))


async def _particle(interaction: Any) -> bool:
    return await _gameplay(interaction, _feature("deity", "use_particle"))


async def _rest(interaction: Any) -> bool:
    """``!odpoczynek``: like ``!wino``, allowed while the channel is busy, never posted into a typed fight."""
    if not await _not_in_a_fight(interaction):
        return False
    if not await ui.ack(interaction):
        return False
    return bool(await _guarded(interaction, lambda: _feature("restkit", "use_rest_kit")(ui.scene_of(interaction))))


def _potion(key: str) -> Callable[[Any], Awaitable[Any]]:
    """``!mikstura <rodzaj>`` of one potion: like ``!wino`` (it waits for the next fight)."""
    async def run(interaction: Any) -> bool:
        from . import potions

        if not await _not_in_a_fight(interaction):
            return False
        if not await ui.ack(interaction):
            return False
        return bool(await _guarded(interaction, lambda: potions.drink(ui.scene_of(interaction),
                                                                      potions.BY_ITEM[key])))

    return run


def _actions() -> tuple[Action, ...]:
    from . import items

    def item(key: str, action: str, run: Callable[[Any], Awaitable[Any]]) -> Action:
        entry = items.BY_KEY[key]
        return Action(action, entry.name, entry.emoji, (key,), run)

    fragment = items.BY_KEY[items.GOD_FRAGMENTS[0]]
    # In the order of the window (items.OLD_COUNTERS first, then items.ITEMS).
    return (
        Action("reroll", "Odrodzenie", "📜", ("reroll_scroll",), _reroll),
        Action("adv-reroll", "Mocne odrodzenie", "📜", ("reroll_scroll",), _adv_reroll),
        Action("enlight", "Oświecenie", "💎", ("rebirth_stones",), _enlight),
        Action("transform", "Transformacja", "🪞", ("mirrors",), _transform),
        item(items.SUMMON_SCROLL, "summon", _summon),
        item(items.TOWER_KEY, "key", _key),
        item(items.FEATHER, "feather", _enlight),
        item(items.BAIT, "bait", _bait),
        item(items.REVIVE_SCROLL, "revive", _revive),
        item(items.DOVA_DIE, "die", _die),
        item(items.DOVA_CARD, "card", _card),
        item(items.BRANCH, "branch", _branch),
        item(items.WINE, "wine", _wine),
        item(items.ASH, "ash", _ash),
        Action("combine", "Złącz fragmenty", fragment.emoji, tuple(items.GOD_FRAGMENTS), _combine),
        item(items.GOD_PARTICLE, "particle", _particle),
        item(items.REST_KIT, "rest", _rest),
        item(items.POTION_SLOW, "p-slow", _potion(items.POTION_SLOW)),
        item(items.POTION_CRIT, "p-crit", _potion(items.POTION_CRIT)),
        item(items.POTION_BLOCK, "p-block", _potion(items.POTION_BLOCK)),
        item(items.POTION_REPLACE, "p-replace", _potion(items.POTION_REPLACE)),
    )


#: Every button that can be shown, in the order of the window.
ACTIONS: tuple[Action, ...] = _actions()
BY_KEY: dict[str, Action] = {action.key: action for action in ACTIONS}


# -- the buttons ------------------------------------------------------------------------------

async def clicked(interaction: Any, player_id: int, action: str) -> bool:
    """A button was clicked: its owner uses the item, anybody else is refused.  Never raises."""
    if getattr(interaction.user, "id", None) != player_id:
        await ui.reply(interaction, ui.MSG_NOT_YOURS_NAMED.format(player_id=player_id))
        return False
    spec = BY_KEY.get(action)
    if spec is None:  # (a button of a version that had it)
        await ui.reply(interaction, ui.MSG_STALE)
        return False
    log.info("Item button %s clicked by %s.", action, player_id)
    try:
        return bool(await spec.run(interaction))
    except Exception as exc:  # noqa: BLE001 - discord.py would only log it: answer and report as a view does
        log.error("Item button %s of %s failed.", action, player_id, exc_info=exc)
        await ui.reply(interaction, ui.MSG_FAILED)
        report = getattr(interaction.client, "log_to_owner", None)
        if report is not None:
            await report(f"Błąd przycisku przedmiotu `{action}` ({interaction.user}): `{type(exc).__name__}: {exc}`")
        return False


class ItemButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"altermmo:item:(?P<action>[a-z0-9-]{1,20}):(?P<player>[0-9]{1,20})"):
    """One item's button of one player (:data:`ACTIONS`)."""

    def __init__(self, action: str, player_id: int, *, row: int | None = None) -> None:
        self.action, self.player_id = str(action), int(player_id)
        spec = BY_KEY.get(self.action)
        label = spec.label if spec is not None else self.action
        emoji = spec.emoji if spec is not None else None
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.secondary,
                                           row=row, custom_id=BUTTON_ID.format(action=self.action,
                                                                               player_id=self.player_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "ItemButton":
        return cls(match["action"], int(match["player"]))

    async def callback(self, interaction: Any) -> None:
        await clicked(interaction, self.player_id, self.action)


def held_actions(held: dict[str, int]) -> list[Action]:
    """The buttons for these counts (``{counter or item key: count}``), in order, at most 25."""
    return [action for action in ACTIONS if any(int(held.get(key) or 0) > 0 for key in action.held)][:MAX_BUTTONS]


async def actions_for(bot: "AlterBot", player_id: Any) -> list[Action]:
    """The buttons of the player's items window: what he holds and can use (stores not there: none)."""
    from . import items, pets

    player_id = int(getattr(player_id, "id", player_id))
    held: dict[str, int] = dict(await pets.owner_counters(bot, player_id))
    held.update(await items.counts(bot, player_id))
    held[items.SUMMON_SCROLL] = int(held.get("summon_scrolls") or 0)
    return held_actions(held)


def items_view(player_id: Any, actions: Sequence[Action]) -> discord.ui.View | None:
    """The buttons of ``actions`` for ``player_id`` (a member or an id); None when there are none."""
    if not actions:
        return None
    player = int(getattr(player_id, "id", player_id))
    view = discord.ui.View(timeout=None)
    for index, action in enumerate(list(actions)[:MAX_BUTTONS]):
        view.add_item(ItemButton(action.key, player, row=index // PER_ROW))
    return view


def register(bot: Any) -> bool:
    """Make the item buttons of windows posted before a restart work.  Call once; never raises."""
    try:
        bot.add_dynamic_items(ItemButton)
        return True
    except Exception:  # noqa: BLE001 - the buttons of old windows stay dead, nothing else
        log.exception("Could not register the item buttons.")
        return False
