"""What the bot says about a recorded fight: the answer to "lag" and ``!walka``.

Owner's request (2026-11-22): "Jeśli ktoś napisze po takiej walce lag, lagi albo
inne odmiany wyślij mu loga z walki i wytłumacz dlaczego przegrał."

The fights are recorded by :mod:`altermmo.core.fightlog`.  Here:

* :func:`on_message` - a player who LOST a typed fight on this channel in the
  last :data:`COMPLAINT_WINDOW` s writes a lag complaint
  (:func:`altermmo.core.fightlog.is_lag_complaint`): the bot answers once per
  fight with the fight's log and why it was lost (:func:`explain`);
* :func:`show` - ``!walka <gracz>`` (administrators): the last recorded fight
  of a member, in the same format.

Rules:

* **honest, never accusing**: the answer says what the bot can see (Discord's
  own timestamps of its prompt and of the player's message, its latency, a
  disturbed connection) and what it cannot (the way between the player's
  device and Discord).  When the journal shows trouble on the bot's side - a
  disrupted round, a high latency, a late event loop - it says so plainly and
  the owner is told once (:func:`troubles`);
* an ordinary channel message that pings only the player who asked;
* **never during a typed fight** on the channel (``challenge.fight_on``): the
  answer waits until the channel is free, at most :data:`REPLY_PATIENCE` s,
  and is dropped after that;
* it waits (bounded) for the journal's late-answer watch of the decisive
  round, so that "your answer came 0.7 s too late" / "nothing came" is known;
* once per fight (a second complaint - of the same player or of another member
  of the party - gets nothing: the log is on the channel already), never for a
  fight that was won, never for somebody who did not fight, never for bots,
  never in private messages.  A fight interrupted for technical reasons gets
  one short line saying exactly that;
* nothing here can break message handling: :func:`on_message` is synchronous,
  never raises and does its waiting in a background task that
  ``fightlog.stop`` cancels at shutdown.

The Żniwiarz's fight (2026-11-30, ``features/reaper.py``) is a fight of
buttons: its answer speaks of rounds ("runda", never "tura" - as the fight's
own message), layouts and clicks (``CLICKS_*``), writes every number with the
Polish decimal comma (as the fight's message does), lists for every round how
soon the next layout followed the click (by Discord's clock; not for the round
that ended the fight - no layout follows it), says so when a click made in
time reached the bot only after its round had ended (trouble on the bot's
side), and otherwise keeps every rule above.

When the bot heard its prompt come back over the gateway (``challenge``, owner,
2026-12-04) it knows whether Discord handed the decisive prompt on to the
players' apps late (:attr:`Round.fanout_excess`): the bot's side is judged by
that, not by how long sending took - a late fan-out is admitted with the time
added to the limit (:data:`TROUBLE_LATE_FANOUT`), a prompt handed on in time
is said to be so, with the player's answer time against his usual one in that
fight (:data:`ON_TIME`).  Without it (no echo, too few prompts to compare)
the slow send is judged as before (:data:`TROUBLE_SLOW_PROMPT`).

A fight interrupted without a disrupted round (the Żniwiarz's fight broken by
an error, or its countdown that could not be posted) was not cut short by the
connection: it gets no answer to a complaint and ``!walka`` does not say
"problemy z połączeniem" about it (review 2026-11-30).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from ..core import challenge, fightlog, io
from ..core.fightlog import End, Fight, LateState, Outcome, Round
from ..settings import is_command_text

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: A complaint is answered when the fight ended at most this many seconds ago.
COMPLAINT_WINDOW = 600.0
#: How long the answer waits for a typed fight on the channel to end before it is dropped.
REPLY_PATIENCE = 120.0
#: How much longer than ``fightlog.LATE_WATCH`` the answer waits for the late-answer watch.
LATE_MARGIN = 5.0
#: How often the waiting answer looks again (seconds).
POLL = 0.25
#: A latency from which the bot's side counts as "not clean" (seconds).
HIGH_LATENCY = 0.4
#: An event loop late by this much in the decisive round is mentioned (seconds; above
#: ``challenge.STALL_LIMIT`` the round is repeated anyway).
STALL_NOTE = 0.25
#: How many of the last rounds the answer lists.
LIST_ROUNDS = 6
#: Discord's limit for a message.
MESSAGE_LIMIT = 2000

NO_MENTIONS = discord.AllowedMentions.none()

# -- texts ------------------------------------------------------------------------------------

MSG_HEAD = "<@{player}> Sprawdziłem zapis tej walki: **{label}**, {result}."
MSG_HEAD_ADMIN = "Ostatnia zapisana walka gracza **{name}**: **{label}**, {result} ({ago})."

RESULT_LOST = "przegrana w turze {number}"
RESULT_LOST_ASKED = "przegrana w turze {number} (pytanie było do **{name}**)"
RESULT_LOST_ASKED_YOU = "przegrana w turze {number} (pytanie było do Ciebie)"
RESULT_LOST_PLAIN = "przegrana"
RESULT_DUEL_LOST = "przegrana z **{winner}** (tur: {turns})"
RESULT_DUEL = "**{winner}** wygrywa z **{loser}** (tur: {turns})"
RESULT_WON = "wygrana"
RESULT_DRAW = "remis"
RESULT_INTERRUPTED = "przerwana przez problemy z połączeniem"
RESULT_UNKNOWN = "bez zapisanego wyniku (trwa albo przerwał ją błąd)"

LABEL_TOWER = "Wieża Śmierci, piętro {floor}"
LABEL_BOSS = "walka z bossem"
LABEL_GROUP = "drużynowa walka z bossem"
LABEL_HUNT = "polowanie"
LABEL_HUNT_PARTY = "polowanie w drużynie"
LABEL_DUEL = "pojedynek"
LABEL_REAPER = "walka ze Żniwiarzem"
LABEL_DEITY = "walka z bóstwem"

MSG_WHY = "**Dlaczego:** {verdict} Słowo „{word}”, limit **{limit}** - {detail}"
#: ... of a deity's round (:attr:`Round.loose`): a whole sentence, not a word.
MSG_WHY_SENTENCE = "**Dlaczego:** {verdict} Zdanie „{word}”, limit **{limit}** - {detail}"
MSG_WHY_UNKNOWN = ("**Dlaczego:** nie mam zapisu tury, która rozstrzygnęła tę walkę, więc nie potrafię "
                   "powiedzieć nic więcej.")

VERDICT_LATE = "{answer} przyszła po czasie."
#: An answer written in time (Discord's stamps) that reached the bot only after the round's verdict
#: (``fightlog.written_in_time``; since 2026-12-04 the round ends at its limit - the owner is told of it).
VERDICT_DELIVERED_LATE = "{answer} była na czas, ale dotarła do mnie dopiero po końcu tury."
VERDICT_NOTHING = "na to pytanie nie dotarła do mnie żadna odpowiedź."
VERDICT_SILENT = "w czasie tury nie dotarła odpowiedź."
VERDICT_WRONG = "pomyłka w słowie - czas nie miał tu znaczenia."
VERDICT_WRONG_SENTENCE = "pomyłka w zdaniu - czas nie miał tu znaczenia."
VERDICT_STALE = "spóźniona odpowiedź z poprzedniej tury została policzona jako odpowiedź na to pytanie."
#: A newcomer's word came with spaces, he was told so (``challenge.coach``) and then the time ran out.
VERDICT_COACHED = "słowo przyszło ze spacjami - była podpowiedź i więcej czasu, ale poprawne słowo nie dotarło w czasie."
DETAIL_COACHED = ("po podpowiedzi, żeby wpisać słowo bez spacji, czas tury wydłużyłem o **{extra}**; poprawne słowo "
                  "nie dotarło przed jego końcem.")
VERDICT_WRONG_PLAYER = "odpisał ktoś inny, niż był pytany."

DETAIL_LATE = ("wiadomość („{text}”) została utworzona na Discordzie **{after}** po moim pytaniu, czyli "
               "**{over} po limicie** (zaliczam odpowiedzi utworzone do {tolerance} po limicie).")
DETAIL_DELIVERED_LATE = ("wiadomość („{text}”) została utworzona na Discordzie **{after}** po moim pytaniu, "
                         "czyli w limicie (zaliczam odpowiedzi utworzone do {tolerance} po nim), ale Discord "
                         "doręczył mi ją dopiero po ogłoszeniu wyniku tury.")
DETAIL_LATE_OTHER = ("{first} („{text}”) została utworzona na Discordzie **{after}** po moim pytaniu, czyli "
                     "**{over} po limicie**, i nie było to wymagane słowo.")
DETAIL_LATE_OTHER_SENTENCE = DETAIL_LATE_OTHER.replace("wymagane słowo", "wymagane zdanie")
DETAIL_NOTHING = ("w czasie tury nie dotarła {none}, a przez następne {watch} po niej nie przyszła {sender} "
                  "żadna odpowiedź (komend i wiadomości o lagu nie liczę).")
DETAIL_NEXT = "w czasie tury nie dotarła {none}; nasłuchiwałem jeszcze {watch}, do następnego pytania."
DETAIL_WATCHING = "w czasie tury nie dotarła {none}; wciąż nasłuchuję, czy coś jeszcze przyjdzie."
DETAIL_SILENT = "w czasie tury nie dotarła {none}."
DETAIL_WRONG = "odpowiedź przyszła w czasie (po **{elapsed}**), ale brzmiała „{typed}”."
DETAIL_STALE = (" To słowo z tury {number}: dotarło już po jej czasie, więc zostało policzone jako "
                "odpowiedź na następne pytanie.")
DETAIL_WRONG_PLAYER = ("pytanie było do gracza **{asked}**, a w czasie (po **{elapsed}**) odpisał gracz "
                       "**{other}** („{typed}”); w tej walce liczy się to jako pomyłka.")

MSG_DUEL_WHY = ("**Dlaczego:** pojedynek rozstrzygają obrażenia z wielu tur - im szybsza poprawna odpowiedź, "
                "tym większe; tura bez odpowiedzi w czasie albo z błędem nie zadaje ich wcale. {tally}")
DUEL_TALLY_YOU = ("Twoje tury: {asked}, z tego poprawne: {correct}, bez odpowiedzi w czasie: {timeouts}, "
                  "z błędem: {wrong}.")
DUEL_TALLY = ("Tury gracza **{name}**: {asked}, z tego poprawne: {correct}, bez odpowiedzi w czasie: "
              "{timeouts}, z błędem: {wrong}.")
MSG_DUEL_LAST = " Ostatnia nieudana tura ({number}): słowo „{word}”, limit **{limit}** - {detail}"

MSG_ROUNDS = "**Ostatnie tury:**"
LINE_PET = "tura {number}{who}: atak towarzysza, bez pytania"
LINE_DISRUPTED = "tura {number}{who}: zakłócona przez połączenie - powtórzona, nie liczy się"
LINE_CORRECT = "tura {number}{who}: limit {limit} - {time}, dobrze"
LINE_WRONG = "tura {number}{who}: limit {limit} - {time}, błędne słowo"
LINE_WRONG_SENTENCE = "tura {number}{who}: limit {limit} - {time}, błędne zdanie"
LINE_WRONG_PLAYER = "tura {number}{who}: limit {limit} - {time}, odpisał gracz {other}"
LINE_LATE = "tura {number}{who}: limit {limit} - {time}, po czasie"
LINE_SILENT = "tura {number}{who}: limit {limit} - brak odpowiedzi"
LINE_RUNNING = "tura {number}{who}: limit {limit} - w toku"
NOTE_SAVED_BY_PET = " (towarzysz ochronił)"
NOTE_SAVED_BY_SPARE = " (zapasowa szansa drużyny)"
NOTE_SAVED_BY_DUST = " (Nieuchwytny pył)"

MSG_HOW = ("**Jak mierzę czas:** od chwili, gdy moje pytanie pojawiło się na Discordzie, do chwili, gdy "
           "Discord utworzył wiadomość z odpowiedzią (oba znaczniki czasu nadaje Discord) - moje własne "
           "opóźnienie się do tego nie wlicza.")
MSG_STEADY = (" W tej turze mój ping wynosił **{ping} ms**, a połączenie z Discordem było stabilne: po "
              "stronie bota nie widzę w tej walce zakłóceń.")
MSG_BLIND = (" Nie widzę natomiast drogi między {device} a Discordem, w obie strony - jeśli tam coś się "
             "opóźniło, ten czas wliczył się do {reply}.")
MSG_BLIND_NOTHING = (" Nie widzę natomiast drogi między {device} a Discordem, w obie strony - jeśli "
                     "wiadomość tam utknęła, Discord jej nie dostał.")
MSG_TROUBLE = (" W tej walce bot miał jednak problemy: {troubles}. Pomiar opiera się na znacznikach czasu "
               "Discorda, więc nie powinno to zmienić wyniku, ale nie mogę tego wykluczyć - zgłoszenie może "
               "być zasadne i przekazałem je właścicielowi.")
MSG_TROUBLE_ADMIN = (" W tej walce bot miał jednak problemy: {troubles}. Pomiar opiera się na znacznikach "
                     "czasu Discorda, więc nie powinno to zmienić wyniku, ale nie da się tego wykluczyć.")
#: With a late fan-out among the troubles: Discord's timestamps do not show that delay - the added time does.
MSG_TROUBLE_FANOUT = (" W tej walce bot miał jednak problemy: {troubles}. Doliczony czas powinien wyrównać to "
                      "opóźnienie, ale nie mogę wykluczyć, że nie wystarczył - zgłoszenie może być zasadne i "
                      "przekazałem je właścicielowi.")
MSG_TROUBLE_FANOUT_ADMIN = (" W tej walce bot miał jednak problemy: {troubles}. Doliczony czas powinien wyrównać "
                            "to opóźnienie, ale nie da się wykluczyć, że nie wystarczył.")
MSG_TECH = " Ping bota w tej walce: {low}-{high} ms; zakłócone tury: {disrupted}."

TROUBLE_DISRUPTED_ONE = "tura {numbers} została zakłócona przez połączenie i powtórzona (nie liczyła się)"
TROUBLE_DISRUPTED_MANY = "tury {numbers} zostały zakłócone przez połączenie i powtórzone (nie liczyły się)"
TROUBLE_LATENCY_DECISIVE = "mój ping w decydującej turze wynosił {ping} ms"
TROUBLE_LATENCY = "mój ping dochodził w tej walce do {ping} ms"
TROUBLE_DROPPED = "połączenie z Discordem zostało zerwane w trakcie tury {numbers}"
TROUBLE_STALL = "bot zaciął się w decydującej turze na {stall}"
TROUBLE_SLOW_PROMPT = ("Discord potwierdził moje pytanie w decydującej turze dopiero po {send} - mogło dotrzeć do "
                       "Ciebie z opóźnieniem, dlatego czas tej tury wydłużyłem o {bonus}")
#: The decisive prompt's fan-out was late (``Round.fanout_excess``): the delay and what the limit grew by.
TROUBLE_LATE_FANOUT = ("Discord rozesłał moje pytanie w decydującej turze z opóźnieniem {delay} względem innych "
                       "pytań - doliczyłem {bonus} do limitu tej tury")
TROUBLE_WATCH = ("moje połączenie z Discordem zostało zerwane, kiedy po decydującej turze nasłuchiwałem "
                 "spóźnionej odpowiedzi - mogłem jej nie usłyszeć")

#: The decisive prompt was handed on in time (its fan-out is known and not late): said plainly ...
ON_TIME = " Discord rozesłał moje pytanie w decydującej turze na czas (bez opóźnienia względem innych pytań){bonus}."
#: ... with the time added all the same because sending it was slow (``challenge.slow_send_bonus``) ...
ON_TIME_BONUS = "; jego wysyłanie trwało jednak dłużej, więc i tak doliczyłem do limitu {bonus}"
#: ... and when the right word came late: when it was created, against the player's usual time in the fight.
ON_TIME_ANSWER = " {answer} została utworzona **{after}** po pojawieniu się pytania{usual}."
ON_TIME_USUAL = ", a {answers} w tej walce przychodziły zwykle po około **{usual}**"

MSG_INTERRUPTED = ("<@{player}> Ta walka (**{label}**) została przerwana przez problemy z połączeniem: kilka "
                   "tur z rzędu było zakłóconych i nie dało się ich uczciwie ocenić. Nikt jej nie przegrał.")

MSG_USAGE = ("Użycie: **!walka gracz** (wzmianka, id albo nick) - ostatnia zapisana walka gracza. Zapis "
             "jest trzymany przez 30 minut po walce i znika przy restarcie bota.")
MSG_NO_FIGHT = ("Nie mam zapisanej walki tego gracza (zapis jest trzymany przez 30 minut po walce i znika "
                "przy restarcie bota).")

#: The Żniwiarz's fight (``fightlog.KIND_REAPER``): rounds of buttons, not of words - "runda" everywhere
#: (the fight's own message says "Runda"), numbers with the decimal comma.
RESULT_CLICKS_LOST = "przegrana w rundzie {number}"
CLICKS_WHY_WRONG = ("**Dlaczego:** trzeba było kliknąć {target}, a kliknięty został {clicked} (po **{elapsed}**) - "
                    "czas nie miał tu znaczenia.")
CLICKS_WHY_LATE = ("**Dlaczego:** kliknięcie ({clicked}) przyszło po czasie: Discord przyjął je **{after}** po "
                   "pokazaniu planszy, a limit wynosił **{limit}** (zaliczam kliknięcia do {tolerance} po limicie).")
#: A click made in time by Discord's clock that reached the bot only after the round had ended.
CLICKS_WHY_DELIVERED_LATE = ("**Dlaczego:** kliknięcie ({clicked}) było na czas - Discord przyjął je **{after}** po "
                             "pokazaniu planszy, przy limicie **{limit}** - ale dotarło do mnie dopiero po końcu "
                             "rundy (po limicie czekam na kliknięcia jeszcze {grace}).")
CLICKS_WHY_SILENT = "**Dlaczego:** w czasie rundy (limit **{limit}**) nie dotarło do mnie żadne kliknięcie."
CLICKS_WHY_UNKNOWN = ("**Dlaczego:** nie mam zapisu rundy, która rozstrzygnęła tę walkę, więc nie potrafię "
                      "powiedzieć nic więcej.")
CLICKS_ROUNDS = "**Ostatnie rundy:**"
CLICKS_LINE_CORRECT = "runda {number}: {target}, limit {limit} - {time}, dobrze"
CLICKS_LINE_WRONG = "runda {number}: {target}, limit {limit} - {time}, kliknięte {clicked}"
CLICKS_LINE_LATE = "runda {number}: {target}, limit {limit} - {time}, po czasie"
CLICKS_LINE_DELIVERED_LATE = "runda {number}: {target}, limit {limit} - {time}, na czas, ale dotarło po końcu rundy"
CLICKS_LINE_SILENT = "runda {number}: {target}, limit {limit} - brak kliknięcia"
CLICKS_LINE_RUNNING = "runda {number}: {target}, limit {limit} - w toku"
CLICKS_LINE_DISRUPTED = "runda {number}: zakłócona - powtórzona, nie liczy się"
#: Not for the round that ended the fight (what followed its click was the end, no layout).
CLICKS_LINE_NEXT = "; następna plansza po {time}"
CLICKS_HOW = ("**Jak mierzę czas:** od chwili, gdy Discord pokazał planszę rundy, do chwili, gdy Discord przyjął "
              "kliknięcie (oba znaczniki czasu nadaje Discord) - moje własne opóźnienie się do tego nie wlicza.")
CLICKS_TURNAROUND = " Od kliknięcia do następnej planszy mijało w tej walce od {low} do {high} (według zegara Discorda)."
CLICKS_TURNAROUND_ONE = " Od kliknięcia do następnej planszy minęło w tej walce {time} (według zegara Discorda)."
CLICKS_STEADY = (" W tej rundzie mój ping wynosił **{ping} ms**, a połączenie z Discordem było stabilne: po "
                 "stronie bota nie widzę w tej walce zakłóceń.")
#: The decisive round's click was in time and reached the bot too late: the trouble decided the fight.
CLICKS_TROUBLE_DECIDED = (" W tej walce bot miał jednak problemy: {troubles}. Kliknięcie w decydującej rundzie było "
                          "na czas, więc zgłoszenie jest zasadne - przekazałem je właścicielowi.")
CLICKS_TROUBLE_DECIDED_ADMIN = (" W tej walce bot miał jednak problemy: {troubles}. Kliknięcie w decydującej rundzie "
                                "było na czas, więc to one zdecydowały o wyniku.")
CLICKS_TECH = " Ping bota w tej walce: {low}-{high} ms; zakłócone rundy: {disrupted}."
CLICKS_TROUBLE_DISRUPTED_ONE = "runda {numbers} została zakłócona przez połączenie i powtórzona (nie liczyła się)"
CLICKS_TROUBLE_DISRUPTED_MANY = "rundy {numbers} zostały zakłócone przez połączenie i powtórzone (nie liczyły się)"
CLICKS_TROUBLE_LATENCY_DECISIVE = "mój ping w decydującej rundzie wynosił {ping} ms"
CLICKS_TROUBLE_DROPPED = "połączenie z Discordem zostało zerwane w trakcie rundy {numbers}"
CLICKS_TROUBLE_STALL = "bot zaciął się w decydującej rundzie na {stall}"
CLICKS_TROUBLE_SLOW_SHOW = ("Discord pokazał planszę decydującej rundy dopiero po {send} - mogła dotrzeć do Ciebie "
                            "z opóźnieniem, dlatego czas tej rundy wydłużyłem o {bonus}")
CLICKS_TROUBLE_DELIVERED_ONE = "kliknięcie z rundy {numbers} było na czas, ale dotarło do bota dopiero po jej końcu"
CLICKS_TROUBLE_DELIVERED_MANY = ("kliknięcia z rund {numbers} były na czas, ale dotarły do bota dopiero po ich "
                                 "końcu")
CLICKS_INTERRUPTED = ("<@{player}> Ta walka (**{label}**) została przerwana przez problemy z połączeniem: kilka "
                      "rund z rzędu było zakłóconych i nie dało się ich uczciwie ocenić. Nikt jej nie przegrał.")
CLICKS_BLIND = (" Nie widzę natomiast drogi między {device} a Discordem, w obie strony - jeśli tam coś się "
                "opóźniło, ten czas wliczył się do kliknięcia.")
CLICKS_BLIND_NOTHING = (" Nie widzę natomiast drogi między {device} a Discordem, w obie strony - jeśli kliknięcie "
                        "tam utknęło, Discord go nie dostał.")

LOG_COMPLAINT = ("Zgłoszenie laga może być zasadne: <@{player}> napisał o lagu po przegranej walce "
                 "({label}), a zapis walki pokazuje problemy po stronie bota: {troubles}. Szczegóły: "
                 "`!walka {player}` (zapis jest trzymany 30 minut).")


# -- small helpers ----------------------------------------------------------------------------

def _s(seconds: float | None) -> str:
    return f"{seconds or 0.0:.2f} s"


def _sc(seconds: float | None) -> str:
    """``1,21 s`` - the Żniwiarz's answer writes numbers as his fight does (the Polish decimal comma)."""
    return _s(seconds).replace(".", ",")


