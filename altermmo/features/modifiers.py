"""Shrine of changes and the modifiers of the next boss.

Port of the legacy ``functions/functions_modifiers.py``.

The modifiers live in ``data/bossModifier.json`` (``bot.store.modifiers``) in
the legacy format - one flat JSON object with the keys of
:data:`INIT_MODIFIERS` - so the file of the production bot can be copied over
as it is (a key the old file does not have yet simply counts as 0).  They are filled by prayers at the shrine (``!modlitwa``), by pet
sacrifices and by skill gems, used by the next boss fight and by hunts, and
zeroed again when the boss fight is over (``boss.reset_end``).  Only supporters
(patrons, crafters, Twitch subscribers, YouTube supporters - see
:mod:`altermmo.features.patrons`) may pray; the events cog checks that, this
module only says so on the shrine.

Differences from the legacy code:

* a missing, empty, corrupt or incomplete file no longer crashes the caller
  (it used to raise in the middle of the boss spawn / a fight): every reader
  gets all the keys, unusable values count as 0;
* the file is written atomically (``bot.store``), never rewritten in place;
* ``load_modifiers`` / ``init_modifiers`` / ``load_desc_modifiers`` /
  ``modify_modifiers`` take the bot instead of a command context: they never
  talked to Discord, and background flows have no context.

New in v2 (owner's request): the "changed commands" modifier
(:data:`COMMANDS_CHANGED`).  While it is on, the fight with the next boss and
the hunts ask for the words of :data:`CHANGED_ACTIONS` instead of the usual
ones (:func:`fight_actions`).  It does not apply to the mythic boss (which
has its own words), to the Death Tower or to duels.

Owner, 2026-11-26: the Karta Dovy (``features/dova.py``) throws the set away
and draws it anew with the prayer's pool and values - so a prayer is one draw
(:func:`draw_modifier`, the values of :data:`VALUE_RANGES`) plus its
announcement (:func:`announce_modifier`), and the card uses the same draw.

Owner, 2026-12-01: "Dodaj perki w kapliczce - rzadsze.  Gwarantowane jajo lub
level up z następnego bossa.  Przegrana to strata losowej liczby zwojów od 1
do 20 zwojów.  Przegrana to wyłączenie z gry aktualnego towarzysza na jeden
dzień.  Daj małą szansę na 2-3 perki jednocześnie."

* :data:`RARE_PERKS` - three more one-off outcomes (like the ban): the winner
  of the next boss certainly gets an egg or a pet level, the loser loses 1-20
  Zwoje odrodzenia, the loser's companion is injured for a day.  What they do
  once the fight is decided: :mod:`altermmo.features.shrineperks` (and the
  boss loot).  Each one is drawn with :data:`RARE_WEIGHT` (a third) of the
  weight of an ordinary outcome - rarer than every other perk - by an own
  roll (:func:`roll_rare`) BEFORE the ordinary draw, so the ordinary draw
  stays the legacy ``random.choice`` the tests rig.  Every draw that uses the
  prayer's pool gets them (a prayer, a sacrifice, a skill gem's silent
  prayers, the Karta Dovy, the Proch poświęcenia).
* A prayer and a sacrifice (the announced draws) sometimes bring 2 or 3
  different perks at once (:data:`MULTI_CHANCES`, :func:`roll_count`),
  announced together (:func:`announce_modifiers`).  The Karta Dovy and the
  Proch keep their own counts.
* Both rolls have their own generator (:data:`_rng`); ``tests/conftest.py``
  switches them off for every test that does not ask for them.
"""

from __future__ import annotations

import asyncio
import logging
import random
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Iterable, Sequence

import discord

