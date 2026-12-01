"""The Fragmenty Boga and the Cząstka Boga they make (``!zloz``).

Owner's request (2026-12-01): "Legendarny boss, mityczny boss i Żniwiarz
(po poświęceniu) mają po 10% szansy na wydropienie fragmentu Boga.  Każdy
fragment jest inny; do połączenia trzeba mieć wszystkie trzy rodzaje.
Łączenie to minigra: kliknij 3 przyciski w pokazanej kolejności.  Porażka:
nic się nie dzieje, spróbuj jeszcze raz.  Gdy fragment wypada, podpowiedz, że
pozostałe dropią z innych najpotężniejszych istot w tym uniwersum."

* **Each source drops its own fragment** (:data:`FRAGMENT_OF`) - that is what
  "the others drop from other mightiest beings" means: the legendary boss the
  Dłoń o czterech palcach, the mythic boss the Stopa, the Żniwiarz the Śmierć.  10 % per
  eligible player per won fight (:data:`CHANCE`): every rewarded member of a
  legendary party rolls on his own, the mythic boss's hunter, the Żniwiarz's
  winner.  The roll is NOT a loot row: the tower and the admin's ``!loot``
  draw from the same Legend/Mythic tables, and no fragment may come from
  them (nor from a duel or a mission).  It is an own roll after the loot
  (:func:`drop_fragment`), with an own generator (:data:`_rng`) - the global
  ``random`` many tests rig is left alone, and ``tests/conftest.py`` turns
  :func:`roll` off for every test that does not ask for it.
* **Joining** (:func:`combine`, ``!zloz``): a player with all three sees the
  order to click (a random one) and three buttons in another random order.
  Every click within :data:`STEP_TIMEOUT` seconds; a right one turns its
  button green and off (a double click cannot count twice), a wrong one or
  silence ends it (the wrong button red) - and NOTHING is taken: the player
  simply tries again.  Only after the third right click does one transaction
  (:func:`join`) lock the three counts, take one of each and give one
  Cząstka Boga - all or nothing, never retried.  A fragment that went
  missing meanwhile (the owner's ``!DajPrzedmiot``, a second ``!zloz`` on
  another channel) leaves everything as it was.
* **Secrecy** (owner, 2026-11-29, as for the Martwa Gałązka, the wine and the
  ash): ``!zloz`` and the fragments are not in ``!pomoc``; their lines in
  ``!przedmioty`` tell the holder what to do.  The Cząstka Boga is used with
  ``!czastka`` (a deity comes) - not here.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import logging
import random
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge, timing, ui
from . import items, shortcuts

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: Percent chance of a fragment per eligible player per won fight (owner, 2026-12-01: "10% szansy").
CHANCE = 10.0
#: The sources of :func:`drop_fragment` - each drops its own fragment.
SOURCE_LEGEND = "legend"    # the legendary boss (the group fight, rarity 3): every rewarded party member
SOURCE_MYTHIC = "mythic"    # the mythic boss (the single fight, rarity 4): its hunter
SOURCE_REAPER = "reaper"    # the Żniwiarz after a sacrifice: his winner
FRAGMENT_OF: dict[str, str] = {
    SOURCE_LEGEND: items.GOD_WRATH,
    SOURCE_MYTHIC: items.GOD_ETERNITY,
    SOURCE_REAPER: items.GOD_DEATH,
}
#: Seconds for each click of the joining (``timing.timeout`` scales it in tests).
STEP_TIMEOUT = 8.0

# -- the texts -----------------------------------------------------------------------------------

#: The drop, after the loot (``{emoji}``, ``{name}``: the fragment), then one of the two hints and the
#: items' hint.
MSG_DROP = "✨ <@{player_id}> - wśród łupów lśni coś, czego nie powinno tu być: {emoji} **{name}**."
MSG_DROP_MORE = "*Pozostałe fragmenty skrywają inne z najpotężniejszych istot tego uniwersum.*"
MSG_DROP_ALL = "Masz już wszystkie trzy fragmenty - złącz je: **!zloz**."
#: The owner's loot log: what the fight's ``log_to_owner`` line gets appended.
LINE_LOG = "👉 {emoji} {name}\n"
LINE_LOG_LOST = "👉 {emoji} {name} - NIE trafił do sakwy, daj go ręcznie (szczegóły wyżej)\n"
#: To the owner (with a ping).
LOG_DROP_UNSURE = ("Fragment Boga: **{name}** gracza <@{player_id}> mógł nie trafić do sakwy - baza danych nie "
                   "odpowiedziała (`{error}`). Sprawdź PLAYER_ITEMS i w razie potrzeby daj go: "
                   "`!DajPrzedmiot @gracz {key} 1`")
LOG_DROP_NO_STORE = ("Fragment Boga: gracz <@{player_id}> wylosował **{name}**, ale tabeli przedmiotów "
                     "(PLAYER_ITEMS) nie ma - fragment nie został wydany. Daj go ręcznie: "
                     "`!DajPrzedmiot @gracz {key} 1`")

#: ``!zloz``: the minigame's message (``{order}``: the emojis to click, joined by arrows).
#: One rule a line (owner, 2026-12-01: "w bardziej przystępnej formie, żeby łatwo to przeczytać"; ``{seconds}``:
#: :data:`STEP_TIMEOUT`): a "- " bullet, the whole rule bold, no emoji in front (owner, the evening of
#: 2026-12-01: "usuń te emotikony").  Nothing says that a mistake takes nothing (owner: "nie dawaj
#: informacji, [że] pomyłka niczego nie zabiera") - here nor in :data:`MSG_SCATTERED`.
MSG_ORDER = ("<@{player_id}>, fragmenty drżą w Twoich dłoniach...\n"
             "- **Kliknij je w tej kolejności: {order}**")  # (no seconds - owner, 2026-12-01: "na każde kliknięcie masz 8 s ... usuń")
ORDER_ARROW = " ➜ "
MSG_SCATTERED = "Fragmenty rozsypują się w Twoich dłoniach, <@{player_id}>, i wracają do sakwy."
MSG_JOINED = ("🌟 Fragmenty stapiają się w jedno. <@{player_id}> trzyma w dłoniach **Cząstkę Boga**. Czuć, że coś "
              "po drugiej stronie właśnie otworzyło oczy. Użyj jej: **!czastka**.")
#: No fragment at all - vague on purpose (the command is not in the help).
MSG_NONE = "Nie masz czego złożyć, <@{player_id}>."
#: Some, not all (``{missing}``: :data:`MISSING_WORDS`, ``{where}``: :data:`MISSING_WHERE`) - no names: the
#: player knows the ones he has.
MSG_MISSING = "Brakuje Ci jeszcze {missing} z trzech fragmentów, <@{player_id}>. {where}"
MISSING_WORDS: dict[int, str] = {1: "jednego", 2: "dwóch"}
#: The hint after :data:`MSG_MISSING` - one missing fragment is no "pozostałe" (plural).
MISSING_WHERE: dict[int, str] = {
    1: "*Brakujący fragment skrywa któraś z najpotężniejszych istot tego uniwersum.*",
    2: "*Pozostałe skrywają inne z najpotężniejszych istot tego uniwersum.*",
}
#: A fragment went missing between the minigame and the join: nothing was taken.
MSG_GONE = ("Jednego z fragmentów nie ma już w Twojej sakwie, <@{player_id}> - nic nie zostało złączone ani "
            "zabrane.")
#: A second ``!zloz`` of the same player while his minigame runs.
MSG_ALREADY = "Fragmenty już drżą w Twoich dłoniach, <@{player_id}> - dokończ to, co zacząłeś."
#: To the owner (with a ping): the join's transaction did not answer - done or not is unknown.
LOG_JOIN_UNSURE = ("Łączenie Fragmentów Boga gracza <@{player_id}>: baza danych nie odpowiedziała (`{error}`) - nie "
                   "wiadomo, czy fragmenty zniknęły i czy **Cząstka Boga** trafiła do sakwy. Sprawdź PLAYER_ITEMS "
                   "i w razie potrzeby popraw: `!DajPrzedmiot @gracz god_particle 1` albo oddaj fragmenty.")

# -- the roll -------------------------------------------------------------------------------------

#: The fragments' own generator (the roll, the order of the joining): the global ``random`` is left alone.
_rng = random.Random()


def roll(chance_percent: float = CHANCE) -> bool:
    """True with ``chance_percent`` % (tests replace this; ``tests/conftest.py`` makes it never hit)."""
    return chance_percent > 0 and _rng.random() * 100.0 < chance_percent


def _mentions(member: Any) -> discord.AllowedMentions:
    """Only ``member`` is pinged (owner rule: a player text mentions only the acting player)."""
    return discord.AllowedMentions(everyone=False, roles=False, users=[member])


async def _tell_owner(bot: "AlterBot", text: str) -> None:
    with contextlib.suppress(Exception):
        await bot.log_to_owner(text, ping=True)


@dataclasses.dataclass(frozen=True)
class Found:
    """A fragment that has dropped (:func:`find_fragment`), not told yet (:func:`tell_fragment`)."""

    member: Any
    #: The line for the owner's loot log.
    line: str
    #: The player's message; "" when he hears nothing (not stored for sure: the owner gives it by hand).
    text: str = ""


async def drop_fragment(scene: "Scene", member: Any, source: str, *, panel: bool = False) -> str:
    """After a won fight's loot: ``source``'s fragment for ``member`` with :data:`CHANCE` %.  Never raises.

    ``source`` is one of :data:`FRAGMENT_OF` (``"legend"``, ``"mythic"``,
    ``"reaper"``).  The fragment is stored first (one transaction, never
    retried: the grant and the counts of the other two, for the hint), told
    afterwards - its own message on ``scene``'s channel, only the player
    pinged.  The return is the line for the owner's loot log ("" when nothing
    dropped).  A store that is not there or a database that did not answer:
    the player hears nothing, the owner is pinged with the ``!DajPrzedmiot``
    line that gives it by hand.

    The two halves apart (:func:`find_fragment`, then :func:`tell_fragment`):
    a fight that must know before its drop embed whether a fragment's message
    will follow it - the one of the two that is last gets "Wróć do Panelu gry"
    (``panel``, owner, 2026-12-01).
    """
    found = await find_fragment(scene, member, source)
    return "" if found is None else await tell_fragment(scene, found, panel=panel)


async def find_fragment(scene: "Scene", member: Any, source: str) -> Found | None:
    """The roll and the store of :func:`drop_fragment`, nothing told yet; None when nothing dropped.  Never raises."""
    key = FRAGMENT_OF.get(source)
    if key is None:
        log.error("God fragments: unknown source %r - no roll.", source)
        return None
    if not roll():
        return None
    bot, item = scene.bot, items.BY_KEY[key]
    try:
        player_id = int(member.id)
    except (AttributeError, TypeError, ValueError):
        log.error("God fragments: %r is no player - no fragment.", member)
        return None
    lost = Found(member, LINE_LOG_LOST.format(emoji=item.emoji, name=item.name))
    try:
        if not await items.table_ready(bot):
            log.warning("God fragments: the %s of %s is left out - the item store is not there.", key, player_id)
            await _tell_owner(bot, LOG_DROP_NO_STORE.format(player_id=player_id, name=item.name, key=key))
            return lost
        async with bot.db.transaction() as con:
            left = await items.grant_in(con, player_id, key)
            complete = True
            for other in items.GOD_FRAGMENTS:
                if other != key and await items.count_in(con, player_id, other) < 1:
                    complete = False
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - given or not: unknown, the owner checks
        log.exception("God fragments: the %s of %s could not be stored.", key, player_id)
        await _tell_owner(bot, LOG_DROP_UNSURE.format(player_id=player_id, name=item.name, key=key,
                                                      error=type(exc).__name__))
        return lost
    log.info("God fragments: %s got a %s from the %s (has %s now; all three: %s).", player_id, key, source, left,
             complete)
    text = "\n".join((MSG_DROP.format(player_id=player_id, emoji=item.emoji, name=item.name),
                      MSG_DROP_ALL if complete else MSG_DROP_MORE, items.DROP_HINT))
    return Found(member, LINE_LOG.format(emoji=item.emoji, name=item.name), text)


async def tell_fragment(scene: "Scene", found: Found, *, panel: bool = False) -> str:
    """Post ``found``'s message (only its player pinged); returns its loot-log line.  Never raises.

    ``panel=True``: the message closes a fight - "Wróć do Panelu gry" under it
    (``shortcuts.panel_view``).  Nothing to tell (``found.text`` empty): nothing posted.
    """
    if not found.text:
        return found.line
    extra = _closing(scene) if panel else {}
    try:
        await scene.send(found.text, allowed_mentions=_mentions(found.member), **extra)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the fragment is stored; only the words are missing
        log.warning("God fragments: the drop of %s could not be told (%s: %s).", getattr(found.member, "id", "?"),
                    type(exc).__name__, exc)
    return found.line


def _closing(scene: "Scene") -> dict[str, Any]:
    """``view=`` with "Wróć do Panelu gry" for a closing message ({} when no panel is known)."""
    view = shortcuts.panel_view(scene.bot, scene.channel)
    return {} if view is None else {"view": view}


# -- !zloz ----------------------------------------------------------------------------------------

#: Players whose joining runs now (in memory: one minigame per player).
_combining: set[int] = set()


def draw_order() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The joining's order to click and the buttons' order - always a different one (the module's generator)."""
    order = tuple(_rng.sample(items.GOD_FRAGMENTS, len(items.GOD_FRAGMENTS)))
    shown = _rng.choice([layout for layout in itertools.permutations(order) if layout != order])
    return order, tuple(shown)