def _delivered_late(entry: Round) -> bool:
    """A click round whose click was made in time (Discord's clock) but reached the bot after the round ended."""
    late = entry.late
    return (entry.click is not None and late is not None and not late.in_grace
            and late.after <= entry.limit + challenge.TOLERANCE)


def _ended_it(fight: Fight, entry: Round) -> bool:
    """``entry`` is the round that ended the fight (what followed its click was the end, not a layout)."""
    return fight.end is not None and bool(fight.rounds) and entry is fight.rounds[-1]


def _plain(text: Any) -> str:
    """``text`` shown as it was typed: no formatting, no mention."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(text or "")))


def _in_code(text: Any) -> str:
    return str(text or "").replace("`", "'")


def label(fight: Fight) -> str:
    """The Polish name of the fight."""
    if fight.kind == fightlog.KIND_TOWER:
        return LABEL_TOWER.format(floor=fight.detail)
    if fight.kind == fightlog.KIND_GROUP:
        return LABEL_GROUP
    if fight.kind == fightlog.KIND_DUEL:
        return LABEL_DUEL
    if fight.kind == fightlog.KIND_HUNT:
        return LABEL_HUNT_PARTY if fight.party else LABEL_HUNT
    if fight.kind == fightlog.KIND_REAPER:
        return LABEL_REAPER
    if fight.kind == fightlog.KIND_DEITY:
        return LABEL_DEITY
    return LABEL_BOSS


@dataclass(frozen=True)
class _Voice:
    """How the player a round was addressed to is spoken about: "you" or by name."""

    answer: str   # nominative, starts a sentence part: "Twoja odpowiedź"
    first: str    # "pierwsza Twoja wiadomość po tym pytaniu"
    none: str     # "żadna Twoja wiadomość"
    sender: str   # "od Ciebie"
    device: str   # "Twoim urządzeniem"
    reply: str    # genitive: "Twojej odpowiedzi"
    answers: str = ""  # plural: "Twoje poprawne odpowiedzi"


_YOU = _Voice("Twoja odpowiedź", "pierwsza Twoja wiadomość po tym pytaniu", "żadna Twoja wiadomość",
              "od Ciebie", "Twoim urządzeniem", "Twojej odpowiedzi", "Twoje poprawne odpowiedzi")


def _voice(entry: Round, viewer_id: int | None) -> _Voice:
    if viewer_id is not None and entry.asked_id == viewer_id:
        return _YOU
    name = _plain(entry.asked_name)
    return _Voice(f"odpowiedź gracza **{name}**", f"pierwsza wiadomość gracza **{name}** po tym pytaniu",
                  f"żadna wiadomość gracza **{name}**", f"od gracza **{name}**", "urządzeniem gracza",
                  f"odpowiedzi gracza **{name}**", f"poprawne odpowiedzi gracza **{name}**")


# -- what went wrong on the bot's side ---------------------------------------------------------

def troubles(fight: Fight) -> list[str]:
    """What the journal shows on the bot's side that could matter (empty: nothing).

    A round repeated because the connection dropped or the event loop
    stalled, a latency of :data:`HIGH_LATENCY` or more, a connection that
    dropped during an answered round, an event loop late by
    :data:`STALL_NOTE` or more in the decisive round, a connection that
    dropped while the journal listened for the decisive round's late answer
    and heard nothing.  The timing itself
    rests on Discord's timestamps, so none of this proves the result wrong -
    but with any of it a complaint may be justified, and the owner is told.
    The Żniwiarz's fight says "runda" and adds a click made in time that
    reached the bot only after its round had ended.
    """
    clicks = fight.kind == fightlog.KIND_REAPER
    found: list[str] = []
    disrupted = [str(entry.number) for entry in fight.disrupted_rounds()]
    if len(disrupted) == 1:
        found.append((CLICKS_TROUBLE_DISRUPTED_ONE if clicks else TROUBLE_DISRUPTED_ONE).format(numbers=disrupted[0]))
    elif disrupted:
        found.append((CLICKS_TROUBLE_DISRUPTED_MANY if clicks else TROUBLE_DISRUPTED_MANY)
                     .format(numbers=", ".join(disrupted)))
    decisive = fight.decisive
    if decisive is not None and decisive.latency >= HIGH_LATENCY:
        found.append((CLICKS_TROUBLE_LATENCY_DECISIVE if clicks else TROUBLE_LATENCY_DECISIVE)
                     .format(ping=round(decisive.latency * 1000)))
    else:
        worst = max((entry.latency for entry in fight.rounds), default=0.0)
        if worst >= HIGH_LATENCY:
            found.append(TROUBLE_LATENCY.format(ping=round(worst * 1000)))
    dropped = [str(entry.number) for entry in fight.rounds
               if entry.disturbed and entry.outcome is not Outcome.DISRUPTED]
    if dropped:
        found.append((CLICKS_TROUBLE_DROPPED if clicks else TROUBLE_DROPPED).format(numbers=", ".join(dropped)))
    if decisive is not None and decisive.stall >= STALL_NOTE:
        found.append(CLICKS_TROUBLE_STALL.format(stall=_sc(decisive.stall)) if clicks
                     else TROUBLE_STALL.format(stall=_s(decisive.stall)))
    if decisive is not None and not clicks and getattr(decisive, "fanout_excess", None) is not None:
        if late_fanout(decisive):  # (known: the fan-out decides, not the send time)
            found.append(TROUBLE_LATE_FANOUT.format(delay=_s(decisive.fanout_excess), bonus=_s(decisive.stretch)))
    elif decisive is not None and getattr(decisive, "stretch", 0.0) > 0:
        found.append(CLICKS_TROUBLE_SLOW_SHOW.format(send=_sc(decisive.send_time), bonus=_sc(decisive.stretch))
                     if clicks else
                     TROUBLE_SLOW_PROMPT.format(send=_s(decisive.send_time), bonus=_s(decisive.stretch)))
    if decisive is not None and decisive.late is None and decisive.watch_disturbed:
        found.append(TROUBLE_WATCH)
    late = [str(entry.number) for entry in fight.rounds if _delivered_late(entry)]
    if len(late) == 1:
        found.append(CLICKS_TROUBLE_DELIVERED_ONE.format(numbers=late[0]))
    elif late:
        found.append(CLICKS_TROUBLE_DELIVERED_MANY.format(numbers=", ".join(late)))
    return found


def late_fanout(entry: Round) -> bool:
    """True when ``entry``'s prompt is known to have reached the players' apps late (more than the jitter)."""
    excess = getattr(entry, "fanout_excess", None)
    return excess is not None and excess > challenge.FANOUT_TOLERANCE


def _usual(fight: Fight, entry: Round) -> float | None:
    """The median time of the asked player's right answers in ``fight`` (not ``entry``); None without any."""
    if entry.asked_id is None:
        return None
    times = sorted(item.elapsed for item in fight.rounds_of(entry.asked_id)
                   if item is not entry and item.outcome is Outcome.CORRECT and item.elapsed is not None)
    if not times:
        return None
    middle = len(times) // 2
    return times[middle] if len(times) % 2 else (times[middle - 1] + times[middle]) / 2