from ..settings import ASSETS_DIR
from . import patrons

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: New in v2: the fights ask for other words (see :data:`CHANGED_ACTIONS`).  One-off, like the ban.
COMMANDS_CHANGED = "commands_changed"
#: New in v2 (owner, 2026-12-01): the winner(s) of the next boss certainly get an egg or a pet level
#: (``boss.rand_loot(..., guaranteed_pet=True)``).  One-off.
GUARANTEED_PET_REWARD = "guaranteed_pet_reward"
#: New in v2 (owner, 2026-12-01): whoever loses the next boss fight loses 1-20 Zwoje odrodzenia
#: (``shrineperks.after_loss``).  One-off.
LOSS_COSTS_SCROLLS = "loss_costs_scrolls"
#: New in v2 (owner, 2026-12-01): whoever loses the next boss fight has his companion injured for a
#: day (``shrineperks.after_loss``).  One-off.
LOSS_INJURES_PET = "loss_injures_pet"
#: The rarer perks (owner: "rzadsze"): drawn by :func:`roll_rare`, never by the ordinary ``random.choice``.
RARE_PERKS: tuple[str, ...] = (GUARANTEED_PET_REWARD, LOSS_COSTS_SCROLLS, LOSS_INJURES_PET)

#: The content of a fresh ``bossModifier.json`` (legacy keys in the legacy order, then the new ones).
INIT_MODIFIERS: dict[str, int] = {
    "hp_reduced_perc": 0,
    "hp_boost_perc": 0,
    "drop_boost_perc": 0,
    "time_reduced_perc": 0,
    "time_increased_perc": 0,
    "rarity_boost": 0,
    "ban_loser": 0,
    "points_boost": 0,
    "player_id": 0,
    COMMANDS_CHANGED: 0,
    GUARANTEED_PET_REWARD: 0,
    LOSS_COSTS_SCROLLS: 0,
    LOSS_INJURES_PET: 0,
}

#: (word to type, prompt) while the "changed commands" modifier is on; ``{foe}`` is "Boss" /
#: "Potwór".  Short on purpose (3-5 letters, no Polish letters): the difficulty is that
#: nobody has them in their fingers, not their length.  Approved by the owner word by word.
CHANGED_ACTIONS: tuple[tuple[str, str], ...] = (
    ("sus", "Ziemia pęka pod Twoimi nogami, wpisz **S U S**"),
    ("mur", "{foe} ciska w Ciebie głazem, wpisz **M U R**"),
    ("hak", "{foe} opuścił gardę! Wpisz **H A K**"),
    ("kop", "{foe} stracił równowagę! Wpisz **K O P**"),
    ("ryk", "{foe} próbuje Cię zastraszyć, odpowiedz tym samym, wpisz **R Y K**"),
    ("tnij", "{foe} się odsłonił! Teraz! Wpisz **T N I J**"),
    ("rzut", "Masz pod ręką kamień, wpisz **R Z U T**"),
    ("urok", "{foe} rzuca klątwę, odpowiedz własną, wpisz **U R O K**"),
    ("garda", "{foe} bierze potężny zamach, wpisz **G A R D A**"),
    ("wypad", "Dostrzegasz lukę w obronie, wpisz **W Y P A D**"),
    ("zwrot", "{foe} zachodzi Cię od tyłu, wpisz **Z W R O T**"),
    ("finta", "Zmyl przeciwnika, wpisz **F I N T A**"),
    ("odwet", "{foe} Cię trafił, oddaj mu! Wpisz **O D W E T**"),
)


def fight_actions(mods: dict[str, int], usual: tuple[tuple[str, str], ...],
                  foe: str) -> tuple[tuple[str, str], ...]:
    """The (word, prompt) pairs a fight draws from.

    ``usual`` - or, while the "changed commands" modifier is on, the whole of
    :data:`CHANGED_ACTIONS` with ``foe`` ("Boss" / "Potwór") in the prompts.
    ``mods``: what :func:`load_modifiers` returned at the start of the fight
    (one fight never mixes the two sets).
    """
    if mods.get(COMMANDS_CHANGED, 0) > 0:
        return tuple((word, prompt.format(foe=foe)) for word, prompt in CHANGED_ACTIONS)
    return usual

#: Pseudo modifier: resets the daily hunting cooldown at once, is never stored.
RESET_CD = "reset_cd"

