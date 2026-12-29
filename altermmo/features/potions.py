"""The potions: drunk with ``!mikstura <rodzaj>``, each strengthens one of its drinker's companion skills for his next fight.

The owner's request of 2026-12-02: "nowe przedmioty w postaci mikstur, które działają na następną stoczoną
walkę. Na przykład mikstura spowolnienia, która daje dodatkowe 10% spowolnienia. Mikstura crita, która zwiększa
szanse na uderzenie krytyczne o 10%. Mikstura bloku. Czy mikstura zastąpienia ataku."

* Four kinds (:data:`KINDS`), each adds :data:`BONUS` percentage points to one of the skills the fights read
  (``boss._PET_SKILL_KEYS``): spowolnienie (``SLOW_PERC``: more time for every word), krytyk (``CRIT_PERC``: a
  right word may count twice), blok (``DEF_PERC``: a mistake may be blocked), zastąpienie ataku
  (``REPLACE_PERC``: the companion may type the word for you).  They work also for a player without a
  companion - the skills are the fight's, the potion lends them.
* They drop (``config/lootConfig.json`` / ``config/mobLootConfig.json``, loot ids 42-45 - :mod:`items`).
* ``!mikstura <rodzaj>`` (or the potion's button under ``!przedmioty``) takes one (atomically) and notes in
  ``runtime.json`` that the player drank it (:data:`_KEY`).  Different kinds add up; the same kind twice before
  the next fight is refused and nothing is taken.
* ``!mikstury`` (and ``!mikstura`` without a kind; no button of the Panel gry - owner, 2026-12-02: "Pod mikstury
  możesz zrobić też osobny panel [...] jak ktoś wpisze wykrzyknik mikstury [...] pojawiają się tylko mikstury do
  użycia. Taki szybki dostęp do mikstur przed walką"): the player's potions only, those already drunk for his next
  fight, and one button per potion he holds (the buttons of ``!przedmioty``, :func:`show_potions`).
* The next fight - exactly where the 100-letnie wino works (``features/wine.py``: a hunt, a boss alone or in a
  party, a floor of the tower, a deity) - takes the notes away (:func:`pour`) and adds the bonuses; one line
  before the countdown names who fights strengthened and by what (:func:`say_felt`).  Not in a duel, the
  tournament or the training: the opponent there is another player.  A deity's test fight only shows them
  (they wait for the real one).
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, MutableMapping

import discord

from . import items

if TYPE_CHECKING:
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: What one potion adds to its skill for the next fight (percentage points).
BONUS = 10
#: ``runtime.json``: ``{"<player id>": {"<item key>": unix time}}`` - the potions drunk for the next fight.
_KEY = "potions_drunk"
#: ``(player id, item key)`` of a drink being made right now: a double click must not take two (review 2026-12-02).
_drinking: set[tuple[int, str]] = set()
#: The potions poured in this hunt / tower run (:func:`tracking`): given back with the attempt (review 2026-12-02).
_TRACKED: contextvars.ContextVar[dict[int, list["Kind"]] | None] = contextvars.ContextVar(
    "altermmo_potions_poured", default=None)


@dataclass(frozen=True)
class Kind:
    #: The item's key (``items.POTION_*``).
    item: str
    #: The skill it adds to (as the fights read it).
    stat: str
    #: What ``!mikstura`` takes (the first is shown in the hints); compared without case and Polish letters.
    words: tuple[str, ...]
    #: A short name in the line before the fight.
    short: str


KINDS: tuple[Kind, ...] = (
    Kind(items.POTION_SLOW, "SLOW_PERC", ("spowolnienie", "spowolnienia", "slow"), "spowolnienie"),
    Kind(items.POTION_CRIT, "CRIT_PERC", ("krytyk", "kryt", "crit", "krytyka", "krytyczne"), "krytyk"),
    Kind(items.POTION_BLOCK, "DEF_PERC", ("blok", "bloku", "block", "obrona"), "blok"),
    Kind(items.POTION_REPLACE, "REPLACE_PERC", ("zastapienie", "zastapienia", "zastapienieataku", "replace"),
         "zastąpienie ataku"),
)
BY_ITEM = {kind.item: kind for kind in KINDS}

VIEW_TITLE = "🧪 Mikstury"
VIEW_COLOUR = 0x7B3FA0
MSG_VIEW_HEAD = "Twoje mikstury, <@{player_id}> - każda działa w następnej walce:"
VIEW_LINE = "{emoji} **{name}**: {count} - {what}"
MSG_VIEW_WAITING = "⏳ Już wypite, czekają na walkę: {names}"
MSG_VIEW_HINT = "Kliknij miksturę, żeby ją wypić przed walką."
MSG_VIEW_EMPTY = ("Nie masz żadnych mikstur, <@{player_id}>. Wypadają czasem z bossów i potworów - a gdy coś "
                  "wypadnie, zobaczysz to tutaj (**!mikstury**).")
#: What each potion does, in the window (the item's hint without its command).
WHAT = {
    "SLOW_PERC": f"+{BONUS}% spowolnienia przeciwnika (więcej czasu na słowo)",
    "CRIT_PERC": f"+{BONUS}% szansy na krytyczne uderzenie",
    "DEF_PERC": f"+{BONUS}% szansy na zablokowanie ataku",
    "REPLACE_PERC": f"+{BONUS}% szansy, że towarzysz wyręczy Cię w ataku",
}
MSG_WHICH = ("Którą miksturę chcesz wypić, <@{player_id}>? Wpisz np. **!mikstura krytyk** - rodzaje: "
             "**spowolnienie**, **krytyk**, **blok**, **zastąpienie**.")
MSG_NONE = "Nie masz mikstury: **{name}**, <@{player_id}>."
MSG_OFF = "Mikstury są chwilowo niedostępne, <@{player_id}>."
MSG_AGAIN = ("Ta mikstura już w Tobie buzuje, <@{player_id}> - druga taka sama poczeka, aż stoczysz kolejną walkę.")
MSG_DRUNK = "🧪 <@{player_id}> wypija miksturę: **{name}**. Działa w następnej walce (+{bonus}%)."
MSG_FAILED = "Coś poszło nie tak, <@{player_id}> <:AlterOMG:1587134856951767160> Mikstura została w buteleczce."
#: Before the countdown of a fight in which potions work.
MSG_FELT = "🧪 Mikstury działają: {who}"
LOG_UNSURE = ("Nie wiadomo, czy mikstura ({name}) gracza <@{player_id}> została zabrana - baza danych nie odpowiedziała "
              "(`{error}`). Sprawdź PLAYER_ITEMS i w razie potrzeby oddaj ją: `!DajPrzedmiot @gracz {name} 1`")
LOG_NOT_NOTED = ("Mikstura ({name}) gracza <@{player_id}> została zabrana, ale nie dało się zapisać, że ją wypił "
                 "(`{error}`), i nie wróciła do niego - oddaj ją: `!DajPrzedmiot @gracz {name} 1`")


def _folded(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "").replace("ł", "l").replace("Ł", "L"))
    return "".join(char for char in text.casefold() if char.isalnum())


def kind_of(text: Any) -> Kind | None:
    """The kind ``text`` names (a word of :attr:`Kind.words`, the item's name or key); None when none."""
    wanted = _folded(text)
    if not wanted:
        return None
    for kind in KINDS:
        item = items.BY_KEY[kind.item]
        if wanted in {_folded(word) for word in kind.words} | {_folded(item.name), _folded(item.key)}:
            return kind
    return None


def _drunk(bot: "AlterBot") -> dict[str, dict[str, Any]]:
    value = bot.store.runtime_get(_KEY) or {}
    if not isinstance(value, dict):
        return {}
    return {str(player): dict(kinds) for player, kinds in value.items() if isinstance(kinds, dict)}


def waiting(bot: "AlterBot", player_id: Any) -> list[Kind]:
    """The potions the player drank for his next fight (none: []).  Never raises."""
    try:
        noted = _drunk(bot).get(str(int(getattr(player_id, "id", player_id))), {})
        return [kind for kind in KINDS if kind.item in noted]
    except Exception:  # noqa: BLE001 - unknown: as if he had drunk nothing
        log.exception("Potions: could not read who drank.")
        return []


def strengthened(pet: dict[str, Any], kinds: Iterable[Kind]) -> dict[str, Any]:
    """A copy of ``pet`` (the skills a fight reads) with every potion of ``kinds`` added."""
    pet = dict(pet)
    for kind in kinds:
        pet[kind.stat] = float(pet.get(kind.stat, 0) or 0) + BONUS
    return pet


def pour(bot: "AlterBot", pets: MutableMapping[Any, dict[str, Any]], *, consume: bool = True) -> dict[int, list[Kind]]:
    """At the start of a fight: the drinkers among ``pets``' players get their potions now.  Never raises.

    ``pets`` maps a player (id) to his skills, as the fights read them; a drinker's entry is replaced by a copy
    with the bonuses (:func:`strengthened`) and - ``consume`` - his notes are taken away (one fight).
    Synchronous: nothing waits for the database.  Returns ``{player id: the kinds}``.
    """
    try:
        drunk = _drunk(bot)
        if not drunk:
            return {}
        poured: dict[int, list[Kind]] = {}
        for key in list(pets):
            player_id = int(getattr(key, "id", key))
            noted = drunk.get(str(player_id))
            if not noted:
                continue
            kinds = [kind for kind in KINDS if kind.item in noted]
            if not kinds:
                continue
            pets[key] = strengthened(pets[key], kinds)
            poured[player_id] = kinds
            if consume:
                drunk.pop(str(player_id), None)
                tracked = _TRACKED.get()
                if tracked is not None:
                    tracked.setdefault(player_id, []).extend(kinds)
        if poured and consume:
            bot.store.runtime_set(_KEY, drunk)
            log.info("Potions: %s work in this fight.", {player: [kind.item for kind in kinds]
                                                          for player, kinds in poured.items()})
        return poured
    except Exception:  # noqa: BLE001 - the fight goes on without the potions
        log.exception("Potions: could not pour for %s.", list(pets))
        return {}


def pour_one(bot: "AlterBot", player_id: Any, pet: dict[str, Any], *,
             consume: bool = True) -> tuple[dict[str, Any], dict[int, list[Kind]]]:
    """:func:`pour` for a fight of one player: ``(his skills, {his id: the kinds} or {})``."""
    one = {int(getattr(player_id, "id", player_id)): pet}
    poured = pour(bot, one, consume=consume)
    return next(iter(one.values())), poured


@contextlib.contextmanager
def tracking():
    """Remember the potions poured inside the block (a hunt, a tower run): :func:`restore_tracked` gives them back."""
    token = _TRACKED.set({})
    try:
        yield
    finally:
        _TRACKED.reset(token)


def restore_tracked(bot: "AlterBot") -> list[int]:
    """The attempt is given back (a technical problem before it was decided): the potions poured in it are drunk
    again - they wait for the next fight.  Returns the players'.  Never raises."""
    try:
        tracked = _TRACKED.get()
        if not tracked:
            return []
        drunk = _drunk(bot)
        for player_id, kinds in tracked.items():
            noted = drunk.setdefault(str(player_id), {})
            for kind in kinds:
                noted.setdefault(kind.item, time.time())
        bot.store.runtime_set(_KEY, drunk)
        players = list(tracked)
        tracked.clear()
        log.info("Potions: given back with the attempt to %s.", players)
        return players
    except Exception:  # noqa: BLE001 - the attempt is given back all the same
        log.exception("Potions: could not give the poured potions back.")
        return []


def note_again(bot: "AlterBot", player_id: Any, kinds: Iterable[Kind]) -> bool:
    """The potions ``kinds`` the player drank for the fight starting now wait for his NEXT fight too.

    The Alchemik's trait (``features/traits/static.py``, owner 2026-12-04): a potion that "did not get used up"
    - it works now and is noted again, as if drunk once more (nothing is taken from his items).  True when
    noted.  Never raises.
    """
    try:
        drunk = _drunk(bot)
        noted = drunk.setdefault(str(int(getattr(player_id, "id", player_id))), {})
        for kind in kinds:
            noted.setdefault(kind.item, time.time())
        bot.store.runtime_set(_KEY, drunk)
        return True
    except Exception:  # noqa: BLE001 - the potion is simply used up then
        log.exception("Potions: could not note the kept potions of %s.", player_id)
        return False


async def say_felt(scene: "Scene", players: Iterable[Any], poured: dict[int, list[Kind]]) -> bool:
    """The line before the countdown: who fights strengthened, by which potions.  Never raises.

    True when the line was posted (``features/veterans.py`` then keeps a short pause to read it).
    """
    if not poured:
        return False
    parts = []
    for player in players:
        kinds = poured.get(int(getattr(player, "id", player)))
        if kinds:
            name = discord.utils.escape_markdown(str(getattr(player, "name", player)))
            parts.append(f"**{name}** ({', '.join(kind.short for kind in kinds)})")
    if not parts:
        return False
    try:
        await scene.send(MSG_FELT.format(who="; ".join(parts)), allowed_mentions=discord.AllowedMentions.none())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - cosmetic
        log.info("Potions: the line before the fight could not be posted.")
        return False
    return True


async def drink(scene: "Scene", which: Any = "") -> bool:
    """``!mikstura <rodzaj>`` of ``scene.author``: True when he drank (one potion taken, his next fight noted).

    ``which``: a :class:`Kind`, or the text the player typed.
    """
    bot, member = scene.bot, scene.author
    player_id = int(member.id)
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[member])
    kind = which if isinstance(which, Kind) else kind_of(which)

    async def say(text: str, **extra: Any) -> None:
        await scene.send(text.format(player_id=player_id, **extra), allowed_mentions=mentions)

    if kind is None:
        await say(MSG_WHICH)
        return False
    name = items.BY_KEY[kind.item].name
    marker = (player_id, kind.item)
    if kind in waiting(bot, player_id) or marker in _drinking:
        await say(MSG_AGAIN)
        return False
    _drinking.add(marker)  # (no await since the look above: a second click waits for nothing - it is refused)
    try:
        return await _drink(scene, kind, name, say)
    finally:
        _drinking.discard(marker)