def _on_time(fight: Fight, entry: Round, voice: _Voice) -> str:
    """The decisive prompt was handed on in time: said so, with the answer's time against the usual one."""
    text = ON_TIME.format(bonus=ON_TIME_BONUS.format(bonus=_s(entry.stretch)) if entry.stretch > 0 else "")
    late = entry.late
    if late is not None and fightlog.answer_matches(entry, late.text):
        usual = _usual(fight, entry)
        answer = voice.answer[:1].upper() + voice.answer[1:]
        text += ON_TIME_ANSWER.format(answer=answer, after=_s(late.after), usual="" if usual is None else
                                      ON_TIME_USUAL.format(answers=voice.answers, usual=_s(usual)))
    return text


# -- the text ---------------------------------------------------------------------------------

def _detail(entry: Round, viewer_id: int | None) -> tuple[str, str]:
    """``(verdict, detail)``: why the round failed, in plain words and with the numbers."""
    voice = _voice(entry, viewer_id)
    if entry.outcome is Outcome.WRONG_WORD:
        detail = DETAIL_WRONG.format(elapsed=_s(entry.elapsed), typed=_plain(entry.typed))
        if entry.stale_of is not None:
            return VERDICT_STALE, detail + DETAIL_STALE.format(number=entry.stale_of)
        return (VERDICT_WRONG_SENTENCE if entry.loose else VERDICT_WRONG), detail
    if entry.outcome is Outcome.WRONG_PLAYER:
        return VERDICT_WRONG_PLAYER, DETAIL_WRONG_PLAYER.format(
            asked=_plain(entry.asked_name), elapsed=_s(entry.elapsed), other=_plain(entry.typed_by_name),
            typed=_plain(entry.typed))
    late = entry.late
    if late is not None:
        numbers = {"text": _plain(late.text), "after": _s(late.after), "over": _s(late.after - entry.limit)}
        if fightlog.answer_matches(entry, late.text) and fightlog.written_in_time(entry):
            return (VERDICT_DELIVERED_LATE.format(answer=voice.answer),
                    DETAIL_DELIVERED_LATE.format(tolerance=_s(challenge.TOLERANCE), **numbers))
        if fightlog.answer_matches(entry, late.text):
            return (VERDICT_LATE.format(answer=voice.answer),
                    DETAIL_LATE.format(tolerance=_s(challenge.TOLERANCE), **numbers))
        return VERDICT_SILENT, (DETAIL_LATE_OTHER_SENTENCE if entry.loose else DETAIL_LATE_OTHER).format(
            first=voice.first, **numbers)
    if getattr(entry, "coach_extra", 0.0) > 0:  # (his spread-out word did arrive: no "nothing came")
        return VERDICT_COACHED, DETAIL_COACHED.format(extra=_s(entry.coach_extra))
    if entry.late_state is LateState.NOTHING:
        return (VERDICT_NOTHING,
                DETAIL_NOTHING.format(none=voice.none, sender=voice.sender, watch=f"{entry.watched:.0f} s"))
    if entry.late_state is LateState.NEXT_PROMPT:
        return VERDICT_SILENT, DETAIL_NEXT.format(none=voice.none, watch=f"{entry.watched:.1f} s")
    if entry.late_state is LateState.WATCHING:
        return VERDICT_SILENT, DETAIL_WATCHING.format(none=voice.none)
    return VERDICT_SILENT, DETAIL_SILENT.format(none=voice.none)


