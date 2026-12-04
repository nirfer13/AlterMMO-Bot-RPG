"""The trait that asks for attention (owner, 2026-12-04): Atencjusz.  (Gaduła lives in :mod:`.edges`.)

Atencjusz - the owner's words of 2026-12-04: "Ile czasu na kliknięcie atencjusza na pobaw się? Niech będzie
15 minut. Jeśli portret zniknął, to bez kary."

* At most ``atencjusz.per_day`` (1) a game day (the daily reset, 02:30 Warsaw: :func:`core.use_daily`) the
  portrait of a present active Atencjusz - its card, drawn as ``!towarzysz`` draws it - pops up on the boss
  channel with its owner mentioned and a "Pobaw się" button only he may click (:class:`PlayButton`: a
  discord.py dynamic item, the player is in its ``custom_id`` - it works after a restart, nothing per message
  is kept in memory).
* ``click_minutes`` (15) to click (the portrait says until when: the hour and the relative time).  Played: a
  "next fight note" ``played_slow`` (+10, :func:`core.add_note`) and a happy line (the portrait's text is
  edited, its button taken off).  The time is up with the portrait still on the channel: a note
  ``ignored_slow`` (-10) and a sulky line, the same way.  Both notes are PET-BOUND (``pet_id``: they work only
  in a fight with this very pet at his side - else they wait).  The portrait removed by something else before
  that (an event or the boss cleared the channel, the start-up tidying, a moderator): nothing at all - no
  penalty (the owner's rule) - and the day's portrait is given back (:func:`core.unuse_daily`).
* It is the trait of the present active pet (the owner: "Cecha działa tylko u towarzysza przy graczu"): only
  such a pet asks (:func:`core.present_pets` - at his side, hatched, not on a mission, not injured, not
  asleep), and when it is no longer at his side when the card is settled (stabled, sent on a mission,
  injured, sacrificed...) the play is lost both ways: no bonus, no penalty (:data:`MSG_GONE`).

When it may come (the owner: nothing ever posted into a running typed fight or event):

* only while the boss channel is FREE (:func:`may_post`): nobody holds the busy flag, no event at all (a
  passive one - a chest, the merchant, the mine - included), no boss from the "wind" on and the boss cycle
  not about to take the channel, no typed fight (``challenge.fight_on``), the start-up tidying done, and the
  next clearing of the channel (the events cog's ``closing_slot``: its next slot, the boss's quiet hour, the
  tournament - as the mine asks it) not sooner than the portrait's ``click_minutes`` plus
  :data:`CLEAR_GRACE` (a portrait wiped by the next event would only use up the day's).  The post itself
  holds the busy flag for the moment of the send (``state.hold_busy``), so nothing can start under it; the
  card is drawn before that (a Holo card can take seconds).
* only for a player who played lately (``active_minutes``, 30: a game command or a game button on the boss
  channel, ``pace.activity``) - my decision of 2026-12-04, not the owner's: a portrait for somebody who is
  not there (at night) would only be a hidden -10.  0 = everybody the pace tracker knows.
* at a random moment: at every look of the watcher (:data:`WATCH_STEP`, 30 s) each such player draws his
  chance ``WATCH_STEP / (mean_minutes * 60)`` with the traits' own dice (``mean_minutes`` 45: on average
  after 45 minutes of his play with the channel free); one portrait per look.

The pending portraits are kept in ``runtime.json`` (:data:`_PENDING_KEY`), so a restart forgets nothing: the
button keeps working and the watcher settles them when their time is up.  A portrait whose time ran out while
the bot was down is settled without a penalty (:data:`MSG_SLEPT`) - he could not click; a click on it after
the restart is answered the same way (:func:`_ran_out_offline`, one rule for both).  The card's text is
edited only when no typed fight is on (the watcher waits for its end; a click is answered by Discord's own
interaction answer, not by a new message).

``!SpawnAtencja @gracz`` (administrators, ``cogs/pets.py``) posts the portrait at once (:func:`summon` with
``force``: no chance, no activity, not counted as the day's) - for the owner's screenshots.

Import ``pets`` lazily (pets imports this package).  Draw with ``core.RNG``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from ...core import challenge, clock, io, ui
from ...core.state import Busy
from . import core

if TYPE_CHECKING:  # pragma: no cover
    from ...bot import AlterBot

log = logging.getLogger(__name__)

TRAIT_ID = "atencjusz"
#: The name of its once-a-day counter (:func:`core.use_daily`) and the source of its notes (:func:`core.add_note`).
DAILY_NAME = TRAIT_ID
NOTE_SOURCE = TRAIT_ID

#: The supervised watcher (started by ``cogs/pets.py``): its name, its first look after a start (the
#: start-up tidying comes first) and the pause between looks.
WATCH_NAME = "trait-attention"
WATCH_FIRST = 60.0
WATCH_STEP = 30.0
#: The busy holder while the portrait is being sent.
BUSY_OWNER = "trait:atencjusz"
#: A click this many seconds after the time is up still counts as in time (Discord's and the bot's clocks).
LATE_GRACE = 5.0
#: A portrait that cannot be looked at (Discord did not answer) is tried this many times, then dropped (no penalty).
SETTLE_TRIES = 3
#: Seconds of room a portrait needs beyond its ``click_minutes`` before the channel's next clearing (:func:`may_post`).
CLEAR_GRACE = 60.0

#: ``runtime.json``: ``{"<player id>": {"message", "channel", "pet", "name", "until", "posted", "tries", "counted"}}``
#: (``counted``: it is the day's portrait - not one of ``!SpawnAtencja``).
_PENDING_KEY = "trait_attention"

# -- what the players read --------------------------------------------------------------------------

PLAY_LABEL = "Pobaw się"
PLAY_EMOJI = "🎈"
PLAY_ID = ui.PREFIX + "trait:play:{player_id}"
#: The portrait's text (``when_t``: Discord's hour of the end, ``when_r``: the same as a relative time).
MSG_CARD = ("🎈 <@{player_id}>, **{name}** domaga się uwagi! Kliknij **Pobaw się** do {when_t} ({when_r}), "
            "zanim się obrazi.")
CARD_TITLE = "🎈 {name} chce się bawić!"
#: One of these under the portrait (drawn with the traits' dice).
CARD_LINES: tuple[str, ...] = (
    "*{name} przynosi patyk, kładzie go u Twoich stóp i wpatruje się w Ciebie bez mrugnięcia.*",
    "*{name} ciągnie Cię za rękaw. Mocniej. Jeszcze mocniej.*",
    "*{name} przewraca się na plecy i udaje, że bez zabawy nie wytrzyma ani minuty dłużej.*",
    "*{name} usiadł dokładnie na Twojej mapie. Przypadek? Nie sądzę.*",
    "*{name} wzdycha głośno. Raz. Drugi. Trzeci. Aż ktoś wreszcie zauważy.*",
    "*{name} stuka Cię łapką w ramię, a potem udaje, że to wcale nie on.*",
)
CARD_FOOTER = "Atencjusz • pobawisz się: {played} spowolnienia w następnej walce • zignorujesz: {ignored}"
#: The portrait after a click in time.
MSG_PLAYED = ("🥰 Zabawa udana! **{name}** aż promienieje - <@{player_id}> ma **{delta} spowolnienia** w "
              "następnej walce.")
#: The portrait after the time ran out (still on the channel).
MSG_IGNORED = ("😤 Nikt się nie pobawił z towarzyszem **{name}**... Obrażony towarzysz gracza <@{player_id}> da **{delta} "
               "spowolnienia** w następnej walce.")
#: The pet is no longer at the player's side when the portrait is settled: no bonus, no penalty.
MSG_GONE = "🎈 **{name}** nie ma już przy <@{player_id}> - zabawa przepadła, tym razem bez kary."
#: The time ran out while the bot was down: no penalty.
MSG_SLEPT = "💤 **{name}** zasnął, czekając na zabawę - tym razem bez kary."
#: The pre-fight line's words of the two notes (``core.MSG_NOTES_FELT``).
LABEL_PLAYED = "zabawa z towarzyszem"
LABEL_IGNORED = "obrażony towarzysz"

#: :func:`summon`'s answers.
POSTED, PENDING, USED, NO_PET, NOT_FREE, FAILED = "posted", "pending", "used", "no_pet", "not_free", "failed"


def _signed(value: float) -> str:
    return ("+" if value > 0 else "") + core.polish_number(value) + "%"


def _numbers(cfg: dict[str, Any] | None = None) -> dict[str, float]:
    cfg = core.config() if cfg is None else cfg
    return {key: core.number(TRAIT_ID, key, cfg=cfg)
            for key in ("per_day", "click_minutes", "played_slow", "ignored_slow", "active_minutes", "mean_minutes")}


# -- the pending portraits ----------------------------------------------------------------------------

def _pending(bot: "AlterBot") -> dict[str, dict[str, Any]]:
    """The portraits waiting for a click (``{player id: entry}``).  Never raises."""
    try:
        value = bot.store.runtime_get(_PENDING_KEY) or {}
    except Exception:  # noqa: BLE001
        log.exception("Atencjusz: the pending portraits could not be read.")
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(player): dict(entry) for player, entry in value.items() if isinstance(entry, dict)}


def pending_of(bot: "AlterBot", player: Any) -> dict[str, Any] | None:
    """The player's portrait waiting for a click, or None."""
    return _pending(bot).get(str(core._pid(player)))