#: What a prayer / sacrifice can draw with the ordinary draw (each outcome is equally likely); the
#: :data:`RARE_PERKS` come from their own, rarer roll (:func:`roll_rare`).
RANDOM_POOL: tuple[str, ...] = (*(name for name in INIT_MODIFIERS if name not in RARE_PERKS), RESET_CD)

#: The weight of each of the :data:`RARE_PERKS` against the weight 1 of every ordinary outcome
#: (my default, 2026-12-01: a third - rarer than every perk there was).
RARE_WEIGHT = Fraction(1, 3)
#: A prayer's / a sacrifice's chance (percent) of bringing this many perks at once (my defaults,
#: 2026-12-01: 5 % two, 1 % three); otherwise one.
MULTI_CHANCES: dict[int, float] = {3: 1.0, 2: 5.0}
#: The dice of :func:`roll_rare` and :func:`roll_count` - their own, so the global ``random`` the
#: tests rig (the ordinary draw) is left alone.
_rng = random.Random()


def roll_rare(ordinary: int, rare: Sequence[str]) -> str | None:
    """One of the rarer perks ``rare`` (those still possible), or None for an ordinary outcome.

    ``ordinary``: how many ordinary outcomes are possible (weight 1 each);
    each rare one weighs :data:`RARE_WEIGHT`.  A module-level hook (like
    ``reaper.roll``): ``tests/conftest.py`` makes it never hit.
    """
    if not rare:
        return None
    weight = RARE_WEIGHT * len(rare)
    if _rng.random() * float(max(0, int(ordinary)) + weight) < float(weight):
        return _rng.choice(list(rare))
    return None


def roll_count() -> int:
    """How many perks this prayer / sacrifice brings: 1, or rarely 2 or 3 (:data:`MULTI_CHANCES`).

    A module-level hook: ``tests/conftest.py`` makes it always 1.
    """
    draw = _rng.random() * 100.0
    for count, chance in sorted(MULTI_CHANCES.items(), reverse=True):
        if draw < chance:
            return count
        draw -= chance
    return 1


#: The value a drawn outcome gets: ``random.randint(low, high)`` for these; 1 for every other outcome
#: (no die is rolled for it), the praying player's id for ``player_id``.  One table for every draw -
#: a prayer, a sacrifice, a skill gem's silent prayers (:func:`random_modifiers`) and the Karta Dovy
#: (``features/dova.py``) give the same values.
VALUE_RANGES: dict[str, tuple[int, int]] = {
    "hp_reduced_perc": (5, 15),
    "hp_boost_perc": (5, 15),
    "drop_boost_perc": (5, 25),
    "time_reduced_perc": (5, 25),
    "time_increased_perc": (5, 25),
    "points_boost": (1, 5),
}
#: The line of a drawn ``reset_cd`` in the style of the boss embed's "Dodatkowe statystyki"
#: (:func:`describe_modifiers`; it is never stored, so the file cannot show it).  A plain "good" marker:
#: the red 🔺 read as a curse beside the 🔻 of a multi-perk list (screenshots, 2026-12-01).
RESET_CD_LINE = "\n✅ Wszyscy bohaterowie są wypoczęci i mogą wyruszyć na polowanie!"

SHRINE_IMAGES = 4  # assets/events/shrines/0.png .. 3.png
SHRINE_COLOR = 0x609AF7
SHRINE_THUMBNAIL = "https://www.altermmo.pl/wp-content/uploads/Prayge.png"


# -- the file ---------------------------------------------------------------------

