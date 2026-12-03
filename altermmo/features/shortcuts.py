"""Shortcut buttons under game messages: "Pokaż towarzysza", "Album" and "Zlecenia".

Owner's request of 2026-11-24: "jeśli ktoś wydropi jajko lub zwiększy się level
towarzysza, to pojawi się pod tym dropem przycisk pokaż towarzysza. Jeśli ktoś
poświęci towarzysza, to chcę, żeby pod komunikatem pojawił się przycisk album,
który od razu pokazuje album."

* :func:`pet_view` goes under a drop that gave the player a new egg at his side
  or a level of his pet (``boss.rand_loot``, ``daily.rand_loot``);
* :func:`album_view` goes under the message that a sacrificed pet was kept in
  the album (``album.saved`` - supporters only, as the album itself), with
  "Pokaż towarzysza z albumu" beside it: the album opened at the new entry
  (owner, 2026-11-24: "żeby ktoś mógł popatrzeć bezpośrednio na nowy nabytek");
* :func:`missions_view` goes under the post "towarzysz wrócił ze zlecenia" of
  the companion missions' notifier (``missions.tick``, 2026-11-25): "Zlecenia"
  opens the player's mission board, as the panel's "Zlecenia" button does.
  Its id also names the mission (``altermmo:show:missions:<id>:<mission>``):
  the player has read that result in the post, so his board does not show it
  a second time (``missions.show_board(seen=...)``);
* :func:`key_view` goes under the answer "Drzwi Wieży Śmierci ani drgną" for a
  player who has a Klucz do wieży (``tower.start_tower``, 2026-11-26): "Użyj
  klucza" is his ``!klucz`` - a gameplay click with the tower's own answers
  (``hub.tower_clicked(use_key=True)``), not a display.
* :func:`pouch_view` goes under the line "nowe jajko trafia do sakwy" (owner, 2026-12-03: "Gdy jajo trafia
  do sakwy, to daj również przycisk sprawdź jajo z sakwy, żeby ktoś nie musiał go wyciągać"): "Sprawdź jajo z
  sakwy" shows THAT egg where it lies (``pets.show_pouch_egg``); its id names the egg too
  (``altermmo:show:pouch:<id>:<pet>``) - the Duża sakwa holds two;
* :func:`with_panel` adds "Wróć do Panelu gry" under the closing message of a
  fight or an event (owner, 2026-12-01: "Na koniec walk, eventów dawaj również
  przycisk wróć do panelu gry, który automatycznie przescrolluje kanał do góry
  i ktoś może przejść do kolejnych akcji").  A bot cannot scroll anybody's
  channel; a LINK button to the pinned panel message does it: Discord jumps to
  the linked message when it is clicked.  A link button has no ``custom_id``,
  sends no interaction and belongs to nobody - anybody may use it, and a view
  keeps being "fully dynamic" with it (discord.py stores nothing for it).

A button belongs to the player of its message: his id is part of the
``custom_id`` (``altermmo:show:pet:<id>``), so the button keeps working after a
restart without any stored state - discord.py's :class:`discord.ui.DynamicItem`
rebuilds it from the id (:func:`register`, called once at start-up).  Anybody
else who clicks is told whose button it is.  A click does exactly what the
panel's "Towarzysz" / "Album" buttons do (``hub.show_display``): the same
gates - nothing during a fight, nothing while the channel is busy - and the
answer is posted on the channel like the typed ``!towarzysz`` / ``!album``.

A view made of these buttons only is "fully dynamic": discord.py keeps nothing
per message for it, so sending many drops does not grow the bot's memory.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import discord

from ..core import challenge, ui

log = logging.getLogger(__name__)

PET_LABEL = "Pokaż towarzysza"
PET_EMOJI = "🐾"
ALBUM_LABEL = "Album"
ALBUM_EMOJI = "📖"
PET_ID = ui.PREFIX + "show:pet:{player_id}"
ALBUM_ID = ui.PREFIX + "show:album:{player_id}"
ENTRY_LABEL = "Pokaż towarzysza z albumu"
ENTRY_EMOJI = "🐾"
ENTRY_ID = ui.PREFIX + "show:entry:{player_id}:{entry_id}"
MISSIONS_LABEL = "Zlecenia"
MISSIONS_EMOJI = "🧭"
MISSIONS_ID = ui.PREFIX + "show:missions:{player_id}:{mission_id}"
POUCH_LABEL = "Sprawdź jajo z sakwy"
POUCH_EMOJI = "👝"
POUCH_ID = ui.PREFIX + "show:pouch:{player_id}:{pet_id}"
KEY_LABEL = "Użyj klucza"
KEY_EMOJI = "🗝️"
KEY_ID = ui.PREFIX + "tower:key:{player_id}"
PANEL_LABEL = "Wróć do Panelu gry"
PANEL_EMOJI = "⬆️"
#: Where a link to a message leads (Discord jumps to that message in the channel).
JUMP_URL = "https://discord.com/channels/{guild}/{channel}/{message}"
#: A display shortcut clicked while the channel is not free yet waits up to this many seconds for it (owner,
#: 2026-12-02: "Pokaż towarzysza" under a drop did not work at once).  The drop is posted while its fight or
#: event is still closing - a hunt holds the channel until every hunter's drop is out, an event until its last
#: message - so a quick click came a moment too early and was refused (during a fight, silently).  Now it is
#: acknowledged and shown as soon as the channel is free; a channel still taken after the wait gets the usual
#: answer (the busy notice).  Long enough for a big event's drops (a raid of 12 defenders: review 2026-12-02).
FREE_WAIT = 30.0
FREE_POLL = 0.25
#: (player, shortcut, entry) of the shortcut clicks being answered now: a player who clicks again while his
#: click still waits for the channel gets ONE display, not one per click (review 2026-12-02).
_answering: set[tuple[int, str, int]] = set()


async def _clicked(interaction: Any, player_id: int, what: str, entry_id: int | None = None) -> bool:
    """A shortcut was clicked: its owner gets the display, anybody else a refusal.  Never raises."""
    if getattr(interaction.user, "id", None) != player_id:
        await ui.reply(interaction, ui.MSG_NOT_YOURS_NAMED.format(player_id=player_id))
        return False
    log.info("Shortcut %s clicked by %s.", what, player_id)
    if what == "key":  # (a gameplay click: the tower's own gate - it never waits to start a run later)
        return await _show(interaction, player_id, what, entry_id)
    key = (player_id, what, int(entry_id or 0))
    if key in _answering:
        await ui.ack(interaction)  # (clicked again: the first click's display is on its way)
        return False
    _answering.add(key)
    try:
        await _wait_free(interaction, stable=what == "missions")
        return await _show(interaction, player_id, what, entry_id)
    finally:
        _answering.discard(key)


async def _show(interaction: Any, player_id: int, what: str, entry_id: int | None) -> bool:
    """The display (or the key's tower run) of a shortcut click.  Never raises."""
    from . import hub  # (lazily: the hub imports half of the game)

    if what == "entry":
        from . import album

        async def show(scene: Any) -> Any:
            return await album.show_entry(scene, int(entry_id or 0))
    elif what == "pouch":
        from . import pets

        async def show(scene: Any) -> Any:
            return await pets.show_pouch_egg(scene, scene.author, int(entry_id or 0))
    else:
        show = hub.show_pet if what == "pet" else hub.show_album
    try:
        if what == "missions":  # (the board's own gate: boss channel only)
            return await hub.missions_clicked(interaction, seen=int(entry_id or 0))
        if what == "key":  # (a gameplay click: the tower's own gate and answers)
            return await hub.tower_clicked(interaction, use_key=True)
        return await hub.show_display(interaction, show)
    except Exception as exc:  # noqa: BLE001 - discord.py would only log it: answer and report as a view does
        log.error("Shortcut %s of %s failed.", what, player_id, exc_info=exc)
        await ui.reply(interaction, ui.MSG_FAILED)
        report = getattr(interaction.client, "log_to_owner", None)
        if report is not None:
            await report(f"Błąd przycisku `{what}` ({interaction.user}): `{type(exc).__name__}: {exc}`")
        return False


def _blocked(interaction: Any, *, stable: bool) -> bool:
    """True while a display would be refused because the channel is taken (see :func:`hub.display_gate`)."""
    from . import hub

    bot = interaction.client
    if challenge.fight_on(interaction.channel):
        return True
    state = bot.state
    return hub.display_blocked_while_busy(bot) and state.busy and not (stable and state.stable_open)


async def _wait_free(interaction: Any, *, stable: bool = False) -> None:
    """Wait (at most :data:`FREE_WAIT`) until the channel is free for a display - the click acknowledged first.

    Returns at once when it is free.  Never raises; the gate of the display decides afterwards as always.
    """
    try:
        if not _blocked(interaction, stable=stable):
            return
        if not await ui.ack(interaction):  # (Discord's 3 seconds: answered now, the display follows on the channel)
            return
        deadline = time.monotonic() + FREE_WAIT
        while time.monotonic() < deadline and _blocked(interaction, stable=stable):
            await asyncio.sleep(FREE_POLL)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - no waiting then: the display's gate answers as it always did
        log.exception("Shortcut: could not wait for a free channel.")


class PetButton(discord.ui.DynamicItem[discord.ui.Button], template=r"altermmo:show:pet:(?P<player>[0-9]{1,20})"):
    """"Pokaż towarzysza" of one player."""

    def __init__(self, player_id: int) -> None:
        self.player_id = int(player_id)
        super().__init__(discord.ui.Button(label=PET_LABEL, emoji=PET_EMOJI, style=discord.ButtonStyle.secondary,
                                           custom_id=PET_ID.format(player_id=self.player_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "PetButton":
        return cls(int(match["player"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "pet")


class AlbumButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"altermmo:show:album:(?P<player>[0-9]{1,20})"):
    """"Album" of one player."""

    def __init__(self, player_id: int) -> None:
        self.player_id = int(player_id)
        super().__init__(discord.ui.Button(label=ALBUM_LABEL, emoji=ALBUM_EMOJI, style=discord.ButtonStyle.secondary,
                                           custom_id=ALBUM_ID.format(player_id=self.player_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "AlbumButton":
        return cls(int(match["player"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "album")


class EntryButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"altermmo:show:entry:(?P<player>[0-9]{1,20}):(?P<entry>[0-9]{1,20})"):
    """"Pokaż towarzysza z albumu": one album entry of one player (the album opened at it)."""

    def __init__(self, player_id: int, entry_id: int) -> None:
        self.player_id, self.entry_id = int(player_id), int(entry_id)
        super().__init__(discord.ui.Button(label=ENTRY_LABEL, emoji=ENTRY_EMOJI, style=discord.ButtonStyle.secondary,
                                           custom_id=ENTRY_ID.format(player_id=self.player_id,
                                                                     entry_id=self.entry_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "EntryButton":
        return cls(int(match["player"]), int(match["entry"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "entry", self.entry_id)


class PouchButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"altermmo:show:pouch:(?P<player>[0-9]{1,20}):(?P<pet>[0-9]{1,20})"):
    """"Sprawdź jajo z sakwy": one egg in one player's egg pouch, shown where it lies."""

    def __init__(self, player_id: int, pet_id: int) -> None:
        self.player_id, self.pet_id = int(player_id), int(pet_id)
        super().__init__(discord.ui.Button(label=POUCH_LABEL, emoji=POUCH_EMOJI, style=discord.ButtonStyle.secondary,
                                           custom_id=POUCH_ID.format(player_id=self.player_id, pet_id=self.pet_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "PouchButton":
        return cls(int(match["player"]), int(match["pet"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "pouch", self.pet_id)


class MissionsButton(discord.ui.DynamicItem[discord.ui.Button],
                     template=r"altermmo:show:missions:(?P<player>[0-9]{1,20}):(?P<mission>[0-9]{1,20})"):
    """"Zlecenia" under a "towarzysz wrócił" post: the player's mission board (that result counts as seen)."""

    def __init__(self, player_id: int, mission_id: int) -> None:
        self.player_id, self.mission_id = int(player_id), int(mission_id)
        super().__init__(discord.ui.Button(label=MISSIONS_LABEL, emoji=MISSIONS_EMOJI,
                                           style=discord.ButtonStyle.secondary,
                                           custom_id=MISSIONS_ID.format(player_id=self.player_id,
                                                                        mission_id=self.mission_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "MissionsButton":
        return cls(int(match["player"]), int(match["mission"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "missions", self.mission_id)


class KeyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"altermmo:tower:key:(?P<player>[0-9]{1,20})"):
    """"Użyj klucza" under the closed Drzwi Wieży Śmierci: ``!klucz`` of one player (features/tower.py)."""

    def __init__(self, player_id: int) -> None:
        self.player_id = int(player_id)
        super().__init__(discord.ui.Button(label=KEY_LABEL, emoji=KEY_EMOJI, style=discord.ButtonStyle.primary,
                                           custom_id=KEY_ID.format(player_id=self.player_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "KeyButton":
        return cls(int(match["player"]))

    async def callback(self, interaction: Any) -> None:
        await _clicked(interaction, self.player_id, "key")


def _view(*items: discord.ui.Item) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in items:
        view.add_item(item)
    return view


def pet_view(player_id: Any) -> discord.ui.View:
    """The "Pokaż towarzysza" button of ``player_id`` (a member or an id)."""
    return _view(PetButton(int(getattr(player_id, "id", player_id))))


def album_view(player_id: Any, entry_id: int | None = None) -> discord.ui.View:
    """The "Album" button of ``player_id`` (a member or an id); with ``entry_id`` also
    "Pokaż towarzysza z albumu" of that entry."""
    player = int(getattr(player_id, "id", player_id))
    if entry_id is None:
        return _view(AlbumButton(player))
    return _view(AlbumButton(player), EntryButton(player, int(entry_id)))


def pouch_view(player_id: Any, pet_id: int) -> discord.ui.View:
    """The "Sprawdź jajo z sakwy" button of ``player_id`` (a member or an id) for the egg ``pet_id`` in his pouch."""
    return _view(PouchButton(int(getattr(player_id, "id", player_id)), int(pet_id)))


def missions_view(player_id: Any, mission_id: int) -> discord.ui.View:
    """The "Zlecenia" button of ``player_id`` (a member or an id) under the post of his mission ``mission_id``."""
    return _view(MissionsButton(int(getattr(player_id, "id", player_id)), int(mission_id)))


def key_view(player_id: Any) -> discord.ui.View:
    """The "Użyj klucza" button of ``player_id`` (a member or an id) under the closed tower door."""
    return _view(KeyButton(int(getattr(player_id, "id", player_id))))


def panel_url(bot: Any, channel: Any = None) -> str | None:
    """The link to the pinned "Panel gry" on ``channel`` (default: the boss channel), or None.

    Read from ``runtime.json`` (``hub.panel_key``), where :func:`hub.post_panel`
    remembers the panel it pinned; None when no panel was posted there (or the
    store cannot be read).  Never raises.
    """
    try:
        from . import hub  # (lazily: the hub imports half of the game)

        channel_id = int(getattr(channel, "id", channel) or bot.ids.boss_channel)
        where = bot.store.runtime_get(hub.panel_key(bot, channel_id))
        if not isinstance(where, dict) or not where.get("message"):
            return None
        guild = getattr(getattr(channel, "guild", None), "id", None) or bot.ids.guild
        return JUMP_URL.format(guild=int(guild), channel=int(where.get("channel") or channel_id),
                               message=int(where["message"]))
    except Exception:  # noqa: BLE001 - no button is better than a broken closing message
        log.debug("No link to the game panel.", exc_info=True)
        return None


def panel_button(bot: Any, channel: Any = None) -> discord.ui.Button | None:
    """The "Wróć do Panelu gry" link button for ``channel`` (default: the boss channel), or None."""
    url = panel_url(bot, channel)
    if url is None:
        return None
    return discord.ui.Button(label=PANEL_LABEL, emoji=PANEL_EMOJI, style=discord.ButtonStyle.link, url=url)


def with_panel(bot: Any, channel: Any = None, view: discord.ui.View | None = None) -> discord.ui.View | None:
    """``view`` (or a new view) with "Wróć do Panelu gry" added - for the LAST message of a fight or an event.

    Returns ``view`` unchanged when no panel is known for ``channel`` (then it
    may be None: ``send(view=None)`` sends no buttons - but ``message.edit(view=None)``
    REMOVES the buttons, so when editing pass ``view=`` only when the result is not None).  A view that already has 25 items is returned unchanged.
    Never raises.
    """
    button = panel_button(bot, channel)
    if button is None:
        return view
    try:
        if view is None:
            view = discord.ui.View(timeout=None)
        if len(view.children) < 25:
            view.add_item(button)
    except Exception:  # noqa: BLE001 - e.g. a full row: the message goes without the link
        log.debug("Could not add the panel link to a view.", exc_info=True)
    return view


def panel_view(bot: Any, channel: Any = None) -> discord.ui.View | None:
    """A view with only "Wróć do Panelu gry" (None when no panel is known)."""
    return with_panel(bot, channel)


def register(bot: Any) -> bool:
    """Make the shortcut buttons of messages posted before a restart work.  Call once; never raises."""
    try:
        bot.add_dynamic_items(PetButton, AlbumButton, EntryButton, PouchButton, MissionsButton, KeyButton)
        return True
    except Exception:  # noqa: BLE001 - the buttons of old messages stay dead, nothing else
        log.exception("Could not register the shortcut buttons.")
        return False