def _save(bot: "AlterBot", pending: dict[str, dict[str, Any]]) -> None:
    bot.store.runtime_set(_PENDING_KEY, pending)


def _claim(bot: "AlterBot", player_id: int, message_id: Any = None) -> dict[str, Any] | None:
    """Take the player's pending portrait away (the click and the watcher race for it: one wins).

    ``message_id``: only that portrait (a click on an older one takes nothing).  Synchronous - nothing is
    awaited between the look and the change.  Never raises.
    """
    try:
        pending = _pending(bot)
        entry = pending.get(str(player_id))
        if entry is None:
            return None
        if message_id is not None and int(entry.get("message", 0) or 0) != int(message_id):
            return None
        pending.pop(str(player_id))
        _save(bot, pending)
        return entry
    except Exception:  # noqa: BLE001
        log.exception("Atencjusz: the portrait of %s could not be taken.", player_id)
        return None


def _put_back(bot: "AlterBot", player_id: int, entry: dict[str, Any]) -> None:
    try:
        pending = _pending(bot)
        pending.setdefault(str(player_id), entry)
        _save(bot, pending)
    except Exception:  # noqa: BLE001
        log.exception("Atencjusz: the portrait of %s could not be put back.", player_id)


# -- when it may come ---------------------------------------------------------------------------------