def _why(fight: Fight, viewer_id: int | None, subject_id: int | None) -> str:
    entry = fight.decisive
    if fight.kind == fightlog.KIND_DUEL:
        loser = fight.losers[0] if fight.losers else subject_id
        mine = fight.rounds_of(loser) if loser is not None else []
        counts = {"asked": len(mine),
                  "correct": sum(1 for item in mine if item.outcome is Outcome.CORRECT),
                  "timeouts": sum(1 for item in mine if item.outcome is Outcome.TIMEOUT),
                  "wrong": sum(1 for item in mine if item.outcome is Outcome.WRONG_WORD)}
        if viewer_id is not None and loser == viewer_id:
            tally = DUEL_TALLY_YOU.format(**counts)
        else:
            tally = DUEL_TALLY.format(name=_plain(fight.name_of(loser)), **counts)
        text = MSG_DUEL_WHY.format(tally=tally)
        if entry is not None:
            text += MSG_DUEL_LAST.format(number=entry.number, word=_plain(entry.word), limit=_s(entry.limit),
                                         detail=_detail(entry, viewer_id)[1])
        return text
    if entry is None:
        return MSG_WHY_UNKNOWN
    verdict, detail = _detail(entry, viewer_id)
    return (MSG_WHY_SENTENCE if entry.loose else MSG_WHY).format(verdict=verdict, word=_plain(entry.word),
                                                                limit=_s(entry.limit), detail=detail)


