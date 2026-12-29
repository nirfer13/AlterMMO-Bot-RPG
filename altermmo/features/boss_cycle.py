"""The big boss life-cycle: schedule -> silence -> wind -> boss -> fight -> repeat.

Replaces the legacy ``task`` loop of ``cogs/spawnboss.py`` and the ``!zaatakuj``
plumbing around the fights.  The legacy loop

* was started only when the database said a respawn was in progress, so after
  an unlucky restart no boss ever came again;
* died silently on the first failed Discord/database call, leaving the
  ``BOSSALIVE`` global at 1, 2 or 3 for good;
* depended on fights returning the next ``BOSSALIVE`` value - a fight that
  raised left it at 5 or 6 for ever.

Here the cycle is a supervised loop over explicit phases
(:class:`altermmo.core.state.BossPhase`).  Each phase handler is safe to enter
again after a crash, the arrival time is persisted in the ``BOSS`` table, and a
fight always ends in a defined state, whatever happens inside it.

Timeline of one cycle (production timings)::

    IDLE       draw respawn delay (30 min - 12 h) => rarity; persist arrival time
    SCHEDULED  1 h of peace after the previous fight, then clear the channel
               and post "Dookoła rozlega się cisza..."
    WAITING    sleep until the arrival time
    PRE_SPAWN  apply shrine modifiers to the rarity, warn pet owners, post
               "Wiatr wzmaga się...", wait 4-7 minutes, show the boss
    VISIBLE    wait for !zaatakuj (or a click on "Zaatakuj")
    ENGAGED    choosing the fighter / gathering a party
    FIGHTING   the fight

The "Zaatakuj" button
---------------------
The boss picture (:func:`altermmo.features.boss.send_boss_image`) carries a
permanent button (:class:`AttackView`, fixed ``custom_id``, registered by the
boss cog): a click is the same as typing ``!zaatakuj`` - the same guards, but
the refusals go through ``ui.reply``.  The cycle remembers the messages that carry the
button and takes it off as soon as the boss is engaged or leaves; when a fight
is interrupted and the boss stays, the notice about it carries the button
again.  While a lobby runs, a click on an old button is handed to the lobby
(:attr:`BossCycle.lobby_door`), like a typed ``!zaatakuj`` is.

Owner's rule: the boss cannot be attacked while a hunt, a tower run or an event
plays on the channel (``state.activity_running``) - neither with the command
nor with the button (:meth:`BossCycle.attack`).  Joining a lobby that already
runs is not an attack and is not affected.  (In production hunts and tower
runs do not start once the boss is on its way, so this is a safeguard; a skill
gem or a pet menu that holds the busy flag does not keep the boss away.)

Summoned bosses (:meth:`BossCycle.summon`: the skill gem, the ritual, the Zwój
przywołania) pause the schedule.  A ritual / gem boss nobody attacks leaves
when the scheduled boss is due; a scroll boss (owner, 2026-11-26) leaves after
its half hour whatever the schedule says, its scroll lost - a restart never
lengthens that stay - and gives its scroll back only when it vanished
unclaimed for a technical reason (a restart that could not bring it back,
``!ResetBoss``, ``!stopSpawnBoss``, spawning off at the start, a
``runtime.json`` too old to trust).  Every summoned boss is announced on the
general chat like the scheduled one, in the words of how it came.

A deity (owner, 2026-12-01: the Cząstka Boga, ``features/deity.py``) comes
like a scroll boss - origin ``"deity"``, ``BossInfo.deity`` names it - and
lives by the scroll boss's rules: half an hour, then it leaves with words of
its own and the Cząstka is lost; back after a restart as that deity; its
Cząstka given back only when it vanished unclaimed for a technical reason.
Its fight is the deity's own (:meth:`BossCycle._fight`), Dova's prizes and
the Proch poświęcenia leave it alone (``dova.window``).

Dova's prizes (``features/dova.py``, owner 2026-11-26) change the boss that is
coming (SCHEDULED / WAITING) or the one standing on the channel unclaimed
(VISIBLE): the Kość Dovy its rarity, the Karta Dovy its modifiers.  A boss on
the channel is then shown again (:meth:`BossCycle.show_again`) - its old
picture and "Zaatakuj" button go; an attack in that moment gets the busy
notice (:data:`BOSS_CHANGING`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord

from ..core import clock, guards, io, ui
from ..core.scene import Scene
from ..core.state import BossInfo, BossPhase, EventType
from . import bossvariants, items
from .fight_types import FightInterrupted, FightResult

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

LOOP_NAME = "boss-cycle"

#: Who holds the busy flag while an item of Dova changes the boss (``features/dova.py``): the boss on the
#: channel is being shown anew, so an attack waits for that moment like for an activity (:meth:`BossCycle.attack`).
BOSS_CHANGING = "dova"
#: The busy owners while a boss is being put on the channel (``_phase_pre_spawn``, ``summon``, the ritual's
#: circle - ``events.spawn_ritual``, made attackable by ``summon(show_image=False)`` right after).
BOSS_SHOWING = ("boss-spawn", "boss-summon", "event:RITUAL")
#: Review 2026-12-02: "Zaatakuj" works the moment players see the boss (its view is registered for good), but
#: the boss becomes attackable only once Discord has answered the bot's send and the phase is VISIBLE.  A quick
#: click in that gap was told to wait for the next boss although this one stood right there.  Now the CLICK
#: waits - at most SHOW_WAIT seconds for the posting (or for a Dova item changing the boss, BOSS_CHANGING),
#: then SHOW_SETTLE for the phase.  A typed ``!zaatakuj`` does not wait: it could be typed before the boss
#: is on the channel at all and would then win it before anybody saw it (second review, 2026-12-02).
SHOW_WAIT = 20.0
SHOW_SETTLE = 5.0
SHOW_POLL = 0.05
#: Seconds the clocks of Discord and of the bot may differ (a message is "posted during the hold").
SHOW_STAMP_SLACK = 2.0

MSG_SILENCE = "Dookoła rozlega się cisza, jedynie wiatr wzbija w powietrze tumany kurzu..."
MSG_WIND = ("Wiatr wzmaga się coraz mocniej, z oddali słychać ryk, "
            "a ziemią targają coraz mocniejsze wstrząsy... <:AlterStrach:1587514037128667388>")
MSG_NOT_ATTACKABLE = "Nie możesz zaatakować bossa, poczekaj na pojawienie się kolejnego <@{user_id}>!"
MSG_FIGHT_INTERRUPTED_STAYS = ("Wystąpił problem techniczny i walka została przerwana "
                               "<:AlterOMG:1587134856951767160> Boss wciąż tu jest - kliknij **Zaatakuj** "
                               "albo wpisz **!zaatakuj**, żeby spróbować ponownie!")
#: Somebody else clicked "Zaatakuj" / typed !zaatakuj under a deity: only its summoner may face it
#: (owner, 2026-12-01: "zaatakować może tylko ten, co przywołał Kronikarza").
MSG_DEITY_NOT_YOURS = "🌌 To bóstwo przywołał <@{player_id}> - tylko on może się z nim zmierzyć."
MSG_BOSS_TAKEN = "Ktoś już walczy z tym bossem - poczekaj na kolejnego! <a:AlterKolejka:1587501634261487709>"
#: A click in the split second between somebody's attack and the message where the
#: others sign up (the party panel of a legendary boss / the minute for a rival).
MSG_PARTY_GATHERS = ("Ktoś zaatakował bossa ułamek sekundy przed Tobą. Za moment pojawi się tu panel "
                     "drużyny - kliknij na nim **Dołącz**, żeby walczyć razem! ⚔️")
MSG_RIVAL_WELCOME = ("Ktoś zaatakował bossa ułamek sekundy przed Tobą. Za moment pojawi się tu wiadomość "
                     "z przyciskiem **Zaatakuj** - kliknij go, jeśli też chcesz zawalczyć o tego bossa! ⚔️")

#: The permanent button under the boss picture.
ATTACK_BUTTON_ID = ui.PREFIX + "boss:attack"
ATTACK_LABEL = "Zaatakuj"
ATTACK_EMOJI = "⚔️"
#: For the owner: a fight broke after it was decided (see ``BossCycle.mark_decided``).
MSG_DECIDED_FIGHT_BROKE = ("Walka z bossem była już rozstrzygnięta, ale przerwał ją błąd przy ogłaszaniu wyniku "
                           "albo wydawaniu nagród (`{error}`). Boss NIE wraca (z jednym bossem walczy się raz) - "
                           "sprawdź w logu, czy nagród nie trzeba przyznać ręcznie.")
MSG_FIGHT_INTERRUPTED_GONE = ("Wystąpił problem techniczny i walka została przerwana "
                              "<:AlterOMG:1587134856951767160> Boss pojawi się później!")
MSG_BOSS_LEFT = ("Nikt nie odważył się stanąć do walki... Potwór odchodzi znudzony. "
                 "Boss pojawi się później! <:AlterRIP:1587509896394576004>")
MSG_SUMMONED_LEFT = ("Nikt nie odważył się stanąć do walki... Przywołany potwór rozpływa się w powietrzu, "
                     "bo z oddali nadciąga już coś innego <:AlterStrach:1587514037128667388>")
#: A boss of a Zwój przywołania that nobody attacked for ``timings.scroll_boss_stay`` (owner, 2026-11-26):
#: it leaves whatever the schedule says, and the scroll is lost.
MSG_SCROLL_BOSS_LEFT = ("Nikt nie odważył się stanąć do walki... Przywołana bestia ziewa, rozpływa się w kłębach "
                        "dymu i wraca tam, skąd przyszła. Zwój przywołania obrócił się w popiół "
                        "<:AlterRIP:1587509896394576004>")
#: The scroll of a boss nobody had claimed yet goes back when the boss vanished for a technical reason
#: (a restart that could not bring it back, !ResetBoss, !stopSpawnBoss...): to the player, only while
#: the boss channel is quiet; the owner is always told.
MSG_SCROLL_REFUNDED = ("📯 Przywołana Twoim zwojem bestia zniknęła z przyczyn technicznych, zanim ktokolwiek "
                       "stanął do walki, <@{player_id}> - Zwój przywołania wraca cały i zdrowy do Twojej sakwy.")
LOG_SCROLL_REFUNDED = ("Zwój przywołania gracza <@{player_id}> wrócił do niego: jego mityczny boss zniknął, "
                       "zanim ktoś go zaatakował ({why}).")
LOG_SCROLL_NOT_REFUNDED = ("Zwój przywołania gracza <@{player_id}> NIE wrócił, choć jego boss zniknął, zanim ktoś "
                           "go zaatakował ({why}): `{error}` - oddaj go: `!DajZwojPrzywolania`")
#: A deity (the Cząstka Boga's, ``features/deity.py``) nobody faced within its stay: it leaves like a scroll
#: boss, with words of its own, and the Cząstka is lost (the scroll boss's rule).  ``{name}``: the deity.
MSG_DEITY_LEFT = ("Nikt nie odważył się stanąć przed bóstwem... **{name}** odwraca wzrok od tego świata i znika "
                  "w mroku między gwiazdami. Cząstka Boga zgasła na zawsze <:AlterRIP:1587509896394576004>")
#: The Cząstka Boga of a deity that vanished unclaimed for a technical reason goes back (as the scroll).
MSG_PARTICLE_REFUNDED = ("🌟 Bóstwo przywołane Twoją Cząstką Boga zniknęło z przyczyn technicznych, zanim ktokolwiek "
                         "stanął do walki, <@{player_id}> - Cząstka Boga wraca do Twojej sakwy.")
LOG_PARTICLE_REFUNDED = ("Cząstka Boga gracza <@{player_id}> wróciła do niego: jego bóstwo zniknęło, zanim ktoś je "
                         "zaatakował ({why}).")
LOG_PARTICLE_NOT_REFUNDED = ("Cząstka Boga gracza <@{player_id}> NIE wróciła, choć jego bóstwo zniknęło, zanim ktoś je "
                             "zaatakował ({why}): `{error}` - oddaj ją: `!DajPrzedmiot @gracz god_particle 1`")
#: Why a scroll went back (the owner's log).
WHY_RESET = "!ResetBoss"
WHY_STOPPED = "!stopSpawnBoss"
WHY_NOT_BACK = "nie wrócił na kanał po restarcie bota"
WHY_SPAWNING_OFF = "respawn bossów był wyłączony przy starcie bota"
WHY_STALE = "bot nie działał ponad 36 godzin"

#: Legendary bosses need a party; outside these hours (and outside weekends)
#: a legendary boss becomes a mythic one that a single player can fight.
LEGENDARY_HOURS = range(16, 23)

_KEY_ENABLED = "boss_spawning_enabled"
_KEY_QUIET_UNTIL = "boss_quiet_until"
#: Rarity of a summoned (ritual / skill gem) boss that is on the channel; kept
#: so that a restart of the bot does not make that boss vanish.  Always an int (or
#: None): ``_restore`` - and the code before 2026-11-26, should it run again - reads it so.
_KEY_SUMMONED = "summoned_boss_rarity"
#: ... and how it came, when, who summoned it and whether anybody has claimed it since
#: (``{"origin": "scroll", "at": "<iso time>", "by": <player id or None>, "claimed": false}``): a key
#: of its own, so that the one above stays a plain int.  Written and cleared with it
#: (``_remember_summoned``).  ``at`` is when its stay began (the summon, or the last interrupted
#: fight): a restart does not begin it anew for a scroll boss.  ``claimed`` stays true once
#: somebody attacked it - such a boss never gives its scroll back.
_KEY_SUMMONED_INFO = "summoned_boss_info"
#: A scroll owed back that the cycle pays after the start (``{"by": id, "why": text}``): written by
#: ``AlterBot._review_saved_state``, which drops a summoned boss of a ``runtime.json`` too old to
#: trust before the cycle exists (see :func:`scroll_refund_owed`).
KEY_REFUND_DUE = "summoned_scroll_refund_due"
#: How a summoned boss may have come (``BossInfo.origin``): '' = not said (the default of
#: :meth:`BossCycle.summon`), the Zwój przywołania, the summoning gem, the ritual.
SUMMON_ORIGINS: tuple[str, ...] = ("", "scroll", "gem", "ritual", "deity")
#: The origins that stay a fixed half hour (``timings.scroll_boss_stay``), leave with their item lost and
#: give it back when they vanish unclaimed for a technical reason: the scroll boss and the deity.
_ITEM_ORIGINS: tuple[str, ...] = ("scroll", "deity")
#: An open passive event a boss summoned with its own picture would close (owner, 2026-11-26: it waits
#: instead, :meth:`BossCycle.open_event_in_the_way`): the merchant's cart, the mine, a chest or a shrine.
OPEN_MERCHANT, OPEN_MINE, OPEN_EVENT = "merchant", "mine", "event"
#: ``runtime.json``: a fight was decided and its post-fight reset has not run yet -
#: ``{"losers": [ids to ban]}``; see ``BossCycle.mark_decided`` and ``_finish_after_restart``.
_KEY_PENDING_RESET = "boss_reset_pending"
#: The write that makes a decided fight restart-safe may take this long (seconds): the result
#: is announced right after it, and ``finish`` writes the same row again anyway.
DECIDED_WRITE_TIMEOUT = 2.0
#: Where the "a monster appeared" notice on the general chat is (``{"channel", "message"}``),
#: so that it can be taken away when the boss is gone - also after a restart of the bot.
_KEY_SPAWN_NOTICE = "boss_spawn_notice"
#: How far back the general chat is searched for left-over notices after a start.
NOTICE_SWEEP_LIMIT = 300
#: Events that only wait for a command; everything else is an activity in progress.
#: (The "Echa rozmów" of 2026-12-01 as well: open while their emojis are looked for, the channel free.)
_PASSIVE_EVENTS = (EventType.SHRINE, EventType.CHEST, EventType.MERCHANT, EventType.DUNGEON, EventType.ECHOES)
#: How long (seconds) the boss waits for a running hunt / event before it takes the channel,
#: and how often it looks (``GameState.wait_until_idle``).  It never waits for the mine.
IDLE_TIMEOUT = 1800.0
IDLE_POLL = 5.0
#: How often (seconds) a boss whose stay is over looks again whether the activity playing on the
#: channel (the Żniwiarz - the only one that may play while a boss stands there) is over.
LEAVE_POLL = 2.0


def somebody_was_first(rarity: int) -> str:
    """Answer to a "Zaatakuj" click that came a moment after somebody else's attack."""
    return MSG_PARTY_GATHERS if int(rarity) == 3 else MSG_RIVAL_WELCOME