def _room_before_clearing(bot: "AlterBot", seconds: float) -> bool:
    """False when the channel's next clearing (the events cog's ``closing_slot``, as the mine asks it) comes
    sooner than ``seconds`` from now; True without a cog or a known moment."""
    try:
        cog = bot.get_cog("Events")
    except Exception:  # noqa: BLE001 - no cog: nobody clears the channel on a schedule
        return True
    slot = cog.closing_slot() if cog is not None and hasattr(cog, "closing_slot") else None
    if slot is None:
        return True
    return (slot - clock.utcnow()).total_seconds() >= seconds


def may_post(bot: "AlterBot", cfg: dict[str, Any] | None = None) -> bool:
    """True while the portrait may be posted on the boss channel (see the module's docstring).  Never raises.

    Free for an activity (``state.free_for_activity``: no busy holder, no event at all, no boss from the
    "wind" on), no typed fight, the start-up tidying done, the boss cycle not taking the channel and the
    next clearing of the channel at least ``click_minutes`` + :data:`CLEAR_GRACE` away.
    """
    try:
        channel = bot.boss_channel
    except Exception:  # noqa: BLE001 - not connected yet
        return False
    try:
        if not bot.state.free_for_activity or challenge.fight_on(channel):
            return False
        cycle = getattr(bot, "boss_cycle", None)
        if cycle is not None and (not bool(getattr(cycle, "tidied", True)) or cycle.wants_the_channel()):
            return False
        return _room_before_clearing(bot, max(1.0, _numbers(cfg)["click_minutes"]) * 60 + CLEAR_GRACE)
    except Exception:  # noqa: BLE001 - when in doubt, not now
        log.exception("Atencjusz: could not tell whether the channel is free.")
        return False


def _recently_active(bot: "AlterBot", minutes: float) -> list[int]:
    """The players who used a game command or button on the boss channel in the last ``minutes`` (0: all known)."""
    from .. import pace  # (lazily)

    seen = dict(pace.activity(bot).seen)
    if minutes <= 0:
        return sorted(seen)
    since = clock.utcnow() - timedelta(minutes=minutes)
    return sorted(player_id for player_id, when in seen.items() if when > since)


def chance_per_look(cfg: dict[str, Any] | None = None) -> float:
    """The chance of one player at one look: ``WATCH_STEP / (mean_minutes * 60)`` (1 for a mean of one look or less)."""
    mean = _numbers(cfg)["mean_minutes"] * 60
    return 1.0 if mean <= WATCH_STEP else WATCH_STEP / mean


