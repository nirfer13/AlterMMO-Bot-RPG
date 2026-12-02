"""The bandits' raid ("chaos"): every defender fights at the same time, each with his own word.

Owner's request of 2026-12-02: "jednym z tych wydarzeń jest chaos. Inwazja na wioskę się zaczyna i
trzeba ją bronić. Minimum 2 graczy. Wszystkie walki toczą się jednocześnie. Dużo czasu stosunkowo na
wpisanie, ale trudnością jest dostrzeżenie, która komenda w ogóle tyczy się nas, przez co potencjalnie
może być naprawdę dużo chaosu."  His picture: bandits attacking a supply wagon by the forest
(``assets/events/chaos/``).

* **Sign-up** like the invasion's (``events._SignUp``): the channel stays FREE meanwhile (the event is
  in ``state.OPEN_SIGN_UP_EVENTS``: pet commands, hunts, the tower work), it is held only while the
  opening is posted and while the fight runs (``events._channel_held`` - the fight waits for a hunt
  that runs when the sign-up ends).  Fewer than :data:`MIN_PLAYERS` defenders: the bandits get away.
* **The fight**: :data:`ROUNDS` rounds.  A round is ONE message with a line for every defender still
  standing - a bandit attacks HIM (his name in bold, never a ping) and he must type HIS word - plus a
  line for somebody who is not fighting (:data:`DECOY_NAMES`), all shuffled.  Every word of a round
  is different.  Everybody types at once (``challenge.ask_many``); only a player's FIRST message
  counts.  A wrong word (somebody else's, the decoy's) or none in time costs a heart
  (:data:`HEARTS`); without hearts the defender is knocked out and gets no more lines.  The time is
  generous (:func:`round_time`) and grows with the number of lines.  A round spoiled by Discord's
  lag is played again and punishes nobody (at most ``challenge.MAX_CONSECUTIVE_DISRUPTIONS`` in a
  row: then the fight ends there and whoever stands has won).
* **The end**: every defender still standing gets loot (``daily.rand_loot``: table 2 without a lost
  heart, else table 1; the boost grows with the number of defenders who signed up, like the
  invasion's).  Nobody standing: the bandits get away with the wagon.  The last message carries
  "Wróć do Panelu gry".
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge, io, timing
from . import daily, events

if TYPE_CHECKING:  # pragma: no cover
    from ..core.scene import Scene

log = logging.getLogger(__name__)

# -- rules ---------------------------------------------------------------------------------------

MIN_PLAYERS = 2
#: At most this many defenders (the sign-up is full then): a round's message must stay under Discord's
#: 2000 characters (a line can take ~120 with a long name) and every line needs its own word (review 2026-12-02).
MAX_PLAYERS = 12
ROUNDS = 6
HEARTS = 3
#: Sign-up (seconds): (production, debug mode).
SIGN_UP = (300, 10)
#: The time of a round (seconds): the base, plus this much for every line beyond two, at most the cap.
ROUND_BASE, ROUND_PER_LINE, ROUND_CAP = 8.0, 1.0, 16.0
#: How many lines of a round address somebody who does not fight.
DECOYS = 1
#: The pause between two rounds (seconds) - the round's summary is read meanwhile.
BETWEEN_ROUNDS = 4
#: The loot boost per defender who signed up (percent), as the invasion's.
BOOST_PER_DEFENDER = 10
#: Who holds the busy flag while the raid posts.
BUSY = "event:CHAOS"

#: The words to type (one per line of a round, all different).
WORDS: tuple[str, ...] = (
    "unik", "blok", "cios", "skok", "kontra", "osłona", "sztych", "parada", "odwrót", "zasłona",
    "pchnięcie", "kopniak", "przewrót", "garda", "riposta", "szarża", "rzut", "pięść", "łokieć", "tarcza",
    "zamach", "fint", "przysiad", "podcięcie", "rozbrojenie", "chwyt", "taran", "okrzyk", "uderzenie", "obrót",
)
#: What attacks a defender: (emoji, text) - the line says "🗡️ **Ala**, zbój z nożem ...! Wpisz **W O R D**".
#: (The name first: a line read from its start tells at once whom it is for - the chaos is in the number of lines.)
THREATS: tuple[tuple[str, str], ...] = (
    ("🗡️", "zbój z nożem zachodzi Cię od tyłu"),
    ("🏹", "łucznik z krzaków bierze Cię na cel"),
    ("🪓", "herszt bandy szarżuje na Ciebie z toporem"),
    ("💰", "rzezimieszek sięga po Twoją sakiewkę"),
    ("🪨", "ktoś ciska w Ciebie kamieniem"),
    ("🔥", "bandyta podpala wóz tuż obok Ciebie"),
    ("⛓️", "zbir zarzuca na Ciebie łańcuch"),
    ("🐎", "jeździec wpada prosto na Ciebie"),
    ("🩸", "ranny zbój łapie Cię za nogę"),
    ("🪵", "dwóch drabów wali w Ciebie pałkami"),
    ("🕸️", "ktoś zarzuca na Ciebie sieć"),
    ("🍺", "pijany bandyta toczy na Ciebie beczkę"),
)
#: Lines for somebody who is NOT fighting: whoever types their word loses a heart.
DECOY_NAMES: tuple[str, ...] = ("Woźnica", "Kupiec", "Sołtys", "Młynarz", "Kowal", "Stara Zielarka")

# -- texts ---------------------------------------------------------------------------------------

TITLE = "⚔️ Napad na wioskę! ⚔️"
DESCR = ("Banda zbójów wpadła do wioski i plądruje wóz z zapasami! Potrzeba co najmniej **{min} obrońców** "
         "(zmieści się najwyżej {max}).\n\n"
         "Walka będzie chaotyczna: w każdej turze wszyscy walczą **naraz**, a każdy dostaje **własne słowo**. "
         "Znajdź w zamieszaniu swoje imię i wpisz swoje słowo, zanim minie czas - czasu jest sporo, "
         "ale liczy się tylko pierwsza wiadomość. Cudze słowo albo spóźnienie kosztuje serce "
         "(masz ich {hearts}).\n\n"
         "Kto dotrwa do końca walki, dostanie łup.")
COLOUR = 0x8B4513
JOIN_EMOJI = "⚔️"
MSG_TOO_FEW = ("Nikt nie stanął do obrony... Zbóje odjechali z całym wozem zapasów. "
               "<:Sadge:936907659142111273>")
MSG_TOO_FEW_SOME = ("Obrońców jest za mało ({count}/{min}) - w pojedynkę nie da się powstrzymać całej bandy. "
                    "Zbóje odjechali z wozem zapasów. <:Sadge:936907659142111273>")
MSG_START = ("Do obrony wioski stają: {names}!\nZa chwilę zacznie się zamieszanie - szukajcie swoich imion! "
             "<:PepoG:790963160528977980>")
MSG_ROUND = "**Tura {round}/{rounds}** - masz **{seconds} s**!"
LINE = "{emoji} **{name}**, {threat}! Wpisz **{word}**"
MSG_ROUND_OK = "✅ Dają radę: {names}"
MSG_ROUND_HIT = "💥 Obrywają: {names}"
MSG_ROUND_OUT = "☠️ Padają: {names}"
MSG_NOBODY_HIT = "Nikt nie oberwał w tej turze!"
MSG_WON = ("Zbóje uciekają w las, gubiąc po drodze łupy! Wioska ocalona dzięki: {names}. "
           "<:POGGERS:936907543849078844>")
MSG_LOST = ("Obrońcy padli jeden po drugim... Zbóje odjeżdżają z wozem pełnym zapasów, "
            "a wioska liczy straty. <:RIP:912797982917816341>")
MSG_INTERRUPTED = "Discord laguje tak, że walki nie da się dokończyć - kto stoi na nogach, ten wygrał."
HEART, LOST_HEART = "❤️", "🤍"  # (a black heart is invisible on Discord's dark theme)


@dataclass
class Defender:
    member: Any
    hearts: int = HEARTS

    @property
    def standing(self) -> bool:
        return self.hearts > 0

    @property
    def unhurt(self) -> bool:
        return self.hearts == HEARTS


def round_time(lines: int) -> float:
    """Seconds for a round of ``lines`` lines (before ``timing``'s scale)."""
    return min(ROUND_CAP, ROUND_BASE + ROUND_PER_LINE * max(0, lines - 2))


def spaced(word: str) -> str:
    """``"unik"`` -> ``"U N I K"`` (as every fight shows its words)."""
    return " ".join(word.upper())


def hearts_text(hearts: int) -> str:
    return HEART * max(0, hearts) + LOST_HEART * max(0, HEARTS - hearts)


def names_of(defenders: list[Defender]) -> list[str]:
    """The names a round shows, one per defender - made unique when two display names are the same."""
    names: list[str] = []
    seen: set[str] = set()  # (the raw names: "a_b" twice must be told apart, escaped or not - review 2026-12-02)
    for defender in defenders:
        name = str(getattr(defender.member, "display_name", None) or defender.member.name)
        if name in seen or name in DECOY_NAMES:
            name = f"{name} ({defender.member.name})"
        seen.add(name)
        names.append(discord.utils.escape_markdown(name))
    return names


def build_round(defenders: list[Defender]) -> tuple[str, dict[int, str]]:
    """The lines of one round (shuffled) and every defender's word (member id -> word)."""
    standing = [defender for defender in defenders if defender.standing]
    words = random.sample(WORDS, len(standing) + DECOYS)
    # (Different attacks within a round while there are enough of them.)
    threats = (random.sample(THREATS, len(words)) if len(words) <= len(THREATS)
               else random.choices(THREATS, k=len(words)))
    expected: dict[int, str] = {}
    lines: list[str] = []
    for defender, name, word, threat in zip(standing, names_of(standing), words, threats):
        expected[int(defender.member.id)] = word
        lines.append(LINE.format(emoji=threat[0], threat=threat[1], name=name, word=spaced(word)))
    for decoy, word, threat in zip(random.sample(DECOY_NAMES, DECOYS), words[len(standing):],
                                   threats[len(standing):]):
        lines.append(LINE.format(emoji=threat[0], threat=threat[1], name=decoy, word=spaced(word)))
    random.shuffle(lines)
    return "\n".join(lines), expected


async def spawn_chaos(scene: "Scene", *, clear: bool = False) -> None:
    """The raid: the sign-up (channel free), then - held - the fight and its loot."""
    bot = scene.bot
    log.info("Chaos (bandits' raid) spawn.")
    embed = events._embed(TITLE, DESCR.format(min=MIN_PLAYERS, max=MAX_PLAYERS, hearts=HEARTS), COLOUR)
    async with events._SignUp(scene, embed, emoji=JOIN_EMOJI, roster_name="Obrońcy ({count})",
                              limit=MAX_PLAYERS) as sign_up:
        async with events._channel_held(scene, BUSY):
            if clear:
                await io.clear_channel(scene.channel)
            await events._send_image(scene, "chaos", "0.png")
            await sign_up.open(events._wait(bot, SIGN_UP))
        users = await sign_up.collect()
        if await sign_up.deleted():
            log.info("Chaos interrupted: its message was deleted.")
            return
    async with events._channel_held(scene, BUSY):
        await play(scene, users)


async def play(scene: "Scene", users: list[Any]) -> None:
    """The fight of ``users`` (the channel is held by the caller)."""
    if len(users) < MIN_PLAYERS:
        log.info("Chaos: too few defenders (%d).", len(users))
        text = MSG_TOO_FEW if not users else MSG_TOO_FEW_SOME.format(count=len(users), min=MIN_PLAYERS)
        await scene.send(text, **events._closing(scene))
        return
    defenders = [Defender(user) for user in users[:MAX_PLAYERS]]
    await scene.send(MSG_START.format(names=", ".join(f"**{name}**" for name in names_of(defenders))))
    await timing.pause(5)
    await challenge.countdown(scene.channel)
    interrupted = not await _fight(scene, defenders)
    await _finish(scene, defenders, signed_up=len(users), interrupted=interrupted)


async def _fight(scene: "Scene", defenders: list[Defender]) -> bool:
    """Play the rounds; False when Discord's lag ended the fight early."""
    bot = scene.bot
    played = 0
    disrupted = 0
    while played < ROUNDS and any(defender.standing for defender in defenders):
        lines, expected = build_round(defenders)
        seconds = round_time(len(expected) + DECOYS)
        header = MSG_ROUND.format(round=played + 1, rounds=ROUNDS, seconds=f"{seconds:g}")
        standing = [defender for defender in defenders if defender.standing]
        result = await challenge.ask_many(bot, scene.channel, f"{header}\n{lines}",
                                          players=[defender.member for defender in standing],
                                          timeout=timing.timeout(seconds))
        if result.disrupted:
            disrupted += 1
            log.warning("Chaos round disrupted (%d/%d in a row).", disrupted, challenge.MAX_CONSECUTIVE_DISRUPTIONS)
            if disrupted >= challenge.MAX_CONSECUTIVE_DISRUPTIONS:
                return False
            await challenge.notify_disrupted(scene.channel)
            continue
        disrupted = 0
        played += 1
        good, hit, out = [], [], []
        for defender, name in zip(standing, names_of(standing)):
            if result.is_correct(defender.member, expected[int(defender.member.id)]):
                good.append(f"**{name}**")
                continue
            defender.hearts -= 1
            (hit if defender.standing else out).append(f"**{name}** {hearts_text(defender.hearts)}")
        summary = [MSG_ROUND_OK.format(names=", ".join(good))] if good else []
        if hit:
            summary.append(MSG_ROUND_HIT.format(names=", ".join(hit)))
        if out:
            summary.append(MSG_ROUND_OUT.format(names=", ".join(out)))
        if not hit and not out:
            summary.append(MSG_NOBODY_HIT)
        await scene.send("\n".join(summary))
        if played < ROUNDS and any(defender.standing for defender in defenders):
            await timing.pause(BETWEEN_ROUNDS)
    return True


async def _finish(scene: "Scene", defenders: list[Defender], *, signed_up: int, interrupted: bool) -> None:
    """The loot of everybody standing, or the lost wagon."""
    winners = [defender for defender in defenders if defender.standing]
    if interrupted:
        await scene.send(MSG_INTERRUPTED)
    if not winners:
        log.info("Chaos lost: every defender was knocked out.")
        await scene.send(MSG_LOST, **events._closing(scene))
        return
    log.info("Chaos won by %s.", [defender.member.id for defender in winners])
    await scene.send(MSG_WON.format(names=", ".join(f"**{name}**" for name in names_of(winners))))
    boost = signed_up * BOOST_PER_DEFENDER
    for number, defender in enumerate(winners, start=1):
        last = number == len(winners)
        try:
            await daily.rand_loot(scene, 2 if defender.unhurt else 1, defender.member, boost, panel=last)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - one failed drop must not take the others' loot
            log.exception("Chaos: the loot of %s failed.", defender.member.id)
            await scene.bot.log_to_owner(f"Napad na wioskę: błąd przy łupie gracza <@{defender.member.id}> - "
                                         "sprawdź log.")
            if last:  # (the drop that was to close the event: the closing line comes all the same)
                await scene.send(events.MSG_EVENT_OVER, **events._closing(scene))