async def held(bot: "AlterBot", player_id: int) -> dict[str, int]:
    """``{fragment: count}`` of the player's three fragments (0 while the item store is not there)."""
    stored = await items.counts(bot, player_id) if await items.table_ready(bot) else {}
    return {key: stored.get(key, 0) for key in items.GOD_FRAGMENTS}


async def join(bot: "AlterBot", player_id: int) -> bool:
    """One transaction: one of each fragment taken, one Cząstka Boga given; False (nothing done) when one is missing.

    The three rows are locked (``FOR UPDATE``, always in the order of
    :data:`items.GOD_FRAGMENTS`, so two joins never deadlock) and counted
    first, so a second join waits for the first and then finds them gone.
    Never retried: a database that does not answer raises.
    """
    if not await items.table_ready(bot):
        return False
    player_id = int(player_id)
    async with bot.db.transaction() as con:
        for key in items.GOD_FRAGMENTS:
            if await items.count_in(con, player_id, key, lock=True) < 1:
                return False
        for key in items.GOD_FRAGMENTS:
            if await items.take_in(con, player_id, key) is None:  # (locked and counted: cannot happen)
                raise RuntimeError(f"{key} of {player_id} vanished inside the join's transaction")
        particles = await items.grant_in(con, player_id, items.GOD_PARTICLE)
    log.info("God fragments: %s joined the three fragments into a Cząstka Boga (has %s now).", player_id, particles)
    return True


