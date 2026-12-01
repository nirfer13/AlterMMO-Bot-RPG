"""The powers of the mythic companions inside a typed fight: the Wymiar Pustki and Martwe wody.

Owner's request (2026-12-01): "Mityczny towarzysz Void dostaje unikalną
umiejętność: 25% szans, że walka odbywa się w wymiarze pustki - wszystkie
komendy stają się tajemniczymi słowami z pustki, ale jest 35% więcej czasu na
wpisanie.  Poinformuj graczy, gdy wymiar się aktywuje." and "Pani martwych
wód: każda walka zaczyna się z dodatkowym spowolnieniem 30%, które spada
o 5% co turę do 0."

The typed fights (a boss alone - the mythic one too -, the legendary party,
a duel and so the tournament's duels, every hunt, every floor of the tower)
call :func:`prepare` once, after their fighters' pets are read and BEFORE
``challenge.countdown`` (nothing may be posted into a running fight), and
then take their words and limits from the :class:`Powers` it returns:

* **Wymiar Pustki** - when any fighter brings the Void's power
  (``petpowers.abilities``: the active, hatched, mythic Void at his side, not
  on a mission), ONE roll per fight (:func:`roll`, :data:`CHANCE` percent,
  however many Void owners fight) decides.  When it hits, the notice
  (:data:`MSG_NOTICE`) goes out, every word of the fight comes from
  :data:`VOID_ACTIONS` (over the usual words, the mythic boss's, the duel's
  and the shrine's "changed commands") and every limit, the first round's
  too, gets :data:`TIME_PERC` percent more (before ``challenge.ask`` adds
  its slow-send bonus).  Each floor of the tower is a fight of its own.
* **Martwe wody** - a prompt ASKED of a fighter who brings the Lady's power
  gets ``petpowers.dead_waters_extra(n)`` percent more time, ``n`` being the
  1-based number of prompts asked in this fight so far (:attr:`Powers.prompts`,
  counted once per asked prompt: a crit, a pet's attack or a saved mistake
  skips no step, a disrupted round asked again keeps its number).  It adds
  to the ``SLOW_PERC`` sum of the limit; the fixed first round, which knows
  no slow, is multiplied by ``(100 + extra) / 100``.  The Void's factor
  multiplies the result.

The fight journal is not told (its records keep their shape); the
dimension goes to ``logs/altermmo.log`` and its words and longer limits are
in the journal's rounds anyway.  The deity fight (sentences) applies Martwe
wody itself and knows no Void.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable, Sequence

import discord

from . import petpowers

if TYPE_CHECKING:  # pragma: no cover
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: The chance (percent) that a fight with a Void at somebody's side happens in the Wymiar Pustki.
CHANCE = 25
#: How much more time (percent) every word of a fight in the Wymiar Pustki gets.
TIME_PERC = 35
#: The same as a factor of the limit.
TIME_FACTOR = (100 + TIME_PERC) / 100

#: The words of the Wymiar Pustki: ``(word, prompt)``; ``{foe}`` is the opponent ("Boss", "Potwór", "Przeciwnik").
VOID_ACTIONS: tuple[tuple[str, str], ...] = (
    ("pustka", "Wszystko wokół gaśnie. Wpisz **P U S T K A**"),
    ("echo", "{foe} powtarza Twoje myśli. Wpisz **E C H O**"),
    ("mrok", "Światło ucieka spomiędzy palców. Wpisz **M R O K**"),
    ("cisza", "{foe} krzyczy, ale nie słychać żadnego dźwięku. Wpisz **C I S Z A**"),
    ("szept", "Coś szepcze Twoje imię zza zasłony. Wpisz **S Z E P T**"),
    ("eter", "Grunt pod stopami znika. Wpisz **E T E R**"),
    ("widmo", "{foe} rozpada się na setki cieni. Wpisz **W I D M O**"),
    ("zew", "Otchłań woła. Odpowiedz, wpisz **Z E W**"),
    ("wir", "Przestrzeń skręca się w spiralę. Wpisz **W I R**"),
    ("omen", "Gwiazdy układają się w zły znak. Wpisz **O M E N**"),
    ("kres", "{foe} sięga po Ciebie z końca wszystkiego. Wpisz **K R E S**"),
    ("sen", "Powieki ciążą jak ołów. Wpisz **S E N**"),
)

#: Before the countdown of a fight in the Wymiar Pustki (owner, 2026-12-01: rules short, one per line; the
#: rules as "- " bullets, wholly bold, no emoji in front - the owner's evening corrections).
MSG_NOTICE = ("🌌 **Wymiar Pustki!** Towarzysz <@{player_id}> rozdarł zasłonę.\n"
              "- **Słowa w tej walce są inne niż zwykle**\n"
              f"- **Na każde masz o {TIME_PERC}% więcej czasu**")

#: The roll's own generator: the game's global ``random`` (which many tests rig) is left alone.
_rng = random.Random()


def roll() -> bool:
    """True with :data:`CHANCE` % (tests replace this; ``tests/conftest.py`` makes it never hit)."""
    return _rng.random() * 100.0 < CHANCE


def scale(limit: float, active: bool) -> float:
    """``limit`` (seconds) of a fight in the Wymiar Pustki when ``active``: :data:`TIME_PERC` % more."""
    return float(limit) * (100 + TIME_PERC) / 100 if active else limit


def void_actions(foe: str) -> tuple[tuple[str, str], ...]:
    """:data:`VOID_ACTIONS` with ``{foe}`` filled in."""
    return tuple((word, prompt.format(foe=foe)) for word, prompt in VOID_ACTIONS)


def _id(player: Any) -> int | None:
    try:
        return int(getattr(player, "id", player))
    except (TypeError, ValueError):
        return None


@dataclass
class Powers:
    """What the companions' powers do to one fight (see the module's docstring).

    ``void``: the fight happens in the Wymiar Pustki (opened by the Void of
    ``opener``); ``waters``: the ids of the fighters who bring Martwe wody;
    ``prompts``: the prompts asked so far (Martwe wody's step).
    """

    void: bool = False
    opener: int | None = None
    waters: frozenset[int] = field(default_factory=frozenset)
    prompts: int = 0

    def actions(self, usual: Sequence[tuple[str, str]], foe: str) -> Sequence[tuple[str, str]]:
        """The fight's words: the Void's in the Wymiar Pustki, else ``usual`` (already chosen by the fight)."""
        return void_actions(foe) if self.void else usual

    def limit(self, asked: Any, seconds: float, percent: float = 100) -> float:
        """The limit of the next prompt, asked of ``asked``; it counts the prompt (call once per asked prompt).

        ``seconds * (percent + Martwe wody) / 100`` - ``percent`` is the
        fight's percent sum (100 + slow and modifiers; 100 for a fixed round),
        Martwe wody adds only when ``asked`` brings it - then the Wymiar
        Pustki's factor.  With no power at all it is ``seconds * percent / 100``.
        """
        self.prompts += 1
        extra = petpowers.dead_waters_extra(self.prompts) if _id(asked) in self.waters else 0
        return scale(seconds * (percent + extra) / 100, self.void)

    def scaled(self, seconds: float) -> float:
        """A limit that is no asked prompt (a pet's attack in a duel): only the Wymiar Pustki's factor."""
        return scale(seconds, self.void)


async def prepare(scene: "Scene", players: Iterable[Any]) -> Powers:
    """Read the fighters' powers, roll the Wymiar Pustki and announce it.  Never raises.

    Call it once per fight, BEFORE ``challenge.countdown``.  The roll is made
    only when somebody brings the Void (one roll, however many do); the
    notice names the first of them in ``players``' order (a mention that
    pings nobody).  Whatever goes wrong means no power - the fight goes on.
    A notice that cannot be posted leaves the dimension open (the prompts
    say what to type).
    """
    players = list(players)
    try:
        powers = await petpowers.abilities(scene.bot, players)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a fight never fails for a pet's power
        log.exception("The pet powers of %s could not be read.", players)
        return Powers()
    waters = frozenset(pid for pid, power in powers.items() if power == petpowers.DEAD_WATERS)
    openers = [pid for pid in (_id(player) for player in players) if pid is not None
               and powers.get(pid) == petpowers.VOID]
    if not openers or not roll():
        return Powers(waters=waters)
    result = Powers(void=True, opener=openers[0], waters=waters)
    log.info("Void dimension: opened by %s's Void on channel %s (fighters %s).", result.opener,
             getattr(getattr(scene, "channel", None), "id", None), sorted(powers))
    try:
        await scene.send(MSG_NOTICE.format(player_id=result.opener),
                         allowed_mentions=discord.AllowedMentions.none())
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - cosmetic: the fight goes on in the Void anyway
        log.info("Void dimension: the notice could not be posted.")
    return result