# -- the portrait ---------------------------------------------------------------------------------------

def play_view(player_id: Any) -> discord.ui.View:
    """The "Pobaw się" button of ``player_id`` (a member or an id)."""
    view = discord.ui.View(timeout=None)
    view.add_item(PlayButton(core._pid(player_id)))
    return view


async def summon(bot: "AlterBot", player: Any, *, force: bool = False) -> str:
    """Post the portrait of the player's Atencjusz now; one of :data:`POSTED` ... :data:`FAILED`.  Never raises.

    :data:`PENDING`: one is waiting already; :data:`USED`: today's are used up (not with ``force``);
    :data:`NO_PET`: no present active Atencjusz; :data:`NOT_FREE`: the channel is not free (:func:`may_post`);
    :data:`FAILED`: Discord or the database failed (logged).  ``force`` (``!SpawnAtencja``): not counted as
    the day's portrait.
    """
    from .. import pets  # (lazily: pets imports this package)

    player_id = core._pid(player)
    try:
        if pending_of(bot, player_id) is not None:
            return PENDING
        cfg = core.config()
        numbers = _numbers(cfg)
        per_day = int(numbers["per_day"])
        if not force and core.daily_count(bot, DAILY_NAME, player_id) >= per_day:
            return USED
        pet_id, stored = (await core.present_pets(bot, [player_id])).get(player_id, (0, ""))
        if stored != TRAIT_ID:
            return NO_PET
        pet = await pets._pet(bot.db, pet_id)
        if pet is None:
            return NO_PET
        if not may_post(bot, cfg):
            return NOT_FREE
        name = pets._called(pet)
        channel = bot.boss_channel
        image: Path | None = None
        try:
            image = await pets.card_of(bot, getattr(channel, "guild", None), player_id, pet)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the portrait goes without its picture
            log.warning("Atencjusz: the card of pet %s could not be drawn (%s: %s).", pet_id, type(exc).__name__, exc)
        until = time.time() + max(1.0, numbers["click_minutes"]) * 60
        embed = discord.Embed(title=CARD_TITLE.format(name=name), color=discord.Color.from_rgb(255, 140, 190),
                              description=core.RNG.choice(CARD_LINES).format(name=name))
        embed.set_footer(text=CARD_FOOTER.format(played=_signed(numbers["played_slow"]),
                                                 ignored=_signed(numbers["ignored_slow"])))
        files: dict[str, Any] = {}
        if image is not None and Path(image).is_file():
            embed.set_image(url=f"attachment://{Path(image).name}")
            files = {"file_path": image}
        ends = datetime.fromtimestamp(until, timezone.utc)
        content = MSG_CARD.format(player_id=player_id, name=name, when_t=ui.when(ends, "t"),
                                  when_r=ui.when(ends, "R"))
        if not may_post(bot, cfg):  # (again: drawing the card took a moment)
            return NOT_FREE
        try:
            with bot.state.hold_busy(BUSY_OWNER):
                message = await io.send(channel, content, embed=embed, view=play_view(player_id),
                                        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                                 users=[discord.Object(player_id)]),
                                        **files)
        except Busy:
            return NOT_FREE
        pending = _pending(bot)
        pending[str(player_id)] = {"message": int(message.id), "channel": int(channel.id), "pet": int(pet_id),
                                   "name": name, "until": until, "posted": time.time(), "tries": 0,
                                   "counted": not force}
        _save(bot, pending)
        if not force:
            core.use_daily(bot, DAILY_NAME, player_id, max(per_day, 1))
        log.info("Atencjusz: the portrait of pet %s of player %s is posted (until %s%s).", pet_id, player_id,
                 int(until), ", by an administrator" if force else "")
        return POSTED
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a portrait is never worth an error
        log.exception("Atencjusz: the portrait of player %s could not be posted.", player_id)
        return FAILED


# -- settling a portrait -----------------------------------------------------------------------------