async def combine(scene: "Scene") -> bool:
    """``!zloz`` of ``scene.author``: True when his three fragments became a Cząstka Boga.

    In the order of the module docstring; never raises for the player's sake.
    Silent while a typed fight is on the channel (also when one started
    during the minigame: nothing is taken then, nothing said).
    """
    member = scene.author
    player_id = int(member.id)
    if challenge.fight_on(scene.channel):  # (owner's rule: nothing between a fight's prompts)
        return False
    if player_id in _combining:
        await _say(scene, member, MSG_ALREADY)
        return False
    _combining.add(player_id)
    try:
        return await _combine(scene, member, player_id)
    finally:
        _combining.discard(player_id)


async def _say(scene: "Scene", member: Any, text: str, *, panel: bool = False) -> None:
    """A line of the joining for ``member`` (only he is pinged).  Never raises.

    Left out while a typed fight is on the channel (owner's rule: nothing
    between a fight's prompts) - one may start while the database is asked.
    ``panel=True``: the joining's result - "Wróć do Panelu gry" under it (owner, 2026-12-01).
    """
    if challenge.fight_on(scene.channel):
        log.info("God fragments: a fight is on - the line for %s is left out.", getattr(member, "id", member))
        return
    extra = _closing(scene) if panel else {}
    try:
        await scene.send(text.format(player_id=int(member.id)), allowed_mentions=_mentions(member), **extra)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("God fragments: a line could not be posted.")