async def _shown_bonus(bot: Any, player_id: int) -> int:
    """The bonus the drink line names: an Alchemik at the player's side brews weaker potions (traits, 2026-12-04)."""
    try:
        from .traits import core as trait_core, static as trait_static
        if await trait_core.active_trait(bot, player_id) == trait_static.ALCHEMIK:
            return int(trait_core.number(trait_static.ALCHEMIK, "potion_bonus"))
    except Exception:  # noqa: BLE001 - only the number in a line
        log.debug("Potions: the Alchemik's bonus could not be read for %s.", player_id, exc_info=True)
    return BONUS


async def _drink(scene: "Scene", kind: Kind, name: str, say: Any) -> bool:
    bot, player_id = scene.bot, int(scene.author.id)
    try:
        if not await items.table_ready(bot):
            await say(MSG_OFF)
            return False
        left = await items.take(bot, player_id, kind.item)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: unknown, the owner checks
        log.exception("Potions: the %s of %s could not be taken.", kind.item, player_id)
        with contextlib.suppress(Exception):
            await bot.log_to_owner(LOG_UNSURE.format(player_id=player_id, name=name, error=type(exc).__name__),
                                   ping=True)
        await say(MSG_FAILED)
        return False
    if left is None:
        await say(MSG_NONE, name=name)
        return False
    try:
        drunk = _drunk(bot)
        drunk.setdefault(str(player_id), {})[kind.item] = time.time()
        bot.store.runtime_set(_KEY, drunk)
    except Exception as exc:  # noqa: BLE001 - not noted: the potion goes back
        log.exception("Potions: could not note that %s drank %s.", player_id, kind.item)
        try:
            await items.grant(bot, player_id, kind.item)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await bot.log_to_owner(LOG_NOT_NOTED.format(player_id=player_id, name=name,
                                                            error=type(exc).__name__), ping=True)
        await say(MSG_FAILED)
        return False
    log.info("Potions: %s drank a %s (%s left).", player_id, kind.item, left)
    await say(MSG_DRUNK, name=name, bonus=await _shown_bonus(bot, player_id))
    return True