def _as_int(key: str, value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        log.warning("Modifier %s has an unusable value %r; using 0.", key, value)
        return 0


def _read(bot: "AlterBot") -> dict[str, int]:
    """The modifiers file as a complete ``{legacy key: int}`` dict (never raises)."""
    try:
        raw = bot.store.modifiers.load()
    except Exception:  # noqa: BLE001 - a broken file must never stop a boss or a fight
        log.exception("Cannot read the modifiers file; using the initial values.")
        raw = None
    if not isinstance(raw, dict):
        if raw is not None:
            log.warning("Modifiers file holds %s instead of an object; using the initial values.",
                        type(raw).__name__)
        raw = {}
    return {key: _as_int(key, raw.get(key, default)) for key, default in INIT_MODIFIERS.items()}


def current_modifiers(bot: "AlterBot") -> dict[str, int]:
    """The modifiers of the next boss, read synchronously (every key of :data:`INIT_MODIFIERS`; never raises).

    For callers that must not wait between reading and writing the file
    (the Karta Dovy): :func:`load_modifiers` is the same read behind an ``await``.
    """
    return _read(bot)


def replace_modifiers(bot: "AlterBot", modifiers: dict[str, int]) -> None:
    """Write ``modifiers`` (the keys of :data:`INIT_MODIFIERS`) as the whole file, synchronously.

    The Karta Dovy throws the old set away and puts its own draws in its place
    in one write (``features/dova.py``).
    """
    bot.store.modifiers.save({key: int(modifiers.get(key, default)) for key, default in INIT_MODIFIERS.items()})
    log.info("Modifiers replaced: %s", modifiers)


async def init_modifiers(bot: "AlterBot") -> None:
    """Set every modifier back to 0 (after a boss fight, on ``!ResetBoss``)."""
    bot.store.modifiers.save(dict(INIT_MODIFIERS))
    log.info("Modifiers reset.")


async def load_modifiers(bot: "AlterBot") -> dict[str, int]:
    """The modifiers of the next boss; every key of :data:`INIT_MODIFIERS` is present.

    Should be called at the beginning of a fight.
    """
    modifiers = _read(bot)
    log.debug("Modifiers loaded: %s", modifiers)
    return modifiers


async def load_desc_modifiers(bot: "AlterBot") -> str:
    """The active modifiers as the "Dodatkowe statystyki" part of a boss/mob description."""
    lines = describe_modifiers(_read(bot))
    if not lines:
        return ""
    return "\n\nDodatkowe statystyki:" + "".join(lines)


def describe_modifiers(modifiers: dict[str, int]) -> list[str]:
    """One line (starting with a new line) per active modifier, as the boss embed's "Dodatkowe statystyki"
    shows them; also the Karta Dovy's new set (``features/dova.py``)."""
    lines: list[str] = []
    for key, value in modifiers.items():
        if value <= 0:
            continue
        if key == "hp_reduced_perc":
            lines.append(f"\n🔺 Życie jest zmniejszone o {value} %")
        elif key == "hp_boost_perc":
            lines.append(f"\n🔻 Życie jest zwiększone o {value} %")
        elif key == "drop_boost_perc":
            lines.append(f"\n🔺 Drop zwiększony o {value} %")
        elif key == "time_reduced_perc":
            lines.append(f"\n🔻 Czas na reakcję zmniejszony o {value} %")
        elif key == "time_increased_perc":
            lines.append(f"\n🔺 Czas na reakcję zwiększony o {value} %")
        elif key == "rarity_boost":
            lines.append(f"\n🔺 Rzadkość zwiększona o {value} {_levels(value)} (nie dotyczy potworów)")
        elif key == "points_boost":
            lines.append(f"\n🔺 Punkty za wygraną zwiększone o {value} (nie dotyczy potworów)")
        elif key == "player_id":
            lines.append("\n🔺 Bossem będzie gracz <@" + str(value) + ">")
        elif key == "ban_loser":
            lines.append("\n🔻 Przegrany zostanie zbanowany")
        elif key == COMMANDS_CHANGED:
            lines.append("\n🔀 Komendy w walce są zmienione (nie dotyczy mitycznego bossa)")
        elif key == GUARANTEED_PET_REWARD:
            lines.append("\n🔺 Zwycięzca na pewno dostanie jajko albo awans towarzysza (nie dotyczy potworów)")
        elif key == LOSS_COSTS_SCROLLS:
            # (No number - owner, the evening of 2026-12-01: "napisz, że ... straci część zwojów odrodzenia, bez
            # konkretnej liczby"; the loss's own message names what was taken: shrineperks.)
            lines.append("\n🔻 Przegrany straci część zwojów odrodzenia (nie dotyczy potworów)")
        elif key == LOSS_INJURES_PET:
            # (The shrine's marks: 🔺 a blessing, 🔻 a curse - owner, 2026-12-01: "wszystkie negatywne powinny
            # mieć po prostu strzałkę w dół, jak na przykład zredukowany czas reakcji".)
            lines.append("\n🔻 Po przegranej towarzysz zostanie ranny na jeden dzień (nie dotyczy potworów)")
    return lines


def _levels(value: int) -> str:
    """The word "poziom" in the form that goes with ``value``: 1 poziom, 2-4 poziomy, 5 poziomów (12-14 too).

    Stacked prayers - or a Karta Dovy drawing the boost twice - make it more than one.
    """
    value = abs(int(value))
    if value == 1:
        return "poziom"
    if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        return "poziomy"
    return "poziomów"


def add_modifier(modifiers: dict[str, int], modifier_name: str, value: int) -> dict[str, int]:
    """Add ``value`` to one modifier of ``modifiers`` (in place; also returned) - ``player_id`` is replaced.

    The one rule of how a drawn outcome lands in the set: a prayer
    (:func:`_apply`) and the Karta Dovy (``features/dova.py``) both use it.
    """
    if modifier_name not in INIT_MODIFIERS:
        raise KeyError(f"Unknown modifier {modifier_name!r} (known: {', '.join(INIT_MODIFIERS)}).")
    if modifier_name == "player_id":
        modifiers[modifier_name] = value  # an id is a value, not a counter
    else:
        modifiers[modifier_name] += value
    return modifiers


def _apply(bot: "AlterBot", modifier_name: str, value: int) -> dict[str, int]:
    """Read-modify-write without a single ``await``: two players cannot interleave."""
    if modifier_name not in INIT_MODIFIERS:
        raise KeyError(f"Unknown modifier {modifier_name!r} (known: {', '.join(INIT_MODIFIERS)}).")
    modifiers = add_modifier(_read(bot), modifier_name, value)
    bot.store.modifiers.save(modifiers)
    log.info("Modifier %s changed by %s -> %s", modifier_name, value, modifiers[modifier_name])
    return modifiers


async def modify_modifiers(bot: "AlterBot", modifier_name: str, value: int) -> None:
    """Add ``value`` to one modifier and save the file.

    ``player_id`` is the exception: the given id replaces the stored one.
    Raises ``KeyError`` for a name that is not a modifier.
    """
    _apply(bot, modifier_name, int(value))


# -- the shrine -------------------------------------------------------------------

async def spawn_modifier_shrine(scene: "Scene", *, view: discord.ui.View | None = None) -> Any:
    """Post the shrine of changes; returns the panel (the embed message).

    The event flags and the "Pomódl się" button (``view``) belong to the
    events cog, which also takes the button off once the shrine is used.
    """
    e_title = "🕯️ Kapliczka zmian! 🕯️"

    e_descr = 'Oto kapliczka zmian, która wpłynie na następnego bossa! '\
        'Jeśli chcesz wpłynąć na następnego bossa, to pomódl się przyciskiem pod tym postem '\
        'albo wpisując **!modlitwa**.\n\n'\
        f'*Tylko {patrons.SUPPORTERS_SHORT} ({patrons.SUPPORTERS_LONG}) znają odpowiednią modlitwę,'\
        ' ale każdy może skorzystać z błogosławieństw rzuconych na potwora.*'

    embed = discord.Embed(title=e_title, description=e_descr, color=SHRINE_COLOR)
    embed.set_thumbnail(url=SHRINE_THUMBNAIL)

    image = ASSETS_DIR / "events" / "shrines" / f"{random.randint(0, SHRINE_IMAGES - 1)}.png"
    if image.is_file():
        try:
            await scene.send(file_path=image)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the picture is decoration, the embed is the event
            log.warning("Could not post the shrine picture %s: %s: %s", image, type(exc).__name__, exc)
    else:
        log.warning("Shrine picture %s is missing; posting the shrine without it.", image)
    extra = {} if view is None else {"view": view}
    panel = await scene.send(embed=embed, **extra)
    log.info("Shrine spawned.")
    return panel


def _eligible(scene: "Scene", current: dict[str, int], leave_out: Iterable[str] = ()) -> list[str]:
    """Outcomes that can be drawn now.

    The legacy code drew again when it hit a one-off modifier that was already
    taken (a player already is the next boss / the ban is already on); drawing
    from the outcomes that are still possible gives the same odds without a loop.
    The changed commands are a one-off as well.  ``leave_out``: outcomes the
    caller does not want at all (the Karta Dovy on a boss already on the
    channel: the rarity and the player-boss could not change it any more).
    """
    skipped = set(leave_out)
    pool = []
    for name in RANDOM_POOL:
        if name in skipped:
            continue
        if name == "player_id" and (current["player_id"] != 0 or scene.author is None):
            continue
        if name == "ban_loser" and current["ban_loser"] != 0:
            continue
        if name == COMMANDS_CHANGED and current[COMMANDS_CHANGED] != 0:
            continue
        pool.append(name)
    return pool


def _rare_eligible(current: dict[str, int], leave_out: Iterable[str] = ()) -> list[str]:
    """The :data:`RARE_PERKS` that can be drawn now: one-offs, so not those already on."""
    skipped = set(leave_out)
    return [name for name in RARE_PERKS if name not in skipped and int(current.get(name, 0) or 0) == 0]


def draw_modifier(scene: "Scene", current: dict[str, int], *, leave_out: Iterable[str] = ()) -> tuple[str, int]:
    """Draw one outcome of a prayer for a boss whose set is ``current``: ``(name, value)``.  Synchronous.

    Each outcome that is still possible (:func:`_eligible`) is equally likely;
    the value comes from :data:`VALUE_RANGES` (1 for the one-off outcomes and
    ``reset_cd``, the praying player's id for ``player_id``).  Nothing is
    stored here: the caller writes it without an ``await`` in between, so two
    draws at the same moment cannot both take a one-off outcome.  The random
    numbers are drawn exactly as the legacy prayer drew them (one ``choice``,
    then a ``randint`` only for an outcome with a range).

    The :data:`RARE_PERKS` (value 1) come first, from their own roll
    (:func:`roll_rare`, each with :data:`RARE_WEIGHT` of an ordinary
    outcome's weight); when it does not hit, the legacy draw follows.
    """
    leave_out = tuple(leave_out)  # (asked twice)
    pool = _eligible(scene, current, leave_out)
    rare = roll_rare(len(pool), _rare_eligible(current, leave_out))
    if rare is not None:
        return rare, 1
    modifier = random.choice(pool)
    if modifier == "player_id":
        return modifier, int(scene.author.id)
    low_high = VALUE_RANGES.get(modifier)
    return modifier, (random.randint(*low_high) if low_high is not None else 1)


def prayer_text(modifier: str, value: int, *, sacrefice: bool = False) -> tuple[str, str]:
    """``(title, description)`` of the embed that announces a drawn outcome (a prayer / a sacrifice)."""
    if sacrefice:
        title = "Poświęcono towarzysza!"
        base_desc = "Poświęcenie sprawiło, że "
    else:
        title = 'Błogosławieństwo kapliczki!'
        base_desc = "Modlitwa w kapliczce sprawiła, że "

    if modifier == "hp_reduced_perc":
        desc = base_desc + \
            "następny boss i potwory **będą miały o " + str(value) + "% mniej życia!**"
    elif modifier == "hp_boost_perc":
        desc = base_desc + \
            "następny boss i potwory **będą miały o " + str(value) + "% więcej życia!**"
    elif modifier == "rarity_boost":
        desc = base_desc + \
            "następny boss **będzie o " + str(value) + " poziom rzadszy!**"
    elif modifier == "drop_boost_perc":
        desc = base_desc + \
            "następny boss **będzie miał o " + str(value) + "% rzadsze przedmioty!**"
    elif modifier == "player_id":
        desc = base_desc + \
            "**zostaniesz następnym bossem i potworami <@" + str(value) + ">!**"
    elif modifier == "ban_loser":
        desc = base_desc + \
            "**następny gracz, który przegra z bossem lub potworami zostanie zbanowany do następnego bossa!**"
    elif modifier == "time_reduced_perc":
        desc = base_desc + \
            "podczas walki z następnym bossem i potworami **będzie o " + str(value) + "% mniej czasu na reakcję!**"
    elif modifier == "time_increased_perc":
        desc = base_desc + \
            "podczas walki z następnym bossem i potworami **będzie o " + str(value) + "% więcej czasu na reakcję!**"
    elif modifier == "points_boost":
        desc = base_desc + \
            "za wygraną z kolejnym bossem **będzie o " + str(value) + " więcej punktów!**"
    elif modifier == COMMANDS_CHANGED:
        desc = base_desc + \
            "w walce z następnym bossem i potworami **obowiązują inne komendy!** " \
            "*(Nie dotyczy mitycznego bossa.)*"
    elif modifier == GUARANTEED_PET_REWARD:
        desc = base_desc + \
            "**zwycięzca następnego bossa na pewno dostanie jajko albo awans towarzysza!**"
    elif modifier == LOSS_COSTS_SCROLLS:
        desc = base_desc + \
            "**przegrany w walce z następnym bossem straci część zwojów odrodzenia!**"
    elif modifier == LOSS_INJURES_PET:
        desc = base_desc + \
            "**przegrany w walce z następnym bossem straci towarzysza na jeden dzień** - " \
            "towarzysz będzie ranny!"
    else:  # reset_cd
        desc = base_desc + \
            "**wszyscy bohaterowie są wypoczęci i mogą wyruszyć na polowanie!**"
    return title, desc


async def announce_modifier(scene: "Scene", modifier: str, value: int, *, sacrefice: bool = False,
                            view: Any = None) -> None:
    """Announce a drawn outcome that is already in force (the shrine's embed).  Never raises.

    A failed post must not make the caller treat the prayer as "did not
    happen" (and allow a second one): the owner is told what works instead.
    ``view``: buttons under the embed (the prayer's "Wróć do Panelu gry", :func:`random_modifiers`).
    """
    title, desc = prayer_text(modifier, value, sacrefice=sacrefice)
    embed = discord.Embed(title=title,
                          url='https://www.altermmo.pl/wp-content/uploads/Prayge.png',
                          description=desc, color=SHRINE_COLOR)
    embed.set_thumbnail(url=SHRINE_THUMBNAIL)
    embed.set_footer(text='Powodzenia!')
    try:
        await scene.send(embed=embed, **({"view": view} if view is not None else {}))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("Modifier %s applied but could not be announced: %s: %s",
                    modifier, type(exc).__name__, exc)
        await scene.bot.log_to_owner(f"Nie udało się ogłosić modyfikatora na kanale ({type(exc).__name__}). "
                                     f"Modyfikator działa: {desc}")


#: The first line of an announcement of several perks at once (owner, 2026-12-01; readable: one perk a line).
MSG_GENEROUS = "✨ **Kapliczka jest dziś hojna - aż {count} perki!**"
#: The flavour line under it (a prayer / a sacrifice).
MSG_GENEROUS_PRAYER = "*Modlitwa odmieniła następnego bossa:*"
MSG_GENEROUS_SACRIFICE = "*Poświęcenie odmieniło następnego bossa:*"


def prayer_text_many(drawn: Sequence[tuple[str, int]], *, sacrefice: bool = False) -> tuple[str, str]:
    """``(title, description)`` of the embed that announces several outcomes drawn at once.

    The readable form (owner, 2026-12-01): a header, one flavour line, then
    one short line per perk, each starting with its emoji - the lines the
    boss's embed shows (:func:`describe_modifiers`; :data:`RESET_CD_LINE` for
    a rest).
    """
    title, _ = prayer_text(drawn[0][0], drawn[0][1], sacrefice=sacrefice)
    lines = "".join(RESET_CD_LINE if name == RESET_CD else "".join(describe_modifiers({name: int(value)}))
                    for name, value in drawn)
    desc = (MSG_GENEROUS.format(count=len(drawn)) + "\n"
            + (MSG_GENEROUS_SACRIFICE if sacrefice else MSG_GENEROUS_PRAYER) + lines)
    return title, desc


async def announce_modifiers(scene: "Scene", drawn: Sequence[tuple[str, int]], *, sacrefice: bool = False,
                             view: Any = None) -> None:
    """Announce outcomes already in force: one of them as always, several in one embed.  Never raises."""
    if len(drawn) == 1:
        await announce_modifier(scene, drawn[0][0], drawn[0][1], sacrefice=sacrefice, view=view)
        return
    title, desc = prayer_text_many(drawn, sacrefice=sacrefice)
    embed = discord.Embed(title=title,
                          url='https://www.altermmo.pl/wp-content/uploads/Prayge.png',
                          description=desc, color=SHRINE_COLOR)
    embed.set_thumbnail(url=SHRINE_THUMBNAIL)
    embed.set_footer(text='Powodzenia!')
    try:
        await scene.send(embed=embed, **({"view": view} if view is not None else {}))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("Modifiers %s applied but could not be announced: %s: %s",
                    [name for name, _ in drawn], type(exc).__name__, exc)
        await scene.bot.log_to_owner(f"Nie udało się ogłosić modyfikatorów na kanale ({type(exc).__name__}). "
                                     f"Modyfikatory działają: {desc}")


async def random_modifiers(scene: "Scene", msg: bool = True, sacrefice: bool = False, *,
                           multi: bool | None = None, panel: bool = False) -> str:
    """Draw a random modifier for the next boss, save it and (``msg``) announce it.

    ``sacrefice`` (legacy spelling) only changes the wording: a pet was
    sacrificed instead of a prayer.  Returns the name of the (first) drawn
    modifier.  The draw (:func:`draw_modifier`) and the announcement
    (:func:`announce_modifier`) are shared with the Karta Dovy.

    ``multi``: whether this draw may bring 2-3 different perks at once
    (:func:`roll_count`, owner 2026-12-01); by default the announced draws
    may - a prayer and a sacrifice - and the silent ones (a skill gem's
    prayers) may not.  The first draw is exactly the draw there always was;
    the next ones leave out what was drawn and its opposite (``ash.OPPOSITES``:
    "+15 % życia" next to "-10 % życia" would undo each other).
    ``panel=True`` (the shrine's prayer - the event's end): "Wróć do Panelu gry"
    under the announcement (``shortcuts.panel_view``).
    """
    bot = scene.bot
    count = roll_count() if (msg if multi is None else multi) else 1
    drawn: list[tuple[str, int]] = []
    rest = False
    for _ in range(max(1, count)):
        current = _read(bot)
        taken = [name for name, _value in drawn]
        if taken:  # (nor the opposite of a perk drawn now: the owner's word on the Proch - features/ash.py)
            from .ash import OPPOSITES  # lazy: ash builds on this module
            taken += [OPPOSITES[name] for name in taken if name in OPPOSITES]
        if drawn and not (_eligible(scene, current, taken) or _rare_eligible(current, taken)):
            break  # (nothing different is left to draw)
        modifier, value = draw_modifier(scene, current, leave_out=taken)
        # The effect comes first and without an await between the draw and the
        # write, so two prayers at the same moment cannot both take a one-off modifier.
        if modifier == RESET_CD:
            rest = True
        else:
            _apply(bot, modifier, int(value))
        drawn.append((modifier, value))
    if len(drawn) > 1:
        log.info("Shrine: %d perks at once: %s", len(drawn), drawn)

    if rest:
        from . import daily  # lazy: daily imports this module
        await daily.clear_daily_file(bot)
        log.info("Shrine: daily hunting cooldown reset.")

    if msg:
        from . import shortcuts  # (lazily: the shortcuts reach the hub)

        await announce_modifiers(scene, drawn, sacrefice=sacrefice,
                                 view=shortcuts.panel_view(bot, scene.channel) if panel else None)
    return drawn[0][0]