async def _combine(scene: "Scene", member: Any, player_id: int) -> bool:
    bot = scene.bot
    try:
        have = await held(bot, player_id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - nothing was taken
        log.exception("God fragments: the fragments of %s could not be counted.", player_id)
        await _say(scene, member, ui.MSG_FAILED)
        return False
    missing = sum(1 for key in items.GOD_FRAGMENTS if have[key] < 1)
    if missing >= len(items.GOD_FRAGMENTS):
        await _say(scene, member, MSG_NONE)
        return False
    if missing:
        await _say(scene, member, MSG_MISSING.replace("{missing}", MISSING_WORDS[missing])
                   .replace("{where}", MISSING_WHERE[missing]))
        return False
    try:
        solved = await _play(scene, member, *draw_order())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - nothing was taken
        log.exception("God fragments: the minigame of %s failed.", player_id)
        if not challenge.fight_on(scene.channel):
            await _say(scene, member, ui.MSG_FAILED)
        return False
    if challenge.fight_on(scene.channel):
        log.info("God fragments: a fight started during the minigame of %s; nothing taken.", player_id)
        return False
    if not solved:
        await _say(scene, member, MSG_SCATTERED, panel=True)
        return False
    try:
        joined = await join(bot, player_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - done or not: unknown, the owner checks
        log.exception("God fragments: the join of %s did not answer.", player_id)
        await _tell_owner(bot, LOG_JOIN_UNSURE.format(player_id=player_id, error=type(exc).__name__))
        await _say(scene, member, ui.MSG_FAILED)
        return False
    await _say(scene, member, MSG_JOINED if joined else MSG_GONE, panel=True)
    return joined


async def _play(scene: "Scene", member: Any, order: tuple[str, ...], shown: tuple[str, ...]) -> bool:
    """The minigame: the order shown, the buttons in ``shown``'s order; True after three right clicks.

    Only ``member`` may click (``ClickView(only=...)``).  The buttons stay on
    the message, switched off, with the right clicks green (and a wrong one red).
    """
    emoji = {key: items.BY_KEY[key].emoji for key in items.GOD_FRAGMENTS}
    choices = [ui.Choice(key, emoji=emoji[key]) for key in shown]
    text = MSG_ORDER.format(player_id=int(member.id), order=ORDER_ARROW.join(emoji[key] for key in order),
                            seconds=f"{STEP_TIMEOUT:g}")
    if challenge.fight_on(scene.channel):  # (one started while the fragments were counted: nothing posted)
        return False
    async with ui.ClickView(choices, only=[member]) as view:
        await view.send(scene.channel, text, allowed_mentions=_mentions(member))
        for expected in order:
            click = await view.next(timing.timeout(STEP_TIMEOUT))
            if click is None:
                await view.close(keep_buttons=True)
                return False
            if click.key != expected:
                view.relabel(click.key, style=discord.ButtonStyle.danger)
                await view.close(keep_buttons=True)
                return False
            # Switched off right here (no await since next() returned it): a second click on it,
            # queued or still on its way, is skipped by view.next().
            view.relabel(click.key, disabled=True, style=discord.ButtonStyle.success)
            if expected != order[-1]:  # (after the last one the closing edit below shows it)
                await view.refresh()
        await view.close(keep_buttons=True)
    return True
