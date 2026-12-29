"""Boss fights: the boss picture, lobbies, single / group / duel fights, loot and roles.

Port of the legacy ``functions/functions_boss.py``.  The boss *life-cycle*
(when a boss comes, what happens after a fight) lives in
:mod:`altermmo.features.boss_cycle`; this module is what the cycle calls.

Differences from the legacy code (the gameplay itself is unchanged):

* fights never touch the boss phase and never run the post-fight reset: they
  return a :class:`~altermmo.features.fight_types.FightResult` and the cycle
  does the rest, so a fight that raises can no longer leave ``BOSSALIVE`` stuck;
* every "type the word" round goes through :func:`altermmo.core.challenge.ask`
  (listening starts before the prompt, the player's reaction time is judged by
  Discord's timestamps, a round broken by a connection problem is repeated
  instead of punishing the player).  The legacy "lag compensation" is gone;
* lobbies queue the players' messages for their whole duration, so a
  ``!zaatakuj`` / ``!tak`` typed while the bot is sending something is not lost;
* buttons next to the typed commands: "Zaatakuj" under the boss picture (see
  :mod:`altermmo.features.boss_cycle`) and in the single lobby, "Dołącz" /
  "Gotowy" in the legendary lobby.  Clicks go into the same queue as the typed
  messages, so both obey the same rules and timing.  The legendary lobby is
  one panel (roster, buttons, time left) edited in place instead of a series
  of messages; it is posted anew only when somebody must be pinged.  The
  fight rounds themselves stay typed - typing in time is the game;
* once the boss is dead the fight is won, whatever happens afterwards: each
  piece of bookkeeping (record, ranking, loot, roles) is guarded on its own and
  a failure is reported to the owner's log channel;
* members who left the server, missing roles and missing channels are handled
  instead of crashing with ``None.attribute``.

``functions_boss.fSaveRespawnToFile`` / ``fReadRespawnFromFile`` (the unused
``respawnTimeInfo.txt`` predecessor of the ``BOSS`` table) and ``getContext``
(replaced by ``bot.boss_scene()``) are not ported.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterator, NamedTuple, Sequence

import discord

from ..core import challenge, fightlog, io, timing, ui
from ..core.challenge import Outcome
from ..settings import ASSETS_DIR, CONFIG_DIR, says_command
from . import (achievements, bond, boss_cycle, bossvariants, database, expsum, fight_types, general, godshards,
               items, lossmsg, modifiers, patrons, shortcuts, shrineperks, xpsteal)

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot
    from ..core.scene import Scene

log = logging.getLogger(__name__)


# -- numbers of the game ------------------------------------------------------------

#: Boss life by rarity: (min, max) of ``random.randint``; unknown rarities use the last one.
BOSS_HP_RANGES: dict[int, tuple[int, int]] = {0: (4, 6), 1: (6, 9), 2: (9, 12), 3: (15, 20)}
BOSS_HP_FALLBACK = (15, 20)

#: Experience for beating the kill record.
RECORD_EXP = 1500
#: Seconds for the very first word of a boss fight.
FIRST_ROUND_TIME = 7
#: Seconds per word against a mythic boss / in a group fight (before modifiers).
MYTHIC_ROUND_TIME = 1.5
GROUP_ROUND_TIME = 4
GROUP_RARITY = 3
GROUP_SIZE = 4
#: Mistakes the whole party may make before the boss wins.
GROUP_SPARE_CHANCES = 1

#: Single lobby: 4 steps of 15 s - one minute (1 s steps in debug mode) for another player to object.
LOBBY_STEPS = 4
LOBBY_STEP = 15
LOBBY_STEP_DEBUG = 1
#: Hard limit for typing the spell, counted from the moment it is shown.
SPELL_TIME = 15

#: Group lobby: steps of 300 s; after the fifth silent one the boss leaves.
GROUP_LOBBY_STEP = 300
GROUP_LOBBY_STEPS = 6
GROUP_CONFIRM_TIME = 60
#: A lobby panel is edited at most once per this many seconds (clicks in between are gathered).
PANEL_EDIT_INTERVAL = 1.0

DUEL_HP = 3000
DUEL_ROUND_TIME = 5
DUEL_MAX_TURNS = 40
DUEL_SPELL_TIME = 30
DUEL_SPELL_TRIES = 10
DUEL_RARITY = 2
DUEL_LOSER_POINTS = -12

#: Used when the guild does not tell its upload limit (10 MiB, Discord's lowest).
DEFAULT_UPLOAD_LIMIT = 10 * 1024 * 1024

LOOT_EXP = 0
LOOT_EGG = 10
LOOT_PET_LEVEL = 12
LOOT_REBIRTH_STONE = 13
LOOT_MIRROR = 14
LOOT_SKILL_GEM = 15
#: Appended to the drop line of a new skill gem (a player can collect several).
SKILL_GEM_HINT = "Działa tylko aktywny klejnot - zmienisz go komendą **!wybierzklejnot numer**."
#: After the line of an egg / a level the shrine's perk guaranteed (``modifiers.GUARANTEED_PET_REWARD``).
GUARANTEE_MARK = " *(dar kapliczki)*"
#: The lines of a guaranteed level / egg when the loot table has no such row to borrow the words from.
GUARANTEE_LEVEL_TEXT = "Twój towarzysz awansował na wyższy poziom! Sprawdź wpisując **!towarzysz**."
GUARANTEE_EGG_TEXT = "Czekaj... Co to? Jajko? Sprawdź wpisując **!towarzysz**."

_LOOT_TABLES: dict[int, str] = {
    0: "loot_details_Normal",
    1: "loot_details_Rare",
    2: "loot_details_Epic",
    3: "loot_details_Legend",
    4: "loot_details_Mythic",
}
_LOOT_TABLE_FALLBACK = "loot_details_Legend"

_PET_SKILL_KEYS = ("CRIT_PERC", "REPLACE_PERC", "DEF_PERC", "DROP_PERC", "LOWHP_PERC", "SLOW_PERC")

#: The chance (percent) that a supporter poses as the boss instead of a monster (``send_boss_image``).
#: Owner, 2026-12-02: "zredukuj szanse na pojawienie się bossa gracza. Może tylko do 10%" (it was the
#: legacy ``randint(0, 100) >= 50``: 51 of 101, about half of all bosses).
PLAYER_BOSS_PERCENT = 10

# -- words ---------------------------------------------------------------------------

#: The spell that decides who fights the boss / who starts a duel.
SPELL_WORDS: tuple[str, ...] = (
    "Zabawowy", "Spolegliwy", "Słonina", "Serownik", "Onegdaj", "Monidło", "Koafiura", "Blurb",
    "Prodiż", "Wszeteczeństwo", "Frymuśny", "Aha", "Kombinatoryka", "Rzęsiście", "Ancymonek",
    "Konkurencja", "Eksploracja", "Przepocony", "Śródziemie", "Ofiarny", "Zdelegalizowany",
    "Zakochany", "Zakłopotany", "Zdematerializowany", "Smoczy", "Zauroczony", "Zawistny",
    "Zaistniały", "Zorganizowany", "Demineralizacja",
)

#: (word to type, prompt) for normal, rare, epic and legendary bosses.
BOSS_ACTIONS: tuple[tuple[str, str], ...] = (
    ("unik", "Boss szarżuje na Ciebie! Wpisz **U N I K**"),
    ("atak", "Boss zawahał się! Teraz! Wpisz **A T A K**"),
    ("paruj", "Boss atakuje, nie masz miejsca na ucieczkę, wpisz **P A R U J**"),
    ("skok", "Boss próbuje ataku w nogi, wpisz **S K O K**"),
    ("bieg", "Boss szykuje potężny atak o szerokim zasięgu, wpisz **B I E G**"),
    ("turlaj", "Boss atakuje w powietrzu, wpisz **T U R L A J**"),
    ("czaruj", "Boss rzuca klątwę, wpisz **C Z A R U J**"),
    ("blok", "Boss atakuje, nie masz miejsca na ucieczkę, wpisz **B L O K**"),
    ("skacz", "Boss próbuje ataku w nogi, wpisz **S K A C Z**"),
    ("akcja", "Boss szarżuje na Ciebie, zrób coś, wpisz **A K C J A**"),
    ("krzyk", "Nie masz pojęcia co robić, wpisz **K R Z Y K**"),
    ("ruch", "Musisz zrobić cokolwiek, wpisz **R U C H**"),
    ("posuw", "Boss rzuca głazem w Twoją stronę, wpisz **P O S U W**"),
    ("impet", "Dostrzegasz szansę na uderzenie, wpisz **I M P E T**"),
    ("zryw", "Pojawiła się chwila zawachania potwora, wpisz **Z R Y W**"),
)

#: (word to type, prompt) for mythic bosses.
MYTHIC_ACTIONS: tuple[tuple[str, str], ...] = (
    ("zmykaj", "Boss szarżuje na Ciebie! Wpisz **Z M Y K A J**"),
    ("agresja", "Boss zawahał się! Teraz! Wpisz **A G R E S J A**"),
    ("parada", "Boss atakuje, nie masz miejsca na ucieczkę, wpisz **P A R A D A**"),
    ("uskok", "Boss próbuje ataku w nogi, wpisz **U S K O K**"),
    ("sprint", "Boss szykuje potężny atak o szerokim zasięgu, wpisz **S P R I N T**"),
    ("kulanie", "Boss atakuje w powietrzu, wpisz **K U L A N I E**"),
    ("zaklęcie", "Boss rzuca klątwę, wpisz **Z A K L Ę C I E**"),
    ("blokada", "Boss atakuje, nie masz miejsca na ucieczkę, wpisz **B L O K A D A**"),
    ("panika", "Nie masz pojęcia co robić, wpisz **P A N I K A**"),
    ("obrót", "Musisz zrobić cokolwiek, wpisz **O B R Ó T**"),
)

#: (word to type, prompt) for duels between two players.
DUEL_ACTIONS: tuple[tuple[str, str], ...] = (
    ("zmykaj", "Przeciwnik szarżuje na Ciebie! Wpisz **Z M Y K A J**"),
    ("agresja", "Przeciwnik zawahał się! Teraz! Wpisz **A G R E S J A**"),
    ("parada", "Przeciwnik atakuje, nie masz miejsca na ucieczkę, wpisz **P A R A D A**"),
    ("uskok", "Przeciwnik próbuje ataku w nogi, wpisz **U S K O K**"),
    ("sprint", "Przeciwnik szykuje potężny atak o szerokim zasięgu, wpisz **S P R I N T**"),
    ("kulanie", "Przeciwnik atakuje w powietrzu, wpisz **K U L A N I E**"),
    ("zaklęcie", "Przeciwnik rzuca klątwę, wpisz **Z A K L Ę C I E**"),
    ("blokada", "Przeciwnik atakuje, nie masz miejsca na ucieczkę, wpisz **B L O K A D A**"),
    ("panika", "Nie masz pojęcia co robić, wpisz **P A N I K A**"),
    ("obrót", "Musisz zrobić cokolwiek, wpisz **O B R Ó T**"),
    ("kontra", "Wróg odsłania gardę! Wpisz **K O N T R A**"),
    ("barykada", "Wróg próbuje Cię przycisnąć! Wpisz **B A R Y K A D A**"),
    ("skok", "Na ziemi pojawia się pułapka! Wpisz **S K O K**"),
    ("cios", "Masz okazję uderzyć! Wpisz **C I O S**"),
    ("czar", "Twoja różdżka drży w dłoni – wpisz **C Z A R**"),
    ("podstęp", "Wróg daje się nabrać na Twój ruch – wpisz **P O D S T Ę P**"),
    ("unik", "Strzały lecą prosto w Ciebie – wpisz **U N I K**"),
    ("okrzyk", "Dodaj sobie odwagi! Wpisz **O K R Z Y K**"),
    ("leczenie", "Czujesz słabnięcie – wpisz **L E C Z E N I E**"),
    ("zamach", "Masz szansę na potężny zamach – wpisz **Z A M A C H**"),
)

# -- texts ---------------------------------------------------------------------------

LOOT_IMAGE = "https://www.altermmo.pl/wp-content/uploads/altermmo-2-112.png"

_THUMB_BASE = "https://emojipedia-us.s3.dualstack.us-west-1.amazonaws.com/thumbs/120/google/313/"
_BOSS_THUMBS: dict[int, str] = {
    0: _THUMB_BASE + "large-green-square_1f7e9.png",
    1: _THUMB_BASE + "large-blue-square_1f7e6.png",
    2: _THUMB_BASE + "large-purple-square_1f7ea.png",
}
_BOSS_THUMB_FALLBACK = _THUMB_BASE + "large-orange-square_1f7ea.png"
_BOSS_COLOURS: dict[int, int] = {0: 0xFFFFFF, 1: 0x0000FF, 2: 0x800080}
_BOSS_COLOUR_FALLBACK = 0x7F5A00
_BOSS_ADJECTIVES: dict[int, str] = {0: "Zwykły", 1: "Rzadki", 2: "Epicki", 3: "Legendarny", 4: "Mityczny"}
_BOSS_KINDS: dict[int, str] = {0: "zwykły", 1: "rzadki", 2: "epicki", 4: "MITYCZNY"}

_ATTACK_HINT = "Kliknij **Zaatakuj** albo wpisz **!zaatakuj**, żeby rozpocząć walkę! ⚔️"

#: Names the attacker (owner's request of 2026-11-21): after a click on "Zaatakuj" there is
#: no typed command on the channel, so nobody could tell who had attacked.
MSG_SINGLE_LOBBY = ("⚔️ <@{user_id}> atakuje bossa! Jesteś sam?... *Inny gracz może kliknąć **Zaatakuj** "
                    "albo wpisać **!zaatakuj**, jeśli chce zawalczyć o bossa!* Zgłoszenia kończą się {deadline}.")
MSG_SINGLE_LOBBY_ALONE = "Jesteś sam?... *Nikt inny nie stanął do walki - <@{user_id}> walczy sam!*"
MSG_SINGLE_LOBBY_RIVAL = "Jesteś sam?... *Nie! <@{user_id}> też chce zawalczyć o bossa!*"
MSG_ALREADY_FIGHTING = "Już stoisz do walki z tym bossem - czekamy, czy ktoś jeszcze się zgłosi ⚔️"
MSG_CALM_DOWN = ('"**SPOKÓJ!!!**" - *słyszyscie głos w swojej głowie.* "Zachowajcie resztki honoru '
                 'i wystawcie do walki najsilniejszego z Was."')
MSG_SPELL_COMING = '"Pierwszy, który PŁYNNIE wypowie zaklęcie, które zaraz zdradzę, będzie godzien walki ze mną!"'
MSG_NOBODY_WORTHY = '"Pfff... Miernoty. Nikt z Was nie jest godzien."'
LOG_SPELL_TIMEOUT = "Cała grupa nie zdążyła wpisac hasła."

#: The rules before a fight: one short line each (owner, 2026-12-01: "w bardziej przystępnej formie, żeby
#: łatwo to przeczytać"), a "- " bullet with the whole rule bold and no emoji in front (owner, the evening
#: of 2026-12-01: "zaznacz pogrubieniem również wielkość liter, a nie tylko nie ma znaczenia", "usuń te
#: emotikony").  A blank line before "Przygotuj się!": Discord would draw it inside the last bullet.
MSG_SINGLE_START = ("Zaatakowałeś bossa <@{user_id}>! <a:AlterWar:1587501917913874555>\n"
                    "- **Wpisuj pojawiające się słowa jak najszybciej**\n"
                    "- **Wielkość liter nie ma znaczenia**\n"
                    "- **Słowa wpisuj bez spacji**\n\n"
                    "Przygotuj się!")
MSG_SINGLE_WON = ("Brawo <@{user_id}>! Pokonałeś bossa! <a:AlterHype:1587501588577001603>"
                  "<a:AlterHype:1587501588577001603><a:AlterHype:1587501588577001603>")
MSG_SINGLE_RECORD = "Pobiłeś rekord i zgarniasz dodatkowe 1500 doświadczenia na discordzie!"
MSG_MISTAKE_LOST = ("Pomyliłeś się! <:AlterOMG:1587134856951767160> Boss pojawi się później! "
                    "<:AlterRIP:1587509896394576004>")
MSG_TOO_SLOW_LOST = ("Niestety nie zdążyłeś! <a:AlterKolejka:1587501634261487709> Boss pojawi się później! "
                     "<:AlterRIP:1587509896394576004>")
MSG_MISTAKE_PROTECTED = "Pomyliłeś się, ale Twój towarzysz Cię chroni!"
MSG_TOO_SLOW_PROTECTED = "Nie zdążyłeś, ale Twój towarzysz Cię chroni!"

MSG_GROUP_LOBBY = ("**Znajdź więcej chętnych do walki. Chyba nie myślisz, że sam dasz radę?...** - "
                   "*słyszysz głos w swojej głowie*... 30...")
MSG_GROUP_START = ("Zaatakowaliście bossa{mentions}! <a:AlterWar:1587501917913874555>\n"
                   "- **Każdy wpisuje słowa przypisane do siebie**\n"
                   "- **Wpisujcie je jak najszybciej**\n"
                   "- **Wielkość liter nie ma znaczenia**\n"
                   "- **Słowa wpisujcie bez spacji**\n\n"
                   "Przygotujcie się!")
MSG_GROUP_WON = ("Wow! Świetnie{mentions}! Pokonaliście legendarnego bossa! <a:AlterHype:1587501588577001603>"
                 "<a:AlterHype:1587501588577001603><a:AlterHype:1587501588577001603>")
MSG_GROUP_RECORD = "Pobiliście rekord i zgarniacie dodatkowe 1500 doświadczenia na discordzie!"
MSG_GROUP_GAVE_UP = ("**Miernoty... Wiedziałem, że nie jesteście godni walki ze mną.**  - "
                     "*słyszycie głos w swojej głowie.*")

# The legendary lobby panel: the boss's voice, what to do and until when, the party.
GROUP_PANEL_TITLE = "⚔️ Drużyna na legendarnego bossa"
VOICE_START = ("**Znajdź więcej chętnych do walki. Chyba nie myślisz, że sam dasz radę?...** - "
               "*słyszysz głos w swojej głowie*...")
VOICE_COWARDS = "**Tchórzycie, co? Pff...** - *słyszycie głos w swojej głowie*..."
VOICE_ALONE = "**Jesteś sam! Zbierz więcej łowców!** - *słyszysz głos w swojej głowie*..."
VOICE_MORE = ("**Nieźle, jest już Was {count}. Zbierzcie więcej łowców!** - "
              "*słyszycie głos w swojej głowie*...")
VOICE_LAST_CHANCE = "**A myślałem, że czas na rozrywkę...** - *słyszycie głos w swojej głowie*..."
VOICE_READY = "**Jesteście gotowi do ataku?** - *słyszycie głos w swojej głowie*..."
VOICE_REGROUP = "**Zbierzcie drużynę przed atakiem...** - *słyszycie głos w swojej głowie*..."
VOICE_SET = "**Wreszcie ktoś godny walki ze mną!** - *słyszycie głos w swojej głowie*..."
GROUP_HOW_TO_JOIN = ("Kliknij **Dołącz** albo wpisz **!zaatakuj**, jeśli chcesz dołączyć do walki! "
                     "Potrzeba {size} łowców. Jeśli drużyna się nie zbierze, boss odejdzie {deadline}.")
GROUP_HOW_TO_CONFIRM = ("Kliknijcie **Gotowy** albo wpiszcie **!tak**. Czas na potwierdzenie mija "
                        "{deadline} - kto nie zdąży, wypada z drużyny.")
GROUP_ROSTER = "Drużyna ({count}/{size})"
GROUP_ROSTER_EMPTY = "*nikogo jeszcze nie ma*"
#: Posted with a new panel, so that the mentioned players / role get a notification.
MSG_GROUP_READY_PING = "Jesteście gotowi do ataku?{mentions}"
MSG_GROUP_REGROUP_PING = "Zbierzcie drużynę przed atakiem...{mentions}"
MSG_GROUP_LAST_CHANCE = "Ostatnia szansa, <@&{role_id}>! Kliknij **Dołącz** albo wpisz **!zaatakuj**."
MSG_GROUP_SET = "Do walki z legendarnym bossem stają:{mentions}"
MSG_GROUP_NOT_GATHERED = "Drużyna się nie zebrała."
# Answers to clicks in the legendary lobby.
MSG_ALREADY_IN_PARTY = "Już jesteś w drużynie! ⚔️"
MSG_PARTY_FULL = "Drużyna jest już w komplecie - poczekaj, czy wszyscy potwierdzą gotowość."
MSG_NOT_IN_PARTY = "Ten przycisk jest dla łowców z drużyny."
# The same for everybody who clicks: one line on the channel is enough (see ui.reply).
ui.GENERAL_NOTICES.update({MSG_PARTY_FULL, MSG_NOT_IN_PARTY})
MSG_ALREADY_READY = "Już potwierdziłeś gotowość ✅"

JOIN_LABEL = "Dołącz"
READY_LABEL = "Gotowy"

MSG_DUEL_START = ("Rozpoczyna się walka pomiędzy <@{first}> oraz <@{second}>! "
                  "<a:AlterWar:1587501917913874555>")
MSG_DUEL_SPELL_COMING = ("Pierwszy, który PŁYNNIE wypowie zaklęcie, które zaraz się pojawi, "
                         "będzie rozpoczynał pojedynek!")
MSG_DUEL_RANDOM_START = "Ten, który atakuje pierwszy, będzie wybrany losowo."
LOG_DUEL_SPELL_TIMEOUT = "Timeout podczas rozpoczynania pojedynku."
MSG_DUEL_DRAW = "Walka trwa zbyt długo. Remis!"
MSG_DUEL_INTERRUPTED = ("Pojedynek został przerwany z powodu problemów technicznych "
                        "<:AlterOMG:1587134856951767160> Remis!")
MSG_DUEL_MISTAKE = "Pomyliłeś się! <:AlterOMG:1587134856951767160> Nie zadajesz obrażeń!"
MSG_DUEL_MISTAKE_WEAK = "Pomyliłeś się, ale Twój towarzysz i tak wyprowadza słaby atak!"
MSG_DUEL_NOT_YOUR_TURN = ("Nie Twoja kolej! <:AlterOMG:1587134856951767160> "
                          "Przeciwnik zadaje maksymalne obrażenia!")
MSG_DUEL_NOT_YOUR_TURN_PROTECTED = "Nie Twoja kolej, ale Twój towarzysz Cię broni!"
MSG_DUEL_TOO_SLOW = "Niestety nie zdążyłeś! <a:AlterKolejka:1587501634261487709> Nie zadajesz obrażeń!"
MSG_DUEL_TOO_SLOW_WEAK = "Nie zdążyłeś, ale Twój towarzysz i tak wyprowadza słaby atak!"

MSG_PET_ATTACKS = "Twój towarzysz wyprowadza atak!"

MSG_DEAD = ("Na kanale <#{channel_id}> poległeś z ręki {killer} <@{user_id}>, a groziło to banem... "
            "<:AlterRIP:1587509896394576004> Musisz odpocząć od przygód aż do momentu zabicia następnego bossa.")

MSG_FLEX = ("Potężny <a:AlterWar:1587501917913874555> <@{user_id}> napina swe sprężyste, naoliwione muskuły! "
            "Co za widok, robi wrażenie! <a:AlterHype:1587501588577001603>")
MSG_FLEX_DENIED = "<:AlterKEKW:1587135729920778280> **Miernota** <:AlterOMG:1587134856951767160>"
MSG_SLAYER_ONLY = "<:AlterKEKW:1587135729920778280> **Kpisz sobie, miernoto?** <:AlterOMG:1587134856951767160>"
MSG_COLOUR_FAILED = "Nie udało się zmienić koloru roli <:AlterOMG:1587134856951767160>"
#: ``!kolor`` told the role's new colour (an embed in that colour; ``{role_id}``, ``{name}``, ``{hex}``).
MSG_COLOUR_CHANGED = "Ranga <@&{role_id}> ma teraz kolor **{name}** ({hex})."
MSG_COLOUR_CHANGED_HEX = "Ranga <@&{role_id}> ma teraz kolor **{hex}**."
MSG_COLOUR_DRAWN = "🎲 Los wybrał kolor **{name}** ({hex}) - ranga <@&{role_id}> już go nosi."
MSG_ICON_CHANGED = "Ikona została zmieniona Wielki Wojowniku. <:AlterGit:1587135193158787173>"
MSG_ICON_BAD_FORMAT = "<@{user_id}>, zły format ikony. Poprawny format to .png. <:AlterMad:1587135092612927641>"
MSG_ICON_MISSING = "Dodaj ikonę w wiadomości z komendą - format .png <:AlterMad:1587135092612927641>"
MSG_ICON_DOWNLOAD_FAILED = "Nie udało się pobrać ikony, spróbuj ponownie <:AlterOMG:1587134856951767160>"
MSG_ICONS_UNAVAILABLE = ("Serwer nie może teraz używać ikon ról (potrzebny jest odpowiedni poziom "
                         "ulepszeń serwera) <:AlterOMG:1587134856951767160>")
MSG_ICON_TOO_BIG = ("Ta ikona jest za duża - Discord przyjmuje ikony ról do 256 KB. "
                    "Zmniejsz obrazek i spróbuj ponownie <:AlterMad:1587135092612927641>")
MSG_ICON_REJECTED = ("Discord nie przyjął tego obrazka (ikona roli: plik .png do 256 KB) "
                     "<:AlterOMG:1587134856951767160>")
MSG_ICON_FORBIDDEN = ("Nie mam uprawnień, żeby zmienić tę rolę <:AlterOMG:1587134856951767160> "
                      "Dałem znać administratorowi.")
MSG_ICON_NOT_SENT = ("Nie udało się teraz zmienić ikony (problem z połączeniem), spróbuj ponownie "
                     "za chwilę <:AlterOMG:1587134856951767160>")
#: Discord's size limit for a role icon (bytes).
ROLE_ICON_LIMIT = 256 * 1024
#: Discord error code: "this server needs more boosts to do that".
_NEEDS_BOOSTS = 50101

_HEX_COLOUR = re.compile(r"^(?:#|0x)?([0-9a-fA-F]{1,6})$")

#: ``!kolor`` by name (owner, 2026-11-30: "może być hex, a może być po prostu kolor, takie typowe kolory typu
#: czerwony, zielony i tak dalej"): the masculine form of each Polish name, in the order the hint lists them.
#: The feminine and neuter forms (czerwona / czerwone) and the spelling without Polish letters work too, in
#: any case (:func:`choose_colour`).  The values are my defaults, chosen to be readable on Discord's dark
#: theme; Discord takes 0x000000 for "no colour", so czarny is 0x010101.
COLOUR_NAMES: dict[str, int] = {
    "czerwony": 0xE74C3C,
    "zielony": 0x2ECC71,
    "niebieski": 0x3498DB,
    "żółty": 0xF1C40F,
    "pomarańczowy": 0xE67E22,
    "fioletowy": 0x9B59B6,
    "różowy": 0xFF69B4,
    "biały": 0xFFFFFF,
    "czarny": 0x010101,
    "szary": 0x95A5A6,
    "złoty": 0xD4AF37,
    "srebrny": 0xC0C0C0,
    "brązowy": 0xA0522D,
    "turkusowy": 0x1ABC9C,
    "błękitny": 0x87CEEB,
    "granatowy": 0x3B5BDB,
    "bordowy": 0xA93246,
    "limonkowy": 0xA3E635,
    "cytrynowy": 0xFFF44F,
    "purpurowy": 0xA020F0,
    "karmazynowy": 0xDC143C,
    "krwisty": 0xC0141C,
    "malinowy": 0xE30B5C,
    "amarantowy": 0xE52B50,
    "koralowy": 0xFF7F50,
    "łososiowy": 0xFA8072,
    "miętowy": 0x98FF98,
    "seledynowy": 0xACE1AF,
    "szmaragdowy": 0x50C878,
    "morski": 0x20B2AA,
    "lazurowy": 0x007FFF,
    "lawendowy": 0xB57EDC,
    "śliwkowy": 0x9C4F96,
    "beżowy": 0xD8C3A5,
    "oliwkowy": 0x9E9D24,
}
#: A few English names - the Polish colour of the same name (the answer names it in Polish).
ENGLISH_COLOUR_NAMES: dict[str, str] = {
    "red": "czerwony", "green": "zielony", "blue": "niebieski", "yellow": "żółty", "orange": "pomarańczowy",
    "violet": "fioletowy", "purple": "purpurowy", "pink": "różowy", "white": "biały", "black": "czarny",
    "gray": "szary", "grey": "szary", "gold": "złoty", "golden": "złoty", "silver": "srebrny", "brown": "brązowy",
    "turquoise": "turkusowy", "lightblue": "błękitny", "navy": "granatowy", "maroon": "bordowy",
    "lime": "limonkowy", "lemon": "cytrynowy", "crimson": "karmazynowy", "raspberry": "malinowy",
    "coral": "koralowy", "salmon": "łososiowy", "mint": "miętowy", "emerald": "szmaragdowy", "teal": "morski",
    "azure": "lazurowy", "lavender": "lawendowy", "plum": "śliwkowy", "beige": "beżowy", "olive": "oliwkowy",
}
#: ``!kolor losowy`` (any form, or "random"): a colour of :data:`COLOUR_NAMES` drawn at random - not one of these
#: dull ones (my default).
RANDOM_COLOUR_WORDS: tuple[str, ...] = ("losowy", "losowa", "losowe", "random")
NOT_DRAWN_COLOURS: tuple[str, ...] = ("czarny", "szary", "beżowy")
#: Only the first word after ``!kolor`` is read (``!kolor jasny zielony`` gives "jasny"): the hint says
#: "jednym słowem" (owner's screenshots, 2026-11-30).
MSG_BAD_COLOUR = ("Podaj kolor jednym słowem po polsku albo w zapisie hex, np. **!kolor czerwony** albo "
                  f"**!kolor ff0000**. Znam kolory: {', '.join(COLOUR_NAMES)} - albo **!kolor losowy**. "
                  "<:AlterMad:1587135092612927641>")


def _colour_word(text: str) -> str:
    """``text`` as a colour name is looked up: no case, no Polish letters, no spaces."""
    text = unicodedata.normalize("NFKD", str(text).replace("ł", "l").replace("Ł", "L"))
    return "".join(char for char in text.casefold() if char.isalnum())


def _colour_forms(name: str) -> tuple[str, ...]:
    """The masculine, feminine and neuter form of a Polish colour name (czerwony / czerwona / czerwone,
    niebieski / niebieska / niebieskie)."""
    stem = name[:-1]
    return (name, stem + "a", stem + ("e" if name.endswith("y") else "ie"))


#: Every accepted word (folded, :func:`_colour_word`) -> the Polish colour name it means.
_COLOUR_WORDS: dict[str, str] = {
    **{_colour_word(form): name for name in COLOUR_NAMES for form in _colour_forms(name)},
    **{_colour_word(word): name for word, name in ENGLISH_COLOUR_NAMES.items()},
}


class ChosenColour(NamedTuple):
    """What ``!kolor`` understood: the value, the Polish name ('' for a hex) and whether it was drawn."""

    value: int
    name: str = ""
    drawn: bool = False


def choose_colour(text: str | None) -> ChosenColour | None:
    """The colour ``!kolor`` was given: a name (:data:`COLOUR_NAMES`, its forms, :data:`ENGLISH_COLOUR_NAMES`),
    :data:`RANDOM_COLOUR_WORDS` or a hex (``ff0000``, ``#ff0000``, ``0xff0000``); None when it is none of them.

    A hex of 0 (``000000``, ``0``, ``#000``, ``0x0``) is black - czarny (review 2026-11-30): Discord takes
    #000000 for "no colour of its own", and whoever types it means black.
    """
    given = str(text or "").strip()
    word = _colour_word(given)
    if word in {_colour_word(random_word) for random_word in RANDOM_COLOUR_WORDS}:
        name = random.choice([name for name in COLOUR_NAMES if name not in NOT_DRAWN_COLOURS])
        return ChosenColour(COLOUR_NAMES[name], name, drawn=True)
    name = _COLOUR_WORDS.get(word) if word else None
    if name is not None:
        return ChosenColour(COLOUR_NAMES[name], name)
    match = _HEX_COLOUR.match(given)
    if match is None:
        return None
    value = int(match.group(1), 16)
    if value == 0:
        return ChosenColour(COLOUR_NAMES["czarny"], "czarny")
    return ChosenColour(value)


def colour_text(role_id: int, chosen: ChosenColour) -> str:
    """The answer of a ``!kolor`` that worked."""
    hex_value = f"#{chosen.value:06X}"
    if chosen.drawn:
        return MSG_COLOUR_DRAWN.format(role_id=role_id, name=chosen.name, hex=hex_value)
    if chosen.name:
        return MSG_COLOUR_CHANGED.format(role_id=role_id, name=chosen.name, hex=hex_value)
    return MSG_COLOUR_CHANGED_HEX.format(role_id=role_id, hex=hex_value)


# -- small helpers -------------------------------------------------------------------

def _pets():
    """The pets feature (imported on first use: it is a sibling that may import us)."""
    from . import pets
    return pets


def _skills():
    """The skill gems feature (imported on first use, like :func:`_pets`)."""
    from . import skills
    return skills


def _id_of(member_or_id: Any) -> int | None:
    """Id of a member (or a bare id); None when there is nobody."""
    if member_or_id is None:
        return None
    try:
        return int(getattr(member_or_id, "id", member_or_id))
    except (TypeError, ValueError):
        return None


def _mentions(players: Sequence[Any]) -> str:
    """Legacy ``playerListString``: `` <@1> <@2> `` (leading space, one after every mention)."""
    return " " + "".join(f"<@{player.id}> " for player in players)


def _num(value: Any) -> str:
    """A number as players should read it: ``3000.0`` -> ``3000``, ``Decimal("7.50")`` -> ``7.5``."""
    number = float(value)
    if number == int(number):
        return str(int(number))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _first_number(text: str) -> int | None:
    """The first whole number in a loot description (``"250 doświadczenia ..."`` -> 250)."""
    numbers = [int(word) for word in str(text).split() if word.isdigit()]
    return numbers[0] if numbers else None


def _scaled_hp(base: int, percent: float) -> int:
    """``base`` changed by ``percent`` %, cut down to a whole number, never below 1.

    Exact decimal maths: the legacy float expression lost a point now and then
    (``20 * 1.15`` is not always 23 in binary floating point).
    """
    scaled = Decimal(int(base)) * (Decimal(100) + Decimal(str(percent))) / Decimal(100)
    return max(1, int(scaled))


def _avatar_url(member: Any) -> str | None:
    avatar = getattr(member, "display_avatar", None)
    url = getattr(avatar, "url", None)
    return str(url) if url else None


async def _pet_skills(bot: "AlterBot", player_id: int) -> dict[str, float]:
    """The player's pet bonuses as plain floats (the database hands out ``Decimal``)."""
    raw = await _pets().get_pet_skills(bot, player_id)
    if not isinstance(raw, dict):
        raw = {}
    return {key: float(raw.get(key) or 0) for key in _PET_SKILL_KEYS}


def _roll(chance_percent: float) -> bool:
    """True with ``chance_percent`` % probability (the legacy ``random()*100 < x`` test)."""
    return random.random() * 100 < chance_percent


async def _decided(bot: "AlterBot", result: "fight_types.FightResult") -> None:
    """The fight is decided: the boss life-cycle remembers it before anything else happens.

    A boss is fought once.  After this call an error, the time limit of the
    encounter or a restart of the bot can no longer bring this boss back
    (:meth:`BossCycle.mark_decided`).  Never raises.
    """
    cycle = getattr(bot, "boss_cycle", None)
    if cycle is not None:
        await cycle.mark_decided(result)


def _decide(bot: "AlterBot", result: "fight_types.FightResult") -> Awaitable[None] | None:
    """:func:`_decided` for a lost fight, in two parts (``lossmsg.lose``; owner, 2026-12-04: "nie zdążyłeś" first).

    The restart-safe part of the mark (``BossCycle.decide``: the encounter is
    decided, the local notes are cleared) is done now; the scheduled boss's
    ``BOSS`` row (a database write, up to ``DECIDED_WRITE_TIMEOUT`` s) is handed
    back - ``lossmsg.lose`` awaits it before any bookkeeping (a mistake: while
    the loss message is posted).

    A loss by a TIMEOUT is marked only once its retraction window has passed
    (owner, 2026-12-06: "Jednak zdążyłeś" - ``lossmsg.lose``): a retracted loss
    must leave the boss undecided, and undoing the mark (the cleared ``BOSS``
    row, the summoned boss's note, the pending reset) is not safe.  The
    trade-off: should the bot stop in those seconds (at most
    ``lossmsg.RETRACT_WINDOW`` after the verdict) after "nie zdążyłeś" was
    posted, the fight is undecided - the boss stays, as after any interrupted
    fight, and the player may try again.  The lenient side: no player loses a
    boss he did not lose.  Never raises (None: nothing to write).
    """
    cycle = getattr(bot, "boss_cycle", None)
    return cycle.decide(result) if cycle is not None else None


async def _lose(scene: "Scene", text: str, *, timed_out: bool,
                result: "fight_types.FightResult") -> "lossmsg.LossMessage":
    """The boss fight is lost: :func:`_say_lost` through ``lossmsg.lose`` - the verdict, the freed channel and
    :func:`_decide`; a timeout may still be retracted (``LossMessage.retracted``: the fight goes on)."""
    return await lossmsg.lose(scene, lambda: _say_lost(scene, text), timed_out=timed_out,
                              decide=lambda: _decide(scene.bot, result))


#: A loss pings only the players it names (a pet's name in the shrine's lines is the players' own text).
_LOSS_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


async def _say_lost(scene: "Scene", text: str, *, view: Any = None) -> "lossmsg.LossMessage":
    """Tell the channel the fight is lost - at once, before its bookkeeping (owner, 2026-12-04: ``lossmsg``).

    A message that cannot be sent changes nothing (the fight stays lost - it
    used to become "interrupted": a second go).  Returns the message's handle:
    ``close(lines, view=closing)`` appends the shrine's and the traits' lines
    and puts "Wróć do Panelu gry" under it once the bookkeeping is done
    (``view``: the whole closing right away instead).  The text is kept within
    Discord's limit, whole lines (``traits.core.fit``).
    """
    return await lossmsg.announce(scene, text, mentions=_LOSS_MENTIONS, view=view,
                                  what="Could not announce the lost boss fight.", logger=log)


async def _guarded(bot: "AlterBot", what: str, awaitable: Awaitable[Any], default: Any = None) -> Any:
    """Await one piece of bookkeeping after a won fight.

    The fight is already won: a failing step is logged and reported to the
    owner (who can hand the reward out by hand) and the rest continues.
    """
    try:
        return await awaitable
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Step after a won fight failed: %s", what)
        await bot.log_to_owner(f"Błąd po wygranej walce ({what}): `{type(exc).__name__}: {exc}`. "
                               "Sprawdź, czy nagrody nie trzeba przyznać ręcznie.", ping=True)
        return default


@contextlib.contextmanager
def _listening(bot: "AlterBot", channel: Any) -> Iterator[asyncio.Queue]:
    """Queue every player message written on ``channel`` while the block runs.

    Lobbies ask several questions in a row; with a plain ``wait_for`` after each
    prompt a ``!zaatakuj`` / ``!tak`` typed while the bot was still sending (or
    adding a reaction) was lost.  Bots and other channels never get in.
    """
    queue: asyncio.Queue = asyncio.Queue()
    channel_id = channel.id

    async def on_message(message: discord.Message) -> None:
        if message.author.bot or message.channel.id != channel_id:
            return
        queue.put_nowait(message)

    bot.add_listener(on_message, "on_message")
    try:
        yield queue
    finally:
        bot.remove_listener(on_message, "on_message")


async def _next_message(queue: asyncio.Queue, accept: Callable[[Any], bool], timeout: float) -> Any:
    """The first queued message that ``accept`` likes within ``timeout`` s, else None."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            message = await asyncio.wait_for(queue.get(), remaining)
        except asyncio.TimeoutError:
            return None
        if accept(message):
            return message


def _forget_queued(queue: asyncio.Queue) -> None:
    """Drop what was written before a question was asked."""
    while not queue.empty():
        queue.get_nowait()


def _says(message: Any, text: str) -> bool:
    return str(message.content).strip().lower() == text.lower()


@dataclass(frozen=True)
class _Knock:
    """A click on a lobby button, queued among the typed messages of the lobby."""

    key: str
    member: Any
    interaction: Any


def _who(item: Any) -> Any:
    """The player behind a queued lobby item (a typed message or a click)."""
    return item.member if isinstance(item, _Knock) else item.author


def _is(item: Any, command: str, key: str) -> bool:
    """True when ``item`` is the typed ``command`` ("!tak", also with the old "$" prefix) or a click on ``key``."""
    if isinstance(item, _Knock):
        return item.key == key
    return says_command(item.content, command)


async def _knock(inbox: asyncio.Queue, interaction: Any, key: str) -> str:
    """Queue an accepted click for the lobby and acknowledge it (the panel shows the result)."""
    inbox.put_nowait(_Knock(key, interaction.user, interaction))
    await ui.ack(interaction)
    return ui.DROP


@contextlib.contextmanager
def _lobby_door(bot: "AlterBot", door: Callable[[Any], Awaitable[None]]) -> Iterator[None]:
    """While the block runs, a click on the boss picture's "Zaatakuj" button goes to ``door``.

    (Like a typed ``!zaatakuj`` goes to the running lobby.)
    """
    cycle = getattr(bot, "boss_cycle", None)
    if cycle is not None:
        cycle.lobby_door = door
    try:
        yield
    finally:
        if cycle is not None and cycle.lobby_door is door:
            cycle.lobby_door = None


async def _answer_door(allow: Callable[[Any, str], Awaitable[str | None]], interaction: Any, key: str) -> None:
    """Handle a click that came through the lobby door like a click on the lobby's own ``key`` button."""
    reason = await allow(interaction, key)
    if reason is None:
        await ui.ack(interaction)
    elif reason != ui.DROP:
        await ui.reply(interaction, reason)


async def _ask(bot: "AlterBot", channel: Any, prompt: str, *, players: Sequence[Any],
               limit: float, **journal: Any) -> challenge.RoundResult | None:
    """One "type the word" round that never blames the players for our lag.

    A disrupted round is announced and asked again; None after
    ``challenge.MAX_CONSECUTIVE_DISRUPTIONS`` disrupted rounds in a row (the
    fight journal then has the fight as interrupted).  ``journal``: what
    ``challenge.ask`` records about the round (``word=``, ``asked=``, ``turn=``).
    """
    for attempt in range(1, challenge.MAX_CONSECUTIVE_DISRUPTIONS + 1):
        result = await challenge.ask(bot, channel, prompt, players=players,
                                     timeout=timing.timeout(max(float(limit), 0.0)), **journal)
        if result.outcome is not Outcome.DISRUPTED:
            return result
        log.warning("Fight round disrupted (%d/%d in a row).", attempt, challenge.MAX_CONSECUTIVE_DISRUPTIONS)
        if attempt < challenge.MAX_CONSECUTIVE_DISRUPTIONS:
            await challenge.notify_disrupted(channel)
    fightlog.interrupted(channel, f"{challenge.MAX_CONSECUTIVE_DISRUPTIONS} rounds in a row were disrupted")
    challenge.fight_over(channel)  # (decided: the channel is free at once)
    return None


async def _boss_round(bot: "AlterBot", channel: Any, prompt: str, *, players: Sequence[Any],
                      limit: float, **journal: Any) -> challenge.RoundResult:
    """:func:`_ask` for boss fights: repeated disruptions interrupt the fight."""
    result = await _ask(bot, channel, prompt, players=players, limit=limit, **journal)
    if result is None:
        raise fight_types.FightInterrupted(
            f"{challenge.MAX_CONSECUTIVE_DISRUPTIONS} fight rounds in a row were disrupted")
    return result


# -- loot ----------------------------------------------------------------------------

def _loot_table(rarity: int) -> list[dict[str, Any]]:
    config = json.loads((CONFIG_DIR / "lootConfig.json").read_text(encoding="utf-8"))
    return config[_LOOT_TABLES.get(int(rarity), _LOOT_TABLE_FALLBACK)]


async def _grant_loot(scene: "Scene", hunter: Any, loot: dict[str, Any], *,
                      cosmetic_rerolls: int = 0, notes: list[str] | None = None) -> bool | str:
    """Hand one loot item to ``hunter``; False when there was nothing to give.

    (A pet that cannot level up any more, a player without room for another
    egg...).  The new items (ids 16-25, ``features/items.py``) go to the item
    store (:func:`items.grant_drop`; False only while the store is not there).
    Items without a mechanic of their own are text only - the owner hands them
    out from the log channel.

    ``cosmetic_rerolls`` (the drop of a special boss, see :func:`rand_loot`)
    concerns only an egg: it is handed on to ``pets.assign_pet``.  Without it
    the call is exactly the one it always was.  The log says whether the egg
    could use the bonus at all (a supporter's egg) or not (anybody else's: no
    cosmetic roll); how many repeats really happened is logged by pets.
    """
    bot = scene.bot
    loot_id = loot["id"]
    if loot_id == LOOT_EXP:
        experience = _first_number(loot["descr"])
        if experience is None:
            log.warning("Loot description without an amount of experience: %r", loot["descr"])
            return False
        expsum.add_file_exp(bot, hunter.id, experience)
        return True
    if loot_id == LOOT_EGG:
        if cosmetic_rerolls <= 0:
            return await _pets().assign_pet(scene, hunter, album_note=notes)  # (``pets.INTO_POUCH`` is truthy too)
        granted = await _pets().assign_pet(scene, hunter, cosmetic_rerolls=cosmetic_rerolls, album_note=notes)
        if granted:
            # (Cosmetics are rolled for supporters only: say which of the two eggs this was, so
            # that the log does not count a bonus for an egg that had no cosmetic roll at all.)
            if patrons.check_if_patron(hunter):
                log.info("Egg of %s (%s) dropped by a special boss: its cosmetic roll could be repeated "
                         "up to %d time(s).", hunter, hunter.id, cosmetic_rerolls)
            else:
                log.info("Egg of %s (%s) dropped by a special boss: not a supporter, so no cosmetic roll "
                         "and no bonus.", hunter, hunter.id)
        return granted
    if loot_id == LOOT_PET_LEVEL:
        return bool(await _pets().level_up_pet(scene, hunter, album_note=notes, chance=True))
    if loot_id == LOOT_REBIRTH_STONE:
        return bool(await _pets().assign_rebirth_stone(scene, 1, hunter.id))
    if loot_id == LOOT_MIRROR:
        return bool(await _pets().assign_mirror(scene, 1, hunter.id))
    if loot_id == bond.LOOT_TREAT:
        return await bond.treat_drop(scene, hunter)  # (eaten at once; nothing without a hatched pet)
    if loot_id == LOOT_SKILL_GEM:
        return bool(await _skills().assign_skill(scene, hunter))
    if loot_id == xpsteal.LOOT_ID:
        # (A right that cannot be stored is reported to the owner with the !DajKradziez line.)
        return await xpsteal.grant_drop(bot, hunter, xpsteal.amount_from_description(loot["descr"]))
    if items.by_loot_id(loot_id) is not None:
        return await items.grant_drop(bot, hunter, loot_id)
    return True


async def _drop(scene: "Scene", hunter: Any, loot: dict[str, Any], *, bonus: bool,
                granted_out: list[Any] | None = None, cosmetic_rerolls: int = 0,
                notes: list[str] | None = None) -> str:
    """Grant one drop and return its line(s) for the drop message ("" when nothing dropped)."""
    bot = scene.bot
    if bonus and loot["id"] == LOOT_EGG:
        return ""  # a second egg never drops (legacy rule)
    try:
        granted = await _grant_loot(scene, hunter, loot, cosmetic_rerolls=cosmetic_rerolls, notes=notes)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - one broken item must not cost the player the others
        log.exception("Could not grant loot %s to %s (%s).", loot.get("id"), hunter, hunter.id)
        await bot.log_to_owner(
            f"Nie udało się przyznać łupu graczowi {hunter} (<@{hunter.id}>): {loot.get('descr')} "
            f"(`{type(exc).__name__}: {exc}`). Przyznaj ręcznie.", ping=True)
        return ""
    if granted_out is not None:
        granted_out.append(granted)  # (an egg: ``True`` = the active pet, ``pets.INTO_POUCH`` = the pouch)
    if not granted:
        log.info("Loot %s rolled for %s but there was nothing to grant.", loot["id"], hunter.id)
        return ""
    line = "👉 " + loot["descr"] + (" (Bonus)\n" if bonus else "\n")
    if loot["id"] == xpsteal.LOOT_ID and not bonus:
        line += xpsteal.COMMAND_HINT + "\n"
    if loot["id"] == LOOT_SKILL_GEM and not bonus:
        line += SKILL_GEM_HINT + "\n"
    if items.by_loot_id(loot["id"]) is not None and not bonus:
        line += items.DROP_HINT + "\n"
    return line


async def rand_loot(scene: "Scene", rarity: int, hunter: Any, boost_percent: float, *,
                    cosmetic_rerolls: int = 0, guaranteed_pet: bool = False, panel: bool = False) -> str:
    """Draw the loot of a boss of ``rarity`` for ``hunter``, grant it and post the drop embed.

    ``boost_percent`` raises every weight; a weight above 100 % is a certain
    drop plus a chance for a second, "(Bonus)" one.  Returns the drop message
    (one ``👉 ...`` line per item) for the owner's log.

    Owner's rule (2026-11-21): an egg and a pet level never come in the same
    drop - once this drop has given the hunter a new egg, a pet level rolled
    in it is not granted (the egg would hatch before the player has seen it).
    An egg that went into the egg pouch does not count (owner, 2026-11-23):
    the active pet is still the old one and gets the level.
    The level's own weight roll is still made, but a level that is not granted
    does not call ``pets.level_up_pet``, so the random draws of a level-up (the
    talent, the skill) are not made either and the draws after it in this drop
    differ from what they would have been.

    ``cosmetic_rerolls`` (owner's request of 2026-11-22): the boss was a special
    variant (:mod:`altermmo.features.bossvariants`) - should this drop bring an
    egg, its cosmetic roll may be repeated that many times
    (``pets.assign_pet``).  What drops, and how often, is not changed by it.
    Only the two boss fights pass it: the duel, the tower and the admin's
    ``!loot`` roll as always.

    ``panel=True``: this drop closes a fight or an event - its last message
    gets "Wróć do Panelu gry" (owner, 2026-12-01; ``shortcuts.with_panel``):
    the drop embed, or what this drop posts after it - the XP theft's hint,
    a Przysmak's news (:func:`_closing_drop`).

    Where the drop comes from (``items.LOOT_SOURCE``, set by the caller's
    context: a summoned boss, a duel, a tower floor; by default a scheduled
    boss) decides which rows may drop (a row's optional ``"sources"``), and a
    row with ``"boost": false`` is not raised by ``boost_percent``.  A row whose
    weight is not above 0 is skipped without a draw (``items.loot_weight``).

    ``guaranteed_pet`` (the shrine's ``modifiers.GUARANTEED_PET_REWARD``, owner
    2026-12-01: "Gwarantowane jajo lub level up z następnego bossa"): when the
    drop itself brought no egg and no level, :func:`_guaranteed_pet_reward`
    adds one - after every ordinary draw, so those stay what they were, and
    never both (an egg or a level of the drop fulfils the promise).

    Inside ``traits.rewards`` (the companions' character traits, owner 2026-12-04): the traits' lines
    for this hunter (``traits.lines_for_drop`` - his after-fight lines, the shared reward's of the last
    player) go INSIDE this drop embed, under its notes; not into the returned drop message.
    """
    bot = scene.bot
    boost = int(boost_percent)
    drop_message = ""
    thefts_before = len(xpsteal.pending(bot, hunter.id))
    new_egg = False  # this very drop gave the hunter an egg that is now the ACTIVE pet
    # The drop changed the pet at the hunter's side (a new egg there, a level): the drop embed
    # gets the "Pokaż towarzysza" button (owner, 2026-11-24; features/shortcuts.py).
    pet_changed = False
    pet_reward = False  # this drop gave an egg (anywhere) or a level: the shrine's promise is kept
    notes: list[str] = []  # the album's note about a new egg: under the drop's lines (owner, 2026-11-24)

    async def drop(loot: dict[str, Any], bonus: bool) -> str:
        nonlocal new_egg, pet_changed, pet_reward
        if new_egg and loot["id"] == LOOT_PET_LEVEL:
            log.info("Pet level rolled for %s together with a new egg: not granted (never both in one drop).",
                     hunter.id)
            return ""
        granted: list[Any] = []
        line = await _drop(scene, hunter, loot, bonus=bonus, granted_out=granted, notes=notes,
                           cosmetic_rerolls=cosmetic_rerolls)
        if line and loot["id"] == LOOT_EGG and granted and granted[0] is True:  # (not pets.INTO_POUCH)
            new_egg = True
            pet_changed = True
        if line and loot["id"] == LOOT_PET_LEVEL:
            pet_changed = True
        if line and loot["id"] in (LOOT_EGG, LOOT_PET_LEVEL):
            pet_reward = True
        return line

    source = items.current_source(items.SOURCE_BOSS)
    for loot in _loot_table(int(rarity)):
        weight = items.loot_weight(loot, boost, source)
        if weight <= 0:
            continue  # (not from here, or weight 0: no die is rolled, the draws after it stay the same)
        if weight > 100:
            drop_message += await drop(loot, False)
            if random.random() * 100 <= weight - 100:
                drop_message += await drop(loot, True)
        elif random.random() * 100 <= weight:
            drop_message += await drop(loot, False)
    if guaranteed_pet and pet_reward:
        log.info("Shrine's guarantee for %s: the drop itself brought an egg or a level.", hunter.id)
    elif guaranteed_pet:
        line, changed = await _guaranteed_pet_reward(scene, hunter, int(rarity), cosmetic_rerolls=cosmetic_rerolls,
                                                     notes=notes)
        drop_message += line
        pet_changed = pet_changed or changed

    trait_lines = await _trait_lines(hunter)
    embed = discord.Embed(title="Boss Drop - " + str(hunter), url=LOOT_IMAGE,
                          description=_with_notes("Boss wydropił:\n" + drop_message, notes + trait_lines),
                          color=0xFCDB03)
    embed.set_thumbnail(url=LOOT_IMAGE)
    embed.set_footer(text="Gratulacje!")
    reminder = len(xpsteal.pending(bot, hunter.id)) > thefts_before
    embed_panel, reminder_panel, news_panel = _closing_drop(scene, hunter, panel, reminder=reminder)
    view = shortcuts.pet_view(hunter) if pet_changed else None
    if embed_panel:
        view = shortcuts.with_panel(bot, scene.channel, view)
    try:
        await scene.send(embed=embed, **({"view": view} if view is not None else {}))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the loot is already granted; keep the caller's log line
        log.warning("Loot of %s granted but the drop embed could not be posted: %s: %s",
                    hunter, type(exc).__name__, exc)
        await bot.log_to_owner(f"Nie udało się pokazać łupu gracza {hunter} na kanale "
                               f"(`{type(exc).__name__}`); łup został przyznany.")
    if reminder:  # how to use the theft: ping + private message
        await xpsteal.remind(scene, hunter, **({"view": shortcuts.panel_view(bot, scene.channel)}
                                               if reminder_panel else {}))
    log.info("Loot for %s (rarity %s, boost %s%%%s): %r", hunter, rarity, boost,
             f", special boss: up to {cosmetic_rerolls} cosmetic repeat(s) for an egg" if cosmetic_rerolls else "",
             drop_message)
    await bond.flush(scene, hunter,  # (a Przysmak's news: after the drop embed)
                     view=shortcuts.panel_view(bot, scene.channel) if news_panel else None)
    return drop_message


async def _guaranteed_pet_reward(scene: "Scene", hunter: Any, rarity: int, *, cosmetic_rerolls: int = 0,
                                 notes: list[str] | None = None) -> tuple[str, bool]:
    """The shrine's promised egg or level for a drop that brought neither: ``(its line, the pet at his side changed)``.

    A level when the pet at the hunter's side can still take one (hatched or
    an egg, below the top level, not on a mission) - ``pets.level_up_pet``
    WITHOUT ``chance``: a promise is never cut by the class of the pet
    (``pets.LEVEL_CHANCE_FACTOR``).  Otherwise an egg, by the loot's own egg
    path (:func:`_drop`: the pouch or a free place, a special boss's cosmetic
    repeats).  ``("", False)`` when neither can be given (no room for an egg):
    logged.  Never raises (a failure is logged and told to the owner).
    """
    bot = scene.bot
    rows = {loot.get("id"): loot for loot in _loot_table(rarity)}
    try:
        leveled = bool(await _pets().level_up_pet(scene, hunter, album_note=notes))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the rest of the drop stands
        log.exception("Shrine's guaranteed level for %s (%s) failed.", hunter, hunter.id)
        await bot.log_to_owner(
            f"Nie udało się dać graczowi {hunter} (<@{hunter.id}>) awansu towarzysza z kapliczki "
            f"(`{type(exc).__name__}: {exc}`). Przyznaj ręcznie (**!PetLvlUp**).", ping=True)
        return "", False
    if leveled:
        log.info("Shrine's guarantee for %s: a pet level.", hunter.id)
        descr = str((rows.get(LOOT_PET_LEVEL) or {}).get("descr") or GUARANTEE_LEVEL_TEXT)
        return "👉 " + descr + GUARANTEE_MARK + "\n", True
    egg = dict(rows.get(LOOT_EGG) or {"id": LOOT_EGG, "descr": GUARANTEE_EGG_TEXT})
    granted: list[Any] = []
    line = await _drop(scene, hunter, egg, bonus=False, granted_out=granted, notes=notes,
                       cosmetic_rerolls=cosmetic_rerolls)
    if not line:
        log.info("Shrine's guarantee for %s: no level possible and no room for an egg - nothing given.", hunter.id)
        return "", False
    log.info("Shrine's guarantee for %s: an egg.", hunter.id)
    return line.rstrip("\n") + GUARANTEE_MARK + "\n", bool(granted and granted[0] is True)


async def _closing(scene: "Scene", fighters: Sequence[Any]) -> Any:
    """The view of a fight's closing message (a loss, a draw): "Wróć do Panelu gry" - or None.

    Credits the fighters' shared day first (``bond.credit_fighters``): a new
    stage's embed then comes after the closing message (``bond.after_fight``
    with ``credited=True`` and the link) and carries the link instead.  None
    as well when no panel is known (``shortcuts.with_panel``).
    """
    await bond.credit_fighters(scene, fighters)
    if bond.news_waiting(scene.bot, fighters):
        return None
    return shortcuts.with_panel(scene.bot, scene.channel)


def _closing_drop(scene: "Scene", hunter: Any, panel: bool, *, reminder: bool = False) -> tuple[bool, bool, bool]:
    """Which message of a closing drop carries "Wróć do Panelu gry": ``(embed, theft hint, Przysmak news)``.

    The last one the drop posts (``boss.rand_loot`` / ``daily.rand_loot``):
    a Przysmak's news (``bond.flush``) comes after the XP theft's hint
    (``reminder``: one was won), which comes after the drop embed.  All
    False without ``panel``.
    """
    if not panel:
        return False, False, False
    if bond.has_news(scene.bot, hunter):
        return False, False, True
    return not reminder, reminder, False


async def _trait_lines(hunter: Any) -> list[str]:
    """The character traits' lines of ``hunter``'s drop embed as ONE note (``[]`` when none).  Never raises."""
    from . import traits

    lines = [str(line) for line in await traits.lines_for_drop(hunter) if line]
    return ["\n".join(lines)] if lines else []


def _with_notes(description: str, notes: Sequence[str]) -> str:
    """A drop's description with the album's notes about its egg under it (cut to Discord's limit)."""
    if not notes:
        return description
    return (description.rstrip("\n") + "\n\n" + "\n\n".join(notes))[:4096]


def shrine_loot(mods: Any) -> dict[str, bool]:
    """The extra keyword of :func:`rand_loot` for the shrine's promise (``modifiers.GUARANTEED_PET_REWARD``).

    Empty while the perk is off: the loot is then rolled by exactly the call it
    always was.  ``mods``: what ``modifiers.load_modifiers`` returned at the start of the fight.
    """
    return {"guaranteed_pet": True} if int(mods.get(modifiers.GUARANTEED_PET_REWARD, 0) or 0) > 0 else {}


def _special_loot(variant: str, rarity: int) -> dict[str, int]:
    """The extra keyword of :func:`rand_loot` for the boss that was just killed.

    Empty for an ordinary boss (and for a special one whose rarity has no bonus
    in ``config/bossVariants.json`` - :func:`send_boss_image` shows such a boss
    without the promise of a better egg): the loot is then rolled by exactly
    the call it always was.  Never raises.
    """
    rerolls = bossvariants.rerolls_for(variant, rarity)
    return {"cosmetic_rerolls": rerolls} if rerolls > 0 else {}


# -- the boss appears ----------------------------------------------------------------

def rarity_for_respawn_time(seconds: float, *, debug: bool) -> int:
    """Boss rarity that belongs to a respawn delay (the longer the wait, the rarer)."""
    respawn = int(seconds)
    if not debug:
        if 0 <= respawn < 14400:        # 0-4 h
            return 0
        if 14400 <= respawn < 28800:    # 4-8 h
            return 1
        if 28800 <= respawn < 39600:    # 8-11 h
            return 2
        if 39600 <= respawn <= 45000:   # 11-12.5 h
            return 3
        return 0
    if 0 <= respawn < 12:
        return 0
    if 10 <= respawn < 17:
        return 1
    if 17 <= respawn <= 20:
        return 2
    if 20 <= respawn <= 25:
        return 3
    return 0


def random_boss_hp(rarity: int) -> int:
    """Number of correct words needed to kill a boss of ``rarity`` (before modifiers)."""
    low, high = BOSS_HP_RANGES.get(int(rarity), BOSS_HP_FALLBACK)
    return random.randint(low, high)


def _boss_reward(rarity: int) -> int:
    """Experience for the player who posed as a boss that was not beaten."""
    return (int(rarity) + 1) * 500


def _boss_picture(rarity: int):
    """A random picture of a boss of ``rarity`` (``assets/boss/<n>.gif``)."""
    first = pow(10, int(rarity))
    if first == 1:
        first = 0
    return ASSETS_DIR / "boss" / f"{random.randint(0, 7) + first}.gif"


class BossShown(NamedTuple):
    """What :func:`send_boss_image` put on the channel.

    ``player_boss`` is the member who earns experience when the boss is not
    beaten, or None; ``variant`` the id of the special variant the boss appeared
    as (:mod:`altermmo.features.bossvariants`), '' for an ordinary boss.
    Unpacking only the first two (``is_player_boss, player_boss, *_ = ...``)
    is fine; ``bossvariants.variant_of`` reads the third from any shape.
    """

    is_player_boss: bool
    player_boss: Any
    variant: str = ""


def _special_variant(picture: Any, special: bool | None) -> "bossvariants.Variant | None":
    """The special variant the monster on ``picture`` appears as, or None (an ordinary boss).

    Decoration only: whatever goes wrong here, the boss comes as an ordinary one.
    """
    try:
        return bossvariants.roll(int(picture.stem), special=special)
    except Exception:  # noqa: BLE001 - never let the variants stop a boss from appearing
        log.exception("Could not decide the special variant of boss picture %s.", picture)
        return None


async def send_boss_image(scene: "Scene", rarity: int, *, special: bool | None = None,
                          monster_only: bool = False, register: bool = True) -> BossShown:
    """Show the boss: its picture (or the avatar of the player posing as it) and the embed.

    The embed carries the permanent "Zaatakuj" button; the boss cycle takes it
    off when the boss is engaged or leaves.  Returns :class:`BossShown`.

    Owner's request (2026-11-22): a monster boss sometimes appears as a special
    variant - the framed portrait ``assets/boss/special/<n>.gif`` instead of
    ``assets/boss/<n>.gif``, and in the embed the variant's own sentence and,
    under it, the hint that an egg from this boss has a better chance of
    ornaments.  The hint is there only when the config pays a bonus for this
    rarity (``bossvariants.rerolls_for(...) > 0``): a special boss of a rarity
    without one keeps its look and promises nothing.  ``special=None`` rolls
    the variant with the chance of ``config/bossVariants.json``, ``True``
    forces it when this picture has a variant (the admin preview), ``False``
    forbids it.  A player posing as the boss is never special (there is no
    framed avatar), also when forced.  The roll comes after every other draw
    of this function, so those are what they always were; with the chance at 0
    nothing more is drawn.  The ready GIF is uploaded like the ordinary
    picture - nothing is composed here.

    ``monster_only=True`` is for the admin preview alone (``!image <rarity>
    s``, which exists to look at the framed portraits): nobody poses as the
    boss - no supporter is drawn and the player the shrine chose is not asked
    for - so the preview always shows a monster.  The game itself never passes
    it: a real boss makes the draws it always made, in the same order.

    ``register=False`` is for the admin preview too: its messages are not the
    boss's (:func:`post_boss`).
    """
    bot = scene.bot
    rarity = int(rarity)

    if monster_only:
        player_boss = None
    else:
        # (One draw, as always: a high one brings a supporter - PLAYER_BOSS_PERCENT of 100.)
        percentage = random.randint(1, 100)
        player_boss = patrons.get_patron(bot) if percentage > 100 - PLAYER_BOSS_PERCENT else None

        # The shrine may have chosen who the next boss is.
        forced_id = (await modifiers.load_modifiers(bot))["player_id"]
        if forced_id > 0:
            player_boss = await bot.member(forced_id)
            if player_boss is None:
                log.info("The player chosen as the boss (%s) left the server; a monster comes instead.", forced_id)

    is_player_boss = player_boss is not None
    picture = None if is_player_boss else _boss_picture(rarity)
    variant = None if is_player_boss else _special_variant(picture, special)
    if variant is not None:
        picture = bossvariants.special_picture(int(picture.stem))
    return await post_boss(scene, rarity, player_boss=player_boss, picture=picture, variant=variant,
                           register=register)


def _pictures_of(rarity: int) -> list[int]:
    """The picture numbers of a boss of ``rarity`` (``assets/boss/<n>.gif``, as :func:`_boss_picture` draws them)."""
    first = pow(10, int(rarity))
    if first == 1:
        first = 0
    return [first + offset for offset in range(8)]


def picture_like(rarity: int, *, variant: str = "", same: Any = None) -> tuple[Any, "bossvariants.Variant | None"]:
    """The picture (and special variant) of a boss on the channel that is shown again (Dova's prizes).

    Owner, 2026-11-26: the boss keeps its look - a special boss stays special
    (in its own variant whenever a picture of ``rarity`` has it, else in any
    variant a picture of that rarity has), an ordinary one stays ordinary.
    ``same``: the picture it was shown with - kept when it still fits (the
    Karta Dovy does not change the rarity: the very same monster comes back).
    Synchronous (the config is a file read): the caller decides the look
    together with the state, without an ``await`` in between.  Never raises:
    whatever goes wrong, an ordinary picture of ``rarity`` comes.
    """
    rarity = int(rarity)
    try:
        numbers = _pictures_of(rarity)
        if (same is not None and same.is_file() and str(same.stem).isdigit()
                and int(same.stem) in numbers):
            kept = bossvariants.variant_for(same.stem) if same.parent.name == "special" else None
            if (kept is None) == (not variant) and (kept is None or kept.id == variant):
                return same, kept
        if variant:
            looks = [(number, bossvariants.variant_for(number)) for number in numbers]
            looks = [(number, look) for number, look in looks if look is not None]
            own = [(number, look) for number, look in looks if look.id == variant]
            if own or looks:
                number, look = random.choice(own or looks)
                return bossvariants.special_picture(number), look
        return _boss_picture(rarity), None
    except Exception:  # noqa: BLE001 - decoration: the boss is shown all the same
        log.exception("Could not choose the picture of a boss shown again (rarity %s, variant %r).", rarity, variant)
        return _boss_picture(rarity), None


async def post_boss(scene: "Scene", rarity: int, *, player_boss: Any = None, picture: Any = None,
                    variant: "bossvariants.Variant | None" = None, register: bool = True) -> BossShown:
    """Post a boss whose look is decided: the picture (or the avatar of ``player_boss``) and the embed.

    The embed carries the permanent "Zaatakuj" button and the modifiers of the
    next fight ("Dodatkowe statystyki", read now).  :func:`send_boss_image`
    draws the look and calls this; Dova's prizes call it to show the boss
    on the channel again with its new rarity / its new modifiers.  The boss
    cycle is told which messages show the boss (the button is taken off when
    the boss is engaged; a boss shown again replaces them) - but not with
    ``register=False``: the owner's ``!image`` preview (any channel) is not the
    boss, and a boss shown again must neither delete it nor take its picture.
    Its stateless button answers like ``!zaatakuj`` (on the boss channel only).
    """
    bot = scene.bot
    rarity = int(rarity)
    is_player_boss = player_boss is not None
    add_desc = ""
    if is_player_boss:
        add_desc = ("\n\n*Bossem jest gracz, a to oznacza, że jeśli nie zostanie pokonany, "
                    "to ten gracz zgarnia " + str(_boss_reward(rarity)) + " doświadczenia!*")
    if variant is not None:
        # The promise of a better egg is shown only when the loot will pay it: the same key
        # of the config (cosmetic_rerolls of this rarity) that _special_loot reads after the
        # fight.  (No random draw, never raises.)
        pays_bonus = bossvariants.rerolls_for(variant.id, rarity) > 0
        if not pays_bonus:
            log.info("Special boss %s of rarity %s has no egg bonus in %s: shown without the hint.",
                     variant.id, rarity, bossvariants.CONFIG_FILE)
        add_desc += bossvariants.description(variant, bonus=pays_bonus)
    add_desc += await modifiers.load_desc_modifiers(bot)

    name = player_boss.name if is_player_boss else "boss"
    # The rarity is in the title in words and as its symbol (owner's request of 2026-11-20).
    symbol = boss_cycle.rarity_emoji(rarity)
    title = f"💀 {symbol} {_BOSS_ADJECTIVES.get(rarity, 'Legendarny')} {name}! {symbol} 💀"
    if rarity in _BOSS_KINDS:
        description = (f"Pojawił się {_BOSS_KINDS[rarity]} boss! Zabij go natychmiast, żeby zgarnąć nagrody! "
                       + _ATTACK_HINT + add_desc)
    else:
        description = ("Pojawił się LEGENDARNY boss! Nie dasz rady sam, będziesz potrzebował kompanów "
                       f"spośród <@&{bot.ids.hunters_role}>! " + _ATTACK_HINT + add_desc)
    embed = discord.Embed(title=title, description=description,
                          color=_BOSS_COLOURS.get(rarity, _BOSS_COLOUR_FALLBACK))
    embed.set_thumbnail(url=_BOSS_THUMBS.get(rarity, _BOSS_THUMB_FALLBACK))

    shown_picture = None
    if is_player_boss:
        avatar = _avatar_url(player_boss)
        if avatar is not None:
            shown_picture = await scene.send(avatar)
    elif picture is not None and picture.is_file():
        shown_picture = await scene.send(file_path=picture)
    else:
        log.warning("Boss picture %s is missing; showing the boss without it.", picture)
    message = await boss_cycle.with_attack_button(lambda view: scene.send(embed=embed, view=view))
    cycle = getattr(bot, "boss_cycle", None) if register else None
    if cycle is not None:
        cycle.note_attack_button(message)
        note_picture = getattr(cycle, "note_boss_picture", None)
        if note_picture is not None:
            note_picture(shown_picture, None if is_player_boss else picture)
    log.info("Boss shown: rarity %s, player boss: %s, special variant: %s.", rarity, player_boss,
             variant.id if variant is not None else "-")
    return BossShown(is_player_boss, player_boss, variant.id if variant is not None else "")


#: A deity's embed (``features/deity.py``, owner 2026-12-01): who called it, the deity's own words, the
#: "Zaatakuj" hint and that it does not wait for ever.
DEITY_CALLED = "🌟 <@{player_id}> uwolnił moc Cząstki Boga - i coś po drugiej stronie odpowiedziało."
DEITY_CALLED_SOMEBODY = "🌟 Ktoś uwolnił moc Cząstki Boga - i coś po drugiej stronie odpowiedziało."
#: Only the one who called the deity may face it (owner, 2026-12-01: "zaatakować może tylko ten, co przywołał
#: Kronikarza").
DEITY_WAITS = "*Zmierzyć się z nim może tylko <@{player_id}>, a bóstwo nie będzie czekać wiecznie.*"
DEITY_WAITS_SOMEBODY = "*Zmierzyć się z nim może tylko ten, kto je przywołał, a bóstwo nie będzie czekać wiecznie.*"
#: ... and of the owner's ``!TestBoga`` (no button: the fight starts by itself).
DEITY_TEST_FOOTER = "Test walki z bóstwem - bez nagród i bez skutków."


async def post_deity(scene: "Scene", deity_id: str, *, summoner: Any = None, register: bool = True) -> BossShown:
    """Post a deity (``features/deity.py``): its picture when there is one, and its embed with "Zaatakuj".

    The picture is ``assets/boss/deities/<id>.gif`` (or ``.png`` / ``.webp``):
    the owner adds it later - without the file the embed goes alone (no
    error).  ``summoner``: who used the Cząstka Boga (a member or an id; None:
    unknown, after a restart of a player who left).  The boss cycle is told
    which messages show it, as for a boss (:func:`post_boss`) - not with
    ``register=False``: the owner's ``!TestBoga`` on a private channel, whose
    embed has no button (its fight starts by itself).
    """
    from . import deity as deities  # (lazily: the deity's fight imports this module)

    bot = scene.bot
    found = deities.find(deity_id)
    name = found.name if found is not None else deities.name_of(deity_id)
    player_id = _id_of(summoner)
    lines = [DEITY_CALLED.format(player_id=player_id) if player_id else DEITY_CALLED_SOMEBODY]
    if found is not None and found.description:
        lines.append(found.description)
    if register:
        waits = DEITY_WAITS.format(player_id=player_id) if player_id else DEITY_WAITS_SOMEBODY
        lines.append(_ATTACK_HINT + "\n" + waits)
    embed = discord.Embed(title=f"🌌 {name} 🌌", description="\n\n".join(lines), color=deities.COLOUR)
    if not register:
        embed.set_footer(text=DEITY_TEST_FOOTER)
    picture = deities.picture_of(deity_id)
    shown_picture = await scene.send(file_path=picture) if picture is not None else None
    if register:
        message = await boss_cycle.with_attack_button(lambda view: scene.send(embed=embed, view=view))
    else:
        message = await scene.send(embed=embed)
    cycle = getattr(bot, "boss_cycle", None) if register else None
    if cycle is not None:
        cycle.note_attack_button(message)
        note_picture = getattr(cycle, "note_boss_picture", None)
        if note_picture is not None:
            note_picture(shown_picture, picture)
    log.info("Deity shown: %s (called by %s, picture: %s).", deity_id, player_id or "?", picture or "-")
    return BossShown(False, None, "")


# -- single fight --------------------------------------------------------------------

async def single_init(scene: "Scene", rarity: int) -> Any:
    """Decide who fights the boss alone.

    One minute for another player to object - with ``!zaatakuj`` or the
    "Zaatakuj" button under the lobby message (whose deadline Discord counts
    down); when somebody does, the first one to type the spell fights.
    Returns the fighter, or None when nobody typed the spell in time (the boss
    leaves).
    """
    bot = scene.bot
    channel = scene.channel
    attacker = scene.author
    step = LOBBY_STEP_DEBUG if bot.debug else LOBBY_STEP
    from . import traits

    # (the attacker's companion may shorten it - Narwany: traits.contest_seconds, owner 2026-12-04; the
    # lobby message then says so: traits.fights.contest_line)
    full = step * LOBBY_STEPS
    seconds = await traits.contest_seconds(bot, attacker, full)
    window = timing.timeout(seconds)

    def objects(item: Any) -> bool:
        return _who(item).id != attacker.id and _is(item, "!zaatakuj", "object")

    with _listening(bot, channel) as inbox:
        async def allow(interaction: Any, key: str) -> str | None:
            if interaction.user.id == attacker.id:
                return MSG_ALREADY_FIGHTING
            return await _knock(inbox, interaction, key)

        async def door(interaction: Any) -> None:
            await _answer_door(allow, interaction, "object")

        async with ui.ClickView([ui.Choice("object", boss_cycle.ATTACK_LABEL, emoji=boss_cycle.ATTACK_EMOJI,
                                           style=discord.ButtonStyle.primary)], allow=allow) as view:
            with _lobby_door(bot, door):
                await view.send(channel, MSG_SINGLE_LOBBY.format(user_id=attacker.id, deadline=ui.when(window))
                                + traits.fights.contest_line(full, seconds))
                rival = await _next_message(inbox, objects, window)
            if rival is None:
                await view.close(content=MSG_SINGLE_LOBBY_ALONE.format(user_id=attacker.id))
                log.info("Boss fight: %s fights alone, nobody objected.", attacker)
                return attacker
            await view.close(content=MSG_SINGLE_LOBBY_RIVAL.format(user_id=_who(rival).id))

        log.info("Boss fight: %s also wants the boss; the spell decides.", _who(rival))
        async with io.safe_typing(channel):
            await timing.pause(2)
        await scene.send(MSG_CALM_DOWN)
        spell = random.choice(SPELL_WORDS)
        await timing.pause(6)
        await scene.send(MSG_SPELL_COMING)
        await timing.pause(8)

        _forget_queued(inbox)
        await scene.send('"Zaklęcie to **' + " ".join(spell.upper()) + '**"')
        with challenge.round_running(channel):  # a typed contest: no answers to clicks meanwhile
            winner = await _next_message(inbox, lambda message: _says(message, spell),
                                         timing.timeout(SPELL_TIME))

    if winner is None:
        challenge.fight_over(channel)  # (nobody fights after it; with a winner his fight follows at once)
        closing = shortcuts.with_panel(bot, channel)  # (the boss leaves: the end of this encounter)
        await scene.send(MSG_NOBODY_WORTHY, **({"view": closing} if closing is not None else {}))
        await bot.log_to_owner(LOG_SPELL_TIMEOUT)
        log.info("Boss fight: nobody typed the spell in time.")
        return None
    log.info("Boss fight: %s typed the spell first.", winner.author)
    return winner.author


def _payout_note(fighters: Sequence[Any], rarity: int, is_player_boss: bool, player_boss: Any) -> tuple[str, Any]:
    """Owner-log sentence about the player boss after a lost fight, and who gets paid.

    A player who is the boss and fights "himself" gets nothing: losing on
    purpose must not be a way to farm experience.
    """
    if not is_player_boss or getattr(player_boss, "id", None) is None:
        return "", None
    if any(fighter.id == player_boss.id for fighter in fighters):
        return (" Bossem był " + player_boss.name + ", ale sam brał udział w walce, "
                "więc nagroda mu się nie należy."), None
    return (" Bossem był " + player_boss.name + " i należy mu się "
            + str(_boss_reward(rarity)) + " expa."), player_boss


async def _report_lost_fight(bot: "AlterBot", line: str, fighters: Sequence[Any], rarity: int,
                             is_player_boss: bool, player_boss: Any) -> None:
    note, paid = _payout_note(fighters, rarity, is_player_boss, player_boss)
    await bot.log_to_owner(line + note, ping=True)
    if paid is not None:
        expsum.add_file_exp(bot, paid.id, _boss_reward(rarity))


async def _settle_record(scene: "Scene", fighters: Sequence[Any], nick: str, turn_time: timedelta,
                         announcement: str, owner_line: str) -> None:
    """Store a new kill record and report the 1500 experience for it to the owner.

    Exactly as in the old bot the record reward is NOT written to the exp
    summary (``!Exp``): the owner hands it out from the pinged log line, so
    adding it there as well would pay it twice.
    """
    bot = scene.bot
    previous, _ = await database.read_record_table(bot)
    if not database.is_new_record(previous, turn_time):
        return
    await bot.log_to_owner(owner_line, ping=True)
    await _guarded(bot, "zapis rekordu", database.update_record_table(bot, nick, turn_time))
    await scene.send(announcement)


async def single_fight(scene: "Scene", hunter: Any, rarity: int, is_player_boss: bool,
                       player_boss: Any, *, variant: str = "") -> fight_types.FightResult:
    """``hunter`` fights the boss alone: type every requested word in time.

    One mistake or one missed word loses the fight - unless the pet protects,
    or else the hunter's Nieuchwytny pył undoes it (once per fight,
    ``items.dust_saves``; it leaves his items only once the fight is
    decided).  A technical failure before the kill propagates; after the kill
    the fight is won whatever happens.

    ``variant``: the special variant the boss was shown as ('' = an ordinary
    boss).  It changes nothing in the fight; only an egg in the loot gets the
    cosmetic bonus of :func:`_special_loot`.
    """
    bot = scene.bot
    channel = scene.channel
    rarity = int(rarity)
    from . import veterans

    # An experienced player skips the rules and their pause (owner, 2026-12-01: features/veterans.py).
    skip_rules = await veterans.experienced(bot, [hunter], channel=channel)
    await scene.send(veterans.opening(MSG_SINGLE_START.format(user_id=hunter.id), skip_rules))
    mods = await modifiers.load_modifiers(bot)
    pet = await _pet_skills(bot, hunter.id)
    from . import wine

    pet, drank = wine.pour_one(bot, hunter.id, pet)  # (a 100-letnie wino: more time - features/wine.py)
    felt = await wine.say_felt(scene, [hunter], [hunter.id] if drank else [])
    from . import potions

    pet, quaffed = potions.pour_one(bot, hunter.id, pet)  # (potions for this fight - features/potions.py)
    felt = await potions.say_felt(scene, [hunter], quaffed) or felt
    from . import traits

    # (the companion's character trait, its notes, the slow clamp - features/traits)
    pet, trait_fight = await traits.fight_start_one(scene, hunter, pet, kind=traits.KIND_BOSS, poured=quaffed)
    felt = trait_fight.felt or felt
    dust = await items.reserve_dust(bot, [hunter])  # (read now: nothing waits for the database in a round)
    from . import voiddim

    powers = await voiddim.prepare(scene, [hunter])  # (the companions' powers, before the countdown: voiddim.py)
    await veterans.lead_in(skip_rules, 6, noticed=felt or powers.void)
    await database.update_history_table(bot, hunter.name)
    await challenge.countdown(channel)

    # The mythic boss keeps its own words: the "changed commands" of the shrine are short
    # and would make it the easiest fight (owner's decision).
    actions = MYTHIC_ACTIONS if rarity == 4 else modifiers.fight_actions(mods, BOSS_ACTIONS, "Boss")
    actions = powers.actions(actions, "Boss")  # (the Wymiar Pustki's words come over all of them)
    boss_hp = _scaled_hp(random_boss_hp(rarity),
                         mods["hp_boost_perc"] - mods["hp_reduced_perc"] - pet["LOWHP_PERC"])
    base_time = MYTHIC_ROUND_TIME if rarity == 4 else 5 - rarity
    round_percent = 100 - mods["time_reduced_perc"] + mods["time_increased_perc"] + pet["SLOW_PERC"]
    round_time = base_time * round_percent / 100
    banned = [hunter] if mods["ban_loser"] > 0 else []
    record_hp = boss_hp  # (the record's turn time: a round undone by a dust adds time, never a turn)
    log.info("Single boss fight: %s (%s) vs rarity %s, hp %s, %.2f s per word.",
             hunter, hunter.id, rarity, boss_hp, round_time)

    fightlog.begin(channel, fightlog.KIND_BOSS, [hunter], detail=rarity)
    started = time.monotonic()
    turn = 0
    while True:
        turn += 1
        word, prompt = actions[random.randint(0, len(actions) - 1)]

        if not _roll(pet["REPLACE_PERC"]):
            limit = (powers.limit(hunter, trait_fight.first_round_seconds(hunter, FIRST_ROUND_TIME)) if turn == 1
                     else powers.limit(hunter, base_time, round_percent))
            result = await _boss_round(bot, channel, str(turn) + ". " + prompt, players=[hunter], limit=limit,
                                       word=word, asked=hunter, turn=turn)
            timed_out = result.outcome is Outcome.TIMEOUT
            correct = result.is_correct(word)
        else:
            fightlog.pet_attack(channel, turn, hunter, word)
            await scene.send("~~" + str(turn) + ". " + prompt + "~~. " + MSG_PET_ATTACKS)
            timed_out = False
            correct = True

        if not correct:
            protected = _roll(pet["DEF_PERC"])
            if timed_out and (protected or items.dust_ready(dust, hunter)):
                # (a save would be spent on a missed word: first, was it typed in time after all? - owner, 2026-12-06)
                correct = await lossmsg.in_time_after_all(scene)
        if not correct:
            if protected:
                fightlog.saved(channel)
                await scene.send(MSG_TOO_SLOW_PROTECTED if timed_out else MSG_MISTAKE_PROTECTED)
                continue
            if await items.dust_saves(scene, dust, hunter, timed_out=timed_out):
                boss_hp += 1  # the round counts for nothing: the boss needs one word more
                continue

            lost = fight_types.FightResult(won=False, losers_to_ban=banned)
            # The loss at once, before any bookkeeping (owner, 2026-12-04: "nie zdążyłeś" came after the answer);
            # the restart-safe mark ("a boss is fought once") is made before a mistake's message (its database
            # write runs during the send) - a timeout's after its retraction window (owner, 2026-12-06: a word
            # typed in time but stuck on its way retracts the loss - _decide, lossmsg.lose).  The shrine's and the
            # traits' lines and "Wróć do Panelu gry" are put on it by an edit (lossmsg).
            loss = await _lose(scene, MSG_TOO_SLOW_LOST if timed_out else MSG_MISTAKE_LOST, timed_out=timed_out,
                               result=lost)
            if loss.retracted is None:
                await items.settle_dust(bot, dust)
                # (the shared day first: an injury of the loss perks must not take the day of this fight)
                closing = await _closing(scene, [hunter])  # (the fight's last message: "Wróć do Panelu gry")
                shrine = await shrineperks.after_loss(bot, [hunter], mods)  # (the shrine's loss perks: once, here)
                await trait_fight.finish(False)  # (the traits' lines go into the loss message)
                await loss.close(shrine + trait_fight.closing_text(), view=closing)
                if timed_out:
                    line = hunter.name + " nie zdążył wpisać komend i boss uciekł."
                else:
                    line = hunter.name + " pomylił się i nie zabił bossa."
                await _report_lost_fight(bot, line, [hunter], rarity, is_player_boss, player_boss)
                log.info("Single boss fight lost by %s (%s) in turn %s.", hunter, "timeout" if timed_out else "mistake",
                         turn)
                # (a shared day with the pet at one's side: features/bond.py; credited by _closing)
                await bond.after_fight(scene, [hunter], credited=True, view=shortcuts.panel_view(bot, channel))
                await trait_fight.close()
                return lost
            # (retracted: the word was typed in time after all - on as after a right answer)

        if _roll(pet["CRIT_PERC"]):
            turn += 1
        if turn >= boss_hp:
            break

    # -- the boss is dead: from here on nothing may turn the victory into a failure --
    fight_time = timedelta(seconds=time.monotonic() - started)  # (measured before anything is awaited)
    turn_time = fight_time / record_hp
    fightlog.won(channel)
    challenge.fight_over(channel)  # (decided: the channel is free at once)
    await _decided(bot, fight_types.FightResult(won=True))
    await items.settle_dust(bot, dust)
    log.info("Single boss fight won by %s (%s) in %.2f s.", hunter, hunter.id, fight_time.total_seconds())

    await _guarded(bot, "ogłoszenie zwycięstwa", scene.send(MSG_SINGLE_WON.format(user_id=hunter.id)))
    await _guarded(bot, "czas walki", scene.send(
        f"Zabicie bossa zajęło Ci: {round(fight_time.total_seconds(), 2):.2f} sekundy! "
        f"Jedna tura zajęła Ci średnio {round(turn_time.total_seconds(), 2):.2f} sekundy!"))
    await _guarded(bot, "rekord", _settle_record(
        scene, [hunter], hunter.name, turn_time, MSG_SINGLE_RECORD,
        hunter.name + " otrzymał: 1500 expa za rekord"))
    await _guarded(bot, "punkty rankingowe",
                   database.update_ranking_table(bot, hunter.id, rarity, mods["points_boost"]))
    # The fight's last message gets "Wróć do Panelu gry" (owner, 2026-12-01): the drop - or what comes
    # after it: the mythic boss's Fragment Boga (an own roll, never a loot row - features/godshards.py;
    # stored now, told after the drop) and a supporter's mythic slayer announcement.  A failure of the
    # supporter question is raised where it always was - after the loot is out and reported.
    found, slayer, patron_error = None, False, None
    if rarity == 4:
        found = await _guarded(bot, "fragment boga", godshards.find_fragment(
            scene, hunter, godshards.SOURCE_MYTHIC), default=None)
        try:
            slayer = bool(patrons.check_if_patron(hunter))
        except Exception as exc:  # noqa: BLE001 - re-raised below
            patron_error = exc
    await bond.credit_fighters(scene, [hunter])  # (its news comes after the drop embed: rand_loot)
    await trait_fight.finish(True)  # (the traits' lines go into the drop embed: traits.rewards)
    with traits.rewards(scene, [hunter], trait_fight):
        drop = await _guarded(bot, "łup", rand_loot(scene, rarity, hunter,
                                                    mods["drop_boost_perc"] + pet["DROP_PERC"],
                                                    **_special_loot(variant, rarity), **shrine_loot(mods),
                                                    panel=not slayer and not (found and found.text)), default="")
    if found is not None:
        drop += await _guarded(bot, "fragment boga", godshards.tell_fragment(scene, found, panel=not slayer),
                               default="")
    await bot.log_to_owner(hunter.name + " otrzymał: \n" + drop, ping=True)
    if patron_error is not None:
        raise patron_error
    if slayer:
        await _guarded(bot, "rola pogromcy mitycznego bossa", set_mythic_slayer(scene, hunter.id, panel=True))
    await _guarded(bot, "licznik zabitych bossów", achievements.add_boss_kill(scene, hunter))
    await bond.after_fight(scene, [hunter], credited=True, view=shortcuts.panel_view(bot, channel))
    await trait_fight.close()
    return fight_types.FightResult(won=True)


# -- duel ----------------------------------------------------------------------------

async def duel_fight(scene: "Scene", participants: Sequence[Any], ban: bool = True, *,
                     panel: bool = True) -> tuple[bool, Any]:
    """Two players fight each other, turn by turn, until one runs out of life.

    Returns ``(True, winner)``, or ``(False, None)`` when the duel ended in a
    draw (40 turns without a winner, or repeated connection problems).  With
    ``ban`` the loser gets the "dead hunter" role until the next boss dies.
    ``panel``: the duel's last message gets "Wróć do Panelu gry" (the arena
    event; a tournament's duel is not its end - it passes False).
    """
    bot = scene.bot
    channel = scene.channel
    duelers = list(participants)[:2]
    first, second = duelers
    ids = {first.id, second.id}

    await scene.send(MSG_DUEL_START.format(first=first.id, second=second.id))
    pets = [await _pet_skills(bot, first.id), await _pet_skills(bot, second.id)]
    # Each fighter's life is lowered by the opponent's pet.
    hp: list[float] = [max(1, min(DUEL_HP, DUEL_HP * (100 - pets[1 - index]["LOWHP_PERC"]) / 100))
                       for index in (0, 1)]

    for index, (square, colour) in enumerate((("🟥", 0xFF0000), ("🟦", 0x0000FF))):
        pet = pets[index]
        description = (
            f"❤️ HP: {_num(hp[index])}\n\n"
            f"🔄 Szansa na zastąpienie ataku: {_num(pet['REPLACE_PERC'])} %\n"
            f"💥 Szansa na krytyczne uderzenie: {_num(pet['CRIT_PERC'])} %\n"
            f"🛡️ Szansa na zablokowanie ataku: {_num(pet['DEF_PERC'])} %\n"
            f"⚔️ Zmniejszenie życia przeciwnika: {_num(pet['LOWHP_PERC'])} %\n"
            f"🐢 Spowolnienie przeciwnika: {_num(pet['SLOW_PERC'])} %"
        )
        embed = discord.Embed(title=square + " " + duelers[index].name, description=description, color=colour)
        avatar = _avatar_url(duelers[index])
        if avatar is not None:
            embed.set_thumbnail(url=avatar)
        await scene.send(embed=embed)
    from . import voiddim

    powers = await voiddim.prepare(scene, duelers)  # (the companions' powers, before the countdown: voiddim.py)
    actions = powers.actions(DUEL_ACTIONS, "Przeciwnik")

    # Who starts: the first one to type the spell.
    spell = random.choice(SPELL_WORDS)
    await timing.pause(6)
    await scene.send(MSG_DUEL_SPELL_COMING)
    await challenge.countdown(channel)
    with _listening(bot, channel) as inbox:
        await scene.send('"Zaklęcie to **' + " ".join(spell.upper()) + '**"')
        tries = 0
        while True:
            message = await _next_message(inbox, lambda m: m.author.id in ids,
                                          timing.timeout(DUEL_SPELL_TIME))
            if message is None:
                await scene.send('"' + MSG_DUEL_RANDOM_START + '"')
                starter = random.choice([0, 1])
                await bot.log_to_owner(LOG_DUEL_SPELL_TIMEOUT)
                break
            if _says(message, spell):
                starter = 0 if message.author.id == first.id else 1
                break
            tries += 1
            if tries > DUEL_SPELL_TRIES:
                await scene.send(MSG_DUEL_RANDOM_START)
                starter = random.choice([0, 1])
                break

    await scene.send("Zaczyna **" + duelers[starter].name + "**.")
    await timing.pause(3)
    await challenge.countdown(channel)
    log.info("Duel: %s vs %s, %s starts.", first, second, duelers[starter])

    challenge.coach(channel, ())  # (no coaching between players: forget newcomers a broken fight may have left)
    fightlog.begin(channel, fightlog.KIND_DUEL, duelers)
    turn = 0
    while True:
        turn += 1
        if turn > DUEL_MAX_TURNS:
            fightlog.draw(channel)
            challenge.fight_over(channel)  # (decided: the channel is free at once)
            closing = await _closing(scene, duelers) if panel else None
            await scene.send(MSG_DUEL_DRAW, **({"view": closing} if closing is not None else {}))
            log.info("Duel %s vs %s: draw after %d turns.", first, second, DUEL_MAX_TURNS)
            # (played to its end: features/bond.py; a tournament's duel - no panel - is credited here)
            await bond.after_fight(scene, duelers, credited=panel,
                                   view=shortcuts.panel_view(bot, channel) if panel else None)
            return False, None

        word, prompt = actions[random.randint(0, len(actions) - 1)]
        me = (starter + turn - 1) % 2
        foe = 1 - me
        fighter = duelers[me]
        pet = pets[me]

        if not _roll(pet["REPLACE_PERC"]):
            limit = powers.limit(fighter, DUEL_ROUND_TIME, 100 + pet["SLOW_PERC"])
            result = await _ask(bot, channel, str(turn) + ". **" + str(fighter.name) + "**: " + prompt,
                                players=duelers, limit=limit, word=word, asked=fighter, turn=turn)
            if result is None:
                await io.send_patient(channel, MSG_DUEL_INTERRUPTED, give_up_after=120)
                log.warning("Duel %s vs %s interrupted by connection problems.", first, second)
                return False, None
            if result.outcome is Outcome.TIMEOUT:
                # Legacy: "weak attack" of the pet after a timeout was (limit - limit) / 3.
                damage = 0.0
                if not _roll(pet["DEF_PERC"]):
                    await scene.send(MSG_DUEL_TOO_SLOW)
                else:
                    fightlog.saved(channel)
                    await scene.send(MSG_DUEL_TOO_SLOW_WEAK)
            elif result.author.id != fighter.id:
                if not _roll(pet["DEF_PERC"]):
                    damage = limit
                    await scene.send(MSG_DUEL_NOT_YOUR_TURN)
                else:
                    damage = limit / 2
                    await scene.send(MSG_DUEL_NOT_YOUR_TURN_PROTECTED)
            elif result.is_correct(word):
                damage = limit - result.elapsed
                if _roll(pet["CRIT_PERC"]):
                    damage *= 2
            elif not _roll(pet["DEF_PERC"]):
                damage = 0.0
                await scene.send(MSG_DUEL_MISTAKE)
            else:
                fightlog.saved(channel)
                damage = (limit - result.elapsed) / 3
                await scene.send(MSG_DUEL_MISTAKE_WEAK)
        else:
            limit = powers.scaled(DUEL_ROUND_TIME)
            fightlog.pet_attack(channel, turn, fighter, word)
            sent_at = time.monotonic()
            await scene.send("~~" + str(turn) + ". " + str(fighter.name) + ":" + prompt + "~~ " + MSG_PET_ATTACKS)
            damage = limit - (time.monotonic() - sent_at)
            if _roll(pet["CRIT_PERC"]):
                damage *= 2

        damage = max(damage, 0.0)
        # A defence above 100 (own points plus the auras of every hatched pet,
        # which add up with no cap) blocks the whole hit - but a negative
        # reduction must never turn the hit into healing.
        reduction = max(0.0, (100 - int(pets[foe]["DEF_PERC"])) / 100)
        dealt = round(damage * 100 * reduction)
        reduced = round(damage * 100 - dealt)
        hp[foe] -= dealt

        if hp[foe] > 0:
            bar = general.victory_bar(hp[0], hp[1])
            await scene.send(f"{fighter.name} zadał {dealt} obrażeń (zredukowane o {reduced}).\n\n"
                             f"{first} 🟥 HP: {_num(hp[0])}\n{second} 🟦 HP: {_num(hp[1])}\n\n{bar}")
            continue

        loser = duelers[foe]
        fightlog.won(channel, winner=fighter, loser=loser)
        challenge.fight_over(channel)  # (decided: the channel is free at once)
        log.info("Duel: %s beat %s in turn %d.", fighter, loser, turn)
        await _guarded(bot, "ogłoszenie wyniku pojedynku",
                       scene.send("**" + str(fighter) + "** wygrał walkę z **" + str(loser) + "**."))
        await _guarded(bot, "punkty zwycięzcy pojedynku",
                       database.update_ranking_table(bot, fighter.id, DUEL_RARITY, 0))
        await bond.credit_fighters(scene, duelers)  # (the loser's news would come after the winner's drop)
        if ban:  # (before the drop: an Obol's notice must not come after "Wróć do Panelu gry")
            await set_dead_players(bot, loser)
        with items.loot_source(items.SOURCE_DUEL):  # (the duel event and the tournament: features/items.py)
            await _guarded(bot, "łup zwycięzcy pojedynku", rand_loot(
                scene, DUEL_RARITY, fighter, pet["DROP_PERC"],
                panel=panel and not bond.news_waiting(bot, [loser])))
        await _guarded(bot, "punkty przegranego pojedynku",
                       database.update_ranking_table(bot, loser.id, DUEL_RARITY, DUEL_LOSER_POINTS))
        await bond.after_fight(scene, duelers, credited=True,
                               view=shortcuts.panel_view(bot, channel) if panel else None)
        return True, fighter


# -- group fight ---------------------------------------------------------------------

class _GroupLobby:
    """The lobby of a legendary boss: one panel with the party, the buttons and the time left.

    The rules and the timing are those of the typed protocol (and typing keeps
    working): players join with ``!zaatakuj`` / "Dołącz"; a silent step of
    :data:`GROUP_LOBBY_STEP` s counts towards the boss leaving (a join starts
    the step anew); when four are there, each has :data:`GROUP_CONFIRM_TIME` s
    (anew after every confirmation) to confirm with ``!tak`` / "Gotowy";
    those who do not are dropped and the gathering goes on.

    The panel is edited in place - at most once per :data:`PANEL_EDIT_INTERVAL`
    s, clicks in between are gathered into one edit - and posted anew only to
    ping somebody (the ready check, the last call to the hunters, a regroup).
    A panel deleted meanwhile is posted again at the next change (with the same
    text, but without pinging anybody again).
    """

    GATHER = "gather"
    CONFIRM = "confirm"
    DONE = "done"

    def __init__(self, scene: "Scene") -> None:
        self.scene = scene
        self.bot = scene.bot
        self.channel = scene.channel
        self.players: list[Any] = [scene.author]
        self.confirmed: list[Any] = []
        self.stage = self.GATHER
        self.voice = VOICE_START
        #: Wall-clock time (``time.time()``) shown with ``ui.when``.
        self.deadline = time.time()
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.view: ui.ClickView | None = None
        self.content: str | None = None
        #: (button key, member id) of clicks queued but not processed yet.
        self._queued: set[tuple[str, int]] = set()
        self._dirty = asyncio.Event()
        self._painter: asyncio.Future | None = None
        self._last_edit = 0.0
        self._lock = asyncio.Lock()
        #: ``{player id: trait}`` of the party's companions, shown in the roster (owner, 2026-12-04: the others
        #: see that they go with a Kleptoman) - read once per player when he joins.
        self.traits: dict[int, str] = {}

    async def _learn_trait(self, member: Any) -> None:
        """Read the character trait of ``member``'s companion for the roster (never raises)."""
        from . import traits

        member_id = getattr(member, "id", None)
        if member_id is None or member_id in self.traits:
            return
        self.traits[member_id] = await traits.active_trait(self.bot, member)

    # -- the flow -------------------------------------------------------------------

    async def run(self) -> list[Any] | None:
        bot = self.bot
        step = timing.timeout(GROUP_LOBBY_STEP)
        confirm_time = timing.timeout(GROUP_CONFIRM_TIME)
        waited = 0
        # The door opens before the first Discord round trip: a click on the boss
        # picture in the meantime already joins the party.
        with _listening(bot, self.channel) as inbox, _lobby_door(bot, self._door):
            self.inbox = inbox
            try:
                await io.safe_react(self.scene.message, "⚔️")
                await self._learn_trait(self.scene.author)
                self._set_deadline(step * (GROUP_LOBBY_STEPS - 1 - waited))
                await self._post(None)
                while True:
                    self._set_deadline(step * (GROUP_LOBBY_STEPS - 1 - waited))
                    joined = await _next_message(inbox, self._joins, step)
                    if joined is None:
                        waited += 1
                        if waited == 1:
                            self.voice = VOICE_COWARDS
                            self._touch()
                        elif waited == GROUP_LOBBY_STEPS - 2:
                            self.voice = VOICE_LAST_CHANCE
                            await self._post(MSG_GROUP_LAST_CHANCE.format(role_id=bot.ids.hunters_role))
                        elif waited == GROUP_LOBBY_STEPS - 1:
                            self.voice = MSG_GROUP_GAVE_UP
                            await self._close(MSG_GROUP_NOT_GATHERED)
                            closing = shortcuts.with_panel(bot, self.channel)  # (the boss leaves: the end)
                            await self.scene.send(MSG_GROUP_GAVE_UP,
                                                  **({"view": closing} if closing is not None else {}))
                            log.info("Group boss fight: the party did not gather.")
                            return None
                        continue

                    self.players.append(_who(joined))
                    await self._learn_trait(self.players[-1])
                    if len(self.players) < GROUP_SIZE:
                        count = len(self.players)
                        self.voice = VOICE_ALONE if count == 1 else VOICE_MORE.format(count=count)
                        self._touch()
                        continue

                    # Four players: everybody has to confirm.
                    self.stage = self.CONFIRM
                    self.confirmed = []
                    self.voice = VOICE_READY
                    self._set_deadline(confirm_time)
                    await self._post(MSG_GROUP_READY_PING.format(mentions=_mentions(self.players)))
                    while len(self.confirmed) < GROUP_SIZE:
                        self._set_deadline(confirm_time)
                        confirmation = await _next_message(inbox, self._confirms, confirm_time)
                        if confirmation is None:
                            break
                        if not isinstance(confirmation, _Knock):
                            await io.safe_react(confirmation, "⚔️")
                        self.confirmed.append(_who(confirmation))
                        self._touch()
                    if len(self.confirmed) == GROUP_SIZE:
                        log.info("Group boss fight: party %s.", ", ".join(str(p) for p in self.players))
                        self.voice = VOICE_SET
                        await self._close(MSG_GROUP_SET.format(mentions=_mentions(self.players)))
                        return self.players

                    # Somebody did not confirm: keep those who did and go on gathering.
                    self.players = list(self.confirmed)
                    self.confirmed = []
                    waited = 0
                    self.stage = self.GATHER
                    self.voice = VOICE_REGROUP
                    self._set_deadline(step * (GROUP_LOBBY_STEPS - 1 - waited))
                    await self._post(MSG_GROUP_REGROUP_PING.format(mentions=_mentions(self.players)))
            finally:
                await self._stop_painter()
                if self.view is not None:
                    await self.view.close()  # an error: at least no buttons stay behind

    def _set_deadline(self, seconds: float) -> None:
        self.deadline = time.time() + max(float(seconds), 0.0)

    # -- typed messages and clicks ----------------------------------------------------

    def _taken(self, item: Any) -> None:
        if isinstance(item, _Knock):
            self._queued.discard((item.key, item.member.id))

    def _joins(self, item: Any) -> bool:
        self._taken(item)
        return (_is(item, "!zaatakuj", "join")
                and all(_who(item).id != player.id for player in self.players))

    def _confirms(self, item: Any) -> bool:
        self._taken(item)
        member_id = _who(item).id
        return (_is(item, "!tak", "ready")
                and any(member_id == player.id for player in self.players)
                and all(member_id != player.id for player in self.confirmed))

    async def _allow(self, interaction: Any, key: str) -> str | None:
        """Who may click what - answered with ui.reply; an accepted click is queued like a typed command."""
        member_id = interaction.user.id
        in_party = any(member_id == player.id for player in self.players)
        if key == "join":
            if self.stage != self.GATHER:
                return MSG_PARTY_FULL
            if in_party or (key, member_id) in self._queued:
                return MSG_ALREADY_IN_PARTY
        elif key == "ready":
            if self.stage != self.CONFIRM or not in_party:
                return MSG_NOT_IN_PARTY
            if any(member_id == player.id for player in self.confirmed) or (key, member_id) in self._queued:
                return MSG_ALREADY_READY
        else:
            return ui.MSG_STALE
        self._queued.add((key, member_id))
        return await _knock(self.inbox, interaction, key)

    async def _door(self, interaction: Any) -> None:
        """A click on the boss picture's "Zaatakuj" during the lobby: like "Dołącz"."""
        await _answer_door(self._allow, interaction, "join")

    # -- the panel ------------------------------------------------------------------------

    def _choices(self) -> list[ui.Choice]:
        if self.stage == self.CONFIRM:
            return [ui.Choice("ready", READY_LABEL, emoji="✅", style=discord.ButtonStyle.success)]
        return [ui.Choice("join", JOIN_LABEL, emoji=boss_cycle.ATTACK_EMOJI,
                          style=discord.ButtonStyle.primary)]

    def _embed(self) -> discord.Embed:
        lines = [self.voice]
        deadline = ui.when(max(self.deadline - time.time(), 0.0))
        if self.stage == self.GATHER:
            lines.append(GROUP_HOW_TO_JOIN.format(size=GROUP_SIZE, deadline=deadline))
        elif self.stage == self.CONFIRM:
            lines.append(GROUP_HOW_TO_CONFIRM.format(deadline=deadline))
        confirmed = {player.id for player in self.confirmed}
        roster = []
        for player in self.players:
            if self.stage == self.GATHER:
                mark = "⚔️"
            elif self.stage == self.CONFIRM:
                mark = "✅" if player.id in confirmed else "⏳"
            else:
                mark = "✅"
            roster.append(f"{mark} <@{player.id}>" + _trait_tag(self.traits.get(player.id, "")))
        embed = discord.Embed(title=GROUP_PANEL_TITLE, description="\n\n".join(lines),
                              color=_BOSS_COLOUR_FALLBACK)
        embed.add_field(name=GROUP_ROSTER.format(count=len(self.players), size=GROUP_SIZE),
                        value="\n".join(roster) or GROUP_ROSTER_EMPTY, inline=False)
        return embed

    async def _post(self, content: str | None, *, ping: bool = True) -> None:
        """Post the panel anew (``content`` pings whoever it mentions); the old one goes away.

        ``ping=False``: the same text, but nobody is notified (a deleted panel
        that is only put back - its ping was already heard).
        Raises like :func:`io.send` - the encounter treats it as a technical problem.
        """
        extra: dict[str, Any] = {} if ping else {"allowed_mentions": discord.AllowedMentions.none()}
        async with self._lock:
            old = self.view
            view = ui.ClickView(self._choices(), allow=self._allow)
            await view.send(self.channel, content, embed=self._embed(), **extra)
            self.view = view
            self.content = content
            self._last_edit = time.monotonic()
        if old is not None:
            await old.close()
            await io.safe_delete(old.message)

    def _touch(self) -> None:
        """The panel shows something old: edit it soon (see :meth:`_paint`)."""
        self._dirty.set()
        if self._painter is None or self._painter.done():
            self._painter = asyncio.ensure_future(self._paint())

    async def _paint(self) -> None:
        """Edit the panel whenever it is out of date, at most once per ``PANEL_EDIT_INTERVAL``."""
        while True:
            await self._dirty.wait()
            delay = self._last_edit + PANEL_EDIT_INTERVAL - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._dirty.clear()
            await self._refresh()

    async def _refresh(self) -> None:
        """One edit of the panel.  Never raises; a deleted panel is posted again."""
        async with self._lock:
            view = self.view
            if view is None or view.closed or view.message is None:
                return
            try:
                await view.message.edit(embed=self._embed(), view=view)
                self._last_edit = time.monotonic()
                return
            except asyncio.CancelledError:
                raise
            except discord.NotFound:
                pass
            except Exception as exc:  # noqa: BLE001 - cosmetic: the next change edits it again
                log.info("Could not update the legendary lobby panel (%s: %s).", type(exc).__name__, exc)
                return
        log.info("The legendary lobby panel was deleted; posting it again (without pinging anybody).")
        try:
            await self._post(self.content, ping=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - typing !zaatakuj / !tak still works
            log.warning("Could not post the legendary lobby panel again (%s: %s).", type(exc).__name__, exc)

    async def _stop_painter(self) -> None:
        painter, self._painter = self._painter, None
        if painter is not None and not painter.done():
            painter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await painter

    async def _close(self, content: str) -> None:
        """The lobby is over: the panel shows the outcome, its buttons go away."""
        await self._stop_painter()
        self.stage = self.DONE
        async with self._lock:
            if self.view is not None:
                await self.view.close(content=content, embed=self._embed())


def _trait_tag(trait_id: str) -> str:
    """`` - 🦝 Kleptoman`` after a party member in the legendary lobby's roster ('' without a trait)."""
    from . import traits

    return traits.roster_tag(trait_id)


async def group_init(scene: "Scene", rarity: int) -> list[Any] | None:
    """Gather a party of four for a legendary boss (see :class:`_GroupLobby`).

    Players join with ``!zaatakuj`` or the "Dołącz" button; when four are
    there, every one of them has 60 s to confirm with ``!tak`` or "Gotowy"
    (those who do not are dropped and the gathering goes on).  Returns the
    four players in the order they joined, or None when the party did not
    gather in time (the boss leaves).
    """
    return await _GroupLobby(scene).run()


async def group_fight(scene: "Scene", players: Sequence[Any], is_player_boss: bool,
                      player_boss: Any, *, variant: str = "") -> fight_types.FightResult:
    """The party fights a legendary boss: each word is addressed to one random member.

    Any message of a party member ends the round; a wrong word, a word typed
    by somebody else than the addressed player, or silence is a mistake.  The
    party may make one mistake; the second one loses the fight.  What saves
    a mistake, in this order: the addressed player's pet, the party's spare
    chance, then the Nieuchwytny pył of the member at fault (the one who
    typed, when it was not the addressed player; once per member and fight -
    ``items.dust_saves``).

    ``variant``: the special variant the boss was shown as ('' = an ordinary
    boss); the egg of every member of the party gets its cosmetic bonus
    (:func:`_special_loot`).
    """
    bot = scene.bot
    channel = scene.channel
    rarity = GROUP_RARITY
    players = list(players)
    party = "Party " + str(players[0].name)
    mentions = _mentions(players)
    from . import veterans

    # The rules and their pause are skipped only when EVERY member is experienced (features/veterans.py).
    skip_rules = await veterans.experienced(bot, players, channel=channel)
    mods = await modifiers.load_modifiers(bot)
    pets = {player.id: await _pet_skills(bot, player.id) for player in players}
    from . import wine

    felt = await wine.say_felt(scene, players, wine.pour(bot, pets))  # (a 100-letnie wino: features/wine.py)
    from . import potions

    quaffed = potions.pour(bot, pets)  # (features/potions.py)
    felt = await potions.say_felt(scene, players, quaffed) or felt
    from . import traits

    # (the companions' character traits, their notes, the slow clamp - features/traits)
    trait_fight = await traits.fight_start(scene, players, pets, kind=traits.KIND_GROUP, poured=quaffed)
    felt = trait_fight.felt or felt
    dust = await items.reserve_dust(bot, players)  # (read now: nothing waits for the database in a round)

    await scene.send(veterans.opening(MSG_GROUP_START.format(mentions=mentions), skip_rules))
    from . import voiddim

    powers = await voiddim.prepare(scene, players)  # (the companions' powers, before the countdown: voiddim.py)
    await veterans.lead_in(skip_rules, 17, noticed=felt or powers.void)
    await database.update_history_table(bot, party)

    boss_hp = _scaled_hp(random_boss_hp(rarity),
                         mods["hp_boost_perc"] - mods["hp_reduced_perc"]
                         - sum(pets[player.id]["LOWHP_PERC"] for player in players))
    chances = GROUP_SPARE_CHANCES
    banned = list(players) if mods["ban_loser"] > 0 else []
    actions = powers.actions(modifiers.fight_actions(mods, BOSS_ACTIONS, "Boss"), "Boss")
    record_hp = boss_hp  # (the record's turn time: a round undone by a dust adds time, never a turn)
    log.info("Group boss fight: %s, hp %s.", party, boss_hp)
    await challenge.countdown(channel)

    fightlog.begin(channel, fightlog.KIND_GROUP, players, detail=rarity)
    started = time.monotonic()
    turn = 0
    while True:
        turn += 1
        word, prompt = actions[random.randint(0, len(actions) - 1)]
        hunter = trait_fight.pick(players)  # (random.choice while no trait weighs in - features/traits)
        pet = pets[hunter.id]

        if not _roll(pet["REPLACE_PERC"]):
            if turn == 1:
                limit = powers.limit(hunter, trait_fight.first_round_seconds(hunter, FIRST_ROUND_TIME))
            else:
                limit = powers.limit(hunter, GROUP_ROUND_TIME, 100 - mods["time_reduced_perc"]
                                     + mods["time_increased_perc"] + pet["SLOW_PERC"])
            result = await _boss_round(bot, channel, str(turn) + ". **" + str(hunter) + "**: " + prompt,
                                       players=players, limit=limit, word=word, asked=hunter, turn=turn)
            timed_out = result.outcome is Outcome.TIMEOUT
            correct = result.is_correct(word, by=hunter)
        else:
            fightlog.pet_attack(channel, turn, hunter, word)
            await scene.send("~~" + str(turn) + ". " + str(hunter) + ":" + prompt + "~~ " + MSG_PET_ATTACKS)
            timed_out = False
            correct = True

        if not correct:
            protected = _roll(pet["DEF_PERC"])
            culprit = items.dust_culprit(result, hunter, players)
            if timed_out and (protected or chances > 0 or items.dust_ready(dust, culprit)):
                # (a save would be spent on a missed word: first, was it typed in time after all? - owner, 2026-12-06)
                correct = await lossmsg.in_time_after_all(scene)
        if not correct:
            if protected:
                fightlog.saved(channel)
                await scene.send(MSG_TOO_SLOW_PROTECTED if timed_out else MSG_MISTAKE_PROTECTED)
                continue
            if chances > 0:
                chances -= 1  # the party's spare chance is used up silently
                fightlog.saved(channel, fightlog.SAVED_BY_SPARE)
                continue
            if await items.dust_saves(scene, dust, culprit, timed_out=timed_out):
                boss_hp += 1  # the round counts for nothing: the boss needs one word more
                continue

            lost = fight_types.FightResult(won=False, losers_to_ban=banned)
            # The loss at once, before any bookkeeping (owner, 2026-12-04), with the restart-safe mark (_decide):
            # a mistake's before it, a timeout's after its retraction window - only the asked member's word
            # typed in time but stuck on its way retracts it (owner, 2026-12-06: lossmsg.lose); completed by
            # an edit below (lossmsg).
            loss = await _lose(scene, MSG_TOO_SLOW_LOST if timed_out else MSG_MISTAKE_LOST, timed_out=timed_out,
                               result=lost)
            if loss.retracted is None:
                await items.settle_dust(bot, dust)
                # (the shared day first: an injury of the loss perks must not take the day of this fight)
                closing = await _closing(scene, players)  # (the fight's last message)
                shrine = await shrineperks.after_loss(bot, players, mods)  # (every member: the ban's scope)
                await trait_fight.finish(False)  # (the traits' lines go into the loss message)
                await loss.close(shrine + trait_fight.closing_text(), view=closing)
                await _report_lost_fight(bot, party + " pomyliło się i nie zabili bossa.", players, rarity,
                                         is_player_boss, player_boss)
                log.info("Group boss fight lost by %s in turn %s.", party, turn)
                # (a shared day with the pet at one's side: features/bond.py; credited by _closing)
                await bond.after_fight(scene, players, credited=True, view=shortcuts.panel_view(bot, channel))
                await trait_fight.close()
                return lost
            # (retracted: the word was typed in time after all - on as after a right answer)

        if _roll(pet["CRIT_PERC"]):
            turn += 1
        if turn >= boss_hp:
            break

    # -- the boss is dead: from here on nothing may turn the victory into a failure --
    fight_time = timedelta(seconds=time.monotonic() - started)  # (measured before anything is awaited)
    turn_time = fight_time / record_hp
    fightlog.won(channel)
    challenge.fight_over(channel)  # (decided: the channel is free at once)
    await _decided(bot, fight_types.FightResult(won=True))
    await items.settle_dust(bot, dust)
    log.info("Group boss fight won by %s in %.2f s.", party, fight_time.total_seconds())

    await _guarded(bot, "ogłoszenie zwycięstwa", scene.send(MSG_GROUP_WON.format(mentions=mentions)))
    await _guarded(bot, "czas walki", scene.send(
        f"Zabicie bossa zajęło Wam: {round(fight_time.total_seconds(), 2):.2f} sekundy! "
        f"Jedna tura zajęła Wam średnio {round(turn_time.total_seconds(), 2):.2f} sekundy!"))
    await _guarded(bot, "rekord", _settle_record(
        scene, players, party, turn_time, MSG_GROUP_RECORD, mentions + " otrzymali: 1500 expa za rekord"))
    special_loot = _special_loot(variant, rarity)  # (read once: the same bonus for the whole party)
    await bond.credit_fighters(scene, players)  # (each one's news comes after his drop embed: rand_loot)
    await trait_fight.finish(True)  # (each one's trait lines go into his drop embed)
    # (a shared reward: Kleptoman / Hojny settle before the last drop embed - features/traits)
    with traits.rewards(scene, players, trait_fight):
        for number, hunter in enumerate(players, start=1):
            await _guarded(bot, f"punkty rankingowe gracza {hunter}",
                           database.update_ranking_table(bot, hunter.id, rarity, mods["points_boost"]))
            # (the legendary boss's own Fragment Boga, rolled for every rewarded member: features/godshards.py;
            # stored now, told after his drop.  The last member's drop - or his fragment - closes the fight
            # with "Wróć do Panelu gry")
            last = number == len(players)
            found = await _guarded(bot, f"fragment boga gracza {hunter}", godshards.find_fragment(
                scene, hunter, godshards.SOURCE_LEGEND), default=None)
            drop = await _guarded(bot, f"łup gracza {hunter}", rand_loot(
                scene, rarity, hunter, mods["drop_boost_perc"] + pets[hunter.id]["DROP_PERC"], **special_loot,
                **shrine_loot(mods), panel=last and not (found and found.text)), default="")
            if found is not None:
                drop += await _guarded(bot, f"fragment boga gracza {hunter}",
                                       godshards.tell_fragment(scene, found, panel=last), default="")
            await bot.log_to_owner(str(hunter) + " otrzymał: " + drop, ping=True)
    await bond.after_fight(scene, players, credited=True, view=shortcuts.panel_view(bot, channel))
    await trait_fight.close()
    return fight_types.FightResult(won=True)


# -- roles ---------------------------------------------------------------------------

def is_boss_slayer(bot: "AlterBot", member: Any) -> bool:
    """True when ``member`` holds the boss slayer ("Rzeźnik Potworów") role."""
    return any(role.id == bot.ids.boss_slayer_role for role in getattr(member, "roles", None) or [])


async def set_boss_slayer(bot: "AlterBot", user_id: int | str) -> bool:
    """Hand the boss slayer role over to the season winner.

    The previous holders lose it.  When the winner left the server nobody gets
    the role and the owner is told.  Returns True when the winner has the role.
    """
    role = bot.role(bot.ids.boss_slayer_role)
    if role is None:
        log.error("The boss slayer role does not exist on the server.")
        await bot.log_to_owner(f"Rola Rzeźnika Potworów nie istnieje na serwerze - "
                               f"nie przyznano jej graczowi <@{user_id}>.", ping=True)
        return False
    winner = await bot.member(user_id)
    for member in list(role.members):
        if winner is None or member.id != winner.id:
            await io.remove_role(member, role, reason="Wordian: koniec sezonu")
    if winner is None:
        log.warning("Season winner %s left the server; nobody gets the boss slayer role.", user_id)
        await bot.log_to_owner(f"Zwycięzca sezonu (<@{user_id}>) opuścił serwer - "
                               "nikt nie otrzymał roli Rzeźnika Potworów.", ping=True)
        return False
    if not await io.add_role(winner, role, reason="Wordian: zwycięzca sezonu"):
        await bot.log_to_owner(f"Nie udało się nadać roli Rzeźnika Potworów graczowi <@{winner.id}>.", ping=True)
        return False
    log.info("Boss slayer role granted to %s (%s).", winner, winner.id)
    return True


async def reset_dead_hunters(bot: "AlterBot") -> None:
    """Bring the fallen back: take the "dead hunter" role from everybody who has it."""
    role = bot.role(bot.ids.dead_hunter_role)
    if role is None:
        log.warning("The dead hunter role does not exist on the server; nothing to reset.")
        return
    stuck = []
    for member in list(role.members):
        if not await io.remove_role(member, role, reason="Wordian: boss pokonany"):
            stuck.append(member)
    if stuck:
        await bot.log_to_owner("Nie udało się zdjąć roli poległego łowcy: "
                               + ", ".join(f"<@{member.id}>" for member in stuck))
    log.info("Dead hunter role removed from everybody.")


async def _set_dead(bot: "AlterBot", member_or_id: Any, killer: str) -> bool:
    """Give the "dead hunter" role and post the notice; never raises.

    An Obol ostatniego kursu of the player is spent instead (``features/obol.py``):
    no role, no notice - False, as for a player who left.
    """
    from . import obol

    user_id = _id_of(member_or_id)
    if user_id is None:
        return False
    member = await bot.member(user_id)
    if member is None:
        log.info("Dead hunter role not granted: %s left the server.", user_id)
        return False
    if await obol.spare(bot, user_id):
        return False
    role = bot.role(bot.ids.dead_hunter_role)
    if not await io.add_role(member, role, reason="Wordian: poległy łowca"):
        await bot.log_to_owner(f"Nie udało się nadać roli poległego łowcy graczowi <@{user_id}>.")
        return False
    log.info("Dead hunter role granted to %s (%s).", member, user_id)
    try:
        notice = bot.get_channel(bot.ids.notice_channel)
        if notice is None:
            log.warning("Notice channel %s is not available; no death notice for %s.",
                        bot.ids.notice_channel, user_id)
        else:
            await io.send(notice, MSG_DEAD.format(channel_id=bot.ids.boss_channel, killer=killer,
                                                  user_id=user_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the notice is cosmetic, the role is what matters
        log.warning("Could not post the death notice for %s: %s: %s", user_id, type(exc).__name__, exc)
    return True


async def set_dead_hunters(bot: "AlterBot", member_or_id: Any) -> bool:
    """The player lost to a boss while the "ban the loser" modifier was on."""
    return await _set_dead(bot, member_or_id, "potwora")


async def set_dead_players(bot: "AlterBot", member_or_id: Any) -> bool:
    """The player lost a duel."""
    return await _set_dead(bot, member_or_id, "drugiego gracza")


async def set_dead_assassin(bot: "AlterBot", member_or_id: Any) -> bool:
    """The player was killed by an assassin."""
    return await _set_dead(bot, member_or_id, "zabójcy")


async def set_mythic_slayer(scene: "Scene", user_id: int | str, *, panel: bool = False) -> None:
    """Give the mythic slayer role and tell the hunters how rare the deed is.

    ``panel=True``: the announcement closes the fight - "Wróć do Panelu gry" goes under it.
    """
    bot = scene.bot
    role = bot.role(bot.ids.mythic_slayer_role)
    earlier = len(role.members) if role is not None else 0
    member = await bot.member(user_id)
    if role is None or member is None or not await io.add_role(
            member, role, reason="Wordian: zabicie mitycznego bossa"):
        await bot.log_to_owner(f"Nie udało się nadać roli pogromcy mitycznego bossa graczowi <@{user_id}>.")
    else:
        log.info("Mythic slayer role granted to %s (%s).", member, user_id)
    announcement = (f"<@&{bot.ids.hunters_role}>! Łowca <@{user_id}> zabił mitycznego bossa! "
                    "<a:AlterHype:1587501588577001603> ")
    if earlier > 0:
        announcement += f"Do tej pory udało się to tylko {earlier} łowcom!"
    else:
        announcement += "Jest to pierwszy łowca, który tego dokonał!"
    closing = shortcuts.with_panel(bot, scene.channel) if panel else None
    await scene.send(announcement, **({"view": closing} if closing is not None else {}))


# -- boss slayer perks ---------------------------------------------------------------

async def flex_gif(scene: "Scene") -> bool:
    """Post a random "flex" gif that fits the server's upload limit; False when none could be sent."""
    folder = ASSETS_DIR / "flexgifs"
    limit = getattr(scene.guild, "filesize_limit", None) or DEFAULT_UPLOAD_LIMIT
    try:
        candidates = sorted(path for path in folder.iterdir()
                            if path.is_file() and path.stat().st_size <= limit)
    except OSError as exc:
        log.warning("Cannot list the flex gifs in %s: %s", folder, exc)
        candidates = []
    if not candidates:
        log.warning("No flex gif below the upload limit of %s bytes in %s.", limit, folder)
        return False
    gif = random.choice(candidates)
    try:
        await scene.send(file_path=gif)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the gif is decoration
        log.warning("Could not post the flex gif %s: %s: %s", gif.name, type(exc).__name__, exc)
        return False
    return True


async def change_color(scene: "Scene", hex_color: str | None) -> bool:
    """Change the colour of the boss slayer role; True when changed.

    A hex (``ff0000``, ``#ff0000``) or - owner, 2026-11-30 - a colour's name
    (``czerwony`` / ``czerwona`` / ``czerwone``, ``red``) or ``losowy``
    (:func:`choose_colour`).  Anything else gets the hint with the names.  A
    change is confirmed with an embed in the new colour (before 2026-11-30 the
    bot said nothing) - except while a fight is on on the channel
    (``challenge.fight_on``: nothing may be posted between its prompts; the
    colour still changes).
    """
    bot = scene.bot
    chosen = choose_colour(hex_color)
    if chosen is None:
        await scene.send(MSG_BAD_COLOUR)
        return False
    role = bot.role(bot.ids.boss_slayer_role)
    if role is None:
        log.error("The boss slayer role does not exist on the server.")
        await scene.send(MSG_COLOUR_FAILED)
        return False
    colour = discord.Colour(chosen.value)
    try:
        await io.retry(lambda: role.edit(colour=colour, reason="Zmiana przez użytkownika."),
                       what="role colour change")
    except discord.HTTPException as exc:
        log.warning("Could not change the boss slayer colour: %s: %s", type(exc).__name__, exc)
        await scene.send(MSG_COLOUR_FAILED)
        return False
    log.info("Boss slayer colour changed to #%06x (%s) by %s.", colour.value, chosen.name or "hex", scene.author)
    if challenge.fight_on(scene.channel):
        log.debug("The new boss slayer colour is not confirmed: a fight is on on the channel.")
        return True
    try:
        await scene.send(embed=discord.Embed(description=colour_text(role.id, chosen), colour=colour),
                         allowed_mentions=discord.AllowedMentions.none())
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the role has its colour; only the word about it is missing
        log.warning("Could not confirm the new boss slayer colour: %s: %s", type(exc).__name__, exc)
    return True


async def change_icon(scene: "Scene") -> bool:
    """Set the boss slayer role icon from the .png attached to the command; True when changed."""
    bot = scene.bot
    attachments = getattr(scene.message, "attachments", None) or []
    if not attachments:
        await scene.send(MSG_ICON_MISSING)
        return False
    attachment = attachments[0]
    content_type = str(getattr(attachment, "content_type", None) or "").split(";")[0].strip().lower()
    if content_type != "image/png":
        await scene.send(MSG_ICON_BAD_FORMAT.format(user_id=scene.author.id))
        return False
    role = bot.role(bot.ids.boss_slayer_role)
    if role is None:
        log.error("The boss slayer role does not exist on the server.")
        await scene.send(MSG_ICONS_UNAVAILABLE)
        return False
    if int(getattr(attachment, "size", 0) or 0) > ROLE_ICON_LIMIT:
        await scene.send(MSG_ICON_TOO_BIG)
        return False
    try:
        image = await io.retry(lambda: attachment.read(), what="icon download")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - Discord said no, or the network gave up after the retries
        log.warning("Could not download the role icon: %s: %s", type(exc).__name__, exc)
        await scene.send(MSG_ICON_DOWNLOAD_FAILED)
        return False
    if len(image) > ROLE_ICON_LIMIT:
        await scene.send(MSG_ICON_TOO_BIG)
        return False
    try:
        await io.retry(lambda: role.edit(display_icon=image, reason="Zmiana przez użytkownika."),
                       what="role icon change")
    except asyncio.CancelledError:
        raise
    except ValueError:  # discord.py: the bytes are not a supported image
        await scene.send(MSG_ICON_BAD_FORMAT.format(user_id=scene.author.id))
        return False
    except discord.HTTPException as exc:
        log.warning("Could not change the boss slayer icon: %s: %s", type(exc).__name__, exc)
        # Too few boosts for role icons (Discord's code 50101, or the server simply has no
        # ROLE_ICONS feature) comes first: it is not the bot's and not the picture's fault.
        features = getattr(getattr(role, "guild", None), "features", None)
        if getattr(exc, "code", 0) == _NEEDS_BOOSTS or (features is not None and "ROLE_ICONS" not in features):
            await scene.send(MSG_ICONS_UNAVAILABLE)
        elif isinstance(exc, discord.Forbidden):  # no "Manage Roles", or the bot's role is below this one
            await scene.send(MSG_ICON_FORBIDDEN)
            await bot.log_to_owner("Nie mogę zmienić ikony roli Rzeźnika Potworów (!ikona): brak uprawnienia "
                                   "\"Zarządzanie rolami\" albo rola bota jest poniżej tej roli.", ping=True)
        else:
            await scene.send(MSG_ICON_REJECTED)
        return False
    except Exception as exc:  # noqa: BLE001 - the network gave up after the retries
        log.warning("Could not change the boss slayer icon: %s: %s", type(exc).__name__, exc)
        await scene.send(MSG_ICON_NOT_SENT)
        return False
    await scene.send(MSG_ICON_CHANGED)
    log.info("Boss slayer icon changed by %s.", scene.author)
    return True


# -- after the fight -----------------------------------------------------------------

async def reset_end(bot: "AlterBot") -> None:
    """Clean up after a boss: zero the modifiers, clear the schedule, revive the dead.

    All three steps always run; the first failure is raised afterwards so the
    boss cycle can report it.
    """
    steps: tuple[tuple[str, Callable[[], Awaitable[Any]]], ...] = (
        ("modifiers", lambda: modifiers.init_modifiers(bot)),
        ("boss table", lambda: database.update_boss_table(bot, 0, 0, False)),
        ("dead hunters", lambda: reset_dead_hunters(bot)),
    )
    first_error: Exception | None = None
    for name, step in steps:
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Reset after the boss: step %r failed.", name)
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error
    log.info("Reset after boss: modifiers, database and dead hunters reset.")
