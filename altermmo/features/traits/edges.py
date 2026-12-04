"""The traits at the edges of a fight (owner, 2026-12-04): Pamiętliwy, Leń, Miksturoholik, Gaduła.

They act right before the countdown or once the fight is decided - never inside its rounds:

* **Miksturoholik** - with ``miksturoholik.chance_percent`` (25) right before a fight the companion drinks by
  itself ONE thing from its owner's backpack: a potion (one of the four kinds he holds and has not poured
  into this fight already) or the 100-letnie wino (not when a glass already works in this fight:
  ``wine.poured_now``) - a random one of what he holds, each kind equally likely.  It is used up exactly as
  drinking it would (``items.take``; a potion also joins ``fight.poured`` and the potions' "given back with
  the attempt" list, like one drunk with ``!mikstura``) and works in THIS fight (``potions.BONUS`` /
  ``wine.EXTRA_SLOW``).  The pre-fight line names what he drank; the wine's line - as every public line of
  the wine (``features/wine.py``) - never says what it does.  Nothing in the owner's test of a deity.
* **Pamiętliwy** - after a LOST fight ``pamietliwy.lost_slow`` (+10) in his next typed fight, after a WON one
  ``won_slow`` (-5): one "next fight note" (``core.add_note``, source ``pamietliwy``) - a new result
  overwrites it.  The note is PET-BOUND (the owner's rule "the trait works only for the companion at the
  player's side", 2026-12-04): it carries the pet's PET_ID and works only in a typed fight where that very
  pet is his present active pet; with another pet at his side (or it resting, injured, on a mission) it
  waits - and a given-back attempt keeps it, as before.  The closing message says what he remembers.
* **Leń** - after a fight it took part in (any result), ``len.rest_chance_percent`` (15) that it falls
  asleep for ``rest_hours`` (24): ``core.start_rest`` - an injury row, so it is out of play everywhere (no
  stats, no aura, no missions) - done at :meth:`core.TraitFight.close` (after the loot and the bond's shared
  day, which the sleep must not take).  The closing message says so (with the time it wakes up); the pet's
  window says "💤 Śpi" (``core.shown_injury``).  A pet the same lost fight injured already (the shrine's
  perk) does not fall asleep: no line, and ``start_rest`` refuses it too (the injury stays "Ranny").
  "Wypoczęty": the first fight with it at the side after the sleep ended (``fight.rest_ended``) gets
  ``rested_slow`` (+10) - pet-bound like the Pamiętliwy's note, and given back with a given-back attempt.
* **Gaduła** - flavour only: after a fight one ABSOLUTELY CRINGE line (the owner: "absolutnie cringe'owe i
  fatalne do słuchania") inside the closing message, at most ``gadula.per_day`` (1) a game day per player
  (``core.use_daily``).  The lines: :data:`GADULA_ANY` (any result), :data:`GADULA_WON`, :data:`GADULA_LOST`.

Every draw uses ``core.RNG``; every number comes from ``config/petTraits.json`` (``fight.number``); every slow
goes through ``core.add_slow`` (the clamp at -10) and is never multiplied by the bond.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import TYPE_CHECKING, Any, Iterable, MutableMapping

import discord

from . import core

if TYPE_CHECKING:  # pragma: no cover
    from ...bot import AlterBot

log = logging.getLogger(__name__)

MIKSTUROHOLIK, PAMIETLIWY, LEN, GADULA = "miksturoholik", "pamietliwy", "len", "gadula"
#: The "next fight note" sources (``core.add_note``).
NOTE_PAMIETLIWY = "pamietliwy"
#: The name of a pet whose row could not be read.
PET_FALLBACK = "Towarzysz"
#: A pet's name in a line is cut to this many characters (as ``pets._called``).
NAME_LIMIT = 60

# -- the texts ---------------------------------------------------------------------------------------

#: Before the countdown: the Miksturoholik drank a potion (``pet``, ``who``: the owner, ``name``: the potion,
#: ``bonus``).
MSG_DRANK_POTION = ("🍾 Miksturoholik **{pet}** dobrał się do sakwy gracza **{who}** i sam wypił: **{name}** - "
                    "działa w tej walce (+{bonus}%).")
#: ... the wine (never what it does - ``features/wine.py``).
MSG_DRANK_WINE = ("🍾 Miksturoholik **{pet}** dobrał się do sakwy gracza **{who}** i wychylił **100-letnie wino**. "
                  "Ktoś się jeszcze zdziwi...")
#: Before the countdown: the Leń slept and is "wypoczęty" (``pet``, ``who``, ``delta``: "+10%").
MSG_RESTED = "💤 **{pet}** (towarzysz gracza **{who}**) wstał wyspany - {delta} spowolnienia w tej walce!"
#: In the closing message: Pamiętliwy after a loss / a win (``pet``, ``delta``: "+10%" / "-5%").
MSG_REMEMBERS_LOSS = "🐘 **{pet}** zapamięta tę porażkę - w następnej walce {delta} spowolnienia."
MSG_REMEMBERS_WIN = "🐘 **{pet}** spoczywa na laurach po wygranej - w następnej walce {delta} spowolnienia."
#: ... the labels of the note (the next fight's line "🎭 **Ala**: +10% spowolnienia (...)").
LABEL_REMEMBERS_LOSS = "Pamiętliwy pamięta porażkę"
LABEL_REMEMBERS_WIN = "Pamiętliwy spoczął na laurach"
#: In the closing message: the Leń falls asleep (``pet``, ``when``: Discord's relative time, ``delta``).
MSG_FALLS_ASLEEP = ("💤 **{pet}** ziewa przeciągle i zasypia - wraca do walki {when} (do tego czasu nie pomaga). "
                    "Wyspany da {delta} spowolnienia w pierwszej walce.")
#: In the closing message: the Gaduła's line (``pet``, ``line``).
MSG_CHATTERBOX = "🗣️ **{pet}** nie może się powstrzymać: *„{line}”*"

#: The Gaduła's lines for any result.  The owner (2026-12-04): "teksty, które będzie wrzucał, daj absolutnie
#: cringe'owe i fatalne do słuchania" - awful puns, fake-deep quotes, boomer jokes, overacted pathos.
GADULA_ANY: tuple[str, ...] = (
    "Życie jest jak klawiatura - czasem trzeba nacisnąć Enter, żeby zacząć nowy rozdział. ✨",
    "Nieważne, ile razy upadasz. Ważne, ile razy wpisujesz komendę bez literówki. #motywacja",
    "Za moich czasów to bossowie byli twardsi, a słowa krótsze. I do lochu chodziło się pod górkę. W obie strony.",
    "Jestem jak Wi-Fi w pociągu - niby jestem, ale nikt na mnie nie liczy. 😔",
    "Co powiedział miecz do tarczy? „Ale z ciebie blokada”. Ba dum tss! 🥁",
    "Bądź jak spowolnienie - daj innym więcej czasu, a sobie więcej klasy. 🌸",
    "Słuchaj, a znasz ten o smoku, który poszedł do dentysty? Ja też nie, ale wymyślę go jutro.",
    "O ty w mordę jeża w kapciach na weselu u szwagra! Ale była walka! 🥳",
    "Wpisywać czy nie wpisywać - oto jest pytanie. Wpisywać. Odpowiedź zawsze brzmi: wpisywać.",
    "Jak mawiał mój dziadek: „Kto rano wstaje, ten bossa nie dostaje, bo boss pojawia się losowo”.",
    "Jesteś jak dobry drop - rzadki, cenny i trochę się Ciebie nie spodziewałem. 🥺👉👈",
    "Pamiętaj: każda literówka to tylko szansa na kolejną literówkę. 💪",
    "Ej, ej, ej. Wiesz, co jest lepsze od jednej walki? Dwie walki. A wiesz, co jest lepsze od dwóch? Dobra, nieważne.",
    "Gdybym miał złotówkę za każdą mądrą rzecz, którą powiedziałem, miałbym... jedną złotówkę. Tę.",
    "Hejka! Tu Twój towarzysz! Zostaw suba, łapkę w górę i kliknij dzwoneczek! 🔔",
    "Kto pyta, nie błądzi. Kto nie pyta, wpisuje słowo. Kto wpisuje słowo, ten... no, coś tam. Chyba.",
    "Moja babcia też by z tym potworem walczyła. Ale ona robi świetne pierogi, więc to inna liga.",
    "Byłeś dziś jak kawa - gorący, mocny i trochę gorzki, jak się pomylisz. ☕",
    "Słowo to tylko litery, które uwierzyły w siebie. 🌈",
    "Ja tu tylko sprzątam. Ale gdybym nie sprzątał, to bym walczył. Jak lew. Mały lew. Kotek, w sumie.",
    "Jeśli kiedyś poczujesz się samotny, pamiętaj: ja zawsze będę obok. Gadał. Bez przerwy. Na zawsze.",
    "Mówią, że milczenie jest złotem. Dlatego jestem biedny. 💸",
    "Jak to mówią w moich stronach: co nagle, to po diable, a co po bossie, to w trzosie. Nikt tak nie mówi. Ja tak mówię.",
    "Słyszałeś o potworze, który bał się klawiatury? Miał *klawiszofobię*. Sam wymyśliłem to słowo. Jestem geniuszem.",
    "Uwaga, mówię coś głębokiego: potwór też człowiek. Znaczy nie. Ale gdyby był, to by mu było smutno.",
    "Tylko nie mów nikomu, ale pod tym futrem bije serce poety. *Ty klikasz, ja patrzę, świat się kręci - "
    "piękne są te nasze chęci.*",
    "Nie jestem gadułą. Jestem *storytellerem z pasją*. To różnica. Duża różnica. Opowiedzieć Ci o niej?",
    "Wiesz, jaki jest ulubiony taniec szkieletu? Kościotrup-step. Nie śmiej się tak głośno, ludzie patrzą.",
    "Carpe diem, jak mawiali starożytni. Czyli: łap dzień. Albo karpia. Łacina to trudny język.",
)
#: ... after a won fight.
GADULA_WON: tuple[str, ...] = (
    "Ten potwór to chyba informatyk - bo się zawiesił. I już się nie odwiesi. Rozumiesz? NIE? Ja też nie.",
    "Kiedy przeciwnik pada, a Ty stoisz... to nie Ty wygrałeś. To wygrała przyjaźń. I ja. Głównie ja.",
    "Ten potwór miał tyle charakteru, co bułka bez masła. A ja mam charakter. Gaduła, na przykład.",
    "Patrzę na to pobojowisko i myślę: jakie to piękne. Jak zachód słońca. Nad stertą kości. 🌅",
    "Z tym potworem było jak z poniedziałkiem - nikt go nie chciał, ale i tak przyszedł. I poszedł. Hehe.",
    "Wiesz, dlaczego szkielet nie walczył do końca? Bo nie miał do tego... serca. HAHAHAHA. Ha. Ha... ha.",
    "Ta walka była jak dobry serial: za długa, za głośna i z otwartym zakończeniem. Czekam na drugi sezon. 🍿",
    "Tak trochę czuję, że ten potwór nie był gotowy na nasz *vibe*. Sorry not sorry. 😎",
)
#: ... after a lost fight.
GADULA_LOST: tuple[str, ...] = (
    "Przegrać to nie wstyd. Wstyd to przegrać i nie wrzucić potem cytatu. Więc: „Porażka to sukces, który się zgubił”. 🙏",
    "No cóż. Jak mawiał mój wujek po weselu: „Jutro też jest dzień”. Potem spał do czwartku.",
    "Nie przegraliśmy. Po prostu wygraliśmy inaczej. Na odwrót.",
    "Potwór 1, my 0. Ale w sercach, mój drogi, w sercach jest remis. 💔",
    "To nie Ty byłeś za wolny. To świat był za szybki. 🌍✨",
    "Nie płacz, że się skończyło. Uśmiechnij się, że się wydarzyło. A potem i tak płacz, bo wpisałeś za wolno.",
)


# -- small helpers -------------------------------------------------------------------------------------

def _signed(value: float) -> str:
    return ("+" if value > 0 else "") + core.polish_number(value) + "%"


def _escaped(text: Any) -> str:
    """A pet's name for a public line: cut to :data:`NAME_LIMIT`, markdown and mentions escaped (the closing
    message of a lost fight allows the mentions of the players it names)."""
    name = str(text or "").strip()[:NAME_LIMIT]
    return discord.utils.escape_mentions(discord.utils.escape_markdown(name)) or PET_FALLBACK


_SQL_PET_NAMES = "SELECT PET_ID, PET_NAME FROM PETS WHERE PET_ID = ANY($1::numeric[])"


async def _pet_names(bot: "AlterBot", pet_ids: Iterable[int]) -> dict[int, str]:
    """``{PET_ID: name (markdown escaped)}`` of these pets (one statement); {} when it cannot be read.  Never raises."""
    wanted = sorted({int(pet_id) for pet_id in pet_ids if int(pet_id) > 0})
    if not wanted:
        return {}
    try:
        rows = await bot.db.fetch(_SQL_PET_NAMES, wanted)
        return {int(row["pet_id"]): _escaped(row["pet_name"]) for row in rows}
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a name is cosmetic
        log.info("Traits: the names of the pets %s could not be read (%s: %s).", wanted, type(exc).__name__, exc)
        return {}


async def _names_of(fight: core.TraitFight, player_ids: Iterable[int]) -> dict[int, str]:
    """``{player id: his present pet's name}`` (the fallback name for an unreadable one)."""
    player_ids = list(player_ids)
    names = await _pet_names(fight.bot, [fight.pet_ids.get(player_id, 0) for player_id in player_ids])
    return {player_id: names.get(fight.pet_ids.get(player_id, 0), PET_FALLBACK) for player_id in player_ids}


def _hit(fight: core.TraitFight, trait_id: str, key: str) -> bool:
    """One roll of the traits' own die against ``trait_id``'s ``key`` (percent)."""
    chance = fight.number(trait_id, key)
    return chance > 0 and core.RNG.random() * 100 < chance


# -- before the countdown ------------------------------------------------------------------------------

@core.register_before(core.ORDER_DRINKS)
async def _miksturoholik(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Miksturoholik: with ``chance_percent`` he drinks one potion or the wine of his owner's backpack."""
    if not fight.consume:
        return
    for player in fight.holders(MIKSTUROHOLIK):
        player_id = core._pid(player)
        if player_id in pets and _hit(fight, MIKSTUROHOLIK, "chance_percent"):
            await _drink_one(fight, player, pets)


async def _drink_one(fight: core.TraitFight, player: Any, pets: MutableMapping[int, dict[str, Any]]) -> None:
    from .. import items, potions, wine  # (lazily)

    bot, player_id = fight.bot, core._pid(player)
    try:
        if not await items.table_ready(bot):
            return
        held = await items.counts(bot, player_id)
        poured = {kind.item for kind in fight.poured.get(player_id, [])}
        choices = [kind.item for kind in potions.KINDS if held.get(kind.item, 0) > 0 and kind.item not in poured]
        if held.get(items.WINE, 0) > 0 and not wine.poured_now(player_id):
            choices.append(items.WINE)
        if not choices:
            log.info("Traits: the Miksturoholik of %s found nothing to drink.", player_id)
            return
        key = core.RNG.choice(choices)
        if await items.take(bot, player_id, key) is None:
            return                                   # (just used up elsewhere: nothing drunk)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - taken or not: the fight goes on without it
        log.warning("Traits: the Miksturoholik of %s could not drink (%s: %s).", player_id, type(exc).__name__, exc)
        return
    stats = pets[player_id]
    pet = (await _names_of(fight, [player_id]))[player_id]
    who = core._display(player)
    if key == items.WINE:
        core.add_slow(stats, wine.EXTRA_SLOW, fight.config)
        fight.lines.append(MSG_DRANK_WINE.format(pet=pet, who=who))
    else:
        kind = potions.BY_ITEM[key]
        if kind.stat == "SLOW_PERC":
            core.add_slow(stats, potions.BONUS, fight.config)
        else:
            core.add_stat(stats, kind.stat, potions.BONUS)
        fight.poured.setdefault(player_id, []).append(kind)
        tracked = potions._TRACKED.get()     # (a given-back attempt gives it back - as one drunk with !mikstura)
        if tracked is not None:
            tracked.setdefault(player_id, []).append(kind)
        fight.lines.append(MSG_DRANK_POTION.format(pet=pet, who=who, name=items.BY_KEY[key].name,
                                                   bonus=potions.BONUS))
    log.info("Traits: the Miksturoholik of %s drank a %s for this %s fight.", player_id, key, fight.kind)


@core.register_before(core.ORDER_FLAT)
async def _rested(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Leń "wypoczęty": the first fight with it at the side after its sleep ended: ``rested_slow``."""
    rested = [player_id for player_id in fight.rest_ended if player_id in pets]
    if not rested:
        return
    delta = fight.number(LEN, "rested_slow")
    names = await _names_of(fight, rested)
    for player_id in rested:
        core.add_slow(pets[player_id], delta, fight.config)
        fight.lines.append(MSG_RESTED.format(pet=names[player_id], who=core._display(fight.member(player_id)),
                                             delta=_signed(delta)))
        log.info("Traits: the Leń of %s is rested: %+g slow in this fight.", player_id, delta)


# -- once the fight is decided -------------------------------------------------------------------------

@core.register_after(core.ORDER_FLAT)
async def _pamietliwy(fight: core.TraitFight, outcome: core.FightOutcome) -> None:
    """Pamiętliwy: the result leaves a note for the next fight (a new one overwrites the old)."""
    holders = [core._pid(player) for player in fight.holders(PAMIETLIWY)]
    if not holders:
        return
    names = await _names_of(fight, holders)
    for player_id in holders:
        won = bool(outcome.won.get(player_id))
        delta = fight.number(PAMIETLIWY, "won_slow" if won else "lost_slow")
        if not delta:
            core.drop_note(fight.bot, player_id, NOTE_PAMIETLIWY)
            continue
        label = LABEL_REMEMBERS_WIN if won else LABEL_REMEMBERS_LOSS
        pet_id = fight.pet_ids.get(player_id, 0)          # (pet-bound: works only with this pet at his side)
        if core.add_note(fight.bot, player_id, NOTE_PAMIETLIWY, delta, label, pet_id=pet_id):
            text = MSG_REMEMBERS_WIN if won else MSG_REMEMBERS_LOSS
            outcome.lines.setdefault(player_id, []).append(text.format(pet=names[player_id], delta=_signed(delta)))


@core.register_after(core.ORDER_FLAT + 10)
async def _len(fight: core.TraitFight, outcome: core.FightOutcome) -> None:
    """Leń: with ``rest_chance_percent`` it falls asleep for ``rest_hours`` - at the fight's close."""
    from .. import shrineperks  # (lazily)

    sleepy = [core._pid(player) for player in fight.holders(LEN)
              if fight.pet_ids.get(core._pid(player), 0) > 0 and _hit(fight, LEN, "rest_chance_percent")]
    if not sleepy or not await shrineperks.table_ready(fight.bot):
        return
    # (A pet this lost fight injured already - the shrine's perk, before the closing message - stays "Ranny".)
    sleepy = [player_id for player_id in sleepy
              if await shrineperks.injured_until(fight.bot, fight.pet_ids[player_id]) is None]
    if not sleepy:
        return
    hours = max(1, int(math.ceil(fight.number(LEN, "rest_hours"))))
    delta = fight.number(LEN, "rested_slow")
    names = await _names_of(fight, sleepy)
    for player_id in sleepy:
        fight.defer(core.start_rest, fight.bot, player_id, fight.pet_ids[player_id], hours)
        outcome.lines.setdefault(player_id, []).append(MSG_FALLS_ASLEEP.format(
            pet=names[player_id], when=_when(hours * 3600), delta=_signed(delta)))
        log.info("Traits: the Leń of %s falls asleep for %s h after this %s fight.", player_id, hours, fight.kind)


def _when(seconds: float) -> str:
    from ...core import ui  # (lazily)

    return ui.when(seconds)


@core.register_after(core.ORDER_FACTOR)
async def _gadula(fight: core.TraitFight, outcome: core.FightOutcome) -> None:
    """Gaduła: one cringe line in the closing message, at most ``per_day`` a game day per player."""
    holders = [core._pid(player) for player in fight.holders(GADULA)]
    if not holders:
        return
    per_day = max(0, int(fight.number(GADULA, "per_day")))
    talking = [player_id for player_id in holders if per_day and core.use_daily(fight.bot, GADULA, player_id, per_day)]
    if not talking:
        return
    names = await _names_of(fight, talking)
    for player_id in talking:
        pool = GADULA_ANY + (GADULA_WON if outcome.won.get(player_id) else GADULA_LOST)
        outcome.lines.setdefault(player_id, []).append(MSG_CHATTERBOX.format(pet=names[player_id],
                                                                             line=core.RNG.choice(pool)))