def is_spawn_notice(content: Any, boss_channel_id: int) -> bool:
    """True for the text of a "a monster appeared" notice - in this bot's and in the old bot's wording.

    A deity's notice (:data:`NOTICE_DEITY`) says "pojawiło się bóstwo" instead.
    """
    text = str(content or "")
    if f"<#{int(boss_channel_id)}>" not in text:
        return False
    return ("pojawił się" in text and "potwór" in text) or "pojawiło się bóstwo" in text


#: Symbol and name of a boss rarity (the usual loot colours; the first three are the
#: squares of the boss embed's thumbnail).  Shown wherever a boss is announced.
RARITY_EMOJI: dict[int, str] = {0: "🟩", 1: "🟦", 2: "🟪", 3: "🟧", 4: "🟥"}
RARITY_NAMES: dict[int, str] = {0: "zwykły", 1: "rzadki", 2: "epicki", 3: "legendarny", 4: "mityczny"}
#: Rarity of a boss that needs a party (see ``boss.GROUP_RARITY``).
_PARTY_RARITY = 3


def rarity_emoji(rarity: int) -> str:
    """The symbol of ``rarity``; an unknown one is shown as legendary (as the boss embed does)."""
    return RARITY_EMOJI.get(int(rarity), RARITY_EMOJI[_PARTY_RARITY])


#: How a boss notice ends: whoever attacks first takes the boss - or, a legendary boss, a party is needed.
NOTICE_FIRST = "Kto pierwszy stanie do walki, ten zgarnie nagrody!"
NOTICE_PARTY = "Sam nikt mu nie podoła - zbierzcie drużynę!"


def spawn_notice(boss_channel_id: int, rarity: int | None = None) -> str:
    """The notice on the general chat when a boss appears (wording refreshed on the owner's request).

    With ``rarity`` it also says how rare the boss is, with the symbol of that
    rarity (owner's request of 2026-11-20).  Whatever is added, the words
    :func:`is_spawn_notice` looks for must stay.
    """
    if rarity is None or int(rarity) not in RARITY_NAMES:
        return f"⚔️ Przygotujcie się! Na kanale <#{boss_channel_id}> właśnie pojawił się potwór. {NOTICE_FIRST}"
    rarity = int(rarity)
    ending = NOTICE_PARTY if rarity == _PARTY_RARITY else NOTICE_FIRST
    return (f"⚔️ Przygotujcie się! Na kanale <#{boss_channel_id}> właśnie pojawił się potwór: "
            f"{RARITY_EMOJI[rarity]} **{RARITY_NAMES[rarity]} boss**. {ending}")


#: The general-chat notice of a summoned boss, by how it came (owner, 2026-11-26).  Each keeps the words
#: :func:`is_spawn_notice` looks for ("pojawił się", "potwór" - a deity's: "pojawiło się bóstwo"): it is
#: removed like the scheduled boss's.
#: The rarity is filled in (:func:`summon_notice`): a scroll boss comes mythic, but the Kość Dovy can
#: change any boss on the channel - its notice is then written anew with the new rarity.
NOTICE_SCROLL = ("📯 **{name}** odczytał Zwój przywołania! Na kanale <#{channel}> właśnie pojawił się potwór: "
                 "{emoji} **{rarity} boss**. {ending}")
NOTICE_GEM = ("💎 Ktoś użył Klejnotu Przywołania! Na kanale <#{channel}> właśnie pojawił się potwór: {emoji} "
              "**{rarity} boss**. {ending}")
NOTICE_RITUAL = ("🕯️ Rytuał się udał! Na kanale <#{channel}> właśnie pojawił się potwór: {emoji} **{rarity} boss**. "
                 "{ending}")
#: The endings of a scroll boss's notice (it leaves after half an hour), as :data:`NOTICE_FIRST` /
#: :data:`NOTICE_PARTY` for the others: a legendary boss needs its party whoever brought it.
NOTICE_SCROLL_FIRST = "Zaatakować go może każdy - kto pierwszy, ten lepszy, a bestia nie będzie czekać wiecznie!"
NOTICE_SCROLL_PARTY = "Sam nikt mu nie podoła - zbierzcie drużynę, bo bestia nie będzie czekać wiecznie!"
#: Who read the scroll, when the notice cannot find his name (he left the server meanwhile).
NOTICE_SOMEBODY = "Ktoś"
#: The notice of a deity (a Cząstka Boga's, ``features/deity.py``): ``{name}`` who used it, ``{deity}`` the deity.
NOTICE_DEITY = ("🌟 **{name}** uwolnił moc Cząstki Boga! Na kanale <#{channel}> właśnie pojawiło się bóstwo: "
                "🌌 **{deity}**. Zmierzyć się z nim może tylko ten, kto je przywołał - a bóstwo nie będzie "
                "czekać wiecznie!")


def summon_notice(boss_channel_id: int, rarity: int, origin: str, name: str = "", *, deity: str = "") -> str:
    """The general-chat notice of a boss of ``rarity`` summoned by ``origin`` (``name``: who read the scroll).

    The name is escaped here (a ``*`` in a nickname must not break the bold);
    the notice is posted without any mention.  A summon that names no origin
    (or a rarity nobody knows) gets the scheduled boss's notice
    (:func:`spawn_notice`).  A legendary boss asks for a party, as the
    scheduled boss's notice does.  A deity (origin ``"deity"``, ``deity``: its
    id) has a notice of its own (:data:`NOTICE_DEITY`), ``name`` who called it.
    """
    shown = discord.utils.escape_markdown(str(name).strip()) or NOTICE_SOMEBODY
    if origin == "deity":
        from . import deity as deities  # (lazily: the deity's fight imports the boss modules)

        return NOTICE_DEITY.format(name=shown, channel=int(boss_channel_id), deity=deities.name_of(deity))
    text = {"scroll": NOTICE_SCROLL, "gem": NOTICE_GEM, "ritual": NOTICE_RITUAL}.get(origin)
    if text is None or int(rarity) not in RARITY_NAMES:
        return spawn_notice(boss_channel_id, rarity)
    rarity = int(rarity)
    party = rarity == _PARTY_RARITY
    if origin == "scroll":
        ending = NOTICE_SCROLL_PARTY if party else NOTICE_SCROLL_FIRST
    else:
        ending = NOTICE_PARTY if party else NOTICE_FIRST
    return text.format(name=shown, channel=int(boss_channel_id), emoji=RARITY_EMOJI[rarity],
                       rarity=RARITY_NAMES[rarity], ending=ending)


def scroll_refund_owed(info: Any) -> dict[str, Any] | None:
    """``{"by": id}`` when the summoned boss noted by ``info`` gives its scroll back should it vanish now.

    Only a boss of a Zwój przywołania whose summoner is known and that nobody
    has claimed (owner, 2026-11-26: a claimed or fought boss never gives its
    scroll back; one that simply left after half an hour neither - that path
    never asks).  ``info`` is the note of :data:`_KEY_SUMMONED_INFO`.  A deity
    (origin ``"deity"``) gives its Cząstka Boga back by the same rule:
    ``{"by": id, "origin": "deity"}``.
    """
    if not isinstance(info, dict) or info.get("origin") not in _ITEM_ORIGINS or info.get("claimed"):
        return None
    try:
        player_id = int(info.get("by") or 0)
    except (TypeError, ValueError):
        return None
    if player_id <= 0:
        return None
    return {"by": player_id, "origin": "deity"} if info.get("origin") == "deity" else {"by": player_id}


def _moment(text: Any) -> datetime | None:
    """An aware UTC moment of ``runtime.json`` (an ISO text), or None when it cannot be read."""
    try:
        moment = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def final_rarity(base_rarity: int, rarity_boost: int, now: datetime, *, debug: bool) -> int:
    """Rarity of the boss that actually appears (legacy "episode 2" rules)."""
    rarity = min(int(base_rarity) + int(rarity_boost), 4)
    off_peak = now.hour not in LEGENDARY_HOURS and not clock.is_weekend(now)
    if rarity == 3 and off_peak and not debug:
        rarity = 4
    return rarity


# -- the "Zaatakuj" button -------------------------------------------------------------