async def show_potions(scene: "Scene", player: Any = None) -> bool:
    """``!mikstury``: the player's potions and their buttons, publicly; False when he has none and drank none."""
    from . import itembuttons

    bot = scene.bot
    player_id = int(getattr(scene.author if player is None else player, "id", 0))
    mentions = discord.AllowedMentions(everyone=False, roles=False, users=[discord.Object(id=player_id)])
    held = await items.counts(bot, player_id)
    drunk = waiting(bot, player_id)
    lines = []
    for kind in KINDS:
        count = int(held.get(kind.item) or 0)
        if count > 0:
            item = items.BY_KEY[kind.item]
            lines.append(VIEW_LINE.format(emoji=item.emoji, name=item.name, count=count, what=WHAT[kind.stat]))
    if not lines and not drunk:
        await scene.send(MSG_VIEW_EMPTY.format(player_id=player_id), allowed_mentions=mentions)
        return False
    if drunk:
        lines += ["", MSG_VIEW_WAITING.format(names=", ".join(f"**{kind.short}**" for kind in drunk))]
    embed = discord.Embed(title=VIEW_TITLE, description=MSG_VIEW_HEAD.format(player_id=player_id) + "\n\n"
                          + "\n".join(lines), color=VIEW_COLOUR)
    actions = [action for action in itembuttons.held_actions(held) if action.held[0] in BY_ITEM]
    view = itembuttons.items_view(player_id, actions)
    if view is not None:
        embed.set_footer(text=MSG_VIEW_HINT)
    await scene.send(embed=embed, allowed_mentions=mentions, view=view)
    return True