def _line(fight: Fight, entry: Round) -> str:
    who = f" ({_in_code(entry.asked_name)})" if fight.party and entry.asked_name else ""
    values = {"number": entry.number, "who": who, "limit": _s(entry.limit)}
    if entry.outcome is Outcome.PET_ATTACK:
        return LINE_PET.format(**values)
    if entry.outcome is Outcome.DISRUPTED:
        return LINE_DISRUPTED.format(**values)
    if entry.outcome is Outcome.CORRECT:
        line = LINE_CORRECT.format(time=_s(entry.elapsed), **values)
    elif entry.outcome is Outcome.WRONG_WORD:
        line = (LINE_WRONG_SENTENCE if entry.loose else LINE_WRONG).format(time=_s(entry.elapsed), **values)
    elif entry.outcome is Outcome.WRONG_PLAYER:
        line = LINE_WRONG_PLAYER.format(time=_s(entry.elapsed), other=_in_code(entry.typed_by_name), **values)
    elif entry.outcome is Outcome.TIMEOUT:
        line = (LINE_LATE.format(time=_s(entry.late.after), **values) if entry.late is not None
                else LINE_SILENT.format(**values))
    else:
        return LINE_RUNNING.format(**values)
    if entry.saved == fightlog.SAVED_BY_PET:
        line += NOTE_SAVED_BY_PET
    elif entry.saved == fightlog.SAVED_BY_SPARE:
        line += NOTE_SAVED_BY_SPARE
    elif entry.saved == fightlog.SAVED_BY_DUST:
        line += NOTE_SAVED_BY_DUST
    return line