async def _outcome(bot: "AlterBot", player_id: int, entry: dict[str, Any], *, played: bool) -> tuple[str, str]:
    """The note of a click in time (``played``) or of the time up - when the pet is still at his side.

    ``(status, line)``: ``played`` / ``ignored`` (noted), ``gone`` (the pet is not at his side: nothing).
    """
    name = str(entry.get("name") or "Towarzysz")
    pet_id, _stored = (await core.present_pets(bot, [player_id])).get(player_id, (0, ""))
    if pet_id != int(entry.get("pet", 0) or 0):
        log.info("Atencjusz: pet %s of player %s is no longer at his side; the play is lost both ways.",
                 entry.get("pet"), player_id)
        return "gone", MSG_GONE.format(name=name, player_id=player_id)
    numbers = _numbers()
    if played:  # (pet-bound notes: they work only in a fight with this very pet at his side)
        core.add_note(bot, player_id, NOTE_SOURCE, numbers["played_slow"], LABEL_PLAYED, pet_id=pet_id)
        log.info("Atencjusz: player %s played with pet %s.", player_id, pet_id)
        return "played", MSG_PLAYED.format(name=name, player_id=player_id, delta=_signed(numbers["played_slow"]))
    core.add_note(bot, player_id, NOTE_SOURCE, numbers["ignored_slow"], LABEL_IGNORED, pet_id=pet_id)
    log.info("Atencjusz: player %s ignored pet %s.", player_id, pet_id)
    return "ignored", MSG_IGNORED.format(name=name, player_id=player_id, delta=_signed(numbers["ignored_slow"]))


async def clicked(interaction: Any, player_id: int) -> str:
    """"Pobaw się" was clicked: the owner plays (or comes too late), anybody else is refused.  Never raises.

    Returns what happened: ``not_yours``, ``over`` (the portrait was settled already: its button is taken
    off), ``played``, ``late`` (after the time: counted as ignored), ``slept`` (the time ran out while the bot
    was down: no penalty, :func:`_ran_out_offline`), ``gone`` (the pet is not at his side).
    """
    try:
        if getattr(interaction.user, "id", None) != player_id:
            await ui.reply(interaction, ui.MSG_NOT_YOURS_NAMED.format(player_id=player_id))
            return "not_yours"
        bot = interaction.client
        message = getattr(interaction, "message", None)
        entry = _claim(bot, player_id, getattr(message, "id", None))
        if entry is None:
            await ui.update(interaction, view=None)
            log.info("Atencjusz: a click of %s on a portrait that is settled already.", player_id)
            return "over"
        late = time.time() > float(entry.get("until", 0) or 0) + LATE_GRACE
        if late and _ran_out_offline(bot, entry):
            status, text = "slept", MSG_SLEPT.format(name=str(entry.get("name") or "Towarzysz"))
            log.info("Atencjusz: a click of %s on a portrait that ran out while the bot was down; no penalty.",
                     player_id)
        else:
            status, text = await _outcome(bot, player_id, entry, played=not late)
        await ui.update(interaction, content=text, view=None, allowed_mentions=discord.AllowedMentions.none())
        return "late" if status == "ignored" else status
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - discord.py would only log it
        log.exception("Atencjusz: the click of %s failed.", player_id)
        await ui.reply(interaction, ui.MSG_FAILED)
        return "failed"


def _ran_out_offline(bot: "AlterBot", entry: dict[str, Any]) -> bool:
    """True when the portrait's time ran out while the bot was down (before this start of the watcher):
    nobody could click it - no penalty, for the watcher (:func:`settle_due`) and a late click alike."""
    started = float(getattr(bot, "_attention_started", 0.0) or 0.0)
    return float(entry.get("until", 0) or 0) < started


async def _expire(bot: "AlterBot", player_id: int, entry: dict[str, Any], *, offline: bool) -> str:
    """The time of a claimed portrait is up: ``removed`` (no penalty; the day's portrait is given back),
    ``slept`` (the bot was down: no penalty), ``ignored`` / ``gone`` (see :func:`_outcome`), ``retry`` (put
    back), ``lost`` (given up: no penalty)."""
    name = str(entry.get("name") or "Towarzysz")
    channel = bot.get_channel(int(entry.get("channel", 0) or 0))
    try:
        if channel is None:
            raise LookupError(f"channel {entry.get('channel')} is not in the cache")
        message = await channel.fetch_message(int(entry.get("message", 0) or 0))
    except asyncio.CancelledError:
        raise
    except discord.NotFound:
        log.info("Atencjusz: the portrait of player %s was removed before its time was up; no penalty.", player_id)
        if entry.get("counted") and core.unuse_daily(bot, DAILY_NAME, player_id):
            log.info("Atencjusz: player %s gets the day's portrait back.", player_id)
        return "removed"
    except Exception as exc:  # noqa: BLE001 - Discord did not answer: later
        entry["tries"] = int(entry.get("tries", 0) or 0) + 1
        if entry["tries"] < SETTLE_TRIES:
            _put_back(bot, player_id, entry)
            return "retry"
        log.warning("Atencjusz: the portrait of player %s could not be looked at (%s: %s); dropped, no penalty.",
                    player_id, type(exc).__name__, exc)
        return "lost"
    if offline:
        text, status = MSG_SLEPT.format(name=name), "slept"
        log.info("Atencjusz: the time of the portrait of player %s ran out while the bot was down; no penalty.",
                 player_id)
    else:
        status, text = await _outcome(bot, player_id, entry, played=False)
    await ui.retire(message, content=text, allowed_mentions=discord.AllowedMentions.none())
    return status