class AttackView(ui.GameView):
    """The permanent, stateless "Zaatakuj" button (works on pictures from before a restart)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label=ATTACK_LABEL, emoji=ATTACK_EMOJI, style=discord.ButtonStyle.primary,
                       custom_id=ATTACK_BUTTON_ID)
    async def attack_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await handle_attack_click(interaction)


async def with_attack_button(send: Callable[[AttackView], Awaitable[Any]]) -> Any:
    """Post a message with the "Zaatakuj" button: ``await with_attack_button(lambda view: ...send(view=view))``.

    The view of the single message is stopped right away (discord.py would
    otherwise keep one view per boss for ever); clicks are answered by the
    view the boss cog registers at start-up (same ``custom_id``).
    """
    view = AttackView()
    try:
        return await send(view)
    finally:
        view.stop()


async def handle_attack_click(interaction: Any) -> None:
    """A click on "Zaatakuj": exactly ``!zaatakuj``; the refusals go through ``ui.reply``.

    The click is acknowledged as soon as the boss is claimed; the encounter
    (lobby and fight) then runs inside this handler.
    """
    bot = interaction.client
    # Same guards as the command: the boss channel only (and no dead hunters -
    # they cannot type the command either).  The busy flag is checked by
    # ``attack`` itself: it stops an attack, not a click that joins a running lobby.
    if not await ui.gate(interaction, unless_busy=False):
        return
    cycle: BossCycle = bot.boss_cycle
    await cycle._wait_shown(interaction)  # (before the door: a click that waited joins the lobby like any other)
    door = cycle.lobby_door
    if bot.state.boss_phase is BossPhase.ENGAGED and door is not None:
        await door(interaction)  # an old button clicked while a lobby runs: like a typed !zaatakuj
        return
    await cycle.attack(ui.scene_of(interaction), interaction=interaction)


class BossCycle:
    """Owns the boss phase transitions.  One instance lives on ``bot.boss_cycle``."""

    def __init__(self, bot: "AlterBot") -> None:
        self.bot = bot
        #: Rarity drawn together with the respawn delay (before modifiers).
        self.base_rarity = 0
        #: When the scheduled boss arrives ("wind" message), aware UTC.
        self.arrives_at: datetime | None = None
        #: End of the quiet hour after the previous fight, aware UTC.
        self.quiet_until: datetime | None = None
        #: Phase to go back to after a summoned (skill/ritual) boss is done.
        self._resume_phase: BossPhase | None = None
        #: When the summoned boss appeared (aware UTC); None without one.
        self._summoned_at: datetime | None = None
        self._restored = False
        #: The clean-up after a start of the process was done (once, see :meth:`tidy_after_start`).
        self._tidied = False
        self._wind_sent = False
        self._appears_at: datetime | None = None
        self._spawn_notice_message: Any = None
        #: Who read the scroll of the boss announced by that notice (its notice is written anew with him).
        self._spawn_notice_name = ""
        #: Messages that carry the "Zaatakuj" button right now.
        self._attack_buttons: list[Any] = []
        #: The picture messages of the boss standing on the channel unclaimed (a boss shown again by
        #: Dova's prizes replaces them, :meth:`show_again`), and the picture file it was last shown with.
        self._boss_pictures: list[Any] = []
        self._shown_picture: Any = None
        #: Where the button was taken off when the boss was engaged (restored when needed).
        self._engaged_buttons: list[Any] = []
        #: The pictures of the boss that was engaged (its face again should it stay after an interrupted fight).
        self._engaged_pictures: list[Any] = []
        self._lobby_door: Callable[[Any], Awaitable[None]] | None = None
        #: The encounter whose lobby is about to open: set by :meth:`attack` at the claim
        #: of the boss, None again as soon as its lobby opens the door (or it ends).
        self._lobby_opening: int | None = None
        #: Who claimed the boss of the running encounter (a second click of theirs says nothing).
        self._claimer_id: int | None = None
        #: Counts the encounters (claims of the boss by :meth:`attack`) and the bosses that
        #: are gone, so that a late notice about an interrupted fight can tell it is out of date.
        self._encounters = 0
        #: ``(encounter, result)`` once the running fight is decided, see :meth:`mark_decided`.
        self._decided: tuple[int, FightResult] | None = None
        #: The encounter whose fight :meth:`attack` is running now (None: none), and its task.
        self._active_encounter: int | None = None
        self._fight_task: asyncio.Task | None = None

    @property
    def lobby_door(self) -> Callable[[Any], Awaitable[None]] | None:
        """Set by a running lobby: ``async (interaction) -> None`` takes a click on an old
        "Zaatakuj" button as a typed ``!zaatakuj`` (and answers it)."""
        return self._lobby_door

    @lobby_door.setter
    def lobby_door(self, door: Callable[[Any], Awaitable[None]] | None) -> None:
        self._lobby_door = door
        if door is not None:
            self._lobby_opening = None

    # -- the "Zaatakuj" button ------------------------------------------------------

    def note_attack_button(self, message: Any) -> None:
        """Remember a message that carries the "Zaatakuj" button (taken off when the boss is engaged)."""
        if message is not None and message not in self._attack_buttons:
            self._attack_buttons.append(message)

    def note_boss_picture(self, message: Any, picture: Any = None) -> None:
        """Remember the picture message of the boss just shown (and its file; None: a player's avatar).

        Called by ``boss.post_boss`` with every boss it shows; only Dova's prizes
        use it - a boss shown again replaces its old picture (:meth:`show_again`).
        """
        self._shown_picture = picture
        if message is not None and message not in self._boss_pictures:
            self._boss_pictures.append(message)

    @property
    def shown_picture(self) -> Any:
        """The picture file the boss on the channel was last shown with (None: unknown, or an avatar)."""
        return self._shown_picture

    async def retire_attack_buttons(self) -> list[Any]:
        """Take the "Zaatakuj" button off every message that carries it.  Never raises.

        Returns those messages.  A purged message is simply skipped.  The boss
        those messages showed is gone: its pictures are forgotten too.
        """
        messages, self._attack_buttons = self._attack_buttons, []
        self._boss_pictures, self._engaged_pictures = [], []
        for message in messages:
            await ui.retire(message)
        return messages

    async def _restore_attack_buttons(self, messages: list[Any]) -> None:
        """Put the button back on ``messages`` (when no new message could carry it).  Never raises."""
        for message in messages:
            try:
                await with_attack_button(lambda view, message=message: message.edit(view=view))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - usually: the message was purged meanwhile
                continue
            self.note_attack_button(message)

    # -- features (imported lazily: they import this module's types) -------------

    @property
    def _boss(self):
        from . import boss
        return boss

    @property
    def _database(self):
        from . import database
        return database

    # -- switches ---------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self.bot.store.runtime_get(_KEY_ENABLED, True))

    def start(self) -> None:
        """(Re)start the supervised loop (idempotent)."""
        self.bot.supervisor.start(LOOP_NAME, self.run)

    async def enable(self) -> None:
        """``!startSpawnBoss``: switch spawning on and restart the loop."""
        self.bot.store.runtime_set(_KEY_ENABLED, True)
        self._restored = False
        self.start()

    async def disable(self) -> None:
        """``!stopSpawnBoss``: no more bosses until enabled again (survives restarts).

        An open mine stays open, but no longer closes at the end of the quiet
        hour (:meth:`silence_at`): it is told its new latest closing at once.
        A boss of a Zwój przywołania that nobody had claimed is gone with it: its
        scroll goes back (:meth:`_refund_scroll`, once - the note is dropped
        before anything is awaited).
        """
        from . import dungeon

        owed = self._owed_refund()
        self.bot.store.runtime_set(_KEY_ENABLED, False)
        self.bot.supervisor.stop(LOOP_NAME)
        self._forget_schedule()
        await self.bot.state.set_boss_phase(BossPhase.IDLE)
        await dungeon.recheck_closing_time(self.bot)
        await self.retire_attack_buttons()
        await self.remove_spawn_notice()
        await self._database.update_boss_table(self.bot, 0, 0, False)
        await self._refund_scroll(owed, WHY_STOPPED)

    async def reset(self) -> None:
        """``!ResetBoss``: drop whatever is going on and start a fresh cycle.

        A boss of a Zwój przywołania that nobody had claimed gives its scroll
        back (as :meth:`disable`); a claimed or fought one does not.
        """
        bot = self.bot
        owed = self._owed_refund()
        bot.supervisor.stop(LOOP_NAME)
        self._forget_schedule()
        bot.state.force_release_busy()
        bot.state.close_event()
        bot.state.boss = BossInfo()
        await bot.state.set_boss_phase(BossPhase.IDLE)
        await self.retire_attack_buttons()
        await self.remove_spawn_notice()
        await self._guarded("reset boss table", self._database.update_boss_table(bot, 0, 0, False))
        await self._guarded("post-fight reset", self._boss.reset_end(bot))
        self._restored = True  # the schedule was wiped on purpose - do not resume it
        if self.enabled:
            self.start()
        await self._refund_scroll(owed, WHY_RESET)

    def _owed_refund(self) -> dict[str, Any] | None:
        """The scroll owed back should the boss on the channel vanish NOW (:func:`scroll_refund_owed`).

        Only while it stands there unclaimed (VISIBLE): a boss that is being
        fought, or leaving on its own, gives nothing back.  Synchronous: the
        callers drop the note right after it (``_forget_schedule``), before any
        await - so no scroll can go back twice.
        """
        if self.bot.state.boss_phase is not BossPhase.VISIBLE:
            return None
        return scroll_refund_owed(self._remembered_info())

    async def _refund_scroll(self, owed: dict[str, Any] | None, why: str) -> bool:
        """Give the Zwój przywołania of ``owed`` (:func:`scroll_refund_owed`) back; True when it went back.

        Never raises.  The note of the boss is already gone (the caller dropped
        it before the first await), so this runs once.  The owner is told
        either way (with a ping when it failed: he gives it back by hand); the
        player only while the boss channel is quiet - nothing may post into a
        fight.  ``give_summon_scrolls``: one transaction, never retried.
        """
        if not owed:
            return False
        bot = self.bot
        player_id = int(owed["by"])
        particle = owed.get("origin") == "deity"  # (a deity's Cząstka Boga, not a scroll)
        try:
            if particle:
                await items.grant(bot, player_id, items.GOD_PARTICLE)
            else:
                from . import pets

                await pets.give_summon_scrolls(bot, player_id, 1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the owner gives it back by hand
            log.exception("The %s of %s could not be given back (%s).", "Cząstka Boga" if particle
                          else "summoning scroll", player_id, why)
            await bot.log_to_owner((LOG_PARTICLE_NOT_REFUNDED if particle else LOG_SCROLL_NOT_REFUNDED).format(
                player_id=player_id, why=why, error=type(exc).__name__), ping=True)
            return False
        log.info("The %s of %s went back: its boss vanished unclaimed (%s).", "Cząstka Boga" if particle
                 else "summoning scroll", player_id, why)
        await bot.log_to_owner((LOG_PARTICLE_REFUNDED if particle else LOG_SCROLL_REFUNDED).format(
            player_id=player_id, why=why))
        try:
            from . import dungeon

            if dungeon.channel_quiet(bot, after_restart=True):
                await io.send(bot.boss_channel, (MSG_PARTICLE_REFUNDED if particle else MSG_SCROLL_REFUNDED).format(
                    player_id=player_id),
                              allowed_mentions=discord.AllowedMentions(
                                  everyone=False, roles=False, users=[discord.Object(id=player_id)]))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the scroll is back; the word about it is only a courtesy
            log.exception("Could not tell %s that the summoning scroll went back.", player_id)
        return True

    async def _pay_refund_due(self) -> None:
        """A scroll owed back since the start (:data:`KEY_REFUND_DUE`, see ``AlterBot._review_saved_state``).

        Never raises; the note is taken off ``runtime.json`` before the scroll
        is given back (once).
        """
        try:
            due = self.bot.store.runtime_get(KEY_REFUND_DUE)
            if due is None:
                return
            self.bot.store.runtime_set(KEY_REFUND_DUE, None)
        except OSError:
            log.exception("Could not read the summoning scroll owed back after the start.")
            return
        owed = scroll_refund_owed({"origin": "deity" if due.get("origin") == "deity" else "scroll",
                                   "by": due.get("by")} if isinstance(due, dict) else None)
        await self._refund_scroll(owed, str(due.get("why") or WHY_STALE) if isinstance(due, dict) else WHY_STALE)

    def _forget_schedule(self) -> None:
        self._encounters += 1  # whatever stood there is gone: a late "still here" notice is out of date
        self.arrives_at = None
        self.quiet_until = None
        self._resume_phase = None
        self._summoned_at = None
        self._wind_sent = False
        self._appears_at = None
        self.bot.store.runtime_set(_KEY_QUIET_UNTIL, None)
        self._remember_summoned(None)

    def _remember_summoned(self, rarity: int | None, *, origin: str = "", at: datetime | None = None,
                           by: int | None = None, claimed: bool = False, deity: str = "") -> None:
        """Note (or forget, ``None``) the summoned boss standing on the channel.  Never raises.

        The rarity goes under :data:`_KEY_SUMMONED` (an int, as always), its
        origin, the moment its stay began, its summoner and whether it was
        claimed under :data:`_KEY_SUMMONED_INFO` - both are cleared together,
        so every path that forgets the boss forgets both.  A deity's id goes
        there too (``"deity"``; only for a deity).
        """
        info = None if rarity is None else {"origin": origin if origin in SUMMON_ORIGINS else "",
                                            "at": (at or clock.utcnow()).isoformat(),
                                            "by": int(by) if by else None, "claimed": bool(claimed)}
        if info is not None and deity:
            info["deity"] = str(deity)
        try:
            if self.bot.store.runtime_get(_KEY_SUMMONED) != rarity:
                self.bot.store.runtime_set(_KEY_SUMMONED, rarity)
            if self.bot.store.runtime_get(_KEY_SUMMONED_INFO) != info:
                self.bot.store.runtime_set(_KEY_SUMMONED_INFO, info)
        except OSError:
            log.exception("Could not persist the summoned boss (%s).", rarity)

    def _remembered_info(self) -> dict[str, Any] | None:
        """The note of the summoned boss in ``runtime.json`` (None when none or not readable).  Never raises."""
        try:
            info = self.bot.store.runtime_get(_KEY_SUMMONED_INFO)
        except OSError:
            log.exception("Could not read how the summoned boss came.")
            return None
        return dict(info) if isinstance(info, dict) else None

    def deity_summoner(self) -> int | None:
        """Who called the deity standing on the channel (only he may face it), or None.

        None without a deity, and for a deity whose caller is not known (the
        note in ``runtime.json`` lost): then anybody may claim it, as before.
        Never raises.
        """
        if not getattr(self.bot.state.boss, "deity", ""):
            return None
        info = self._remembered_info() or {}
        try:
            summoner = int(info.get("by") or 0)
        except (TypeError, ValueError):
            return None
        return summoner or None

    def _remembered_origin(self) -> str:
        """The origin of the summoned boss kept in ``runtime.json`` ('' when none or not readable).  Never raises."""
        origin = (self._remembered_info() or {}).get("origin")
        return origin if isinstance(origin, str) and origin in SUMMON_ORIGINS else ""

    def _amend_summoned(self, **changes: Any) -> None:
        """Change the note of the summoned boss (``claimed=True``, a new ``at``) - when there is one.  Never raises."""
        info = self._remembered_info()
        if info is None:
            return
        info.update({key: value.isoformat() if isinstance(value, datetime) else value
                     for key, value in changes.items()})
        try:
            self.bot.store.runtime_set(_KEY_SUMMONED_INFO, info)
        except OSError:
            log.exception("Could not update the note of the summoned boss (%s).", changes)

    def seconds_to_arrival(self) -> float | None:
        return clock.seconds_until(self.arrives_at) if self.arrives_at is not None else None

    # -- the loop ---------------------------------------------------------------

    async def run(self) -> None:
        """The supervised loop.  Any exception restarts it; phases are re-entrant."""
        bot = self.bot
        await bot.wait_until_ready()
        if not self._tidied:
            # Once per start of the process - not when the loop is merely restarted.
            self._tidied = True
            await self.tidy_after_start()
            await self._pay_refund_due()  # (a scroll boss of a runtime.json too old to trust)
            if bot.state.boss_phase < BossPhase.VISIBLE:
                # A reset owed by a fight decided before the restart (also with spawning switched off).
                await self._finish_after_restart()
        if not self.enabled:
            # A scroll boss lives on this loop (it leaves after its half hour): with spawning off it
            # would never come back nor leave - its scroll goes back now, if nobody had claimed it.
            # (A gem / ritual boss waits for !startSpawnBoss, as it always did.)
            owed = scroll_refund_owed(self._remembered_info())
            if owed is not None and bot.state.boss_phase < BossPhase.VISIBLE:
                self._remember_summoned(None)
                await self._refund_scroll(owed, WHY_SPAWNING_OFF)
            log.info("Boss spawning is switched off (!startSpawnBoss enables it).")
            await asyncio.Event().wait()
        if not self._restored:
            await self._restore()
            self._restored = True

        handlers = {
            BossPhase.IDLE: self._phase_idle,
            BossPhase.SCHEDULED: self._phase_scheduled,
            BossPhase.WAITING: self._phase_waiting,
            BossPhase.PRE_SPAWN: self._phase_pre_spawn,
            BossPhase.VISIBLE: self._phase_visible,
            BossPhase.ENGAGED: self._phase_fight_in_progress,
            BossPhase.FIGHTING: self._phase_fight_in_progress,
        }
        while True:
            await handlers[bot.state.boss_phase]()

    async def tidy_after_start(self) -> None:
        """The bot has just started: what the previous run left behind goes.  Never raises.

        Owner's request.  Nothing from before a restart is alive any more - a
        boss picture whose boss is not attackable, buttons of events and hunts
        that died with the process, half a fight.  So:

        * the boss channel is cleared exactly as it is before an event (pinned
          messages and the oldest one - the "how to play" post - stay);
        * "a monster appeared" notices of this bot on the general chat go: no
          boss is standing there now (a boss that was, comes back with a fresh
          notice - see :meth:`_restore`);
        * the pinned game panel gets the current text and buttons (a pinned
          message survives every clearing, also one posted by older code).

        Runs before the schedule is restored, so a summoned boss that comes
        back is posted on the clean channel.
        """
        bot = self.bot
        state = bot.state
        try:
            if state.busy:
                log.info("Start-up: the boss channel is not cleared - %s already runs.", state.busy_owner)
            else:
                # Held for the moment of the purge: a hunt started in that second would lose its first lines.
                with state.hold_busy("startup-clear"):
                    deleted = await io.clear_channel(bot.boss_channel)
                log.info("Start-up: boss channel cleared (%s messages removed; pinned ones and the oldest stay).",
                         deleted)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - tidying up must never stop the boss loop
            log.exception("Start-up: could not clear the boss channel.")
        try:
            await self.remove_spawn_notice()
            removed = await self._sweep_spawn_notices()
            if removed:
                log.info("Start-up: removed %s left-over boss notice(s) from the general chat.", removed)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Start-up: could not remove left-over boss notices.")
        try:
            from . import hub
            await hub.refresh_panel(bot)  # never raises
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Start-up: could not refresh the game panel.")

    async def _sweep_spawn_notices(self) -> int:
        """Delete this bot's "a monster appeared" notices from the general chat; returns how many.

        Only messages written by the bot itself whose text is such a notice
        (:func:`is_spawn_notice`); the last :data:`NOTICE_SWEEP_LIMIT` messages
        are looked at.  Nothing else on that channel is touched.
        """
        bot = self.bot
        me = getattr(bot.user, "id", None)
        if me is None:
            return 0
        announce = bot.text_channel(bot.ids.announce_channel)
        doomed = []
        async for message in announce.history(limit=NOTICE_SWEEP_LIMIT):
            if (getattr(message.author, "id", None) == me and not getattr(message, "pinned", False)
                    and is_spawn_notice(message.content, bot.ids.boss_channel)):
                doomed.append(message)
        removed = 0
        for message in doomed:
            if await io.safe_delete(message):
                removed += 1
        return removed

    def _remember_spawn_notice(self, message: Any) -> None:
        """Note (or forget) the notice on the general chat.  Never raises."""
        self._spawn_notice_message = message
        try:
            value = None if message is None else {"channel": int(message.channel.id), "message": int(message.id)}
            if self.bot.store.runtime_get(_KEY_SPAWN_NOTICE) != value:
                self.bot.store.runtime_set(_KEY_SPAWN_NOTICE, value)
        except Exception:  # noqa: BLE001 - only bookkeeping
            log.exception("Could not persist the boss spawn notice.")

    async def remove_spawn_notice(self) -> None:
        """Take the "a monster appeared" notice off the general chat.  Never raises.

        Called when the boss it announced is gone (fought, left, reset) - a
        notice about a boss that is not there is only clutter (owner's request) -
        and before a new one is posted.  Works after a restart too: the
        notice is remembered in ``runtime.json``.
        """
        bot = self.bot
        message = self._spawn_notice_message
        try:
            if message is None:
                remembered = bot.store.runtime_get(_KEY_SPAWN_NOTICE)
                if isinstance(remembered, dict):
                    channel = bot.get_channel(int(remembered.get("channel") or 0))
                    if channel is not None:
                        try:
                            message = await channel.fetch_message(int(remembered.get("message") or 0))
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - usually: deleted by hand meanwhile
                            message = None
            await io.safe_delete(message)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Could not remove the boss spawn notice.")
        finally:
            self._remember_spawn_notice(None)

    async def _restore(self) -> None:
        """After a (re)start: continue the persisted schedule or begin a new one."""
        bot = self.bot
        if bot.state.boss_phase < BossPhase.VISIBLE:
            # (Normally done by run() already; here for a reset that failed then - the marker says so.)
            await self._finish_after_restart()
        row = await self._database.read_boss_table(bot)
        if bot.state.boss_phase >= BossPhase.VISIBLE:
            # Spawning was switched on while a summoned boss is on the channel (or
            # being fought): that boss stays; only the schedule is picked up.  The
            # scheduled boss itself (!startSpawnBoss while it waits) is not a
            # summoned one: it keeps waiting for ever, nothing is picked up.
            summoned = bot.store.runtime_get(_KEY_SUMMONED) is not None
            if summoned and row is not None and row.respawn_started and row.respawn_at is not None:
                self.base_rarity = row.rarity
                self.arrives_at = row.respawn_at
                self._resume_phase = BossPhase.SCHEDULED
                if self._summoned_at is None:
                    self._summoned_at = clock.utcnow()
            log.info("Boss loop (re)started during an encounter (phase %s); it goes on.",
                     bot.state.boss_phase.name)
            return
        if row is not None and row.respawn_started and row.respawn_at is not None:
            self.base_rarity = row.rarity
            self.arrives_at = row.respawn_at
            raw_quiet = bot.store.runtime_get(_KEY_QUIET_UNTIL)
            try:
                self.quiet_until = datetime.fromisoformat(raw_quiet) if raw_quiet else None
            except (TypeError, ValueError):
                self.quiet_until = None
            bot.state.boss_rarity = row.rarity
            log.info("Resuming boss schedule: rarity %s, arrives at %s (in %.0f s).",
                     row.rarity, row.respawn_at.isoformat(), clock.seconds_until(row.respawn_at))
            await bot.state.set_boss_phase(BossPhase.SCHEDULED)
        else:
            log.info("No boss respawn in progress - starting a new cycle.")
            await bot.state.set_boss_phase(BossPhase.IDLE)

        # A ritual / skill gem / scroll boss that was standing there when the bot stopped comes back
        # (a scroll boss with what is left of its half hour, see summon's ``restored``).  One that
        # cannot come back is forgotten - a scroll boss nobody had claimed gives its scroll back.
        summoned = bot.store.runtime_get(_KEY_SUMMONED)
        if summoned is not None:
            info = self._remembered_info()
            back = False
            try:
                back = await self.summon(bot.boss_scene(), int(summoned), origin=self._remembered_origin(),
                                         restored=info or {})
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the regular schedule matters more
                log.exception("Could not bring the summoned boss back after a restart.")
            if back:
                log.info("Summoned boss of rarity %s is back on the channel after a restart.", summoned)
            else:
                self._remember_summoned(None)
                await self._refund_scroll(scroll_refund_owed(info), WHY_NOT_BACK)

    async def _phase_idle(self) -> None:
        """Legacy episode 0: draw the respawn delay, derive the rarity, persist."""
        bot = self.bot
        timings = bot.timings
        delay = random.randint(timings.respawn_min, timings.respawn_max) * timings.respawn_multiplier
        rarity = self._boss.rarity_for_respawn_time(delay, debug=bot.debug)
        now = clock.utcnow()
        quiet_until = now + timedelta(seconds=timings.post_fight_pause)
        arrives_at = quiet_until + timedelta(seconds=delay)

        await self._database.update_boss_table(bot, rarity, timings.post_fight_pause + delay, True)
        bot.store.runtime_set(_KEY_QUIET_UNTIL, quiet_until.isoformat())
        self.base_rarity = rarity
        self.quiet_until = quiet_until
        self.arrives_at = arrives_at
        self._wind_sent = False
        self._appears_at = None
        log.info("Boss scheduled: delay %s s, rarity %s, arrives at %s.", delay, rarity, arrives_at.isoformat())
        if bot.state.boss_phase is not BossPhase.IDLE:
            # A boss was summoned (ritual, skill gem) while the schedule was being
            # saved: it keeps the channel and the schedule goes on after it.
            self._resume_phase = BossPhase.SCHEDULED
            return
        bot.state.boss = BossInfo(rarity=rarity)
        await bot.state.set_boss_phase(BossPhase.SCHEDULED)

    async def _phase_scheduled(self) -> None:
        """Quiet hour after the last fight, then clear the channel and announce silence.

        The moment the quiet hour ends the boss cycle needs the channel: an
        open mine is closed at once (:meth:`_wait_for_the_channel`) - that is
        the moment :meth:`silence_at` tells.
        """
        bot = self.bot
        if self.quiet_until is not None:
            remaining = clock.seconds_until(self.quiet_until)
            if remaining > 0 and not await bot.state.sleep_while_boss_phase(BossPhase.SCHEDULED, remaining):
                return
        await self._wait_for_the_channel()
        if bot.state.boss_phase is not BossPhase.SCHEDULED:
            return
        channel = bot.boss_channel
        await io.clear_channel(channel)
        await io.send_patient(channel, MSG_SILENCE)
        if bot.state.boss_phase is BossPhase.SCHEDULED:
            await bot.state.set_boss_phase(BossPhase.WAITING)

    async def _phase_waiting(self) -> None:
        """Sleep until the arrival time (in slices, so clock changes cannot strand us)."""
        bot = self.bot
        while True:
            remaining = clock.seconds_until(self.arrives_at) if self.arrives_at is not None else 0.0
            if remaining <= 0:
                break
            if not await bot.state.sleep_while_boss_phase(BossPhase.WAITING, min(remaining, 300.0)):
                return
        if bot.state.boss_phase is BossPhase.WAITING:
            await bot.state.set_boss_phase(BossPhase.PRE_SPAWN)

    async def _phase_pre_spawn(self) -> None:
        """Legacy episodes 2 and 3: "wind" warning, a few minutes of suspense, the boss."""
        bot = self.bot
        state = bot.state
        timings = bot.timings

        if not self._wind_sent:
            await self._wait_for_the_channel()
            if state.boss_phase is not BossPhase.PRE_SPAWN:
                return
            rarity = self.base_rarity
            try:
                from . import modifiers
                loaded = await modifiers.load_modifiers(bot)
                rarity = final_rarity(self.base_rarity, loaded.get("rarity_boost", 0), clock.now(),
                                      debug=bot.debug)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let a broken modifiers file stop the boss
                log.exception("Could not apply modifiers to the boss rarity; using the base rarity.")
            state.boss = BossInfo(rarity=rarity)
            await self._guarded("pet boss detection", self._detect(rarity))
            await io.send_patient(bot.boss_channel, MSG_WIND)
            self._appears_at = clock.utcnow() + timedelta(
                seconds=random.uniform(timings.pre_spawn_min, timings.pre_spawn_max))
            self._wind_sent = True

        remaining = clock.seconds_until(self._appears_at) if self._appears_at is not None else 0.0
        if remaining > 0 and not await state.sleep_while_boss_phase(BossPhase.PRE_SPAWN, remaining):
            return

        if not await self._wait_for_the_channel() and state.busy:
            # An activity still holds the channel after half an hour: the loop comes
            # back here and waits on.  (An unclaimed shrine/chest does not stop the
            # boss: as in the old bot it is closed below once the wait is over.)
            return
        if state.boss_phase is not BossPhase.PRE_SPAWN:
            return
        with state.hold_busy("boss-spawn"):
            state.close_event()
            channel = bot.boss_channel
            await io.clear_channel(channel)
            await self._announce_spawn()
            scene = bot.boss_scene()
            shown = await self._boss.send_boss_image(scene, state.boss.rarity)
            is_player_boss, player_boss, *_ = shown
            # (The special variant the boss appeared as goes with it into the fight: the loot needs it.)
            state.boss = BossInfo(rarity=state.boss.rarity, is_player_boss=is_player_boss,
                                  player_boss=player_boss, variant=bossvariants.variant_of(shown))
        self._wind_sent = False
        self._appears_at = None
        self._resume_phase = None
        await state.set_boss_phase(BossPhase.VISIBLE)

    async def _close_mine(self) -> None:
        """The boss needs the channel: an open mine (``features/dungeon.py``) closes NOW.  Never raises.

        Owner's rule: the mine is closed BY the boss - the boss never waits
        for it.  It is closed by its own rule (only who took his loot has it:
        an expedition still in a chamber loses everything, undecided eggs go
        where there is room or are lost), and that waits for nobody's answer -
        at most a few seconds for a click that is being handled
        (``dungeon.CLOSE_WAIT``).  A no-op without an open mine.
        """
        from . import dungeon

        await self._guarded("closing the mine", dungeon.close(self.bot))

    async def _wait_for_the_channel(self) -> bool:
        """``state.wait_until_idle`` for the boss; False when the channel is still taken after half an hour.

        A hunt, a tower run, an interactive event and an unclaimed chest /
        shrine are waited for as they always were.  The mine is not: it is
        closed at the first look, and at every later one should it have been
        opened while the boss still waits for something else.
        """
        return await self.bot.state.wait_until_idle(timeout=IDLE_TIMEOUT, poll=IDLE_POLL, each_look=self._close_mine)

    def wants_the_channel(self) -> bool:
        """True while an open mine would be closed at once: the boss cycle is taking the channel.

        From the end of the quiet hour until the "silence" line is posted, and
        from the moment the scheduled boss is due.  The events cog does not
        draw the mine then (it would live for seconds).
        """
        phase = self.bot.state.boss_phase
        if phase is BossPhase.SCHEDULED:
            return self.quiet_until is None or self.quiet_until <= clock.utcnow()
        return phase >= BossPhase.PRE_SPAWN

    @property
    def tidied(self) -> bool:
        """True once the start-up tidying of the boss channel has begun (see :meth:`tidy_after_start`).

        The channel is held busy while it is cleared, so "tidied and not busy"
        means: what is posted now stays.
        """
        return self._tidied

    def silence_at(self) -> datetime | None:
        """When the quiet hour after the last fight ends, while that is still ahead - else None.

        At that moment the boss cycle needs the channel for its "silence"
        line and closes an open mine AT ONCE (:meth:`_phase_scheduled` - also
        when it then still has to wait for a hunt before it clears the
        channel), so no mine is open after it.  It is the only moment of the
        boss's way that is no secret (a fixed pause after the fight): the
        arrival itself is never told - the rarity follows from it and the
        pets' boss detection is a reward - so a mine opened after the silence
        only knows the next slot of the event loop.
        """
        if self.bot.state.boss_phase is not BossPhase.SCHEDULED or self.quiet_until is None:
            return None
        return self.quiet_until if self.quiet_until > clock.utcnow() else None

    async def _detect(self, rarity: int) -> None:
        from . import pets
        await pets.detect_boss(self.bot, rarity)

    async def _announce_spawn(self, text: str | None = None) -> None:
        """General-chat notice; the previous one is removed.  Purely best effort.

        ``text``: the notice of a summoned boss (:func:`summon_notice`); None -
        the scheduled boss's (:func:`spawn_notice`).  Posted without any
        mention (a summoner's name is only a name).  The notice itself is
        removed again when its boss is gone (:meth:`remove_spawn_notice`).
        """
        bot = self.bot
        await self.remove_spawn_notice()
        try:
            announce = bot.text_channel(bot.ids.announce_channel)
            if text is None:
                text = spawn_notice(bot.ids.boss_channel, getattr(bot.state.boss, "rarity", None))
            self._remember_spawn_notice(
                await io.send(announce, text, allowed_mentions=discord.AllowedMentions.none()))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Could not post the boss spawn notice.")

    async def _announce_summoned(self, scene: Scene, rarity: int, origin: str, summoner: int | None) -> None:
        """The general-chat notice of a boss :meth:`summon` has just put on the channel.  Never raises.

        Posted once the boss is there (``BossInfo`` set, the phase VISIBLE) -
        on every way a boss is summoned, a boss brought back after a restart
        included.  The scroll's notice names the reader: the scene's author, or
        (after a restart) the member noted as the summoner.  Should the boss be
        gone already when the notice is out (fought within a second, reset), the
        notice goes at once.
        """
        try:
            name = ""
            if origin in _ITEM_ORIGINS:  # (the scroll's reader, the one who used the Cząstka Boga)
                member = scene.author
                if member is None and summoner:
                    member = await self.bot.member(summoner)
                name = (getattr(member, "display_name", None) or str(member)) if member is not None else ""
            self._spawn_notice_name = name  # (a boss changed by the Kość Dovy gets its notice anew with him)
            await self._announce_spawn(summon_notice(self.bot.ids.boss_channel, rarity, origin, name,
                                                     deity=getattr(self.bot.state.boss, "deity", "")))
            if self.bot.state.boss_phase < BossPhase.VISIBLE:
                await self.remove_spawn_notice()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a notice is never worth an error
            log.exception("Could not post the notice of the summoned boss.")

    def summoned_leaves_at(self) -> datetime | None:
        """When an unattacked summoned boss leaves (None: never).

        Owner's rule: a ritual / skill gem boss waits only until the scheduled
        boss is due - but at least ``timings.summoned_min_stay`` after it
        appeared, so nobody summons a boss that is gone within seconds.

        A boss of a Zwój przywołania (owner, 2026-11-26) leaves
        ``timings.scroll_boss_stay`` (half an hour) after it appeared, whatever
        the schedule says: a scheduled boss that falls due meanwhile waits.
        """
        if self._resume_phase is None:
            return None
        if getattr(self.bot.state.boss, "origin", "") in _ITEM_ORIGINS:  # (a scroll boss, a deity: the same)
            if self._summoned_at is None:
                self._summoned_at = clock.utcnow()
            return self._summoned_at + timedelta(seconds=self.bot.timings.scroll_boss_stay)
        if self.arrives_at is None or not self.enabled:
            return None
        if self._summoned_at is None:
            self._summoned_at = clock.utcnow()
        stays_until = self._summoned_at + timedelta(seconds=self.bot.timings.summoned_min_stay)
        return max(self.arrives_at, stays_until)

    def _phase_after_scroll_boss(self) -> BossPhase:
        """Where the schedule stands once a scroll boss nobody attacked has left.

        It leaves at its own time, not when the scheduled boss is due: SCHEDULED
        while the quiet hour after the last fight lasts (its "silence" and the
        mine's closing are still to come), WAITING after it, IDLE without a
        schedule at all (a new one is drawn).
        """
        if self.arrives_at is None or not self.enabled:
            return BossPhase.IDLE
        if self.quiet_until is not None and self.quiet_until > clock.utcnow():
            return BossPhase.SCHEDULED
        return BossPhase.WAITING

    async def _summoned_boss_leaves(self) -> None:
        """The summoned boss nobody attacked is gone: the scheduled boss is due (or its half hour is over).

        Called with the boss already claimed (ENGAGED), so nobody can attack it
        any more.  Nothing is reset: the shrine modifiers, the dead hunters and
        the schedule belong to the boss that arrives now - without the quiet
        hour that follows a fight.  Its general-chat notice goes.

        A boss of a Zwój przywołania leaves at the end of its half hour with a
        text of its own; its scroll is lost (owner, 2026-11-26: a refund would
        let anybody block the channel for free) and the schedule goes on where
        it stands (:meth:`_phase_after_scroll_boss`).  A ritual / gem boss
        leaves for the scheduled boss, which is due now (WAITING).

        When the loop is cancelled meanwhile by !ResetBoss / !stopSpawnBoss, the
        phase is left alone: they have set their own (IDLE) already.  A plain
        restart of the loop (!startSpawnBoss while spawning is on) sets nothing,
        so the boss - claimed, with no fight - is still sent away: ENGAGED
        without a fight would block the channel for two hours.
        """
        bot = self.bot
        scroll = getattr(bot.state.boss, "origin", "") in _ITEM_ORIGINS  # (a deity leaves as a scroll boss)
        left = MSG_SCROLL_BOSS_LEFT if scroll else MSG_SUMMONED_LEFT
        if getattr(bot.state.boss, "deity", ""):
            from . import deity as deities

            try:  # (a registry the owner broke must never keep the phase stuck in ENGAGED)
                name = deities.name_of(bot.state.boss.deity)
            except Exception:  # noqa: BLE001
                log.exception("The leaving deity's name could not be read.")
                name = deities.UNKNOWN_NAME
            left = MSG_DEITY_LEFT.format(name=name)
        log.info("Nobody attacked the summoned boss (rarity %s, %s); it leaves.", bot.state.boss.rarity,
                 "its half hour is over" if scroll else "the scheduled boss is due")
        self._encounters += 1  # the boss is gone: a late "still here" notice is out of date
        cancelled = False
        try:
            await self.retire_attack_buttons()  # in case clearing the channel fails
            await self.remove_spawn_notice()
            await io.clear_channel(bot.boss_channel)
            await io.send_patient(bot.boss_channel, left)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self._remember_summoned(None)
            resume = self._phase_after_scroll_boss() if scroll else BossPhase.WAITING
            self._resume_phase = None
            self._summoned_at = None
            if not cancelled or bot.state.boss_phase is BossPhase.ENGAGED:
                bot.state.boss = BossInfo(rarity=self.base_rarity)
                await bot.state.set_boss_phase(resume)

    async def _phase_visible(self) -> None:
        """The boss waits for an attacker.

        The scheduled boss waits for ever (optionally: ``boss_visible_timeout``);
        a summoned one only until the scheduled boss is due.

        A boss that leaves clears the channel - not while an activity plays
        there (``state.activity_running``): the Żniwiarz may come while a boss
        stands unclaimed (``features/reaper.py``), and the boss then leaves
        when he is gone (:data:`LEAVE_POLL`).
        """
        bot = self.bot
        timeout = bot.settings.boss_visible_timeout
        leaves_at = self.summoned_leaves_at()
        if leaves_at is not None:
            remaining = clock.seconds_until(leaves_at)
            if timeout is None or remaining <= timeout:
                if remaining > 0:
                    # In slices, like the wait for the scheduled boss: a changed clock cannot strand us.
                    await bot.state.sleep_while_boss_phase(BossPhase.VISIBLE, min(remaining, 300.0))
                elif bot.state.activity_running:
                    await bot.state.sleep_while_boss_phase(BossPhase.VISIBLE, LEAVE_POLL)
                elif bot.state.try_engage_boss():
                    await self._summoned_boss_leaves()
                return
        if timeout is None:
            await bot.state.wait_boss_phase(*(p for p in BossPhase if p is not BossPhase.VISIBLE))
            return
        if await bot.state.sleep_while_boss_phase(BossPhase.VISIBLE, timeout):
            while bot.state.activity_running and bot.state.boss_phase is BossPhase.VISIBLE:
                await bot.state.sleep_while_boss_phase(BossPhase.VISIBLE, LEAVE_POLL)
            if bot.state.boss_phase is BossPhase.VISIBLE and bot.state.try_engage_boss():
                log.info("Nobody attacked the boss for %.0f s - it leaves.", timeout)
                await io.send_patient(bot.boss_channel, MSG_BOSS_LEFT)
                await self.finish(FightResult(won=False))

    async def _phase_fight_in_progress(self) -> None:
        """A fight is running in the command's task; just wait for it to end.

        The fight itself is bounded by ``boss_fight_time_limit``.  If the loop
        finds an ENGAGED/FIGHTING phase without a running fight (the process of
        elimination: a restart of this loop cannot cause it, a bug could), it
        releases the boss after the same limit instead of waiting for ever.
        """
        bot = self.bot
        limit = bot.settings.boss_fight_time_limit + 300.0
        waiting_for = (BossPhase.IDLE, BossPhase.SCHEDULED, BossPhase.WAITING,
                       BossPhase.PRE_SPAWN, BossPhase.VISIBLE)
        if not await bot.state.wait_boss_phase(*waiting_for, timeout=limit):
            log.error("Boss stuck in %s for %.0f s - forcing the end of the encounter.",
                      bot.state.boss_phase.name, limit)
            await bot.log_to_owner("Boss utknął w walce - wymuszam zakończenie i nowy respawn.", ping=True)
            await self.finish(FightResult(won=False))

    # -- summoned bosses (skill gem, ritual) --------------------------------------

    def can_summon(self) -> bool:
        """A boss may be summoned only while no boss is on (or coming to) the channel."""
        return self.bot.state.boss_phase <= BossPhase.WAITING

    def activity_in_the_way(self) -> bool:
        """True while a hunt / tower run / interactive event (also its open sign-up) runs.

        A boss that brings its own picture (skill gem) must not barge in: it
        would wipe the sign-up post of a duel or ritual, or appear twice.
        """
        state = self.bot.state
        return state.busy or (state.event_alive and state.event_type not in _PASSIVE_EVENTS)

    def open_event_in_the_way(self) -> str | None:
        """The open passive event a summoned boss would close now - :data:`OPEN_MERCHANT`,
        :data:`OPEN_MINE` (``dungeon.is_open`` implies its event), :data:`OPEN_EVENT` (a chest,
        a shrine) - or None.

        Owner, 2026-11-26: a summon no longer sends them away (the merchant's
        cart, an expedition in the mine, an unclaimed chest): the Zwój
        przywołania and the summoning gem wait until they are gone, and nothing
        is used up meanwhile.  (The scheduled boss still closes them: it never
        waits for them.)
        """
        state = self.bot.state
        if not state.event_alive or state.event_type not in _PASSIVE_EVENTS:
            return None
        if state.event_type is EventType.MERCHANT:
            return OPEN_MERCHANT
        if state.event_type is EventType.DUNGEON:
            return OPEN_MINE
        return OPEN_EVENT

    async def summon(self, scene: Scene, rarity: int, *, show_image: bool = True,
                     is_player_boss: bool = False, player_boss: Any = None, variant: str = "",
                     origin: str = "", restored: dict[str, Any] | None = None, deity: str = "") -> bool:
        """Put an extra boss on the channel right now (skill gem / ritual / Zwój przywołania).

        The regular schedule is only paused: when the summoned boss is dealt
        with, the scheduled one still arrives at its original time - and when
        nobody attacks the summoned boss until then, it leaves (see
        :meth:`summoned_leaves_at`).  Returns False (and does nothing) when a
        boss is already there or on its way.

        ``show_image=True`` clears the channel and posts the boss picture (skill
        gem, scroll); with ``show_image=False`` the caller already presented the
        boss (ritual) and passes ``is_player_boss`` / ``player_boss`` itself -
        and ``variant``, the special variant it showed the boss as ('' =
        ordinary; with ``show_image=True`` the picture posted here decides).
        With its own picture the boss also waits for an activity on the channel
        and for an open passive event (:meth:`open_event_in_the_way`: False,
        nothing is closed).

        ``origin`` (:data:`SUMMON_ORIGINS`): how the boss came - the Zwój
        przywołania passes ``"scroll"``, the summoning gem ``"gem"``, the ritual
        ``"ritual"``; it is kept in ``BossInfo.origin`` and in ``runtime.json``
        (a restart brings it back with it).  '' (the default) says nothing.  A
        scroll boss is refused while boss spawning is off: only the running
        loop sends it away after its half hour.  The summoner is the scene's
        author (named in the scroll's general-chat notice, given his scroll back
        should the boss vanish unclaimed).

        ``restored``: the note of the boss in ``runtime.json`` when it comes back
        after a restart (:meth:`_restore`; the scene has no author then) - its
        summoner and whether it was claimed go on, and a scroll boss keeps the
        moment its stay began: a restart never makes it stay longer, it only
        gets at least ``timings.summoned_min_stay`` more.

        Once the boss is there its notice goes to the general chat
        (:meth:`_announce_summoned`).

        ``origin="deity"`` (the Cząstka Boga, ``features/deity.py``): the deity
        ``deity`` (its id; after a restart the note's) comes instead of a boss -
        shown by ``boss.post_deity``, kept by the scroll boss's rules.  An id
        no deity of ``config/deities.json`` has is refused (False).
        """
        bot = self.bot
        state = bot.state
        origin = origin if origin in SUMMON_ORIGINS else ""
        if not self.can_summon():
            return False
        if origin in _ITEM_ORIGINS and not self.enabled:
            return False
        if origin == "deity":
            from . import deity as deities

            deity = str(deity or (restored or {}).get("deity") or "")
            if deities.find(deity) is None:
                log.warning("A deity %r was to come, but no deity has that id - it does not come.", deity)
                return False
        else:
            deity = ""
        if show_image:
            if self.activity_in_the_way() or self.open_event_in_the_way() is not None:
                return False
            # Posting the picture takes a moment: the channel is kept meanwhile, so
            # nothing else (a ritual that has just ended...) can show a second boss.
            with state.hold_busy("boss-summon"):
                await self._close_mine()  # (a no-op: an open mine refused the summon above)
                state.close_event()
                await io.clear_channel(scene.channel)
                if deity:
                    caller = getattr(scene.author, "id", None) or (restored or {}).get("by")
                    shown = await self._boss.post_deity(scene, deity, summoner=caller)
                else:
                    shown = await self._boss.send_boss_image(scene, rarity)
                is_player_boss, player_boss, *_ = shown
                variant = bossvariants.variant_of(shown)
            if not self.can_summon():
                return False  # the scheduled boss started arriving while we were posting
        else:
            state.close_event()
        # Read only now: the phase may have moved on (IDLE -> SCHEDULED) during the upload.
        self._resume_phase = state.boss_phase
        now = clock.utcnow()
        summoner = getattr(scene.author, "id", None)
        claimed, began = False, now
        if restored is not None:
            claimed = bool(restored.get("claimed"))
            try:
                summoner = summoner or int(restored.get("by") or 0) or None
            except (TypeError, ValueError):
                summoner = None
            if origin in _ITEM_ORIGINS:
                timings = bot.timings
                latest_start = now - timedelta(seconds=timings.scroll_boss_stay - timings.summoned_min_stay)
                stored = _moment(restored.get("at"))
                began = min(max(stored, latest_start), now) if stored is not None else latest_start
        self._summoned_at = began
        self._encounters += 1  # a new boss: notices about the previous one are out of date
        state.boss = BossInfo(rarity=int(rarity), is_player_boss=is_player_boss, player_boss=player_boss,
                              variant=variant if isinstance(variant, str) else "", origin=origin, deity=deity)
        self._remember_summoned(int(rarity), origin=origin, at=began, by=summoner, claimed=claimed, deity=deity)
        await state.set_boss_phase(BossPhase.VISIBLE)
        await self._announce_summoned(scene, int(rarity), origin, summoner)
        return True

    # -- Dova's prizes (features/dova.py) ------------------------------------------
    #
    # Owner, 2026-11-26: the Kość Dovy re-rolls the rarity and the Karta Dovy the modifiers of the
    # next scheduled boss, or of the boss standing on the channel unclaimed.  The feature decides
    # and draws; the cycle owns the state it changes.  Every write here is synchronous: the caller
    # checks the phase and writes without an await in between.

    def next_boss_waits(self) -> bool:
        """True while the scheduled boss is coming and has not shown itself yet (the Kość Dovy's window).

        Phase SCHEDULED or WAITING, spawning on, a schedule drawn, no summoned
        boss on the channel (the schedule waiting behind one).
        """
        return (self.bot.state.boss_phase in (BossPhase.SCHEDULED, BossPhase.WAITING) and self.enabled
                and self.arrives_at is not None and self._resume_phase is None)

    def boss_token(self) -> int:
        """Changes whenever the boss on the channel is claimed, gone or replaced (the encounter counter).

        Equal before and after an ``await``: it is still the same unclaimed boss.
        """
        return self._encounters

    def claimed_since(self, token: int) -> bool:
        """True when the boss of ``token`` (:meth:`boss_token`) was claimed by an attack since; its encounter goes on.

        Fought now, or back on the channel after an interrupted fight.  Not when
        it left on its own (a summoned boss's stay, ``boss_visible_timeout``), was
        reset or is gone: those move the counter as well, but only
        :meth:`attack` notes its encounter (``_active_encounter``).
        """
        return self._active_encounter is not None and self._active_encounter == self._encounters == token + 1

    def _still_shown(self, token: int) -> bool:
        """The boss of ``token`` still stands on the channel unclaimed."""
        return self.bot.state.boss_phase is BossPhase.VISIBLE and self._encounters == token

    def set_next_rarity(self, rarity: int) -> None:
        """The scheduled boss that is coming gets ``rarity`` as its drawn (base) rarity.  Synchronous.

        Its arrival time does not move; the shrine's boost and the hour still
        apply when it comes (:func:`final_rarity` in :meth:`_phase_pre_spawn`).
        The ``BOSS`` row is the caller's (``database.set_boss_rarity``).
        """
        self.base_rarity = int(rarity)
        self.bot.state.boss_rarity = int(rarity)
        log.info("Dova: the coming boss will be of rarity %s (arrives at %s, unchanged).", rarity,
                 self.arrives_at.isoformat() if self.arrives_at is not None else "?")

    def change_visible_boss(self, rarity: int, *, variant: str, base: int | None = None) -> bool:
        """The boss on the channel becomes ``rarity`` with the special ``variant`` ('' = ordinary).  Synchronous.

        It keeps everything else: the player posing as it, its origin, and for a
        summoned boss its stay.  ``base`` (the Kość Dovy): its drawn rarity
        changed too - a summoned boss notes its new rarity in ``runtime.json`` (a
        restart brings it back so), the scheduled one keeps ``base`` as its drawn
        rarity.  True when the caller must write ``base`` to the ``BOSS`` row
        (only for the scheduled boss: for a summoned one the row holds the
        paused schedule of the boss still to come).
        """
        state = self.bot.state
        state.boss = dataclasses.replace(state.boss, rarity=int(rarity), variant=variant or "")
        if base is None:
            return False
        if self._resume_phase is not None:
            try:
                if self.bot.store.runtime_get(_KEY_SUMMONED) is not None:
                    self.bot.store.runtime_set(_KEY_SUMMONED, int(rarity))
            except OSError:
                log.exception("Could not note the new rarity %s of the summoned boss.", rarity)
            return False
        self.base_rarity = int(base)
        return True

    async def show_again(self, scene: Scene, *, token: int, picture: Any = None, variant: Any = None) -> bool:
        """Show the boss on the channel again, as it is now (Dova's prizes).  Never raises.

        The way the spawn shows it (``boss.post_boss``): its picture (``picture``
        / ``variant``, chosen by the caller; a player posing as the boss: his
        avatar), a fresh embed with the modifiers' "Dodatkowe statystyki" and a
        working "Zaatakuj" button.  The old picture and embed are deleted first -
        a message that cannot be deleted at least loses its button - so no old
        button is left that shows the old boss.  Nothing is posted when the boss
        was claimed or is gone (``token``: :meth:`boss_token` when the change was
        written).  True when the new boss stands on the channel.

        Nobody can claim the boss meanwhile: the caller holds the busy flag as
        :data:`BOSS_CHANGING`, and :meth:`attack` waits for that.  The boss can
        still go - a summoned boss's stay ends, ``boss_visible_timeout``,
        ``!ResetBoss`` / ``!stopSpawnBoss``.  So the old messages go one at a
        time, each taken off the books only as it goes (whatever takes the boss
        meanwhile finds the rest - a claim keeps them, a boss that leaves clears
        the channel), with a look before each; and a new face posted while the
        boss left goes again - only the messages this call posted.  (Should a
        claim get in all the same, the boss keeps its new face, without a live
        button while it is fought.)
        """
        bot = self.bot
        try:
            # (The buttons first: no old "Zaatakuj" is left a moment longer than it must.)
            while self._attack_buttons or self._boss_pictures:
                if not self._still_shown(token):
                    return False  # (claimed or gone while the old face went: nothing new is shown)
                message = (self._attack_buttons or self._boss_pictures).pop(0)
                if not await io.safe_delete(message):
                    await ui.retire(message)
            if not self._still_shown(token):
                return False
            info = bot.state.boss
            noted = self._attack_buttons + self._boss_pictures
            await self._boss.post_boss(scene, info.rarity, player_boss=info.player_boss if info.is_player_boss
                                       else None, picture=picture, variant=variant)
            if self._still_shown(token):
                return True
            posted = [message for message in self._attack_buttons + self._boss_pictures if message not in noted]
            if self.claimed_since(token):
                log.info("Dova: the boss was claimed while it was shown again; it keeps its new face.")
                if bot.state.boss_phase in (BossPhase.ENGAGED, BossPhase.FIGHTING):
                    for message in posted:  # (noted after the claim took the others: no live button in a fight)
                        if message in self._attack_buttons:
                            self._attack_buttons.remove(message)
                            self._engaged_buttons.append(message)
                            await ui.retire(message)
                        elif message in self._boss_pictures:
                            self._boss_pictures.remove(message)
                            self._engaged_pictures.append(message)
                return bot.state.boss_phase is BossPhase.VISIBLE
            log.info("Dova: the boss left while it was shown again; its new face goes.")
            for message in posted:
                for books in (self._attack_buttons, self._boss_pictures):
                    if message in books:
                        books.remove(message)
                if not await io.safe_delete(message):
                    await ui.retire(message)
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the change is in force; the picture is only its face
            log.exception("Dova: the boss could not be shown again.")
            await bot.log_to_owner(f"Nie udało się pokazać bossa ponownie po użyciu przedmiotu Dovy "
                                   f"(`{type(exc).__name__}: {exc}`) - boss i tak jest na kanale, a "
                                   "zmiana działa.")
            return False

    async def refresh_spawn_notice(self, old_rarity: int) -> None:
        """The boss on the channel changed its rarity: its notice on the general chat says the new one.  Never raises.

        Edited in place (no new message, nobody pinged), written anew from the
        boss as it is now: the scheduled boss's words (:func:`spawn_notice`) or
        the summoned boss's (:func:`summon_notice` - the scroll's naming its
        reader again); a legendary boss asks for a party.  The edited message
        is kept (discord.py returns a new object for it; the old one keeps the
        old text).
        """
        message = self._spawn_notice_message
        info = self.bot.state.boss
        old, new = int(old_rarity), int(info.rarity)
        if message is None or old == new or new not in RARITY_NAMES:
            return
        channel = self.bot.ids.boss_channel
        origin = getattr(info, "origin", "")
        if origin in ("scroll", "gem", "ritual"):
            text = summon_notice(channel, new, origin, self._spawn_notice_name if origin == "scroll" else "")
        else:
            text = spawn_notice(channel, new)
        try:
            edited = await message.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - only a notice
            log.exception("Could not change the boss notice on the general chat to the new rarity.")
            return
        if edited is not None and self._spawn_notice_message is message:  # (not removed meanwhile)
            self._spawn_notice_message = edited

    # -- fights -----------------------------------------------------------------

    async def _wait_shown(self, interaction: Any = None) -> None:
        """A click on "Zaatakuj" while its boss is still being posted (or changed by a Dova item) waits until
        it is attackable (:data:`SHOW_WAIT`).

        Only a click (``interaction``): its button exists only once the boss is
        on the channel.  It is acknowledged first (Discord's 3 seconds).
        Returns at once when nothing is being posted.  Never raises.
        """
        state = self.bot.state
        if interaction is None:
            return
        showing = state.busy_owner in BOSS_SHOWING and state.boss_phase not in (BossPhase.VISIBLE, BossPhase.ENGAGED)
        changing = state.busy_owner == BOSS_CHANGING and state.boss_phase is BossPhase.VISIBLE
        if not (showing or changing):
            return
        # Only the button of the boss being posted now: one left from an earlier picture (a ritual overtaken by
        # the scheduled boss) is older than the posting - it must not wait and win the boss unseen (review 3).
        posted = getattr(getattr(interaction, "message", None), "created_at", None)
        held = state.busy_for
        try:
            if posted is not None and held is not None and                     (clock.utcnow() - posted).total_seconds() > held + SHOW_STAMP_SLACK:
                return
        except (TypeError, AttributeError):  # (a naive stamp: not worth guessing)
            pass
        await ui.ack(interaction)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SHOW_WAIT
        while state.busy_owner in (*BOSS_SHOWING, BOSS_CHANGING) and loop.time() < deadline:
            await asyncio.sleep(SHOW_POLL)
        settle = loop.time() + SHOW_SETTLE  # (the phase follows the posting at once - see _phase_pre_spawn)
        while state.boss_phase not in (BossPhase.VISIBLE, BossPhase.ENGAGED) and loop.time() < settle:
            await asyncio.sleep(SHOW_POLL)

    async def attack(self, scene: Scene, *, interaction: Any = None) -> None:
        """``!zaatakuj``: claim the visible boss and run the whole encounter.

        ``interaction``: set when the attack is a click on "Zaatakuj" - the
        refusals are then private answers to the click, and the click is
        acknowledged as soon as the boss is claimed.

        Acknowledging the click and taking the buttons off are Discord round
        trips: they run in the background, so the lobby - and with it the door
        for the other players' clicks (:attr:`lobby_door`) - opens right after
        the claim.  A click that still comes in between is told where to sign
        up in a moment (:func:`somebody_was_first`), not that the boss is gone.

        Owner's rule: no attack while a hunt / tower run / event plays on the
        channel - the boss stays and waits.  Nor in the moment an item of Dova
        changes the boss (:data:`BOSS_CHANGING`, :meth:`show_again`): it is
        being shown anew, and the attacker would fight a boss whose face is
        about to change - he gets the busy notice and attacks a moment later
        (owner: when busy, notify).
        """
        bot = self.bot
        state = bot.state
        await self._wait_shown(interaction)
        if state.boss_phase is BossPhase.ENGAGED:
            # Other players' !zaatakuj during the lobby is handled by the lobby itself.
            if interaction is not None:
                if self._lobby_opening is None:
                    await ui.reply(interaction, MSG_BOSS_TAKEN)
                elif getattr(interaction.user, "id", None) == self._claimer_id:
                    await ui.ack(interaction)  # the attacker clicked twice: the attack is already on
                else:
                    await ui.reply(interaction, somebody_was_first(state.boss.rarity))
            return
        if state.boss_phase is BossPhase.VISIBLE and (state.activity_running
                                                      or state.busy_owner == BOSS_CHANGING):
            # (Only with a boss to attack: without one the answer below is the true one.)
            if interaction is not None:
                await ui.reply(interaction, ui.MSG_BUSY)
            else:
                await guards.notify_busy(scene)  # type: ignore[arg-type] - needs only ``.channel``
            return
        summoner = self.deity_summoner()
        if (state.boss_phase is BossPhase.VISIBLE and summoner is not None
                and getattr(scene.author, "id", None) != summoner):
            refusal = MSG_DEITY_NOT_YOURS.format(player_id=summoner)
            if interaction is not None:
                await ui.reply(interaction, refusal)
            else:
                await io.send(scene.channel, refusal, allowed_mentions=discord.AllowedMentions.none())
            return
        if not state.try_engage_boss():
            refusal = MSG_NOT_ATTACKABLE.format(user_id=scene.author.id)
            if interaction is not None:
                await ui.reply(interaction, refusal)
            else:
                await io.send(scene.channel, refusal)
            return
        if self._resume_phase is not None:
            # A summoned boss was claimed: from now on it never gives a Zwój przywołania back
            # (also after a restart - the note says so).
            self._amend_summoned(claimed=True)
        self._encounters += 1
        encounter = self._encounters
        self._decided = None
        self._active_encounter = encounter
        self._fight_task = asyncio.current_task()
        self._lobby_opening = encounter
        self._claimer_id = getattr(scene.author, "id", None)
        self._engaged_buttons, self._attack_buttons = self._attack_buttons, []
        # (Claimed: its face is no longer replaced by Dova's prizes - unless it stays after an interrupted fight.)
        self._engaged_pictures, self._boss_pictures = self._boss_pictures, []
        claimed = asyncio.ensure_future(self._claimed(interaction, self._engaged_buttons))
        try:
            # Wake the cycle loop: it then watches the encounter with its time limit
            # (try_engage_boss is synchronous and cannot notify the waiters itself).
            await state.set_boss_phase(BossPhase.ENGAGED)
            info = state.boss
            try:
                result = await asyncio.wait_for(self._encounter(scene, info),
                                                timeout=bot.settings.boss_fight_time_limit)
                await asyncio.wait({claimed})
            except asyncio.CancelledError:
                if self._decided_result(encounter) is None:  # (a decided boss never comes back)
                    await self._interrupted(scene, "cancelled", claimed=claimed)
                raise
            except Exception as exc:  # noqa: BLE001 - whatever happened, leave a defined state
                if isinstance(exc, (FightInterrupted, asyncio.TimeoutError)):
                    log.warning("Boss fight interrupted: %s: %s", type(exc).__name__, exc)
                else:
                    log.exception("Boss fight crashed.")
                await asyncio.wait({claimed})  # the old buttons are off before the boss is attackable again
                decided = self._decided_result(encounter)
                if decided is None:
                    await self._interrupted(scene, f"{type(exc).__name__}: {exc}", claimed=claimed)
                    return
                # The fight was decided and broke afterwards (while the result was being told or
                # the rewards handed out): the boss is gone all the same - it is fought once.
                await bot.log_to_owner(MSG_DECIDED_FIGHT_BROKE.format(error=f"{type(exc).__name__}: {exc}"),
                                       ping=True)
                result = decided
        finally:
            if self._lobby_opening == encounter:
                self._lobby_opening = None
        await self.finish(result)

    async def _claimed(self, interaction: Any, messages: list[Any]) -> None:
        """The boss was claimed: acknowledge the click and take the buttons off ``messages``.  Never raises."""
        if interaction is not None:
            await ui.ack(interaction)
        for message in messages:
            await ui.retire(message)

    async def _encounter(self, scene: Scene, info: BossInfo) -> FightResult:
        """The fight with the boss ``info`` (:meth:`_fight`), with the loot of a summoned boss when it is one.

        A summoned boss - it has an origin, or the schedule waits behind it
        (``_resume_phase``: also a boss of the code before, brought back after a
        restart without its origin) - draws its loot as ``summoned``
        (``items.LOOT_SOURCE``): some rows of the loot tables never drop from a
        summoned boss (a Zwój przywołania cannot bring the next one).  Set here,
        so that no signature of the fights changed.
        """
        summoned = bool(getattr(info, "origin", "")) or self._resume_phase is not None
        if not summoned:
            return await self._fight(scene, info)
        with items.loot_source(items.SOURCE_SUMMONED):
            return await self._fight(scene, info)

    async def _fight(self, scene: Scene, info: BossInfo) -> FightResult:
        boss = self._boss
        state = self.bot.state
        # A special boss (features/bossvariants.py) tells the fight which variant it is: the
        # loot of a won fight depends on it.  An ordinary boss is fought by exactly the call
        # it always was.
        special = {"variant": info.variant} if getattr(info, "variant", "") else {}
        if getattr(info, "deity", ""):
            # A deity (the Cząstka Boga): only its summoner may claim it (``attack`` refuses the
            # others), so there is no minute for rivals - the claimer fights at once.
            from . import deity

            hunter = scene.author
            await state.set_boss_phase(BossPhase.FIGHTING)
            return await deity.fight(scene, hunter, info)
        if info.rarity == 3:
            players = await boss.group_init(scene, info.rarity)
            if not players:
                return FightResult(won=False)
            await state.set_boss_phase(BossPhase.FIGHTING)
            return await boss.group_fight(scene, players, info.is_player_boss, info.player_boss, **special)
        hunter = await boss.single_init(scene, info.rarity)
        if hunter is None:
            return FightResult(won=False)
        await state.set_boss_phase(BossPhase.FIGHTING)
        return await boss.single_fight(scene, hunter, info.rarity, info.is_player_boss, info.player_boss,
                                       **special)

    async def mark_decided(self, result: FightResult) -> None:
        """The running fight is decided - the boss is dead or the hunters have lost.  Never raises.

        Called by the fight before it says or hands out anything.  A boss is
        fought once: from here on neither an error, nor the time limit of the
        encounter, nor a restart of the bot may bring this boss back.

        * :meth:`attack` ends a decided encounter with :meth:`finish` instead
          of treating a late failure as "interrupted - the boss stays".
        * What a restart would bring the boss back from is cleared now, not
          after the rewards: the note about a summoned boss, and for the
          scheduled boss its row in ``BOSS`` (the paused schedule of a
          summoned boss stays in the row - that boss is still to come).
        """
        write = self.decide(result)
        if write is not None:
            await write

    def decide(self, result: FightResult) -> Awaitable[None] | None:
        """:meth:`mark_decided` split in two: its local part now, the database write handed back.  Never raises.

        Synchronous: when it returns, the encounter counts as decided and the
        local notes a restart would bring the boss back from are cleared.  The
        scheduled boss's ``BOSS`` row is cleared by the returned awaitable
        (None: nothing to write) - a lost fight posts its loss message while it
        runs (owner, 2026-12-04: "nie zdążyłeś" first) and awaits it before
        any bookkeeping.  Must be called from the fight's own task.
        """
        try:
            if self.bot.state.boss_phase not in (BossPhase.ENGAGED, BossPhase.FIGHTING):
                return None  # (not an encounter of the cycle)
            if self._active_encounter != self._encounters:
                return None  # (a fight left over from before !ResetBoss: the boss standing now is another one)
            if self._fight_task is not None and asyncio.current_task() is not self._fight_task:
                return None  # (the same, when somebody has attacked the new boss meanwhile)
            self._decided = (self._encounters, result)
            self._remember_summoned(None)
            # The reset after the fight (shrine modifiers, the dead, the bans) runs in finish();
            # should the bot stop before that, the next start makes up for it.
            self._remember_pending_reset([getattr(loser, "id", loser) for loser in result.losers_to_ban])
            if self._resume_phase is None:
                return self._guarded("boss table after a decided fight", asyncio.wait_for(
                    self._database.update_boss_table(self.bot, 0, 0, False), timeout=DECIDED_WRITE_TIMEOUT))
        except Exception:  # noqa: BLE001 - see "Never raises"
            log.exception("Boss cycle: marking the fight as decided failed.")
        return None

    def _remember_pending_reset(self, losers: list[Any] | None) -> None:
        """Note (None: forget) that a decided fight still owes its post-fight reset.  Never raises."""
        try:
            value = None if losers is None else {"losers": [int(loser) for loser in losers]}
            if self.bot.store.runtime_get(_KEY_PENDING_RESET) != value:
                self.bot.store.runtime_set(_KEY_PENDING_RESET, value)
        except (OSError, TypeError, ValueError):
            log.exception("Could not persist the pending post-fight reset (%s).", losers)

    async def _finish_after_restart(self) -> None:
        """The bot stopped between a decided fight and its reset: do the reset now.  Never raises.

        Without it the shrine modifiers of the fought boss would also work for
        the next one, the dead would stay dead and the losers unbanned.  (Not
        the boss table: ``mark_decided`` wrote it, and for a summoned boss it
        holds the paused schedule.)
        """
        bot = self.bot
        try:
            pending = bot.store.runtime_get(_KEY_PENDING_RESET)
        except OSError:
            log.exception("Could not read the pending post-fight reset.")
            return
        if pending is None:
            return
        losers = pending.get("losers", []) if isinstance(pending, dict) else []
        from . import modifiers, obol

        # (A loser an Obol ostatniego kursu spared in that fight keeps his escape - and his other obols.)
        losers = [loser for loser in losers if not obol.spared_recently(bot, loser)]
        log.warning("The bot stopped before the reset after a decided boss fight; doing it now (bans: %s).",
                    losers)
        steps = [("modifiers after a restart", lambda: modifiers.init_modifiers(bot)),
                 ("dead hunters after a restart", lambda: self._boss.reset_dead_hunters(bot))]
        steps += [(f"dead hunter role for {loser}", lambda loser=loser: self._boss.set_dead_hunters(bot, loser))
                  for loser in losers]
        failed: list[str] = []
        for what, step in steps:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the others still run; the marker stays for the next start
                failed.append(what)
                log.exception("Step failed: %s", what)
        if not failed:
            self._remember_pending_reset(None)
        else:
            await bot.log_to_owner("Po restarcie nie udało się dokończyć resetu po walce z bossem "
                                   f"({', '.join(failed)}) - spróbuję przy następnym starcie; szczegóły są w "
                                   "logu bota.", ping=True)

    def _decided_result(self, encounter: int) -> FightResult | None:
        """The result of ``encounter`` when its fight was decided before something broke."""
        if self._decided is not None and self._decided[0] == encounter:
            return self._decided[1]
        return None

    async def _interrupted(self, scene: Scene, reason: str, *, claimed: asyncio.Future | None = None) -> None:
        """A fight ended because of a technical problem, not because of the players.

        By policy (``boss_returns_after_interrupted_fight``) the boss stays.  A
        summoned boss then gets its minimal stay anew: the rule that makes it
        leave for the scheduled boss is about a boss nobody attacked, and it
        must not leave at the very moment the "still here" notice appears.  A
        scroll boss gets a fresh half hour - noted in ``runtime.json`` too, so
        that a restart counts from here.  What showed the boss (its picture, the
        embed whose button went) is its face again: a boss shown anew by Dova's
        prizes replaces it (:meth:`show_again`), no copy with the old stats stays.
        """
        bot = self.bot
        stays = bot.settings.boss_returns_after_interrupted_fight
        if stays:
            if self._resume_phase is not None:
                self._summoned_at = clock.utcnow()
                self._amend_summoned(at=self._summoned_at)
            face, self._engaged_pictures = self._engaged_pictures + self._engaged_buttons, []
            self._boss_pictures += [message for message in face if message not in self._boss_pictures]
            await bot.state.set_boss_phase(BossPhase.VISIBLE)
            message = MSG_FIGHT_INTERRUPTED_STAYS
        else:
            await self.finish(FightResult(won=False))
            message = MSG_FIGHT_INTERRUPTED_GONE
        # Notify in the background: Discord may be unreachable right now and the
        # state must not wait for it.
        asyncio.ensure_future(self._notify_interrupted(scene, message, reason, attack_button=stays,
                                                       encounter=self._encounters, claimed=claimed))

    async def _notify_interrupted(self, scene: Scene, message: str, reason: str, *,
                                  attack_button: bool = False, encounter: int | None = None,
                                  claimed: asyncio.Future | None = None) -> None:
        """Tell the channel (and the owner) about an interrupted fight.  Never raises.

        ``attack_button``: the boss stays and the notice carries the "Zaatakuj"
        button - but only while that is still true when the notice is finally
        posted (``encounter``: the value of the encounter counter at the
        interruption): a notice that arrives after the boss was engaged again,
        or is gone, carries no live button, and no button is put back.
        """
        if attack_button:
            if claimed is not None:
                await asyncio.wait({claimed})  # the buttons are off before they may be put back
            # The boss stays: the notice carries the "Zaatakuj" button.  When it
            # cannot be posted, the button goes back under the boss picture.
            engaged, self._engaged_buttons = self._engaged_buttons, []
            posted = await with_attack_button(
                lambda view: io.send_patient(scene.channel, message, view=view))
            current = (self.bot.state.boss_phase is BossPhase.VISIBLE
                       and (encounter is None or encounter == self._encounters))
            if not current:
                log.info("The interrupted-fight notice came too late: the boss was engaged again or is gone.")
                await ui.retire(posted)
            elif posted is not None:
                self.note_attack_button(posted)
            else:
                # (Its own embed - unless a boss shown anew by Dova's prizes has replaced it meanwhile.)
                back = [message for message in engaged if message in self._boss_pictures]
                self._boss_pictures = [message for message in self._boss_pictures if message not in back]
                await self._restore_attack_buttons(back)
        else:
            await io.send_patient(scene.channel, message)
        await self.bot.log_to_owner(f"Walka z bossem przerwana z powodu błędu: `{reason}`", ping=True)

    async def finish(self, result: FightResult) -> None:
        """End of an encounter: post-fight reset, dead-hunter roles, next phase.

        Bookkeeping is best effort - a failing step is logged and reported, but
        the boss phase always moves on, so the next boss always comes.
        """
        bot = self.bot
        self._engaged_buttons, self._engaged_pictures = [], []
        self._encounters += 1  # the boss is gone: a late "still here" notice is out of date
        try:
            await self.retire_attack_buttons()  # e.g. a boss that left unattacked
            await self.remove_spawn_notice()  # the boss it announced is gone
            await self._guarded("post-fight reset", self._boss.reset_end(bot))
            for loser in result.losers_to_ban:
                await self._guarded(f"dead hunter role for {loser}", self._boss.set_dead_hunters(bot, loser))
        finally:
            bot.state.boss = BossInfo()
            self._remember_summoned(None)
            self._remember_pending_reset(None)
            self._summoned_at = None
            resume, self._resume_phase = self._resume_phase, None
            if (resume in (BossPhase.SCHEDULED, BossPhase.WAITING) and self.arrives_at is not None
                    and self.enabled):
                # A summoned boss: the regular schedule goes on as planned, after
                # the usual quiet hour that keeps the fight result on the channel.
                quiet_until = clock.utcnow() + timedelta(seconds=bot.timings.post_fight_pause)
                self.quiet_until = quiet_until
                self.arrives_at = max(self.arrives_at, quiet_until)
                try:
                    bot.store.runtime_set(_KEY_QUIET_UNTIL, quiet_until.isoformat())
                except OSError:  # the phase below must change whatever the disk says
                    log.exception("Could not persist the quiet period after a summoned boss.")
                bot.state.boss = BossInfo(rarity=self.base_rarity)
                await self._guarded("restore boss schedule", self._database.update_boss_table(
                    bot, self.base_rarity, max(clock.seconds_until(self.arrives_at), 0), True))
                await bot.state.set_boss_phase(BossPhase.SCHEDULED)
            else:
                await bot.state.set_boss_phase(BossPhase.IDLE)

    async def _guarded(self, what: str, awaitable) -> None:
        """Await a bookkeeping step; failures are logged and reported, never raised."""
        try:
            await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Boss cycle step failed: %s", what)
            await self.bot.log_to_owner(f"Błąd w cyklu bossa ({what}): `{type(exc).__name__}: {exc}`")