def _rounds(fight: Fight) -> str:
    """The last rounds as a short list (empty when nothing was recorded)."""
    shown = fight.rounds[-LIST_ROUNDS:]
    if not shown:
        return ""
    if fight.kind == fightlog.KIND_REAPER:
        return CLICKS_ROUNDS + "\n```\n" + "\n".join(_click_line(fight, entry) for entry in shown) + "\n```"
    return MSG_ROUNDS + "\n```\n" + "\n".join(_line(fight, entry) for entry in shown) + "\n```"


# -- the Żniwiarz's rounds of buttons ----------------------------------------------------------

def _target(entry: Round) -> str:
    return entry.click.target if entry.click is not None else _in_code(entry.word)


def _click_line(fight: Fight, entry: Round) -> str:
    """One round of buttons in the list: the target, the limit, the reaction - and how soon the next layout came."""
    values = {"number": entry.number, "target": _target(entry), "limit": _sc(entry.limit)}
    if entry.outcome is Outcome.DISRUPTED:
        return CLICKS_LINE_DISRUPTED.format(number=entry.number)
    if entry.outcome is Outcome.CORRECT:
        line = CLICKS_LINE_CORRECT.format(time=_sc(entry.elapsed), **values)
    elif entry.outcome in (Outcome.WRONG_WORD, Outcome.WRONG_PLAYER):
        line = CLICKS_LINE_WRONG.format(time=_sc(entry.elapsed), clicked=_in_code(entry.typed or "?"), **values)
    elif entry.outcome is Outcome.TIMEOUT:
        if entry.late is None:
            line = CLICKS_LINE_SILENT.format(**values)
        else:
            line = (CLICKS_LINE_DELIVERED_LATE if _delivered_late(entry) else CLICKS_LINE_LATE).format(
                time=_sc(entry.late.after), **values)
    else:
        return CLICKS_LINE_RUNNING.format(**values)
    if entry.click is not None and entry.click.next_after is not None and not _ended_it(fight, entry):
        line += CLICKS_LINE_NEXT.format(time=_sc(entry.click.next_after))
    if entry.saved == fightlog.SAVED_BY_DUST:
        line += NOTE_SAVED_BY_DUST
    return line


