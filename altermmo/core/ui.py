"""Buttons, select menus and pop-up windows (``discord.ui``) for the game flows.

The old bot knew only typed commands and reactions.  Everything clickable goes
through this module, so that every panel behaves the same way:

* a click is ALWAYS answered - Discord shows "interaction failed" when a bot
  stays silent for 3 seconds;
* answers are ordinary messages everybody sees, as in the old bot (owner's
  decision of 2026-11-20: nothing "visible only to you" - what is on the
  channel is what everybody reads, and the channel is cleared at the events
  anyway).  A public answer names the player it is for.  To keep the channel
  readable (see :func:`reply`): a player's repeated click does not repeat the
  same notice, the busy notice is shared with the typed commands (one per 20 s),
  and while players are typing a fight on the channel no notice is posted at all;
* an error inside a click handler is answered, logged and reported to the owner
  (:class:`GameView`);
* buttons of a flow that is over (also: from before a restart of the bot) say
  so and disappear instead of failing (:func:`handle_stale`, wired up in
  ``altermmo/cogs/ui.py``) - but a click that came before the bot had even
  registered its new message is handed to that message's flow (:func:`late_click`);
* who may click: a gameplay button works only for members who may write on the
  channel (:func:`may_play`).  The "dead hunter" ban of this server is a role
  that takes the right to write on the boss channel away - a button can be
  clicked without that right, so the same rule is checked here.

Two kinds of buttons:

**Flow buttons** (:class:`ClickView`, :func:`confirm`, :func:`pick`) live as
long as the coroutine that posted them: an event waiting for volunteers, a
"are you sure?" question, a menu.  The flow reads the clicks from a queue::

    async with ui.ClickView([ui.Choice("join", "Wkrocz do lasu", emoji="🌲")]) as view:
        await view.send(scene.channel, embed=embed)
        click = await view.next(timeout=600)        # None: nobody clicked
        if click is not None:
            player = click.member

**Permanent buttons** (a pinned panel, the "attack" button under a boss) must
work after a restart: subclass :class:`GameView` with ``timeout=None``, give
every item a fixed ``custom_id`` starting with :data:`PREFIX` (but not
:data:`FLOW_PREFIX`), keep no state in the view and register one instance at
start-up with :func:`register`.

Texts shown to players are Polish, like the rest of the game.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Sequence

import discord

from ..settings import command_word, says_command
from . import challenge, guards, io
from .scene import Scene

log = logging.getLogger(__name__)

#: Every ``custom_id`` of this bot starts with this.
PREFIX = "altermmo:"
#: ``custom_id`` prefix of flow buttons (they die with their flow).
FLOW_PREFIX = PREFIX + "flow:"

MSG_STALE = "Ten przycisk już nie działa - to wydarzenie dobiegło końca."
MSG_NOT_YOURS = "Ten przycisk nie jest dla Ciebie."
MSG_NOT_YOURS_NAMED = "Ten przycisk jest dla <@{player_id}>."
MSG_CANNOT_PLAY = ("Nie możesz teraz brać udziału w zabawie na tym kanale <:AlterRIP:1587509896394576004> "
                   "(polegli łowcy odpoczywają aż do zabicia następnego bossa).")
MSG_WRONG_CHANNEL = "To działa tylko na kanale <#{channel_id}>."
MSG_BUSY = "Trwa teraz inne wydarzenie – spróbuj ponownie za chwilę <a:AlterKolejka:1587501634261487709>"
MSG_FAILED = "Coś poszło nie tak. Spróbuj ponownie za chwilę <:AlterOMG:1587134856951767160>"

#: Return this from an ``allow`` callback that has answered the click itself.
DROP = ""

#: The same plain notice is not posted again for the same player within this many seconds
#: (a double click, an impatient third one).  The click is acknowledged silently instead -
#: the notice is still on the screen.
NOTICE_GAP = 10.0
#: Notices that mean the same for everybody ("this button no longer works"): one on the
#: channel is enough for all who click within :data:`NOTICE_GAP` - twenty players clicking
#: one dead button must not post twenty lines.  Features add their own texts.
GENERAL_NOTICES: set[str] = {MSG_STALE, MSG_CANNOT_PLAY}
#: Keyword arguments that make an answer more than a plain notice (it is then always posted).
_CONTENT_KWARGS = ("embed", "embeds", "view", "file", "files")
#: ``(channel id, player id or None for a general notice, text)`` -> when it was last
#: posted (``time.monotonic``).
_recent_notices: dict[tuple[int, int | None, str], float] = {}

#: Ids of the messages whose flow buttons somebody is listening to right now.
_live: set[int] = set()
#: The view that listens under each live message (:func:`late_click` hands it a click discord.py did not).
_live_views: dict[int, Any] = {}
#: Messages with flow buttons being posted right now, per channel id: Discord already shows them, but
#: until it has answered the bot's send neither discord.py nor :data:`_live` knows them (:func:`late_click`).
_posting: collections.Counter[int] = collections.Counter()
#: Ids of the interactions a view of this bot was handed (by discord.py or by :func:`late_click`).
_dispatched: collections.deque[int] = collections.deque(maxlen=512)
#: Ids of messages that were live once and are not any more (their clicks are simply stale).
_was_live: collections.deque[int] = collections.deque(maxlen=1024)
#: Clicks waiting in :func:`late_click` for a message to go live, in the order they came: woken in
#: that order by :func:`_go_live`, so the quickest of them is handed over first.
_waiting: dict[int, list[asyncio.Future[None]]] = {}

#: :func:`late_click`: a click on a message that is not live waits for it at most this long while a
#: message with buttons is being posted on that channel (Discord answered sends in up to 4.5 s in the
#: fight archive; one attempt of ``io.send`` may take up to ``io.ATTEMPT_TIMEOUT`` = 120 s)...
LATE_WAIT = 130.0
#: ... and this long for a message that was posted a moment ago (:data:`FRESH_MESSAGE`) when nothing
#: is being posted there;
FRESH_WAIT = 1.0
#: a message is "a moment old" when the click came within this many seconds of it (Discord's clock);
FRESH_MESSAGE = 30.0
#: a click still waiting after this many seconds - or this long after the click by Discord's stamp - is
#: acknowledged (once), so that Discord does not show "interaction failed" (it gives a bot 3 s);
LATE_ACK_AFTER = 1.0
LATE_ACK_CLICK_AGE = 2.0
#: and it looks every this many seconds.
LATE_POLL = 0.05
#: Ids of the last interactions answered as stale: discord.py hands one click to
#: the view AND to the ``on_interaction`` listener - only one of them may answer.
_stale_answered: collections.deque[int] = collections.deque(maxlen=256)


# -- answering an interaction ----------------------------------------------------------

def _files(kwargs: dict[str, Any]) -> dict[str, Any]:
    """``file_path=`` / ``file_paths=`` (as in :func:`altermmo.core.io.send`) -> ``discord.File``."""
    built = dict(kwargs)
    path = built.pop("file_path", None)
    paths = built.pop("file_paths", None)
    if path is not None:
        built["file"] = discord.File(str(path))
    if paths is not None:
        built["files"] = [discord.File(str(item)) for item in paths]
    return built


def answers_are_private(interaction: Any) -> bool:
    """False (the owner's decision): answers to clicks are public messages.

    ``Settings.private_answers`` switches back to answers only the clicker sees.
    """
    settings = getattr(getattr(interaction, "client", None), "settings", None)
    return bool(getattr(settings, "private_answers", False))


def _addressed(interaction: Any, content: str) -> str:
    """``content`` with the clicker's mention in front, unless it names the clicker already.

    A public answer to a click does not show who clicked - without the name
    nobody could tell whom "you cannot do that now" is for.  Not in private
    messages (there is only one reader).
    """
    user_id = getattr(getattr(interaction, "user", None), "id", None)
    if user_id is None or getattr(interaction, "guild", None) is None:
        return content
    if f"<@{user_id}>" in content or f"<@!{user_id}>" in content:
        return content
    return f"<@{user_id}> {content}"


def _notice_key(interaction: Any, content: str) -> tuple[int, int | None, str]:
    channel_id = getattr(getattr(interaction, "channel", None), "id", 0) or 0
    user_id = None if content in GENERAL_NOTICES else getattr(getattr(interaction, "user", None), "id", None)
    return channel_id, user_id, content


def _just_said(interaction: Any, content: str) -> bool:
    """True when this notice was posted (for this player) less than :data:`NOTICE_GAP` s ago."""
    if NOTICE_GAP <= 0:
        return False
    last = _recent_notices.get(_notice_key(interaction, content))
    return last is not None and time.monotonic() - last < NOTICE_GAP


def _note_said(interaction: Any, content: str) -> None:
    """Remember that the notice is on the channel now (called once it really was posted)."""
    if NOTICE_GAP <= 0:
        return
    now = time.monotonic()
    if len(_recent_notices) > 256:  # forget what is long over
        for old in [k for k, moment in _recent_notices.items() if now - moment >= NOTICE_GAP]:
            del _recent_notices[old]
    _recent_notices[_notice_key(interaction, content)] = now


def _swallowed(interaction: Any, content: str, *, repeat: bool = False) -> bool:
    """True when a public plain notice must not be posted now (the click is only acknowledged).

    * anything while players are typing a fight on the channel
      (``challenge.fight_on``): nothing is posted between the fight's prompts -
      not even the busy notice;
    * the busy notice: at most one per 20 s per channel, together with the
      typed commands (``guards.busy_notice_due``);
    * a notice this player (or, for :data:`GENERAL_NOTICES`, anybody) got moments ago -
      unless ``repeat`` (see :func:`reply`).
    """
    channel = getattr(interaction, "channel", None)
    if challenge.fight_on(channel):
        return True
    if content == MSG_BUSY:
        return not guards.busy_notice_due(getattr(channel, "id", 0) or 0, note=False)
    return not repeat and _just_said(interaction, content)


async def reply(interaction: Any, content: str | None = None, *, ephemeral: bool | None = None,
                repeat: bool = False, **kwargs: Any) -> bool:
    """Answer a click with a message.  Never raises.

    The answer is an ordinary message on the channel (see the module
    docstring).  It starts with the clicker's mention and pings nobody else.
    A plain notice (text only) is sometimes not posted - the click is then
    only acknowledged - see :func:`_swallowed`: a repeated one, the busy
    notice more often than the typed commands show it, anything during a
    typed fight.  ``ephemeral=True`` / ``False`` overrides the setting.
    ``repeat=True`` posts the notice even when this player got the same text
    moments ago: for an answer that reports a NEW state (a toggle switched on,
    off and on again within seconds), where staying silent would leave the
    previous, now wrong, answer as the last word on the channel.

    Works before and after the interaction was acknowledged.  ``embed=``,
    ``view=``, ``file_path=`` ... are passed on.  False when Discord refused.
    """
    private = answers_are_private(interaction) if ephemeral is None else bool(ephemeral)
    try:
        built = _files(kwargs)
        plain = not any(built.get(name) for name in _CONTENT_KWARGS)
        notice = content if (not private and content is not None and plain) else None
        if notice is not None and _swallowed(interaction, notice, repeat=repeat):
            return await ack(interaction)
        if not private and content is not None:
            content = _addressed(interaction, content)
            # Only the clicker is pinged: "this button is for <@somebody>" must not
            # notify that somebody every time another player clicks.
            built.setdefault("allowed_mentions", discord.AllowedMentions(
                everyone=False, roles=False, users=[interaction.user]))
        ephemeral = private
        if not interaction.response.is_done():
            await interaction.response.send_message(content, ephemeral=ephemeral, **built)
        else:
            await interaction.followup.send(content, ephemeral=ephemeral, **built)
        if notice == MSG_BUSY:  # (only now: a notice that failed to be sent was not seen)
            guards.note_busy_notice(getattr(getattr(interaction, "channel", None), "id", 0) or 0)
        elif notice is not None:
            _note_said(interaction, notice)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - an answer is never worth an error
        log.info("Could not answer an interaction of %s (%s: %s).",
                 getattr(interaction.user, "id", "?"), type(exc).__name__, exc)
        return False


async def ack(interaction: Any) -> bool:
    """Acknowledge a click without showing anything (no "interaction failed").  Never raises."""
    try:
        if not interaction.response.is_done():
            await interaction.response.defer()
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("Could not acknowledge an interaction (%s: %s).", type(exc).__name__, exc)
        return False


async def update(interaction: Any, **kwargs: Any) -> bool:
    """Edit the message the clicked component sits on (this also answers the click).  Never raises."""
    try:
        if not interaction.response.is_done():
            await interaction.response.edit_message(**kwargs)
        else:
            await interaction.message.edit(**kwargs)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("Could not update the message of an interaction (%s: %s).", type(exc).__name__, exc)
        return False


async def retire(message: Any, **kwargs: Any) -> bool:
    """Take the buttons off ``message`` (``content=`` / ``embed=`` may be changed too).  Never raises.

    ``view=`` puts other buttons in their place in the same edit - e.g. the
    "Wróć do Panelu gry" link of a flow's last message (``shortcuts.panel_view``;
    None, as by default, leaves no buttons).
    """
    if message is None:
        return False
    kwargs.setdefault("view", None)
    try:
        await message.edit(**kwargs)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - usually: the message was purged meanwhile
        return False


# -- who, where, when --------------------------------------------------------------------

def scene_of(interaction: Any) -> Scene:
    """The :class:`Scene` of a click: its channel, the member who clicked, no message."""
    return Scene(bot=interaction.client, channel=interaction.channel, author=interaction.user)


def may_play(channel: Any, member: Any) -> bool:
    """True when ``member`` may write on ``channel`` (see the module docstring: dead hunters)."""
    try:
        return bool(channel.permissions_for(member).send_messages)
    except Exception:  # noqa: BLE001 - unknown member/channel type: do not lock anybody out
        return True


async def gate(interaction: Any, *, boss_channel: bool = True, unless_busy: bool = True,
               players_only: bool = True, stable: bool = False) -> bool:
    """The guards of a gameplay command, for a click.  Refusals are answered with :func:`reply`.

    ``boss_channel``  only on the boss channel (owner's rule for gameplay);
    ``unless_busy``   not while an event / hunt / tower run holds the channel, and not while
                      players are typing a fight on it (a boss fight does not hold the busy
                      flag, but nothing may be posted between its prompts either);
    ``players_only``  only members who may write on the channel;
    ``stable``        a button of the stable: the busy flag does not stop it while its holder
                      keeps the stable open (``GameState.stable_open``, as
                      ``guards.unless_busy(stable=True)``); a typed fight still does.
    Returns True when the click may go on (nothing was answered yet).
    """
    bot = interaction.client
    if boss_channel and not bot.is_boss_channel(interaction.channel):
        await reply(interaction, MSG_WRONG_CHANNEL.format(channel_id=bot.ids.boss_channel))
        return False
    if players_only and not may_play(interaction.channel, interaction.user):
        await reply(interaction, MSG_CANNOT_PLAY)
        return False
    if unless_busy and ((bot.state.busy and not (stable and bot.state.stable_open))
                        or challenge.fight_on(interaction.channel)):
        await reply(interaction, MSG_BUSY)
        return False
    return True


_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def place(position: int) -> str:
    """Label of a position in a ranking: a medal on the podium, ``**4.**`` from there on."""
    return _MEDALS.get(int(position)) or f"**{int(position)}.**"


def when(moment: datetime | float | int, style: str = "R") -> str:
    """Discord time markup, e.g. ``<t:1700000000:R>`` - shown as "za 3 godziny".

    ``moment``: an aware datetime, or seconds from now.  Styles: ``R`` relative,
    ``t`` time, ``f`` date and time.  Discord renders it in every reader's own
    language and time zone - but only in message content and embed
    descriptions / field values, NOT in embed titles, footers or button labels.
    """
    if isinstance(moment, datetime):
        unix = moment.timestamp()
    else:
        unix = time.time() + float(moment)
    return f"<t:{int(unix)}:{style}>"


# -- views -------------------------------------------------------------------------------

class GameView(discord.ui.View):
    """Base of every view: a failing click handler is answered and reported."""

    async def _scheduled_task(self, item: Any, interaction: Any, *args: Any, **kwargs: Any) -> Any:
        """discord.py's handling of one click under this view: noted first (see :func:`late_click`)."""
        _dispatched.append(getattr(interaction, "id", None))
        return await super()._scheduled_task(item, interaction, *args, **kwargs)  # type: ignore[misc]

    async def on_error(self, interaction: Any, error: Exception, item: Any, /) -> None:
        log.error("Click handler failed (view %s, item %s, user %s).", type(self).__name__,
                  getattr(item, "custom_id", item), getattr(interaction.user, "id", "?"), exc_info=error)
        await reply(interaction, MSG_FAILED)
        bot = interaction.client
        report = getattr(bot, "log_to_owner", None)
        if report is not None:
            await report(f"Błąd przycisku `{getattr(item, 'custom_id', '?')}` ({interaction.user}): "
                         f"`{type(error).__name__}: {error}`")


def register(bot: Any, view: discord.ui.View) -> bool:
    """Register a permanent view at start-up (``cog_load``), so old messages keep working.  Never raises."""
    try:
        bot.add_view(view)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the buttons of old messages stay dead, nothing else
        log.exception("Could not register the permanent view %s.", type(view).__name__)
        return False


@dataclass(frozen=True)
class Choice:
    """One button of a :class:`ClickView`."""

    key: str
    label: str | None = None
    emoji: Any = None
    style: discord.ButtonStyle = discord.ButtonStyle.secondary
    row: int | None = None
    disabled: bool = False


@dataclass
class Click:
    """One accepted click: which button, who, and the interaction (already acknowledged)."""

    key: str
    member: Any
    interaction: Any


class ClickView(GameView):
    """Buttons whose clicks are queued for the flow that posted them.

    ``only``          members (or ids) who may click; everybody else gets a refusal (:func:`reply`) -
                      ``not_yours`` (with ``{player_id}``) instead of the usual text when given - and then,
                      while a typed round runs on the channel (``challenge.fight_on``), as a private answer
                      only the clicker sees: a public notice would be swallowed and the click would look
                      dead (owner's report 2026-12-08: the scribe's quiz).  Without it such a refusal stays
                      silent during a round (the Żniwiarz);
    ``allow``         ``async (interaction, key) -> str | None``: None accepts the click, a text
                      refuses it with that text (:func:`reply`), :data:`DROP` when the callback has
                      answered the click itself;
    ``players_only``  refuse members who may not write on the channel (dead hunters);
    ``auto_ack``      acknowledge accepted clicks at once (default).  Switch off when the flow
                      answers each click itself within 3 seconds (a pop-up window, an
                      ``interaction.response.edit_message``).

    Use it as ``async with`` (or call :meth:`close`): the buttons are taken off
    the message when the flow is over, whatever happens.
    """

    def __init__(self, choices: Sequence[Choice], *, only: Iterable[Any] | None = None,
                 allow: Callable[[Any, str], Awaitable[str | None]] | None = None,
                 players_only: bool = True, auto_ack: bool = True, not_yours: str | None = None) -> None:
        super().__init__(timeout=None)
        self.clicks: asyncio.Queue[Click] = asyncio.Queue()
        self.message: Any = None
        self.closed = False
        self._only: set[int] | None = None if only is None else {int(getattr(m, "id", m)) for m in only}
        self._allow = allow
        self._players_only = players_only
        self._auto_ack = auto_ack
        self._not_yours = not_yours
        self._buttons: dict[str, discord.ui.Button] = {}
        #: Keys of buttons the flow switched off (see :meth:`relabel`).
        self._switched_off: set[str] = set()
        for choice in choices:
            self.add_choice(choice)

    # -- buttons ------------------------------------------------------------------

    def add_choice(self, choice: Choice) -> discord.ui.Button:
        button: discord.ui.Button = discord.ui.Button(
            style=choice.style, label=choice.label, emoji=choice.emoji, row=choice.row,
            disabled=choice.disabled, custom_id=f"{FLOW_PREFIX}{choice.key}")
        button.callback = functools.partial(self._clicked, choice.key)  # type: ignore[method-assign]
        self._buttons[choice.key] = button
        self.add_item(button)
        return button

    def replace_choices(self, choices: Sequence[Choice]) -> None:
        """Put these buttons in place of all the others; call :meth:`refresh` (or edit with ``view=``) to show them.

        For a flow whose buttons change from step to step on ONE message (a
        story card by card).  discord.py keeps dispatching a key the message
        had before; such a click reaches the queue with that key - the flow
        ignores keys it does not offer now.
        """
        self.clear_items()
        self._buttons.clear()
        self._switched_off.clear()
        for choice in choices:
            self.add_choice(choice)

    def button(self, key: str) -> discord.ui.Button:
        return self._buttons[key]

    def relabel(self, key: str, label: str | None = None, *, disabled: bool | None = None,
                style: discord.ButtonStyle | None = None) -> None:
        """Change a button; call :meth:`refresh` (or edit the message with ``view=``) to show it.

        A button switched off with ``disabled=True`` stops counting at once:
        the player's screen shows it as clickable until the edit arrives, and a
        second quick click must not reach the flow (a memory rune pressed twice).
        """
        button = self._buttons[key]
        if label is not None:
            button.label = label
        if disabled is not None:
            button.disabled = disabled
            if disabled:
                self._switched_off.add(key)
            else:
                self._switched_off.discard(key)
        if style is not None:
            button.style = style

    def allow_only(self, members: Iterable[Any] | None) -> None:
        """Change who may click from now on (None: everybody)."""
        self._only = None if members is None else {int(getattr(m, "id", m)) for m in members}

    async def _clicked(self, key: str, interaction: Any) -> None:
        user = interaction.user
        if self.closed:
            await handle_stale(interaction)
            return
        if getattr(user, "bot", False):
            return
        if key in self._switched_off:
            await ack(interaction)  # pressed again before the edit that switched it off was shown
            return
        if self._only is not None and user.id not in self._only:
            named = (self._not_yours or MSG_NOT_YOURS_NAMED) if len(self._only) == 1 else None
            text = named.format(player_id=next(iter(self._only))) if named is not None else MSG_NOT_YOURS
            private = named is not None and self._not_yours is not None and challenge.fight_on(interaction.channel)
            await reply(interaction, text, ephemeral=True if private else None)
            return
        if self._players_only and not may_play(interaction.channel, user):
            await reply(interaction, MSG_CANNOT_PLAY)
            return
        if self._allow is not None:
            reason = await self._allow(interaction, key)
            if reason is not None:
                if reason != DROP:
                    await reply(interaction, reason)
                elif not interaction.response.is_done():
                    await ack(interaction)
                return
        if self.closed:  # the flow ended while ``allow`` was asking the database
            await handle_stale(interaction)
            return
        if self._auto_ack:
            await ack(interaction)
            if self.closed:  # the flow ended during the acknowledgement: nobody would read the click
                await reply(interaction, MSG_STALE)
                return
        self.clicks.put_nowait(Click(key, user, interaction))

    # -- the flow's side ----------------------------------------------------------

    async def send(self, destination: Any, content: str | None = None, **kwargs: Any) -> Any:
        """Post the message that carries the buttons (like :func:`altermmo.core.io.send`)."""
        with _posting_to(destination):
            self.message = await io.send(destination, content, view=self, **kwargs)
            if not self.closed:
                _go_live(self.message, self)
        return self.message

    def attach(self, message: Any) -> None:
        """Tell the view which message carries it when it was not sent with :meth:`send`."""
        self.message = message
        if not self.closed:
            _go_live(message, self)

    async def refresh(self, **kwargs: Any) -> bool:
        """Show changed buttons (``content=`` / ``embed=`` may be changed too).  Never raises."""
        if self.message is None or self.closed:
            return False
        try:
            await self.message.edit(view=self, **kwargs)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - cosmetic; usually the message was purged
            return False

    async def next(self, timeout: float | None) -> Click | None:
        """The next accepted click; None after ``timeout`` seconds (None: wait for ever).

        Clicks on a button the flow has switched off meanwhile (:meth:`relabel`)
        are skipped: they were made before the player could see the change.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            try:
                if remaining is not None and remaining <= 0:
                    click = self.clicks.get_nowait()
                else:
                    click = await asyncio.wait_for(self.clicks.get(), remaining)
            except (asyncio.QueueEmpty, asyncio.TimeoutError):
                return None
            if click.key not in self._switched_off:
                return click

    def pending(self) -> list[Click]:
        """Every accepted click not read yet (does not wait)."""
        clicks: list[Click] = []
        while not self.clicks.empty():
            clicks.append(self.clicks.get_nowait())
        return clicks

    async def close(self, *, keep_buttons: bool = False, keep_message: bool = False, **kwargs: Any) -> None:
        """Stop listening and take the buttons off the message (idempotent, never raises).

        ``keep_buttons=True`` leaves them visible but disabled; ``content=`` /
        ``embed=`` change the message in the same edit.  ``keep_message=True``
        does not touch the message at all: the flow has shown its last state
        itself (e.g. through the click's own ``edit_message``).
        """
        if self.closed:
            return
        self.closed = True
        self.stop()
        if self.message is None:
            return
        _go_dead(self.message.id)
        if keep_message:
            return
        if keep_buttons:
            for button in self._buttons.values():
                button.disabled = True
            try:
                await self.message.edit(view=self, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass
        else:
            await retire(self.message, **kwargs)

    async def __aenter__(self) -> "ClickView":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


def is_live(message_id: int | None) -> bool:
    """True while a flow listens to the buttons under this message."""
    return message_id in _live


def _go_live(message: Any, view: Any) -> None:
    """``view`` listens under ``message`` from now on (clicks that waited for it are woken, oldest first)."""
    _live.add(message.id)
    _live_views[message.id] = view
    for waiter in _waiting.pop(message.id, ()):
        if not waiter.done():
            waiter.set_result(None)


def _go_dead(message_id: int) -> None:
    """Nobody listens under this message any more."""
    if message_id in _live:
        _was_live.append(message_id)
    _live.discard(message_id)
    _live_views.pop(message_id, None)


@contextlib.contextmanager
def _posting_to(destination: Any) -> Any:
    """A message with flow buttons is being posted to ``destination`` (see :func:`late_click`)."""
    channel_id = getattr(destination, "id", None)
    if channel_id is not None:
        _posting[channel_id] += 1
    try:
        yield
    finally:
        if channel_id is not None:
            _posting[channel_id] -= 1
            if _posting[channel_id] <= 0:
                del _posting[channel_id]


def _fresh(interaction: Any, message: Any) -> bool:
    """True when the click came within :data:`FRESH_MESSAGE` seconds of the message (Discord's stamps)."""
    posted = getattr(message, "created_at", None)
    clicked = getattr(interaction, "created_at", None) or datetime.now(timezone.utc)
    try:
        return posted is not None and (clicked - posted).total_seconds() < FRESH_MESSAGE
    except (TypeError, AttributeError):  # (a naive and an aware stamp: not worth guessing)
        return False


def _click_age(interaction: Any) -> float:
    """Seconds since the click by Discord's stamp (0 when unknown).  The bot's clock may be off by a second."""
    clicked = getattr(interaction, "created_at", None)
    try:
        return 0.0 if clicked is None else (datetime.now(timezone.utc) - clicked).total_seconds()
    except (TypeError, AttributeError):
        return 0.0


async def late_click(interaction: Any) -> bool:
    """A click on flow buttons of a message that is not live: True when its flow got it after all.  Never raises.

    discord.py starts listening under a new message only once Discord has
    answered the bot's send - usually half a second, sometimes several seconds
    after the players already see the message and its buttons.  A quick
    player's click in that gap reaches no view, and the "stale button" listener
    (``altermmo/cogs/ui.py``) used to answer it as stale: it said "this button no
    longer works" and took the buttons off the message while its flow went on
    (owner's report 2026-11-30: the sage's "Pomóż Sanczo" vanished six seconds
    after the event began, its countdown still running; six such clicks since
    2026-11-20 - the sage, an invasion, a hunt, the pet's "are you sure?").

    Now a click on a message that was never live waits until it is - at most
    :data:`LATE_WAIT` while a message with buttons is being posted on that
    channel, :data:`FRESH_WAIT` for a message posted a moment ago otherwise -
    and is handed to its view the way discord.py hands a click over; waiting
    clicks are handed over in the order they came.  A click still waiting
    after :data:`LATE_ACK_AFTER` (or :data:`LATE_ACK_CLICK_AGE` after it was
    made) is acknowledged first, once.  False: nothing to wait for, the message
    never became live, or its flow ended before the click was handed over -
    the click is stale.
    """
    try:
        message = getattr(interaction, "message", None)
        if message is None or message.id in _was_live:
            return False  # (its flow is over: stale at once, as always)
        channel = getattr(interaction, "channel", None) or getattr(message, "channel", None)
        channel_id = getattr(channel, "id", None)
        if not _posting.get(channel_id) and not _fresh(interaction, message):
            return False
        started = time.monotonic()
        acknowledged = False
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        _waiting.setdefault(message.id, []).append(waiter)
        try:
            while not is_live(message.id):
                waited = time.monotonic() - started
                if message.id in _was_live:
                    return False  # it went live and its flow is already over
                if waited >= LATE_WAIT or (waited >= FRESH_WAIT and not _posting.get(channel_id)):
                    log.info("Click %s on message %s: the message never became live (waited %.2f s).",
                             getattr(interaction, "id", "?"), message.id, waited)
                    return False
                if not acknowledged and (waited >= LATE_ACK_AFTER or _click_age(interaction) >= LATE_ACK_CLICK_AGE):
                    acknowledged = True  # (once: a failed acknowledgement is not retried)
                    await ack(interaction)
                    continue
                await asyncio.wait({waiter}, timeout=LATE_POLL)
        finally:
            waiters = _waiting.get(message.id)
            if waiters is not None and waiter in waiters:
                waiters.remove(waiter)
                if not waiters:
                    del _waiting[message.id]
        await asyncio.sleep(0)  # a dispatch discord.py made at the same moment starts first
        if getattr(interaction, "id", None) in _dispatched:
            return True  # discord.py handed it over itself after all
        view = _live_views.get(message.id)
        if view is None or view.is_finished():
            return False  # its flow ended meanwhile: stale, like any click after the end
        custom_id = str((getattr(interaction, "data", None) or {}).get("custom_id", ""))
        item = next((child for child in view.children if getattr(child, "custom_id", None) == custom_id), None)
        if item is None:
            await ack(interaction)  # live, but not with this button any more: nothing to count
            return True
        log.info("Click %s (%s) by %s came before message %s was live; handed to its view after %.2f s.",
                 getattr(interaction, "id", "?"), custom_id, getattr(interaction.user, "id", "?"), message.id,
                 time.monotonic() - started)
        await view._scheduled_task(item, interaction)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the caller answers it as stale, as it always did
        log.exception("A click that came before its message was live could not be handed over.")
        return False


class PanelView(GameView):
    """Buttons that live for a while with no coroutine waiting for them.

    For a player's own panel (``!towarzysz`` with its action buttons): subclass
    it, add the buttons with ``@discord.ui.button(custom_id=ui.FLOW_PREFIX +
    "...")`` and post it with :meth:`send`.  After ``timeout`` seconds without
    a click - or when a handler calls :meth:`finish` - the buttons are taken
    off the message.  Give the items ``custom_id``\\ s that start with
    :data:`FLOW_PREFIX`: a click after a restart is then answered as stale.

    ``owner``  the only member who may click (None: everybody).
    """

    def __init__(self, *, owner: Any = None, timeout: float = 180.0) -> None:
        super().__init__(timeout=timeout)
        self.owner_id: int | None = None if owner is None else int(getattr(owner, "id", owner))
        self.message: Any = None

    async def interaction_check(self, interaction: Any, /) -> bool:
        if self.owner_id is None or interaction.user.id == self.owner_id:
            return True
        await reply(interaction, MSG_NOT_YOURS_NAMED.format(player_id=self.owner_id))
        return False

    async def send(self, destination: Any, content: str | None = None, **kwargs: Any) -> Any:
        """Post the panel (like :func:`altermmo.core.io.send`)."""
        with _posting_to(destination):
            self.message = await io.send(destination, content, view=self, **kwargs)
            if not self.is_finished():
                _go_live(self.message, self)
        return self.message

    async def finish(self, **kwargs: Any) -> None:
        """Take the buttons off now (``content=`` / ``embed=`` may be changed too).  Never raises."""
        self.stop()
        if self.message is not None:
            _go_dead(self.message.id)
            await retire(self.message, **kwargs)

    async def on_timeout(self) -> None:
        await self.finish()


async def handle_stale(interaction: Any) -> None:
    """Answer a click on a flow button nobody listens to any more and take the buttons away.

    Safe to call twice for one click (the view and the listener of
    ``altermmo/cogs/ui.py`` may both notice it): only the first call answers.
    """
    interaction_id = getattr(interaction, "id", None)
    if interaction_id is not None:
        if interaction_id in _stale_answered:
            return
        _stale_answered.append(interaction_id)
    message = getattr(interaction, "message", None)
    if message is not None and is_live(message.id):
        # A flow listens under it after all: its buttons must stay (owner's report 2026-11-30).
        await ack(interaction)
        return
    if not interaction.response.is_done():
        try:
            await interaction.response.edit_message(view=None)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - e.g. the message was purged meanwhile
            log.debug("Could not remove stale buttons.", exc_info=True)
            await retire(message)
    else:  # (acknowledged while :func:`late_click` waited)
        await retire(message)
    await reply(interaction, MSG_STALE)


# -- "are you sure?" ---------------------------------------------------------------------

@dataclass
class Confirmation:
    """Result of :func:`confirm`; truthy when the member confirmed."""

    confirmed: bool
    #: False when the member answered "no", True when they did not answer at all.
    timed_out: bool = False
    #: The question (its buttons are already gone).
    message: Any = None
    #: Set when the answer was a click (acknowledged; ``reply`` works on it).
    interaction: Any = None
    #: Set when the answer was typed.
    typed: Any = None
    #: The key of the button that answered ("yes", "no" or the ``extra`` one); "" when typed or not answered.
    choice: str = ""

    def __bool__(self) -> bool:
        return self.confirmed


async def confirm(bot: Any, channel: Any, member: Any, content: str | None = None, *,
                  timeout: float, yes_label: str = "Potwierdzam", no_label: str = "Anuluj",
                  typed: str | None = "!potwierdzam", extra: Choice | None = None,
                  **send_kwargs: Any) -> Confirmation:
    """Ask ``member`` a yes/no question with two buttons only they can use.

    The old way - typing ``!potwierdzam`` - keeps working (``typed``; None
    switches it off).  The bot listens before it asks, so a quick answer is
    never lost.  Sending the question may raise, like :func:`io.send`.

    ``extra``: a second "yes" button between the two (e.g. a sacrifice without
    the album, ``pets.NO_ALBUM``); its click confirms too and the answer's
    ``choice`` is its key.  A typed answer is the plain "yes".
    """
    choices = [Choice("yes", yes_label, emoji="✅", style=discord.ButtonStyle.success),
               *([extra] if extra is not None else []),
               Choice("no", no_label, emoji="✖️", style=discord.ButtonStyle.secondary)]
    waiter: asyncio.Future | None = None
    if typed is not None:
        wanted = typed.strip().lower()
        if command_word(wanted) is not None:  # a command word: "!potwierdzam", also with the old "$"
            def check(message: Any) -> bool:
                return says_command(message.content, wanted)
        else:
            def check(message: Any) -> bool:
                return str(message.content).strip().lower() == wanted
        waiter = asyncio.ensure_future(io.wait_for_message(
            bot, channel, authors=[member], check=check, timeout=None))
        await asyncio.sleep(0)  # let the listener register itself
    view = ClickView(choices, only=[member], players_only=False)
    clicker: asyncio.Future | None = None
    try:
        message = await view.send(channel, content, **send_kwargs)
        clicker = asyncio.ensure_future(view.next(timeout))
        done, _ = await asyncio.wait({clicker} | ({waiter} if waiter is not None else set()),
                                     return_when=asyncio.FIRST_COMPLETED)
        if clicker in done:
            click = clicker.result()
            if click is None:
                return Confirmation(False, timed_out=True, message=message)
            confirmed = click.key == "yes" or (extra is not None and click.key == extra.key)
            return Confirmation(confirmed, message=message, interaction=click.interaction, choice=click.key)
        return Confirmation(True, message=message, typed=waiter.result())  # type: ignore[union-attr]
    finally:
        for task in (clicker, waiter):
            if task is not None and not task.done():
                task.cancel()
        await view.close()


# -- choosing from a list ----------------------------------------------------------------

@dataclass(frozen=True)
class Option:
    """One entry of a :func:`pick` menu (Discord allows 25 of them)."""

    value: str
    label: str
    description: str | None = None
    emoji: Any = None
    default: bool = False


@dataclass
class Pick:
    """Result of :func:`pick`; ``value`` is None when nothing was chosen."""

    value: str | None
    timed_out: bool = False
    message: Any = None
    #: The interaction of the choice (acknowledged; ``reply`` works on it).
    interaction: Any = None

    def __bool__(self) -> bool:
        return self.value is not None


class PickView(GameView):
    """A select menu (and an optional "cancel" button) answered by one member."""

    def __init__(self, options: Sequence[Option], *, only: Any = None, placeholder: str | None = None,
                 cancel_label: str | None = "Anuluj") -> None:
        super().__init__(timeout=None)
        self.result: asyncio.Future[tuple[str | None, Any]] = asyncio.get_running_loop().create_future()
        self._only = None if only is None else int(getattr(only, "id", only))
        self.select: discord.ui.Select = discord.ui.Select(
            custom_id=f"{FLOW_PREFIX}pick", placeholder=placeholder, min_values=1, max_values=1,
            options=[discord.SelectOption(label=option.label[:100], value=option.value,
                                          description=(option.description or None) and option.description[:100],
                                          emoji=option.emoji, default=option.default)
                     for option in options[:25]])
        self.select.callback = self._chosen  # type: ignore[method-assign]
        self.add_item(self.select)
        if cancel_label is not None:
            cancel: discord.ui.Button = discord.ui.Button(style=discord.ButtonStyle.secondary,
                                                          label=cancel_label, custom_id=f"{FLOW_PREFIX}pick-cancel")
            cancel.callback = self._cancelled  # type: ignore[method-assign]
            self.add_item(cancel)

    async def _mine(self, interaction: Any) -> bool:
        if self._only is None or interaction.user.id == self._only:
            return True
        await reply(interaction, MSG_NOT_YOURS_NAMED.format(player_id=self._only))
        return False

    async def _chosen(self, interaction: Any) -> None:
        if not await self._mine(interaction):
            return
        await ack(interaction)
        if not self.result.done():
            self.result.set_result((self.select.values[0], interaction))

    async def _cancelled(self, interaction: Any) -> None:
        if not await self._mine(interaction):
            return
        await ack(interaction)
        if not self.result.done():
            self.result.set_result((None, interaction))


async def pick(channel: Any, member: Any, content: str | None = None, *, options: Sequence[Option],
               timeout: float, placeholder: str | None = None, cancel_label: str | None = "Anuluj",
               **send_kwargs: Any) -> Pick:
    """Post a select menu only ``member`` can use and wait for their choice.

    The menu is taken off the message afterwards.  Sending may raise, like :func:`io.send`.
    """
    view = PickView(options, only=member, placeholder=placeholder, cancel_label=cancel_label)
    message = None
    try:
        with _posting_to(channel):
            message = await io.send(channel, content, view=view, **send_kwargs)
            _go_live(message, view)
        try:
            value, interaction = await asyncio.wait_for(asyncio.shield(view.result), timeout)
        except asyncio.TimeoutError:
            return Pick(None, timed_out=True, message=message)
        return Pick(value, message=message, interaction=interaction)
    finally:
        view.stop()
        if not view.result.done():
            view.result.cancel()
        if message is not None:
            _go_dead(message.id)
            await retire(message)


# -- a pop-up window with one text field -------------------------------------------------

class TextModal(discord.ui.Modal):
    """A pop-up window with one text field; see :func:`ask_text`."""

    def __init__(self, title: str, label: str, *, default: str | None = None, placeholder: str | None = None,
                 min_length: int = 1, max_length: int = 32, timeout: float = 300.0) -> None:
        super().__init__(title=title[:45], timeout=timeout)
        self.field: discord.ui.TextInput = discord.ui.TextInput(
            label=label[:45], default=default, placeholder=placeholder, required=True,
            min_length=min_length, max_length=max_length)
        self.add_item(self.field)
        #: What the member typed (stripped); None until the window is submitted.
        self.value: str | None = None
        #: The interaction of the submission - the caller must answer it within 3 seconds.
        self.interaction: Any = None

    async def on_submit(self, interaction: Any) -> None:
        self.value = str(self.field.value).strip()
        self.interaction = interaction

    async def on_error(self, interaction: Any, error: Exception, /) -> None:
        log.error("Pop-up window failed (user %s).", getattr(interaction.user, "id", "?"), exc_info=error)
        await reply(interaction, MSG_FAILED)


async def ask_text(interaction: Any, title: str, label: str, **kwargs: Any) -> TextModal | None:
    """Open a pop-up window as the answer to ``interaction`` (which must not be acknowledged yet).

    Returns the submitted window - read ``.value`` and answer ``.interaction``
    (``ui.reply`` / ``ui.ack``) at once - or None when the member closed it,
    let it time out or it could not be opened.
    """
    modal = TextModal(title, label, **kwargs)
    try:
        await interaction.response.send_modal(modal)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("Could not open a pop-up window (%s: %s).", type(exc).__name__, exc)
        return None
    timed_out = await modal.wait()
    if timed_out or modal.value is None or modal.interaction is None:
        return None
    return modal
