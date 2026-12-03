"""The Żniwiarz (the Reaper): after a sacrifice he may come for the pet's soul - a fight of buttons.

Owner's request of 2026-11-30 (in Polish, paraphrased): a picture of a reaper
("Kościana dłoń żniwiarza na ołtarzu") comes with a low chance, about 1 %, at
every sacrifice of a pet; more for a Shiny or Ultra Shiny pet, more still for
a mythic one.  The fight is different: several rounds, each a set of buttons
with many emoji, and the player must click the skull (or the bones - "z
czaszką lub kośćmi różnie"); every round says WHAT to click - it is about a
quick eye.  He asked how fast the clicks travel, so that nobody feels a lag.
Only the Reaper drops the new item, the Proch poświęcenia
(``items.ASH``; what it does is ``features/ash.py``).

How it works (MY defaults - the architect's, 2026-11-30 - are marked "default"
and are tunable in ``config/reaperConfig.json``, read live, :func:`load_config`):

* **the roll** - every committed sacrifice (``pets._sacrificed``: ``!porzucam``,
  the pet panel's "Porzuć", the mine's egg sacrifice and egg swap) calls
  :func:`after_sacrifice` with the class of the pet that was really deleted
  (``DELETE ... RETURNING``; a non-supporter's egg in the mine: the egg's own
  class).  Default chances: ordinary 1 %, Shiny 2 %, Ultra Shiny 4 %, mythic
  10 %.  The roll is :func:`roll` with a private generator (the game's global
  ``random`` is left alone); it never raises and never makes the sacrifice
  wait: a hit starts the Reaper in the background;
* **only the sacrificer** fights him (he came for that pet's soul; nobody may
  snipe it), and **one Reaper at a time** - a second hit while one waits or
  plays is dropped (a log line);
* **when he shows himself** (:func:`why_not_free`): nothing holds the channel
  (busy), no typed fight is on, the boss is not coming (PRE_SPAWN) or being
  fought (ENGAGED / FIGHTING) - a boss standing unclaimed (VISIBLE) does NOT stop
  him: an attack meanwhile gets the busy notice as during every event, and a
  summoned boss whose stay ends leaves after him (``BossCycle._phase_visible``)
  - and no event is open, except the chest, the shrine and the merchant, which
  he closes exactly as the next random event does.  The mine is never closed by
  him: he waits until it is over.  Not free: he WAITS (in memory; a restart
  forgets him - the first log line of the wait says so), looking every
  :data:`WAIT_POLL` s, at most ``max_wait_seconds`` (default 900); then he
  simply never comes (a log line; nothing is taken from anybody).  The time
  while the open mine is the ONLY thing in his way does not count (review
  2026-11-30: a mine nobody enters lives until the next event slot, longer
  than his wait; its life is bounded by that slot, the boss and the
  tournament).  The event loop's slot yields to a waiting Reaper who could
  take the channel at once (``EventsCog.run_one_event``) - a passive event is
  never opened only for him to close it a few seconds later.  A player who
  became a fallen hunter meanwhile (cannot write on the channel) is not
  visited: he leaves without a word and closes nothing;
* **the appearance** - one message: the player's mention, the picture
  (``assets/events/reaper/0.*``, looked up every time: a new picture works
  without a restart), the challenge and the "Stań do walki" button only he may
  click, for ``accept_seconds`` (default 60).  No click: he leaves with the
  soul, nothing lost.  The whole appearance and fight hold the channel as the
  event ``EventType.REAPER`` (never drawn by the event loop); the channel is
  NOT cleared (the Reaper continues the story of the sacrifice);
* **the fight** (:class:`_Fight`) - a one-line countdown ("Walka za 3... 2...
  1...") that becomes the fight message; default 5 rounds of 15 / 20 / 25 /
  25 / 25 buttons (5 in a row; 25 is Discord's most), 7 / 6 / 6 / 5 / 5 s,
  from the third round on the other two skull emoji are among the decoys (read
  what to click!).  The target is 💀 "czaszkę", ☠️ "trupią główkę" or 🦴 "kość",
  never the same twice in a row.  A wrong click or no click in time loses -
  unless the player carries a Nieuchwytny pył: the owner's rule, his first
  mistake or missed turn in any fight is forgiven and one pył is used up (the
  round is repeated with a fresh layout).  Lost: the last layout stays, its
  buttons disabled, the clicked one red, the right one green;
* **the speed** (the owner's question): every next round is shown by the
  click's OWN answer - ``interaction.response.edit_message``, one call that
  acknowledges the click and shows the new layout - with no database work
  before it; nothing else is posted between the rounds.  Clicks are judged by
  Discord's clock only: the reaction is Discord's stamp of the click minus
  Discord's stamp of the layout (the edit's ``edited_at``), allowed up to the
  limit plus ``challenge.TOLERANCE``; the bot listens :data:`LISTEN_GRACE` s
  longer (``challenge.MAX_GRACE``: a click cannot be found later in the
  channel's history like a typed answer) so that a click merely delivered late
  still counts - one that comes even later is written into the journal as such
  (the lag answer says so).  A click made faster than :data:`STALE_REACTION`
  was aimed at the layout before (or is a blind double click) and does not
  count - measured from the earliest moment the layout could have appeared
  when its stamp may be late (:attr:`Layout.earliest`; review 2026-11-30).  A
  round the bot could not show, or whose timeout fell into a dropped
  connection or a stalled event loop, is repeated; :data:`challenge.MAX_CONSECUTIVE_DISRUPTIONS` in a row end
  the fight without a loser;
* **the prize** - stored first (``items.grant``, never retried; a failure
  pings the owner with the ``!DajPrzedmiot`` line), told afterwards, once per
  Reaper; then a normal monster drop like a won game of Dova's cups (default
  rarity 2, boost 20..55 %);
* **the fight journal** (``core/fightlog.py``): kind ``reaper``, every round
  with its target, layout stamp, click stamp, reaction, outcome and the time
  from the click to the next layout by Discord's clock - the answer to the
  owner's question, ``tools/fight_lag_report.py`` prints it;
* ``!SpawnReaper [@gracz]`` (administrators, ``cogs/events.py``) brings him
  through the same path as a hit (class "" for the texts).

Buttons whose keys change from round to round: discord.py 2.7.1 stops
dispatching a key once an edit has removed it, and does not know a new key
until the edit's answer has come back - :func:`answer_orphan` (wired in
``EventsCog.on_interaction``) acknowledges such clicks, and hands a click on
the layout being shown to the fight (a quick player must never lose a click
because Discord's answer to the bot was slow).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

import discord

from ..core import challenge, fightlog, io, timing, ui
from ..core.state import BossPhase, EventType
from ..settings import ASSETS_DIR, CONFIG_DIR
from . import daily, godshards, items, shortcuts

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

CONFIG_FILE = CONFIG_DIR / "reaperConfig.json"
#: Where the owner's picture is: ``0.png`` (or .jpg/.jpeg/.webp/.gif), looked up every time.
PICTURES_DIR = ASSETS_DIR / "events" / "reaper"
PICTURE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")

COLOUR = 0x8B1A1A
#: The appearance's title; the fight's message has its own (no 💀 right above "kliknij trupią główkę ☠️" -
#: owner's screenshots, 2026-11-30).
TITLE = "💀 Żniwiarz"
FIGHT_TITLE = "⚔️ Walka ze Żniwiarzem"
#: Button keys: ``reaper:accept`` under the appearance, ``reaper:<layout>:<button>`` in the fight
#: (``<layout>`` counts every layout shown in the fight - a repeated round gets a new one).
KEY_PREFIX = "reaper:"
ACCEPT_KEY = KEY_PREFIX + "accept"
ACCEPT_LABEL = "Stań do walki"
ACCEPT_EMOJI = "⚔️"
#: Discord's most buttons under a message (5 rows of 5).
MAX_BUTTONS, ROW_BUTTONS = 25, 5

#: Seconds between the sacrifice's own messages and the Reaper (default; a dramatic pause).
APPEAR_PAUSE = 2.0
#: How often (seconds) a waiting Reaper looks whether the channel is free.
WAIT_POLL = 3.0
#: A click this soon (Discord's clock) after its layout was shown was aimed at the layout before
#: - or is a blind double click: no human finds a skull among 15 buttons in 0.2 s.  Acknowledged only.
STALE_REACTION = 0.2
#: How long a round listens after its limit (seconds): the most ``challenge`` ever gives a typed
#: round - a click cannot be recovered from the channel's history like a late typed answer (review
#: 2026-11-30).  Whether a click was in time is still decided by Discord's clock alone.
LISTEN_GRACE = challenge.MAX_GRACE
#: An orphan click (a key discord.py does not dispatch) is looked at this long after it came: the
#: view's own handling of a click it does know is scheduled first and must have marked it by then.
ORPHAN_SETTLE = 0.05
#: How long the fight's message keeps answering clicks still on their way after the end (seconds).
AFTERGLOW = 10.0
#: A Discord call of the fight: attempts and the longest one attempt may take (seconds).
EDIT_ATTEMPTS, EDIT_TIMEOUT = 3, 15.0

#: Open events the Reaper closes the way the next random event does (the mine he waits for).
CLOSES = (EventType.CHEST, EventType.SHRINE, EventType.MERCHANT)
#: Boss phases in which he may show himself.
FREE_PHASES = (BossPhase.IDLE, BossPhase.SCHEDULED, BossPhase.WAITING, BossPhase.VISIBLE)

#: Pet classes (``petcards.tier_of``) by the names of the config file.
CLASS_KEYS: Mapping[str, str] = {"zwykly": "", "shiny": "S", "ultra_shiny": "U", "mityczny": "M"}

# -- texts --------------------------------------------------------------------------------------

MSG_APPEAR = ("Ołtarz jeszcze nie ostygł, gdy z mroku wyłania się **Żniwiarz**. Kościstą dłoń kładzie na kamieniu, "
              "na którym przed chwilą złożono w ofierze towarzysza, i powoli odwraca kaptur w Twoją stronę, "
              "<@{player_id}>.")
#: When he came after waiting for the channel.
MSG_APPEAR_LATE = ("Z mroku wyłania się **Żniwiarz**. Przyszedł po duszę towarzysza, którego niedawno złożono "
                   "w ofierze na ołtarzu, i powoli odwraca kaptur w Twoją stronę, <@{player_id}>.")
#: A line for a soul of a better class (default flavour; nothing for an ordinary pet).
MSG_SOUL: Mapping[str, str] = {
    "S": "*Lśniąca dusza - takich Żniwiarz nie przepuszcza.*",
    "U": "*Dusza jasna jak gwiazda - takie zdarzają się rzadko.*",
    "M": "*Mityczna dusza. Nawet Żniwiarz rzadko takie widuje.*",
}
#: The challenge and the rules (shown until the fight is over; gone when nobody accepted).
#: (One rule a line - owner, 2026-12-01: "w bardziej przystępnej formie, żeby łatwo to przeczytać"; a "- "
#: bullet, the whole rule bold, no emoji in front - the owner's evening corrections.)
MSG_CHALLENGE = ("*Dusze należą do mnie. Chcesz coś ode mnie dostać? Pokaż, że w ciemności widzisz lepiej niż ja.*"
                 "\n\n- **W każdej rundzie Żniwiarz wskaże czaszkę 💀, trupią główkę ☠️ albo kość 🦴**"
                 "\n- **Znajdź ją wśród przycisków i kliknij, zanim minie czas**"
                 "\n- **Jedna pomyłka albo spóźnienie - Żniwiarz odchodzi z duszą, a Ty z niczym**")
#: Only while the button is there (Discord's live "za minutę").
MSG_ACCEPT_UNTIL = "Kliknij **Stań do walki** - czas mija {when}."
MSG_ACCEPTED = "⚔️ <@{player_id}> staje do walki!"
#: Nobody accepted: the opening stays, the challenge and the rules go.
MSG_NOT_ACCEPTED = "*Żniwiarz czekał na próżno. Zabiera duszę i rozpływa się w mroku.*"
#: The countdown in one line (owner's rule); the same message becomes the fight.
COUNTDOWN: tuple[tuple[str, float], ...] = (("Walka za 3...", 1.0), ("2...", 1.0), ("1...", 1.0))

MSG_ROUND = "**Runda {number}/{total}** - kliknij **{what}** {emoji} (masz {seconds} s)"
LINE_CORRECT = "✅ Runda {number}: {emoji} w {time} s"
LINE_SAVED = ("✨ Runda {number}: pomyłka, ale **Nieuchwytny pył** rozwiewa się w powietrzu - nic się nie stało! "
              "Jeszcze raz.")
LINE_SAVED_SLOW = ("✨ Runda {number}: za wolno, ale **Nieuchwytny pył** rozwiewa się w powietrzu - nic się nie "
                   "stało! Jeszcze raz.")
#: (Also when the bot itself stalled: "połączenie" covers both sides.)
LINE_DISRUPTED = "⚡ Runda {number}: połączenie się zacięło - ta próba się nie liczy. Jeszcze raz."
LINE_WRONG = "❌ Runda {number}: {clicked} zamiast {emoji}"
#: A click after the limit: on the right button (``{emoji}`` the target) / on a wrong one.
LINE_LATE = "⌛ Runda {number}: {emoji} dopiero po {time} s"
LINE_LATE_WRONG = "⌛ Runda {number}: {clicked} zamiast {emoji}, do tego dopiero po {time} s"
LINE_TIMEOUT = "⌛ Runda {number}: zabrakło czasu"
MSG_LOST_WRONG = "❌ **To nie to!** Żniwiarz zabiera duszę i rozpływa się w mroku."
MSG_LOST_SLOW = "⌛ **Za wolno!** Żniwiarz zabiera duszę i rozpływa się w mroku."
MSG_WON = "🏆 **Wszystkie rundy zaliczone!**"
MSG_INTERRUPTED = "Żniwiarz rozpływa się w mroku - coś zakłóciło walkę."

MSG_PRIZE_HEAD = "Żniwiarz cofa kościstą dłoń. *Masz bystre oko, śmiertelniku...*"
MSG_PRIZE = (MSG_PRIZE_HEAD + " Na ołtarzu zostaje garść szarego prochu: {emoji} **{name}** trafia do Twojej "
             "sakwy, <@{player_id}>. " + items.DROP_HINT)

#: To the owner.
LOG_PRIZE_UNSURE = ("Żniwiarz: **Proch poświęcenia** gracza <@{player_id}> mógł nie trafić do sakwy - baza danych "
                    "nie odpowiedziała (`{error}`). Sprawdź PLAYER_ITEMS i w razie potrzeby daj go: "
                    "`!DajPrzedmiot @gracz proch poświęcenia 1`")
LOG_PRIZE_NO_STORE = ("Żniwiarz: gracz <@{player_id}> wygrał, ale tabeli przedmiotów (PLAYER_ITEMS) nie ma - "
                      "**Proch poświęcenia** nie został wydany. Daj go ręcznie: "
                      "`!DajPrzedmiot @gracz proch poświęcenia 1`")
LOG_LOOT_FAILED = ("Żniwiarz: łup gracza <@{player_id}> po wygranej przerwał błąd (`{error}`) - sprawdź w logu, "
                   "co dostał.")
LOG_INTERRUPTED = ("Żniwiarz: walka gracza <@{player_id}> przerwana - {count} rundy z rzędu zakłócone "
                   "(połączenie z Discordem albo opóźnienia bota). Nikt nic nie stracił.")
LOG_FAILED = "Żniwiarz przerwany przez błąd (gracz <@{player_id}>): `{error}` - sprawdź log."
LOG_CONFIG = ("Żniwiarz: plik `config/reaperConfig.json` ma błędy - {problems}. Do czasu poprawki obowiązują tam "
              "wartości domyślne.")
#: ``!SpawnReaper`` (administrators).
MSG_SPAWN_COMING = ("Żniwiarz przyjdzie po <@{player_id}>, gdy tylko kanał bossa będzie wolny (czeka najwyżej "
                    "{minutes} min).")
MSG_SPAWN_ALREADY = "Żniwiarz już przyszedł albo czeka na wolny kanał - naraz może być tylko jeden."

NO_MENTIONS = discord.AllowedMentions.none()
#: An embed's description may not be empty.
EMPTY = "\N{ZERO WIDTH SPACE}"


# -- the config ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class RoundRule:
    """One round of the fight: how many buttons, how many seconds, the other skulls among the decoys or not."""

    buttons: int
    seconds: float
    skull_decoys: bool


@dataclass(frozen=True)
class Config:
    #: Chance in percent by the class of the sacrificed pet ("" ordinary, "S", "U", "M").
    chance_percent: Mapping[str, float]
    accept_seconds: float
    max_wait_seconds: float
    rounds: tuple[RoundRule, ...]
    loot_rarity: int
    boost_min: int
    boost_max: int

    def chance(self, tier: str) -> float:
        return float(self.chance_percent.get(tier or "", self.chance_percent.get("", 0.0)))


#: The built-in defaults (the shipped file holds the same numbers).
DEFAULTS = Config(
    chance_percent={"": 1.0, "S": 2.0, "U": 4.0, "M": 10.0},
    accept_seconds=60.0,
    max_wait_seconds=900.0,
    rounds=(RoundRule(15, 7.0, False), RoundRule(20, 6.0, False), RoundRule(25, 6.0, True),
            RoundRule(25, 5.0, True), RoundRule(25, 5.0, True)),
    loot_rarity=2, boost_min=20, boost_max=55,
)
#: The limits a value of the file must keep (else the default is used and the owner is told).
LIMITS: Mapping[str, tuple[float, float]] = {
    "chance_percent": (0.0, 100.0), "accept_seconds": (5.0, 600.0), "max_wait_seconds": (0.0, 7200.0),
    "buttons": (2, MAX_BUTTONS), "seconds": (1.0, 60.0), "rarity": (0, 2), "boost": (0, 200),
}
MAX_ROUNDS = 10


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def parse(raw: Any) -> tuple[Config, list[str]]:
    """The usable config of a decoded file and what was wrong with it (Polish, for the owner).

    A value that is missing or wrong falls back to its default; nothing raises.
    """
    problems: list[str] = []
    if not isinstance(raw, dict):
        return DEFAULTS, ["plik musi zawierać obiekt JSON"]

    def ranged(where: str, value: Any, limits: tuple[float, float], default: float, *, whole: bool = False) -> float:
        number = _number(value)
        low, high = limits
        if number is None or not low <= number <= high or (whole and not number.is_integer()):
            problems.append(f"`{where}`: {value!r} (dozwolone {low:g}-{high:g})")
            return default
        return number

    chances = dict(DEFAULTS.chance_percent)
    section = raw.get("chance_percent", {})
    if not isinstance(section, dict):
        problems.append("`chance_percent` musi być obiektem")
        section = {}
    for name, tier in CLASS_KEYS.items():
        if name in section:
            chances[tier] = ranged(f"chance_percent.{name}", section[name], LIMITS["chance_percent"], chances[tier])
    for name in section:
        if name not in CLASS_KEYS:
            problems.append(f"`chance_percent.{name}`: nieznana klasa (znane: {', '.join(CLASS_KEYS)})")

    accept = ranged("accept_seconds", raw.get("accept_seconds", DEFAULTS.accept_seconds), LIMITS["accept_seconds"],
                    DEFAULTS.accept_seconds)
    wait = ranged("max_wait_seconds", raw.get("max_wait_seconds", DEFAULTS.max_wait_seconds),
                  LIMITS["max_wait_seconds"], DEFAULTS.max_wait_seconds)

    rounds = DEFAULTS.rounds
    listed = raw.get("rounds", None)
    if listed is not None:
        if not isinstance(listed, list) or not 1 <= len(listed) <= MAX_ROUNDS:
            problems.append(f"`rounds`: lista od 1 do {MAX_ROUNDS} rund")
        else:
            parsed: list[RoundRule] = []
            for number, entry in enumerate(listed, 1):
                fallback = DEFAULTS.rounds[min(number, len(DEFAULTS.rounds)) - 1]
                if not isinstance(entry, dict):
                    problems.append(f"`rounds[{number}]` musi być obiektem")
                    parsed.append(fallback)
                    continue
                buttons = ranged(f"rounds[{number}].buttons", entry.get("buttons", fallback.buttons),
                                 LIMITS["buttons"], fallback.buttons, whole=True)
                seconds = ranged(f"rounds[{number}].seconds", entry.get("seconds", fallback.seconds),
                                 LIMITS["seconds"], fallback.seconds)
                decoys = entry.get("skull_decoys", fallback.skull_decoys)
                if not isinstance(decoys, bool):
                    problems.append(f"`rounds[{number}].skull_decoys`: {decoys!r} (true albo false)")
                    decoys = fallback.skull_decoys
                parsed.append(RoundRule(int(buttons), seconds, decoys))
            rounds = tuple(parsed)

    loot = raw.get("loot", {})
    if not isinstance(loot, dict):
        problems.append("`loot` musi być obiektem")
        loot = {}
    rarity = ranged("loot.rarity", loot.get("rarity", DEFAULTS.loot_rarity), LIMITS["rarity"], DEFAULTS.loot_rarity,
                    whole=True)
    low = ranged("loot.boost_min", loot.get("boost_min", DEFAULTS.boost_min), LIMITS["boost"], DEFAULTS.boost_min,
                 whole=True)
    high = ranged("loot.boost_max", loot.get("boost_max", DEFAULTS.boost_max), LIMITS["boost"], DEFAULTS.boost_max,
                  whole=True)
    if low > high:
        problems.append(f"`loot.boost_min` ({low:g}) większe niż `loot.boost_max` ({high:g})")
        low, high = DEFAULTS.boost_min, DEFAULTS.boost_max
    return Config(chances, accept, wait, rounds, int(rarity), int(low), int(high)), problems


def load_config(path: Path | None = None) -> tuple[Config, str | None]:
    """The config as it is on the disk now, and what is wrong with it (None: nothing).  Never raises."""
    path = CONFIG_FILE if path is None else path
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return DEFAULTS, "pliku nie ma"
    except (OSError, ValueError, RecursionError) as exc:
        return DEFAULTS, f"nie da się go odczytać ({type(exc).__name__})"
    try:
        config, problems = parse(raw)
    except Exception as exc:  # noqa: BLE001 - whatever the file holds, the game goes on
        log.exception("%s could not be understood; the defaults apply.", path)
        return DEFAULTS, f"nie da się go zrozumieć ({type(exc).__name__})"
    return config, ("; ".join(problems) if problems else None)


#: Problems the owner was told about (once each, until the bot restarts).
_reported: set[str] = set()


def _report(bot: "AlterBot", problem: str | None) -> None:
    """Log a problem of the config file and tell the owner once (in the background).  Never raises."""
    if not problem:
        return
    log.warning("%s: %s - the defaults apply there.", CONFIG_FILE.name, problem)
    if problem in _reported:
        return
    _reported.add(problem)
    _spawn(bot.log_to_owner(LOG_CONFIG.format(problems=problem), ping=True), "reaper-config")


# -- the roll -------------------------------------------------------------------------------------

#: The Reaper's own generator: the game's global ``random`` (which many tests rig) is left alone.
_rng = random.Random()


def roll(chance_percent: float) -> bool:
    """True with ``chance_percent`` % (tests replace this; ``tests/conftest.py`` makes it never hit)."""
    return chance_percent > 0 and _rng.random() * 100.0 < chance_percent


# -- what is to be clicked ------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    emoji: str
    #: What the round says: "kliknij **czaszkę**".
    accusative: str
    #: The journal's word.
    name: str
    #: Decoys that look a bit like it (none of them CONTAINS it: no 🏴‍☠️, no 🍖).
    lookalikes: tuple[str, ...]


#: Review of the screenshots (2026-11-30): ✴️, 🕷️, 👾 and 🕸️ nearly vanished on the grey buttons and were
#: replaced by ❇️, 🌙, 😵 and 🧪; the ☠️ rounds got pale faces among the decoys (👻 🗿 🤖 👽 - shared with the
#: 💀's on purpose: the trupia główka is a pale face too) so that they are no easier than the others.
SKULL = Target("💀", "czaszkę", "czaszka",
               ("👻", "👽", "🤖", "🙀", "😱", "🥶", "🗿", "🧟", "🤡", "👺", "🎃", "🌚", "😶", "😵", "🧛"))
CROSSBONES = Target("☠️", "trupią główkę", "trupia główka",
                    ("☢️", "☣️", "⚛️", "❇️", "⚜️", "⚠️", "🔱", "⚔️", "⚕️", "♨️", "✳️", "💠", "🛡️", "⚙️",
                     "👻", "🗿", "🤖", "👽"))
BONE = Target("🦴", "kość", "kość",
              ("🥖", "🦷", "🪵", "🧻", "🥢", "🦯", "🥜", "🌭", "🍌", "🧄", "🥄", "🪥", "🪄", "🦐", "🪶"))
TARGETS: tuple[Target, ...] = (SKULL, CROSSBONES, BONE)
#: The dark decoys every layout draws from as well.
DARK_POOL: tuple[str, ...] = ("🦇", "🌙", "🧪", "🐀", "🦉", "🌑", "🕯️", "⚰️", "🪦", "🔮", "🧿", "🍄", "🥀", "🗝️",
                              "⛓️", "🪓", "🗡️", "🩸", "🦂", "🐍", "👁️", "🥚", "🐚", "🌕")


@dataclass
class Layout:
    """One layout of buttons shown in the fight (a repeated round gets a new one)."""

    number: int
    step: int
    target: Target
    grid: tuple[str, ...]
    answer: int
    #: Seconds the player has (scaled by ``timing.timeout``) and the seconds he is told.
    limit: float
    seconds: float
    #: Discord's stamp of the layout (or the estimate, see ``_Fight._estimate``) and the bot's monotonic then.
    shown_at: datetime | None = None
    shown_mono: float = 0.0
    #: Set when :attr:`shown_at` may be later than the moment the player saw the layout (the click's
    #: answer raised after Discord had applied it, or an edit had to be sent again): the earliest
    #: moment it could have appeared by Discord's clock (``_Fight._estimate`` before the first send).
    earliest: datetime | None = None
    #: The bot's monotonic just before the layout was sent (a dropped connection after it disturbs the round).
    started: float = 0.0
    record: Any = fightlog.NO_CLICK

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(button_key(self.step, index) for index in range(len(self.grid)))

    def choices(self) -> list[ui.Choice]:
        return [ui.Choice(key, emoji=emoji, row=index // ROW_BUTTONS)
                for index, (key, emoji) in enumerate(zip(self.keys, self.grid))]


def button_key(step: int, index: int) -> str:
    return f"{KEY_PREFIX}{step}:{index}"


def draw_layout(rule: RoundRule, *, number: int, step: int, previous: Target | None = None,
                rng: random.Random | None = None) -> Layout:
    """A fresh layout for round ``number``: a target other than ``previous`` among ``rule.buttons`` emoji.

    Every emoji differs from the others.  About half of the decoys look a bit
    like the target, the rest are dark ones; with ``rule.skull_decoys`` the two
    other skull emoji are among them too (read what to click!).
    """
    rng = _rng if rng is None else rng
    target = rng.choice([candidate for candidate in TARGETS if candidate is not previous] or list(TARGETS))
    wanted = max(1, min(MAX_BUTTONS, rule.buttons) - 1)
    others = [candidate.emoji for candidate in TARGETS if candidate is not target] if rule.skull_decoys else []
    decoys = others[:wanted]
    alike = [emoji for emoji in target.lookalikes if emoji not in decoys]
    taken = rng.sample(alike, min(len(alike), (wanted - len(decoys) + 1) // 2))
    decoys += taken
    pool = [emoji for emoji in (*DARK_POOL, *alike) if emoji not in decoys and emoji != target.emoji]
    decoys += rng.sample(pool, min(len(pool), wanted - len(decoys)))
    rng.shuffle(decoys)
    answer = rng.randrange(len(decoys) + 1)
    grid = (*decoys[:answer], target.emoji, *decoys[answer:])
    return Layout(number=number, step=step, target=target, grid=grid, answer=answer,
                  limit=timing.timeout(rule.seconds), seconds=rule.seconds)


# -- small helpers --------------------------------------------------------------------------------

_tasks: set[asyncio.Future] = set()


def _spawn(coroutine: Any, name: str) -> asyncio.Future | None:
    """Run ``coroutine`` in the background, keeping a reference until it is done.  Never raises."""
    try:
        task = asyncio.ensure_future(coroutine)
    except Exception:  # noqa: BLE001 - e.g. no running loop
        with contextlib.suppress(Exception):
            coroutine.close()
        log.exception("Reaper: could not start %s.", name)
        return None
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _comma(seconds: float) -> str:
    """``1,84`` - the Polish decimal comma."""
    return f"{seconds:.2f}".replace(".", ",")


def _whole_or_comma(seconds: float) -> str:
    """``7`` or ``6,5``."""
    return str(int(seconds)) if float(seconds).is_integer() else f"{seconds:g}".replace(".", ",")


def _latency(bot: Any) -> float:
    latency = getattr(bot, "latency", 0.0) or 0.0
    return 0.0 if latency != latency or latency == float("inf") else float(latency)  # (NaN before a heartbeat)


def _player_id(player: Any) -> int:
    return int(getattr(player, "id", player))


def picture() -> Path | None:
    """``assets/events/reaper/0.<png|jpg|jpeg|webp|gif>`` (first found), or None.  Looked up every time."""
    for suffix in PICTURE_SUFFIXES:
        path = PICTURES_DIR / f"0{suffix}"
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def why_not_free(bot: "AlterBot", channel: Any, *, except_mine: bool = False) -> str | None:
    """Why the Reaper cannot show himself on ``channel`` now (for the log), or None: he can.

    Synchronous: the caller takes the channel with no ``await`` in between.  An
    open chest / shrine / merchant does not stop him (he closes it, see
    :data:`CLOSES`); one being claimed right now does (its type stays set until
    the claim is over).  ``except_mine``: as if the mine were not open (None
    then means the mine is the only thing in his way).
    """
    state = bot.state
    if state.busy:
        return f"busy ({state.busy_owner})"
    if challenge.fight_on(channel):
        return "a fight is on"
    if state.boss_phase not in FREE_PHASES:
        return f"boss {state.boss_phase.name}"
    if state.event_type is not EventType.NONE or state.event_alive:
        passive = state.event_alive and state.event_type in CLOSES
        if not passive and not (except_mine and state.event_type is EventType.DUNGEON):
            return f"event {state.event_type.name}"
    if daily.is_gathering(channel):
        return "a hunt gathers"
    return None


# -- the one Reaper ---------------------------------------------------------------------------------

#: The Reaper who waits or plays now (one at a time).
_current: "Reaper | None" = None
#: The fight message id -> the fight played there (:func:`answer_orphan` looks here).
_fights: dict[int, "_Fight"] = {}


def current() -> "Reaper | None":
    return _current


def after_sacrifice(scene: "Scene", player: Any, tier: str = "") -> bool:
    """A sacrifice was committed: the Reaper may come for the soul.  True when he is on his way.

    ``tier``: the class of the sacrificed pet ("M" / "U" / "S" / "").  Only the
    roll happens here; a hit starts the Reaper in the background.  Never
    raises, never waits.
    """
    try:
        bot = scene.bot
        config, problem = load_config()
        _report(bot, problem)
        chance = config.chance(tier)
        hit = roll(chance)
        log.info("Reaper: roll after the sacrifice of %s (%s, class %s, chance %g %%): %s.", player,
                 _player_id(player), tier or "ordinary", chance, "HIT" if hit else "no")
        if not hit:
            return False
        return start(scene, player, tier)
    except Exception:  # noqa: BLE001 - a sacrifice must never fail because of him
        log.exception("Reaper: the roll after a sacrifice failed.")
        return False


def start(scene: "Scene", player: Any, tier: str = "", *, forced: bool = False) -> bool:
    """Send the Reaper to ``player`` (a hit, or ``!SpawnReaper``); False when one waits or plays already."""
    global _current
    if _current is not None:
        log.info("Reaper: another one for %s (%s) dropped - the one for %s is still %s.", player,
                 _player_id(player), _current.player_id, _current.stage)
        return False
    reaper = Reaper(scene, player, tier, forced=forced)
    task = _spawn(reaper.run(), "the Reaper")
    if task is None:
        return False
    _current = reaper
    reaper.task = task
    return True


async def stop() -> None:
    """Cancel every Reaper task (shutdown, the end of a test).  Never raises."""
    global _current
    tasks = [task for task in _tasks if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _tasks.clear()
    _current = None
    _fights.clear()


def reset() -> None:
    """Forget everything (tests; no event loop needed)."""
    global _current
    for task in list(_tasks):
        with contextlib.suppress(Exception):  # (a task of a loop that is closed already)
            task.cancel()
    _tasks.clear()
    _current = None
    _fights.clear()
    _reported.clear()


class Reaper:
    """One Reaper: waits for the channel, shows himself, and - if accepted - fights once."""

    def __init__(self, scene: "Scene", player: Any, tier: str, *, forced: bool = False) -> None:
        self.scene = scene
        self.bot = scene.bot
        self.channel = scene.channel
        self.player: Any = player
        self.player_id = _player_id(player)
        self.tier = tier or ""
        self.forced = forced
        self.config = DEFAULTS
        self.task: asyncio.Future | None = None
        #: "waiting" / "playing" / "gone" (for the log).
        self.stage = "waiting"
        #: True when he had to wait for the channel (the texts say he came later).
        self.came_late = False
        #: The passive event he closed when he took the channel.
        self.closed: EventType | None = None
        self.fight: _Fight | None = None
        self.started = False
        #: Claimed before the prize is stored (once per Reaper).
        self.paid = False

    async def run(self) -> None:
        """The whole visit.  Never raises (an error is logged and the owner is pinged)."""
        global _current
        if self.started:
            return
        self.started = True
        try:
            await self._run()
        except asyncio.CancelledError:
            log.info("Reaper of %s cancelled (%s).", self.player_id, self.stage)
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Reaper of %s failed (%s).", self.player_id, self.stage)
            with contextlib.suppress(Exception):
                await self.bot.log_to_owner(LOG_FAILED.format(player_id=self.player_id,
                                                              error=f"{type(exc).__name__}: {exc}"[:300]), ping=True)
        finally:
            self.stage = "gone"
            if _current is self:
                _current = None
            fight = self.fight
            if fight is not None and not fight.finished:
                # (Its last state was shown: it stays; cut off in the middle: the buttons go.)
                await fight.finish(clean=fight.ended)

    async def _run(self) -> None:
        global _current
        config, problem = load_config()
        _report(self.bot, problem)
        self.config = config
        await timing.pause(APPEAR_PAUSE)
        with contextlib.ExitStack() as held:
            if not await self._take_channel(held):
                return
            self.stage = "playing"
            await self._visit()
        # The channel is free again (another Reaper may come); the fight's message still answers
        # the clicks that are on their way.
        if _current is self:
            _current = None
        if self.fight is not None:
            await self.fight.linger()

    async def _take_channel(self, held: contextlib.ExitStack) -> bool:
        """Wait (at most ``max_wait_seconds``) until the channel is free and take it; False: he never came.

        The time while the open mine is the only thing in his way does not
        count against the wait (he waits for the mine as long as it lives).
        A player who cannot play on the channel now (a fallen hunter) is not
        visited: nothing is closed for him.
        """
        state = self.bot.state
        deadline = time.monotonic() + timing.timeout(self.config.max_wait_seconds)
        waiting_since: float | None = None
        looked = time.monotonic()
        while True:
            reason = why_not_free(self.bot, self.channel)
            if reason is None:
                # (No await from the look until the channel is held.)
                if not self.may_play_now():
                    log.info("Reaper for %s does not come: the player cannot play on the channel now (a fallen "
                             "hunter); nothing is closed for him.", self.player_id)
                    return False
                if state.event_alive and state.event_type in CLOSES:
                    self.closed = state.event_type
                    state.close_event()  # as the next event does: the chest / shrine expires, the merchant leaves
                held.enter_context(state.running_event(EventType.REAPER))
                if waiting_since is not None:
                    log.info("Reaper for %s takes the channel after %.0f s.", self.player_id,
                             time.monotonic() - waiting_since)
                return True
            now = time.monotonic()
            only_mine = why_not_free(self.bot, self.channel, except_mine=True) is None
            if only_mine:
                deadline += now - looked  # (the time since the last look does not count)
            looked = now
            if waiting_since is None:
                waiting_since = now
                self.came_late = True
                log.info("Reaper for %s (class %s) waits for the channel (%s), at most %.0f s (the time while only "
                         "the mine is open does not count) - a restart forgets him.", self.player_id,
                         self.tier or "ordinary", reason, self.config.max_wait_seconds)
            if not only_mine and now >= deadline:
                log.info("Reaper for %s never came: the channel stayed taken (%s) for %.0f s.", self.player_id,
                         reason, now - waiting_since)
                return False
            await asyncio.sleep(WAIT_POLL if only_mine else max(0.0, min(WAIT_POLL, deadline - now)))

    def may_play_now(self) -> bool:
        """False when the player (as the server's cache knows him) may not write on the channel: a fallen
        hunter.  Unknown to the cache: True (``_visit`` looks again with the member fetched)."""
        guild = getattr(self.channel, "guild", None)
        member = guild.get_member(self.player_id) if guild is not None and hasattr(guild, "get_member") else None
        return member is None or ui.may_play(self.channel, member)

    async def _visit(self) -> None:
        """He shows himself; accepted, the fight; won, the prize.  The channel is held by the caller."""
        bot = self.bot
        if self.closed in (EventType.CHEST, EventType.SHRINE):
            cog = bot.get_cog("Events")
            if cog is not None:
                await cog.retire_panel()  # (never raises; the merchant takes his own panel away)
        member = await bot.member(self.player_id)
        if member is None:
            log.info("Reaper: %s left the server meanwhile; he does not come.", self.player_id)
            return
        self.player = member
        if not ui.may_play(self.channel, member):
            # (A fallen hunter sits out until the next boss is killed: no ping, no challenge he cannot take.
            # Usually seen already before the channel was taken - this is for a member the cache did not know.)
            log.info("Reaper: %s is a fallen hunter now (cannot write on the channel); he does not come.",
                     self.player_id)
            return
        log.info("Reaper shows himself to %s (%s, class %s%s%s).", member, self.player_id, self.tier or "ordinary",
                 ", after waiting" if self.came_late else "", ", forced" if self.forced else "")
        if not await self._appear():
            return
        with challenge.round_running(self.channel):  # (from now on nothing else is posted between the rounds)
            guard = await items.reserve_dust(bot, [member])
            fightlog.begin(self.channel, fightlog.KIND_REAPER, [member], detail=self.tier or None)
            try:
                message = await challenge.count_in_line(self.channel, COUNTDOWN)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Discord is down: nobody loses anything
                log.warning("Reaper: the countdown could not be posted (%s: %s).", type(exc).__name__, exc)
                fightlog.interrupted(self.channel, "countdown")
                return
            self.fight = _Fight(self, message, guard)
            try:
                result = await self.fight.play()
            except Exception:
                fightlog.interrupted(self.channel, "error")  # (nobody lost it; the dust is not taken)
                raise
        challenge.fight_over(self.channel)  # (the prize's buttons work at once - challenge.fight_over)
        if result in (_Fight.WON, _Fight.LOST):
            await items.settle_dust(bot, guard)  # (never raises)
        if result == _Fight.WON:
            await self._prize()
        elif result == _Fight.LOST and self.fight.panel_left:
            await self._panel_alone()

    async def _panel_alone(self) -> None:
        """ "Wróć do Panelu gry" on a message of its own (a lost fight's full grid had no room).  Never raises."""
        view = shortcuts.panel_view(self.bot, self.channel)
        if view is None:
            return
        try:
            await io.send(self.channel, view=view)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - only a shortcut
            log.info("Reaper: the panel's link could not be posted (%s: %s).", type(exc).__name__, exc)

    def _appearance(self, *, picture_name: str | None, when: str | None = None, line: str | None = None,
                    challenge_shown: bool = True) -> discord.Embed:
        """The appearance's embed: with the deadline while the button is there, with ``line`` afterwards.

        ``challenge_shown=False``: the challenge and the rules are left out (nobody accepted - he is gone).
        """
        head = (MSG_APPEAR_LATE if self.came_late else MSG_APPEAR).format(player_id=self.player_id)
        tail = MSG_ACCEPT_UNTIL.format(when=when) if when is not None else line
        rules = MSG_CHALLENGE if challenge_shown else ""
        text = "\n\n".join(part for part in (head, MSG_SOUL.get(self.tier, ""), rules, tail) if part)
        embed = discord.Embed(title=TITLE, description=text, color=COLOUR)
        if picture_name is not None:
            embed.set_image(url=f"attachment://{picture_name}")
        return embed

    async def _appear(self) -> bool:
        """The picture, the challenge and "Stań do walki"; True when the player accepted in time."""
        seconds = timing.timeout(self.config.accept_seconds)
        shown = picture()
        name = shown.name if shown is not None else None
        embed = self._appearance(picture_name=name, when=ui.when(seconds))
        extra: dict[str, Any] = {} if shown is None else {"file_path": shown}
        choice = ui.Choice(ACCEPT_KEY, ACCEPT_LABEL, emoji=ACCEPT_EMOJI, style=discord.ButtonStyle.danger)
        view = ui.ClickView([choice], only=[self.player], auto_ack=False)
        try:
            try:
                await view.send(self.channel, f"<@{self.player_id}>", embed=embed,
                                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                         users=[self.player]), **extra)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - Discord is down: he does not come, nobody loses anything
                log.warning("Reaper: could not show himself to %s (%s: %s).", self.player_id, type(exc).__name__, exc)
                return False
            click = await view.next(seconds)
            if click is None:
                log.info("Reaper: %s did not accept in time.", self.player_id)
                # (He is gone: the visit's last message gets "Wróć do Panelu gry" in place of the button.)
                await view.close(embed=self._appearance(picture_name=name, line=MSG_NOT_ACCEPTED,
                                                        challenge_shown=False),
                                 view=shortcuts.panel_view(self.bot, self.channel))
                return False
            accepted = self._appearance(picture_name=name, line=MSG_ACCEPTED.format(player_id=self.player_id))
            answered = await ui.update(click.interaction, embed=accepted, view=None)
            await view.close(keep_message=answered, embed=accepted)
            log.info("Reaper: %s accepts the fight.", self.player_id)
            return True
        finally:
            await view.close()
            for late in view.pending():  # (a double click on the button)
                await ui.ack(late.interaction)

    async def _prize(self) -> None:
        """The Proch poświęcenia (stored first, told afterwards; once), a monster's drop and, rarely, his Fragment
        Boga (``godshards.drop_fragment``).  Never raises.

        The visit's last message gets "Wróć do Panelu gry" (owner, 2026-12-01): the drop, or the
        fragment's message after it (stored before the drop, told after it - ``find_fragment``).
        """
        if self.paid:
            return
        self.paid = True  # (claimed before anything is awaited)
        bot, member = self.bot, self.player
        stored = await self._store_ash()
        ash = items.BY_KEY[items.ASH]
        text = (MSG_PRIZE.format(emoji=ash.emoji, name=ash.name, player_id=self.player_id) if stored
                else MSG_PRIZE_HEAD)
        try:
            await io.send(self.channel, text, allowed_mentions=NO_MENTIONS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the ash is stored; only the words are missing
            log.warning("Reaper: the prize of %s could not be told (%s: %s).", self.player_id, type(exc).__name__, exc)
        found = None
        try:  # (his own Fragment Boga: features/godshards.py; it never raises)
            found = await godshards.find_fragment(self.scene.with_author(member), member, godshards.SOURCE_REAPER)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the ash is given; the owner reads the log
            log.exception("Reaper: the god fragment roll of %s failed.", self.player_id)
        config = self.config
        boost = _rng.randint(config.boost_min, config.boost_max)
        try:
            # The companion that drops here brings the Mgła cienia (owner, 2026-12-03: "mgła z potwora po
            # poświęceniu"; pets.egg_effect) - only this drop.
            from . import pets  # (lazily: the pets reach the reaper back through a sacrifice)

            with pets.egg_effect("mgla"):
                await daily.rand_loot(self.scene.with_author(member), config.loot_rarity, member, boost,
                                      panel=not (found and found.text))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - half given or not: the owner checks
            log.exception("Reaper: the drop of %s failed.", self.player_id)
            with contextlib.suppress(Exception):
                await bot.log_to_owner(LOG_LOOT_FAILED.format(player_id=self.player_id, error=type(exc).__name__),
                                       ping=True)
        if found is not None:  # (after the ash and the loot)
            try:
                await godshards.tell_fragment(self.scene.with_author(member), found, panel=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the fragment is given; the owner reads the log
                log.exception("Reaper: the god fragment of %s could not be told.", self.player_id)

    async def _store_ash(self) -> bool:
        """One Proch poświęcenia into the player's items (never retried).  Never raises."""
        bot = self.bot
        try:
            if not await items.table_ready(bot):
                log.warning("Reaper: the ash of %s is left out - the item store is not there.", self.player_id)
                with contextlib.suppress(Exception):
                    await bot.log_to_owner(LOG_PRIZE_NO_STORE.format(player_id=self.player_id), ping=True)
                return False
            left = await items.grant(bot, self.player_id, items.ASH)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - given or not: unknown, the owner checks
            log.exception("Reaper: the ash of %s could not be stored.", self.player_id)
            with contextlib.suppress(Exception):
                await bot.log_to_owner(LOG_PRIZE_UNSURE.format(player_id=self.player_id, error=type(exc).__name__),
                                       ping=True)
            return False
        log.info("Reaper: %s won a Proch poświęcenia (has %s now).", self.player_id, left)
        return True


# -- the fight ------------------------------------------------------------------------------------

class _Grid(ui.ClickView):
    """The fight's buttons: only the fighter's clicks of the layout shown now are queued (answered by the fight).

    Every click it is handed is remembered (:meth:`saw`), so that the orphan
    acknowledger never answers one twice.
    """

    def __init__(self, fight: "_Fight") -> None:
        super().__init__([], only=[fight.player_id], allow=self._allow_click, auto_ack=False)
        self.fight = fight
        self._seen: set[int] = set()

    def saw(self, interaction: Any) -> bool:
        return getattr(interaction, "id", None) in self._seen

    async def _allow_click(self, interaction: Any, key: str) -> str | None:
        if self.fight.offers(key):
            return None
        self.fight.not_counted(interaction, key)
        return ui.DROP  # (acknowledged: a layout before, or the fight is over)

    async def _clicked(self, key: str, interaction: Any) -> None:  # type: ignore[override]
        self._note(interaction)
        if key in self._switched_off and not self.closed and self._fighters(interaction):
            # (A button of the end's layout, all disabled: the click was on its way - only acknowledged,
            # but the journal hears of it.)
            self.fight.not_counted(interaction, key)
        await super()._clicked(key, interaction)

    def _fighters(self, interaction: Any) -> bool:
        return getattr(getattr(interaction, "user", None), "id", None) == self.fight.player_id

    async def forward(self, key: str, interaction: Any) -> None:
        """A click discord.py did not dispatch (the layout's keys were not registered yet): handle it as ours."""
        self._note(interaction)
        await ui.ClickView._clicked(self, key, interaction)

    def _note(self, interaction: Any) -> None:
        self._seen.add(getattr(interaction, "id", None))
        if not self._fighters(interaction):
            self.fight.note_ignored()  # (somebody else: answered silently by the ClickView, never counts)


@dataclass
class _Decision:
    """How a round ended: ``kind`` is one of the ``_Fight`` outcomes."""

    kind: str
    click: ui.Click | None = None
    reaction: float | None = None
    gateway: bool = False
    stall: float = 0.0


class _Fight:
    """The rounds on one message (the countdown's), shown through the clicks' own answers."""

    WON, LOST, INTERRUPTED = "won", "lost", "interrupted"
    CORRECT, WRONG, LATE, TIMEOUT, DISRUPTED = "correct", "wrong", "late", "timeout", "disrupted"

    def __init__(self, reaper: Reaper, message: Any, guard: items.DustGuard) -> None:
        self.reaper = reaper
        self.bot = reaper.bot
        self.channel = reaper.channel
        self.player = reaper.player
        self.player_id = reaper.player_id
        self.rules = reaper.config.rounds
        self.message = message
        self.guard = guard
        self.view = _Grid(self)
        self.view.attach(message)
        _fights[int(message.id)] = self
        #: The keys of the layout shown now (key -> button); empty once the fight is decided.
        self.offered: dict[str, int] = {}
        self.layout: Layout | None = None
        #: The layout whose round ended without a click in time, until the first click on it comes
        #: (:meth:`not_counted` writes that one into the journal).
        self.missed: Layout | None = None
        self.lines: list[str] = []
        self.step = 0
        self.ended = False
        self.finished = False
        self.first = True
        #: A lost fight whose last layout filled the grid: "Wróć do Panelu gry" comes on a message of
        #: its own after the fight (:meth:`Reaper._panel_alone`) - no room for it under the buttons.
        self.panel_left = False
        #: The last Discord stamp known and the bot's monotonic when it was learnt (:meth:`_estimate`).
        stamp = getattr(message, "created_at", None)
        self.anchor: tuple[datetime, float] | None = (stamp, time.monotonic()) if isinstance(stamp, datetime) else None
        self._acks: set[asyncio.Future] = set()

    # -- what the view and the orphan acknowledger ask -------------------------------------------

    def offers(self, key: str) -> bool:
        return not self.ended and key in self.offered

    def note_ignored(self) -> None:
        if self.layout is not None:
            self.layout.record.ignored()

    def not_counted(self, interaction: Any, key: str) -> None:
        """A click that does not count (it is acknowledged elsewhere); the journal hears of it.

        The fighter's first click on the layout whose round has just ended
        without a click in time came after the bot stopped listening: it is
        written into that round (``ClickRound.after_deadline`` - made in time
        by Discord's clock or not), so that the lag answer never says that
        nothing came.  Every other one is counted as ignored.
        """
        missed = self.missed
        user = getattr(interaction, "user", None)
        if missed is None or key not in missed.keys or getattr(user, "id", None) != self.player_id:
            self.note_ignored()
            return
        self.missed = None  # (the first click after the time is the one the journal keeps)
        reaction, _since = self._reaction(interaction, missed)
        in_time = reaction <= missed.limit + challenge.TOLERANCE
        missed.record.after_deadline(user, missed.grid[missed.keys.index(key)], clicked_at=_created(interaction),
                                     reaction=reaction, in_time=in_time)
        log.info("Reaper: a click of %s on round %s came after the bot stopped listening (%.2f s after the layout, "
                 "%s).", self.player_id, missed.number, reaction,
                 "made in time" if in_time else "made after the limit too")

    # -- the rounds ----------------------------------------------------------------------------------

    async def play(self) -> str:
        """All the rounds; ``WON`` / ``LOST`` / ``INTERRUPTED`` (the journal has been told)."""
        number, previous, disruptions = 1, None, 0
        via: tuple[ui.Click, Any] | None = None   # the click that decided the round before, and its record
        while number <= len(self.rules):
            rule = self.rules[number - 1]
            self.step += 1
            layout = draw_layout(rule, number=number, step=self.step, previous=previous)
            previous = layout.target
            if not await self._show(layout, via):
                via = None
                layout.record.disrupted()
                disruptions += 1
                self.lines.append(LINE_DISRUPTED.format(number=number))
                if disruptions >= challenge.MAX_CONSECUTIVE_DISRUPTIONS:
                    return await self._interrupted(disruptions)
                continue
            via = None
            decision = await self._decide(layout)
            click = decision.click
            if decision.kind == self.DISRUPTED:
                layout.record.disrupted(gateway=decision.gateway, stall=decision.stall)
                disruptions += 1
                self.lines.append(LINE_DISRUPTED.format(number=number))
                if disruptions >= challenge.MAX_CONSECUTIVE_DISRUPTIONS:
                    return await self._interrupted(disruptions)
                if decision.gateway:
                    net = getattr(self.bot, "net", None)
                    if net is not None:
                        await net.wait_connected(timeout=120)
                continue
            disruptions = 0
            self._record(layout, decision)
            if decision.kind == self.CORRECT:
                self.lines.append(LINE_CORRECT.format(number=number, emoji=layout.target.emoji,
                                                      time=_comma(decision.reaction or 0.0)))
                via = (click, layout.record) if click is not None else None
                number += 1
                continue
            if self.guard.take(self.player_id):
                # The owner's rule: a Nieuchwytny pył forgives the first mistake / missed turn of any fight.
                fightlog.saved(self.channel, fightlog.SAVED_BY_DUST)
                log.info("Reaper: the Nieuchwytny pył of %s undid round %s (%s).", self.player_id, number,
                         decision.kind)
                self.lines.append((LINE_SAVED if decision.kind == self.WRONG else LINE_SAVED_SLOW)
                                  .format(number=number))
                via = (click, layout.record) if click is not None else None
                continue
            return await self._lost(layout, decision)
        return await self._won(via)

    def _record(self, layout: Layout, decision: _Decision) -> None:
        record, click = layout.record, decision.click
        if click is None:
            record.timed_out(stall=decision.stall)
            return
        emoji = layout.grid[self.offered_index(click.key, layout)]
        clicked_at = _created(click.interaction)
        if decision.kind == self.LATE:
            record.late(click.member, emoji, clicked_at=clicked_at, reaction=decision.reaction or 0.0)
        else:
            record.clicked(click.member, emoji, correct=decision.kind == self.CORRECT, clicked_at=clicked_at,
                           reaction=decision.reaction or 0.0, net=getattr(self.bot, "net", None),
                           since=layout.started)

    @staticmethod
    def offered_index(key: str, layout: Layout) -> int:
        return layout.keys.index(key)

    async def _decide(self, layout: Layout) -> _Decision:
        """The click that decides ``layout`` (or the time running out).

        The bot listens :data:`LISTEN_GRACE` s after the limit (a click cannot
        be recovered from the history like a typed answer); in time or not is
        Discord's clock alone.
        """
        deadline = layout.shown_mono + layout.limit + LISTEN_GRACE
        keys = layout.keys
        while True:
            click = await self.view.next(max(0.0, deadline - time.monotonic()))
            if click is None:
                break
            if click.key not in keys:
                self._ack(click)
                layout.record.ignored()
                continue
            reaction, since = self._reaction(click.interaction, layout)
            if since < STALE_REACTION:
                log.info("Reaper: a click of %s %.2f s after the layout ignored (meant for the one before).",
                         self.player_id, since)
                self._ack(click)
                layout.record.ignored()
                continue
            self._took(click)
            if reaction > layout.limit + challenge.TOLERANCE:
                return _Decision(self.LATE, click, reaction)
            index = keys.index(click.key)
            return _Decision(self.CORRECT if index == layout.answer else self.WRONG, click, reaction)
        overshoot = time.monotonic() - deadline
        self.offered = {}  # (the layout stops counting: a click still on its way is only acknowledged)
        net = getattr(self.bot, "net", None)
        if net is not None and net.disrupted_since(layout.started):
            log.warning("Reaper: round %s disrupted - the gateway connection dropped.", layout.number)
            decision = _Decision(self.DISRUPTED, gateway=True, stall=overshoot)
        elif overshoot > challenge.STALL_LIMIT:
            log.warning("Reaper: round %s disrupted - the event loop stalled for %.2f s.", layout.number, overshoot)
            decision = _Decision(self.DISRUPTED, stall=overshoot)
        else:
            decision = _Decision(self.TIMEOUT, stall=overshoot)
            self.missed = layout  # (a click on it from now on came after the bot stopped listening)
        self._drain()
        return decision

    def _took(self, click: ui.Click) -> None:
        """``click`` decides the round: the layout stops counting at once, the other queued clicks are answered."""
        self.offered = {}
        created = _created(click.interaction)
        if created is not None:
            self.anchor = (created, time.monotonic())
        self._drain()

    def _drain(self) -> None:
        for extra in self.view.pending():
            self.not_counted(extra.interaction, extra.key)
            self._ack(extra)

    def _ack(self, click: ui.Click) -> None:
        """Acknowledge a click that does not count - in the background (never in a round's way)."""
        task = _spawn(ui.ack(click.interaction), "an acknowledgement")
        if task is not None:
            self._acks.add(task)
            task.add_done_callback(self._acks.discard)

    def _reaction(self, interaction: Any, layout: Layout) -> tuple[float, float]:
        """``(reaction, since)`` of a click on ``layout`` in seconds, by Discord's clock.

        ``reaction``: Discord's stamp of the click minus Discord's stamp of the
        layout.  ``since``: the same from the earliest moment the layout could
        have appeared - what tells a click on it from one aimed at the layout
        before.  The two differ only when the layout's stamp may be late
        (:attr:`Layout.earliest`): a click made before that stamp then counts
        from the earliest moment instead (never negative) - a click carrying
        this layout's keys was made on it (review 2026-11-30).
        """
        created = _created(interaction)
        if created is None or layout.shown_at is None:
            elapsed = time.monotonic() - layout.shown_mono  # (no stamp at all: the bot's own clock)
            return elapsed, elapsed
        reaction = (created - layout.shown_at).total_seconds()
        if layout.earliest is None:
            return reaction, reaction
        since = (created - layout.earliest).total_seconds()
        return (reaction if reaction > 0 else max(since, 0.0)), since

    # -- showing ----------------------------------------------------------------------------------

    def _embed(self, *, current: str | None = None, end: str | None = None) -> discord.Embed:
        parts = ["\n".join(self.lines)] if self.lines else []
        parts += [part for part in (current, end) if part]
        return discord.Embed(title=FIGHT_TITLE, description="\n\n".join(parts) or EMPTY, color=COLOUR)

    def _round_text(self, layout: Layout) -> str:
        return MSG_ROUND.format(number=layout.number, total=len(self.rules), what=layout.target.accusative,
                                emoji=layout.target.emoji, seconds=_whole_or_comma(layout.seconds))

    async def _show(self, layout: Layout, via: tuple[ui.Click, Any] | None) -> bool:
        """Put ``layout`` on the message - through the deciding click's own answer when there is one."""
        self.view.replace_choices(layout.choices())  # (the layout before stops counting at once)
        self.offered = {key: index for index, key in enumerate(layout.keys)}
        self.layout = layout
        layout.record = fightlog.open_click_round(self.channel, turn=layout.number, asked=self.player,
                                                  word=layout.target.name, target=layout.target.emoji,
                                                  limit=layout.limit, buttons=len(layout.grid))
        fields: dict[str, Any] = {"embed": self._embed(current=self._round_text(layout)), "view": self.view}
        if self.first:
            fields["content"] = ""  # (the countdown's line goes)
        layout.started = time.monotonic()
        stamp, how, earliest = await self._put(via[0] if via is not None else None, fields)
        if stamp is None:
            self.offered = {}
            return False
        self.first = False
        layout.shown_at, layout.shown_mono = stamp, time.monotonic()
        if earliest is not None and earliest < stamp:
            layout.earliest = earliest
            log.info("Reaper: round %s's layout may have appeared up to %.2f s before its stamp (shown again).",
                     layout.number, (stamp - earliest).total_seconds())
        send_time = layout.shown_mono - layout.started
        layout.record.shown(self.message.id, stamp, how=how, latency=_latency(self.bot), grace=LISTEN_GRACE,
                            send_time=send_time)
        # A layout Discord took long to apply probably reached the player late as well - the owner's rule
        # for typed rounds (2026-11-30, "Wydłuż limit rundy") applies here too.
        bonus = challenge.slow_send_bonus(send_time)
        if bonus > 0:
            log.info("Reaper: round %s was shown slowly (%.2f s); its limit grows by %.2f s.", layout.number,
                     send_time, bonus)
            layout.limit += bonus
            layout.record.stretched(bonus)
        if via is not None:
            via[1].next_shown(stamp, how=how)
        return True

    async def _put(self, click: ui.Click | None, fields: dict[str, Any]
                   ) -> tuple[datetime | None, str, datetime | None]:
        """Show ``fields``: as the click's answer (one call), else by editing the message.

        Returns Discord's stamp of the change, how it was learnt ("response" /
        "edit" / "estimate") and - only when that stamp may be later than the
        moment the player saw the change - the earliest moment it could have
        appeared: the click's answer raised (Discord may have applied it before
        the error) and the message was edited instead, or the edit was sent
        more than once.  ``(None, "", None)`` when nothing could be shown.
        """
        earliest = self._estimate()  # (Discord's clock before the first send: nothing appears before it)
        answer_failed = False
        if click is not None and not click.interaction.response.is_done():
            interaction = click.interaction
            try:
                response = await interaction.response.edit_message(**fields)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the message is edited instead
                answer_failed = True
                log.info("Reaper: the click's answer failed (%s: %s); editing the message instead.",
                         type(exc).__name__, exc)
            else:
                stamp = _later(getattr(getattr(response, "resource", None), "edited_at", None),
                               _created(interaction))
                return (*self._learnt(stamp, "response"), None)
        sent = 0

        def edit() -> Any:
            nonlocal sent
            sent += 1
            return self.message.edit(**fields)

        try:
            edited = await io.retry(edit, attempts=EDIT_ATTEMPTS, attempt_timeout=EDIT_TIMEOUT,
                                    what="edit of the Reaper's fight")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the round is disrupted (repeated)
            log.warning("Reaper: the fight's message could not be edited (%s: %s).", type(exc).__name__, exc)
            return None, "", None
        stamp, how = self._learnt(_later(getattr(edited, "edited_at", None), self.anchor[0] if self.anchor else None),
                                  "edit")
        return stamp, how, (earliest if answer_failed or sent > 1 else None)

    def _learnt(self, stamp: datetime | None, how: str) -> tuple[datetime, str]:
        if stamp is None:
            return self._estimate(), "estimate"
        self.anchor = (stamp, time.monotonic())
        return stamp, how

    def _estimate(self) -> datetime:
        """Discord's clock now, as well as the bot can tell without a stamp (a documented fallback).

        The last Discord stamp the bot learnt plus the time since it learnt it,
        plus half the gateway latency (that stamp reached the bot about that
        late).  Used only when Discord's answer had no usable ``edited_at``; the
        journal marks such a layout "estimate".
        """
        now = time.monotonic()
        if self.anchor is None:
            return datetime.now(timezone.utc)
        stamp, learnt = self.anchor
        return stamp + timedelta(seconds=now - learnt + _latency(self.bot) / 2)

    # -- the end ------------------------------------------------------------------------------

    async def _lost(self, layout: Layout, decision: _Decision) -> str:
        """The last layout stays, every button disabled: the clicked one red, the right one green."""
        self.ended, self.offered = True, {}
        click = decision.click
        clicked = layout.keys.index(click.key) if click is not None else None
        for index, key in enumerate(layout.keys):
            style = (discord.ButtonStyle.success if index == layout.answer
                     else discord.ButtonStyle.danger if index == clicked else discord.ButtonStyle.secondary)
            self.view.relabel(key, disabled=True, style=style)
        if decision.kind == self.WRONG and clicked is not None:
            self.lines.append(LINE_WRONG.format(number=layout.number, clicked=layout.grid[clicked],
                                                emoji=layout.target.emoji))
            end = MSG_LOST_WRONG
        else:
            if decision.kind == self.LATE and clicked is not None:
                values = {"number": layout.number, "emoji": layout.target.emoji,
                          "time": _comma(decision.reaction or 0.0)}
                line = (LINE_LATE.format(**values) if clicked == layout.answer
                        else LINE_LATE_WRONG.format(clicked=layout.grid[clicked], **values))
            else:
                line = LINE_TIMEOUT.format(number=layout.number)
            self.lines.append(line)
            end = MSG_LOST_SLOW
        # The visit's last message: "Wróć do Panelu gry" under the grid while there is room (Discord: 25
        # buttons a message), else on a message of its own after the fight (self.panel_left).
        buttons = len(self.view.children)
        shortcuts.with_panel(self.bot, self.channel, self.view)
        self.panel_left = len(self.view.children) == buttons
        await self._end(click, layout, {"embed": self._embed(end=end), "view": self.view}, end)
        fightlog.lost(self.channel, timed_out=decision.kind != self.WRONG)
        log.info("Reaper: %s lost in round %s (%s).", self.player_id, layout.number, decision.kind)
        return self.LOST

    async def _won(self, via: tuple[ui.Click, Any] | None) -> str:
        self.ended, self.offered = True, {}
        await self._end(via[0] if via is not None else None, None, {"embed": self._embed(end=MSG_WON), "view": None},
                        MSG_WON, record=via[1] if via is not None else None)
        fightlog.won(self.channel)
        log.info("Reaper: %s won.", self.player_id)
        return self.WON

    async def _interrupted(self, count: int) -> str:
        self.ended, self.offered = True, {}
        await self._end(None, None, {"embed": self._embed(end=MSG_INTERRUPTED), "view": None}, MSG_INTERRUPTED)
        fightlog.interrupted(self.channel, "disrupted")
        log.warning("Reaper: the fight of %s interrupted after %s disrupted rounds in a row.", self.player_id, count)
        with contextlib.suppress(Exception):
            await self.bot.log_to_owner(LOG_INTERRUPTED.format(player_id=self.player_id, count=count))
        return self.INTERRUPTED

    async def _end(self, click: ui.Click | None, layout: Layout | None, fields: dict[str, Any], words: str, *,
                   record: Any = None) -> None:
        """Show the last state (the deciding click's answer when there is one); the words alone if that fails."""
        self._drain()
        stamp, how, _earliest = await self._put(click, fields)
        if stamp is None:
            with contextlib.suppress(Exception):
                await io.send_patient(self.channel, words, give_up_after=120)
            return
        target = record if record is not None else (layout.record if layout is not None and click is not None
                                                    else None)
        if target is not None:
            target.next_shown(stamp, how=how)

    async def linger(self) -> None:
        """Keep answering clicks still on their way for :data:`AFTERGLOW` s, then let the message go."""
        if self.finished:
            return
        try:
            await asyncio.sleep(AFTERGLOW)
        finally:
            await self.finish(clean=True)

    async def finish(self, *, clean: bool) -> None:
        """Stop listening (``clean``: the message stays as the fight showed it; else its buttons go)."""
        if self.finished:
            return
        self.finished = True
        self.ended, self.offered = True, {}
        for extra in self.view.pending():
            self._ack(extra)
        await self.view.close(keep_message=clean)
        _fights.pop(int(self.message.id), None)


def _created(interaction: Any) -> datetime | None:
    """Discord's stamp of a click (``interaction.created_at``)."""
    created = getattr(interaction, "created_at", None)
    return created if isinstance(created, datetime) else None


def _later(stamp: Any, after: datetime | None) -> datetime | None:
    """``stamp`` when it is a time later than ``after`` - else None (not the stamp of this change)."""
    if not isinstance(stamp, datetime):
        return None
    if after is not None and stamp <= after:
        return None
    return stamp


# -- clicks discord.py does not dispatch ----------------------------------------------------------

async def answer_orphan(interaction: Any) -> None:
    """A click on a fight button discord.py did not hand to the fight's view.  Never raises.

    The keys change with every layout: a click on the layout before (its keys
    are gone) is only acknowledged - the player would otherwise read
    "interaction failed".  A click on the layout being shown whose keys
    discord.py does not know yet (Discord showed the layout to the player
    before its answer reached the bot) is handed to the fight - judged by
    Discord's clock like any other.  Clicks under a message that is not a
    fight are left to ``cogs/ui.py``.
    """
    try:
        if interaction.type is not discord.InteractionType.component:
            return
        custom_id = str((interaction.data or {}).get("custom_id", ""))
        if not custom_id.startswith(ui.FLOW_PREFIX + KEY_PREFIX):
            return
        fight = _fights.get(getattr(getattr(interaction, "message", None), "id", None))
        if fight is None:
            return
        await asyncio.sleep(ORPHAN_SETTLE)
        if interaction.response.is_done() or fight.view.saw(interaction):
            return
        key = custom_id[len(ui.FLOW_PREFIX):]
        if fight.offers(key) and not fight.view.closed:
            await fight.view.forward(key, interaction)
            return
        fight.not_counted(interaction, key)
        await ui.ack(interaction)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - an acknowledgement is never worth an error
        log.debug("Reaper: could not answer an orphan click.", exc_info=True)