def _why_clicks(entry: Round | None) -> str:
    if entry is None:
        return CLICKS_WHY_UNKNOWN
    if entry.outcome in (Outcome.WRONG_WORD, Outcome.WRONG_PLAYER):
        return CLICKS_WHY_WRONG.format(target=_target(entry), clicked=_plain(entry.typed or "?"),
                                       elapsed=_sc(entry.elapsed))
    if entry.late is not None and _delivered_late(entry):
        return CLICKS_WHY_DELIVERED_LATE.format(clicked=_plain(entry.late.text), after=_sc(entry.late.after),
                                                limit=_sc(entry.limit), grace=_sc(entry.grace))
    if entry.late is not None:
        return CLICKS_WHY_LATE.format(clicked=_plain(entry.late.text), after=_sc(entry.late.after),
                                      limit=_sc(entry.limit), tolerance=_sc(challenge.TOLERANCE))
    return CLICKS_WHY_SILENT.format(limit=_sc(entry.limit))


def _how_clicks(fight: Fight, viewer_id: int | None, *, admin: bool) -> str:
    """How a click is timed, how soon the layouts followed the clicks, the bot's side, what it cannot see."""
    entry = fight.decisive
    text = CLICKS_HOW
    turnarounds = [item.click.next_after for item in fight.rounds
                   if item.click is not None and item.click.next_after is not None and not _ended_it(fight, item)]
    if len(turnarounds) == 1:
        text += CLICKS_TURNAROUND_ONE.format(time=_sc(turnarounds[0]))
    elif turnarounds:
        text += CLICKS_TURNAROUND.format(low=_sc(min(turnarounds)), high=_sc(max(turnarounds)))
    found = troubles(fight)
    decided = entry is not None and _delivered_late(entry)
    if found and decided:
        text += (CLICKS_TROUBLE_DECIDED_ADMIN if admin else CLICKS_TROUBLE_DECIDED).format(troubles="; ".join(found))
    elif found:
        text += (MSG_TROUBLE_ADMIN if admin else MSG_TROUBLE).format(troubles="; ".join(found))
    elif entry is not None:
        text += CLICKS_STEADY.format(ping=round(entry.latency * 1000))
    if entry is not None and entry.outcome is Outcome.TIMEOUT and not decided:
        device = _voice(entry, viewer_id).device
        text += (CLICKS_BLIND if entry.late is not None else CLICKS_BLIND_NOTHING).format(device=device)
    return text


def _how(fight: Fight, viewer_id: int | None, *, admin: bool) -> str:
    """How the time is measured, what the bot's side looked like, what the bot cannot see."""
    entry = fight.decisive
    text = MSG_HOW
    found = troubles(fight)
    if found and entry is not None and late_fanout(entry):
        text += (MSG_TROUBLE_FANOUT_ADMIN if admin else MSG_TROUBLE_FANOUT).format(troubles="; ".join(found))
    elif found:
        text += (MSG_TROUBLE_ADMIN if admin else MSG_TROUBLE).format(troubles="; ".join(found))
    elif entry is not None:
        text += MSG_STEADY.format(ping=round(entry.latency * 1000))
    if entry is not None and entry.outcome is Outcome.TIMEOUT:
        voice = _voice(entry, viewer_id)
        if getattr(entry, "fanout_excess", None) is not None and not late_fanout(entry):
            text += _on_time(fight, entry, voice)
        if entry.late is not None:
            text += MSG_BLIND.format(device=voice.device, reply=voice.reply)
        else:
            text += MSG_BLIND_NOTHING.format(device=voice.device)
    return text


def _result(fight: Fight, viewer_id: int | None, subject_id: int | None) -> str:
    if fight.kind == fightlog.KIND_DUEL and fight.end is End.WON:
        winner = _plain(", ".join(fight.name_of(player_id) for player_id in fight.winners))
        turns = max((entry.number for entry in fight.rounds), default=0)
        if viewer_id is not None and viewer_id in fight.losers:
            return RESULT_DUEL_LOST.format(winner=winner, turns=turns)
        loser = _plain(", ".join(fight.name_of(player_id) for player_id in fight.losers))
        return RESULT_DUEL.format(winner=winner, loser=loser, turns=turns)
    if fight.end is End.LOST:
        entry = fight.decisive
        if entry is None:
            return RESULT_LOST_PLAIN
        if not fight.party:
            return RESULT_LOST.format(number=entry.number)
        if viewer_id is not None and entry.asked_id == viewer_id:
            return RESULT_LOST_ASKED_YOU.format(number=entry.number)
        return RESULT_LOST_ASKED.format(number=entry.number, name=_plain(entry.asked_name))
    if fight.end is End.WON:
        return RESULT_WON
    if fight.end is End.DRAW:
        return RESULT_DRAW
    if fight.end is End.INTERRUPTED and fight.disrupted_rounds():
        return RESULT_INTERRUPTED
    return RESULT_UNKNOWN  # (interrupted with no disrupted round: an error, not the connection)


def _ago(fight: Fight) -> str:
    age = time.monotonic() - (fight.ended if fight.ended is not None else fight.started)
    return "przed chwilą" if age < 60 else f"{int(age // 60)} min temu"