async def settle_due(bot: "AlterBot", *, now: float | None = None) -> dict[int, str]:
    """Settle the portraits whose time is up (not while a typed fight is on: after it); ``{player id: status}``."""
    now = time.time() if now is None else now
    settled: dict[int, str] = {}
    for key, entry in _pending(bot).items():
        until = float(entry.get("until", 0) or 0)
        if until + LATE_GRACE > now:
            continue
        channel = bot.get_channel(int(entry.get("channel", 0) or 0))
        if channel is not None and challenge.fight_on(channel):
            continue  # (its text is edited once the fight is over)
        player_id = int(key)
        claimed = _claim(bot, player_id, entry.get("message"))
        if claimed is None:
            continue
        settled[player_id] = await _expire(bot, player_id, claimed, offline=_ran_out_offline(bot, claimed))
    return settled


# -- the watcher -------------------------------------------------------------------------------------

async def tick(bot: "AlterBot") -> int:
    """One look: settle what is due, then perhaps one portrait; the id of the player whose portrait came (0: none)."""
    await settle_due(bot)
    cfg = core.config()
    if not may_post(bot, cfg):
        return 0
    numbers = _numbers(cfg)
    per_day = int(numbers["per_day"])
    if per_day <= 0:
        return 0
    pending = _pending(bot)
    candidates = [player_id for player_id in _recently_active(bot, numbers["active_minutes"])
                  if str(player_id) not in pending and core.daily_count(bot, DAILY_NAME, player_id) < per_day]
    if not candidates:
        return 0
    holders = sorted(player_id for player_id, (_pet, stored) in (await core.present_pets(bot, candidates)).items()
                     if stored == TRAIT_ID)
    chance = chance_per_look(cfg)
    core.RNG.shuffle(holders)
    for player_id in holders:
        if chance < 1 and core.RNG.random() >= chance:
            continue
        status = await summon(bot, player_id)
        if status == POSTED:
            return player_id
        if status == NOT_FREE:
            return 0
    return 0


async def watch(bot: "AlterBot") -> None:
    """Supervised loop (``cogs/pets.py``): every :data:`WATCH_STEP` seconds one :func:`tick`."""
    await bot.wait_until_ready()
    if getattr(bot, "_attention_started", None) is None:
        bot._attention_started = time.time()  # type: ignore[attr-defined] - (the portraits that ran out before: no penalty)
    await asyncio.sleep(WATCH_FIRST)
    while True:
        try:
            await tick(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the next look tries again
            log.exception("Atencjusz: a look failed.")
        await asyncio.sleep(WATCH_STEP)


# -- the button --------------------------------------------------------------------------------------

class PlayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"altermmo:trait:play:(?P<player>[0-9]{1,20})"):
    """"Pobaw się" of one player's portrait (works after a restart: the player is in its ``custom_id``)."""

    def __init__(self, player_id: int) -> None:
        self.player_id = int(player_id)
        super().__init__(discord.ui.Button(label=PLAY_LABEL, emoji=PLAY_EMOJI, style=discord.ButtonStyle.success,
                                           custom_id=PLAY_ID.format(player_id=self.player_id)))

    @classmethod
    async def from_custom_id(cls, interaction: Any, item: Any, match: re.Match[str], /) -> "PlayButton":
        return cls(int(match["player"]))

    async def callback(self, interaction: Any) -> None:
        await clicked(interaction, self.player_id)


def register(bot: Any) -> bool:
    """Make "Pobaw się" of portraits posted before a restart work.  Call once; never raises."""
    try:
        bot.add_dynamic_items(PlayButton)
        return True
    except Exception:  # noqa: BLE001 - the buttons of old portraits stay dead, nothing else
        log.exception("Atencjusz: could not register the Pobaw się button.")
        return False