def explain(fight: Fight, viewer_id: int | None = None, *, subject_id: int | None = None) -> str:
    """The fight's log and why it was lost, as one Discord message.

    ``viewer_id``: the player the answer is for ("you" where a round was
    his); None for the administrators' view of ``subject_id``'s fight, where
    everybody is named.  Always within :data:`MESSAGE_LIMIT`.
    """
    admin = viewer_id is None
    clicks = fight.kind == fightlog.KIND_REAPER  # (buttons, not words: its own wording)
    if clicks and fight.end is End.LOST:
        result = (RESULT_CLICKS_LOST.format(number=fight.decisive.number) if fight.decisive is not None
                  else RESULT_LOST_PLAIN)
    else:
        result = _result(fight, viewer_id, subject_id)
    if admin:
        head = MSG_HEAD_ADMIN.format(name=_plain(fight.name_of(subject_id)), label=label(fight),
                                     result=result, ago=_ago(fight))
    else:
        head = MSG_HEAD.format(player=viewer_id, label=label(fight), result=result)
    lost = bool(fight.losers)
    parts = [head]
    if lost:
        parts.append(_why_clicks(fight.decisive) if clicks else _why(fight, viewer_id, subject_id))
    rounds = _rounds(fight)
    if rounds:
        parts.append(rounds)
    if lost:
        parts.append(_how_clicks(fight, viewer_id, admin=admin) if clicks else _how(fight, viewer_id, admin=admin))
    elif fight.rounds:
        latencies = [entry.latency for entry in fight.rounds if entry.outcome is not Outcome.PET_ATTACK]
        parts.append((CLICKS_TECH if clicks else MSG_TECH).strip().format(
            low=round(min(latencies, default=0.0) * 1000), high=round(max(latencies, default=0.0) * 1000),
            disrupted=len(fight.disrupted_rounds())))
    text = "\n".join(parts)
    if len(text) > MESSAGE_LIMIT and rounds:   # (long names: the list goes first)
        parts.remove(rounds)
        text = "\n".join(parts)
    return text if len(text) <= MESSAGE_LIMIT else text[:MESSAGE_LIMIT - 1] + "…"


# -- the complaint ----------------------------------------------------------------------------

def on_message(bot: "AlterBot", message: Any) -> bool:
    """A message was written: answer it when it is a lag complaint about a fight just lost.

    True when an answer was started (it is sent by a background task).
    Synchronous and silent about everything else; never raises.
    """
    try:
        return _on_message(bot, message)
    except Exception:  # noqa: BLE001 - this feature must never break message handling
        log.exception("Could not look at a possible lag complaint.")
        return False


def _on_message(bot: "AlterBot", message: Any) -> bool:
    author = message.author
    if getattr(author, "bot", False) or getattr(message, "guild", None) is None:
        return False
    text = str(message.content or "")
    if is_command_text(text) or not fightlog.is_lag_complaint(text):
        return False
    fight = fightlog.last_fight(author.id)
    if fight is None or fight.answered or fight.channel_id != message.channel.id:
        return False
    # (A fight that is still running has no end: "lag" typed in it is an answer to its round.)
    if fight.ended is None or time.monotonic() - fight.ended > COMPLAINT_WINDOW:
        return False
    # (Interrupted with no disrupted round: an error or a countdown that could not be posted, not the
    # connection - no answer, as for a fight that raised.)
    interrupted_by_net = fight.end is End.INTERRUPTED and bool(fight.disrupted_rounds())
    if author.id not in fight.losers and not interrupted_by_net:
        return False
    fight.answered = True  # claimed before anything is awaited: a second complaint gets nothing
    return fightlog.spawn(_answer(bot, message.channel, author, fight), name="fight-report") is not None


async def _late_answer_known(fight: Fight) -> None:
    """Wait (bounded) until the watch for the decisive round's late answer is over."""
    entry = fight.decisive
    deadline = time.monotonic() + fightlog.LATE_WATCH + LATE_MARGIN
    while entry is not None and entry.late_state is LateState.WATCHING and time.monotonic() < deadline:
        await asyncio.sleep(POLL)


async def _channel_free(channel: Any) -> bool:
    """Wait until no typed fight is on the channel; False when that takes too long."""
    deadline = time.monotonic() + REPLY_PATIENCE
    while challenge.fight_on(channel):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(POLL)
    return True


async def _answer(bot: "AlterBot", channel: Any, player: Any, fight: Fight) -> None:
    """Send the answer to a complaint (see the module docstring for the rules).  Never raises."""
    try:
        await _late_answer_known(fight)
        if not await _channel_free(channel):
            log.info("Lag complaint of %s (%s): the channel stayed busy with a fight for %.0f s, "
                     "no answer.", player, player.id, REPLY_PATIENCE)
            return
        if fight.end is End.INTERRUPTED:
            text = (CLICKS_INTERRUPTED if fight.kind == fightlog.KIND_REAPER else MSG_INTERRUPTED).format(
                player=player.id, label=label(fight))
            found: list[str] = []
        else:
            text = explain(fight, player.id)
            found = troubles(fight)
        await io.send(channel, text, allowed_mentions=discord.AllowedMentions(
            everyone=False, roles=False, replied_user=False, users=[player]))
        log.info("Lag complaint of %s (%s) answered: %s, %s.", player, player.id, fightlog.kind_text(fight),
                 "trouble on the bot's side: " + "; ".join(found) if found else "nothing wrong on the bot's side")
        if found and not fight.owner_told:
            fight.owner_told = True
            await bot.log_to_owner(LOG_COMPLAINT.format(player=player.id, label=label(fight),
                                                        troubles="; ".join(found)), ping=True)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - an explanation is never worth an error
        log.exception("Could not answer the lag complaint of %s.", getattr(player, "id", player))


# -- !walka -----------------------------------------------------------------------------------

async def show(scene: "Scene", who: str | None) -> None:
    """``!walka <gracz>``: the last recorded fight of a member (pings nobody).

    Like every other answer it is not posted between the prompts of a typed
    fight: on a channel where one is on, it waits for the fight to end (at
    most :data:`REPLY_PATIENCE` s, then it is dropped - ask again, or on
    another channel).
    """
    if not who or not who.strip():
        text = MSG_USAGE
    else:
        found = fightlog.find_fight(who)
        text = MSG_NO_FIGHT if found is None else explain(found[0], None, subject_id=found[1])
    if not await _channel_free(scene.channel):
        log.info("!walka: the channel stayed busy with a fight for %.0f s, no answer.", REPLY_PATIENCE)
        return
    await io.send(scene.channel, text, allowed_mentions=NO_MENTIONS)
