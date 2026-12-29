"""Random events on the boss channel and the weekly PvP tournament.

Port of ``spawn_event`` / ``pvp_tournament_scheduler`` from the legacy
``cogs/spawnboss.py``.  The legacy loop had no error handling at all: the first
failed Discord or database call inside any event killed it for good, usually
with ``BUSY``/``EVENT_ALIVE`` left set ("events stopped working").  Here the
loop is supervised, every event runs inside ``state.running_event`` (flags are
always released) and a failing event is logged and skipped.

The passive events (chest, shrine) wait for a player with no coroutine
running: their panel carries a *permanent* button ("Otwórz skrzynię" /
"Pomódl się", fixed ``custom_id``, registered in ``cog_load``) that does
exactly what ``!skrzynia`` / ``!modlitwa`` do - same guards, same atomic
claim, the refusals answered with ``ui.reply``.  The cog remembers the panel and takes
its button off once the event is claimed (by a click or by the command) or
closed by the next event / the tournament; a click on a panel the cog no longer
knows (e.g. from before a restart) is refused and its button removed.

The mine ("Kopalnia Ostatniej Lampy", ``features/dungeon.py``) is passive too,
but closing it means settling its expeditions: whoever closes a passive event
here calls :meth:`EventsCog.close_mine` (the boss cycle closes it itself, the
moment it needs the channel), the mine's own supervised loop
(``dungeon.watch``) notices every other closing, finishes a closing that was
interrupted and closes a mine the previous run of the bot left open, and the
event loop tells the mine the latest moment it can be open
(:meth:`EventsCog.closing_slot`: its next slot - or, when they come sooner,
the end of the boss's quiet hour and the tournament).

The Żniwiarz (``features/reaper.py``, 2026-11-30) is no drawn event: he comes
after a sacrifice.  This cog answers the clicks on his fight's buttons that
discord.py does not hand to it (:meth:`EventsCog.on_interaction`), gives the
administrators ``!SpawnReaper``, and gives him the event slot when he waits
and could take the channel at once (:meth:`EventsCog.run_one_event`: after the
previous passive event and the mine are closed, nothing new is opened - he
would close it a few seconds later; review 2026-11-30).
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import discord
from discord.ext import commands

from ..core import clock, guards, io, scheduler, ui
from ..core.scene import Scene
from ..core.state import OPEN_SIGN_UP_EVENTS, EventType

log = logging.getLogger(__name__)

LOOP_NAME = "event-loop"
TOURNAMENT_JOB = "pvp-tournament"
#: When the weekly PvP tournament starts: ``(weekday - Monday is 0 -, hour, minute)``, Warsaw time.
TOURNAMENT_AT = (5, 19, 0)

#: Order matters: the weight tuples below are positional (legacy order; the companion
#: training of 2026-11-22 stands next to the duel, then the wandering merchant of the same
#: day, the mine of 2026-11-23, the stories of 2026-11-28 and the owner's three events of
#: 2026-12-02 - the bandits' raid, the scribe's spelling and old words; the ritual stays last).
EVENT_ORDER = (EventType.SHRINE, EventType.CHEST, EventType.INVASION, EventType.PARTY,
               EventType.MEMORY, EventType.HUNTING, EventType.HAZARD, EventType.DUEL,
               EventType.TRAINING, EventType.MERCHANT, EventType.DUNGEON, EventType.STORY,
               EventType.CHAOS, EventType.SPELLING, EventType.MEANINGS,
               EventType.RITUAL)
#: Evenings (18:00-22:59 - until 23 since the owner's word of 2026-12-01) and weekends: more multiplayer events.  The ritual (last
#: place) was switched off in the old bot (weight 0); the owner enabled it in v2.
#: The companion training has the weights of the duel; it is left out of the draw
#: until the owner has supplied its picture (``EventsCog.not_drawable``).  The wandering
#: merchant has weight 1 at every hour (like the ritual) but comes at most once a day
#: (``merchant.came_today``); what he sells and how often each ware comes is in
#: ``config/merchantConfig.json``.  The mine ("Kopalnia Ostatniej Lampy") has the merchant's
#: weight - 1 at every hour - and no limit per day; its chambers, chances and loot are in
#: ``config/dungeonConfig.json``.  The stories ("Przeprawa za jedno imię" and the ones to come,
#: ``features/story.py``) have the mine's weight too - one event type for all of them; which
#: story comes is drawn by the weights in their files (``config/stories/``).  The bandits' raid
#: ("chaos", at least two defenders) has the duel's weights - an evening/weekend event; the scribe's
#: two quizzes (one player is enough) weight 1 at every hour, like the stories.
#: Owner, 2026-12-03: "zredukuj jednak częstotliwość eventów na kanale i zwiększ częstotliwość eventów,
#: w których po prostu się walczy, czyli na przykład wejście do lasu" (and no patch note for it).  The slots
#: come more rarely (``config/eventPace.json``) and the events with a typed fight weigh more: the Mroczny las
#: 3 at every hour (it was 1), the duel and the bandits' raid 4 in the evenings (it was 2; 3 would have
#: made them ~10 % rarer than before with the longer pauses - review 2026-12-03).  With 10+ players and
#: two of them live: a forest about 1.8x as often as before, the duel and the raid ~1.1x, every other
#: event about 40 % less often.
#: The ritual (a gathering first) and the invasion (a roll, nobody types) keep their weights.
PEAK_WEIGHTS = (1, 1, 2, 1, 1, 3, 1, 4, 2, 1, 1, 1, 4, 1, 1, 1)
#: Owner, 2026-12-01 ("Wyrównaj w ciągu dnia dwie pierwsze kategorie"): off-peak every drawable event
#: has the same chance (it was 2 for the shrine, chest, memory, hunting and Dova, 1 for the rest) -
#: except the Mroczny las since 2026-12-03 (3, see above); the party, the duel, the training and the
#: raid stay evening/weekend events.
OFF_PEAK_WEIGHTS = (1, 1, 1, 0, 1, 3, 1, 0, 0, 1, 1, 1, 0, 1, 1, 1)
DEBUG_WEIGHTS = (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1)
PEAK_HOURS = range(18, 23)
#: A ritual is not started when the scheduled boss is due sooner than the
#: ritual lasts plus this margin (seconds): its boss could not be summoned.
RITUAL_MARGIN, RITUAL_MARGIN_DEBUG = 180.0, 10.0

#: Passive events: posted, then they wait for ``!modlitwa`` / ``!skrzynia``.
PASSIVE = (EventType.SHRINE, EventType.CHEST)
#: A click on "Otwórz skrzynię" / "Pomódl się" that comes while the panel is still being posted waits at most
#: this many seconds for it (review 2026-12-02).  The button works the moment players see the panel - its view
#: is registered for good - but the event opens only once Discord has answered the bot's send: a quick click
#: got "Czy ta skrzynia jest tutaj z nami w pokoju?" and the button was taken off the panel, the chest opening
#: a moment later with nobody able to click it.  A typed ``!skrzynia`` / ``!modlitwa`` does not wait: it may
#: be typed before the panel is on the channel at all, and would then open a chest nobody saw yet.
PANEL_WAIT = 15.0
PANEL_POLL = 0.1
#: Events that stay open with the channel free and are closed by the next event / the
#: tournament: the chest, the shrine, the wandering merchant (passive since 2026-11-23,
#: his own coroutine notices the close and leaves) and the mine (its expeditions are
#: settled by ``EventsCog.close_mine``).
CLOSED_BY_NEXT = (*PASSIVE, EventType.MERCHANT, EventType.DUNGEON)

MSG_NOT_A_BELIEVER = ("Nie umiesz pacierza. Poczekaj na kogoś bardziej wierzącego. "
                      "<a:AlterProsze:1587501455219363922>")
MSG_NO_SHRINE = "Do kogo Ty chcesz się modlić? Przecież tu nic nie ma..."
MSG_RITUAL_BOSS_GONE = ("Przywołany potwór rozpłynął się w powietrzu - nadciąga coś innego... "
                        "<:AlterHmm:1587514062961639555>")
MSG_NO_CHEST = "Powiedz mi... Czy ta skrzynia jest tutaj z nami w pokoju? <:AlterHmm:1587514062961639555>"
# The same for everybody who clicks: one line on the channel is enough (see ui.reply).
ui.GENERAL_NOTICES.update({MSG_NO_CHEST, MSG_NO_SHRINE, MSG_NOT_A_BELIEVER})
MSG_CHEST_OPENED = "🗝️ Skrzynię otwiera {mention}!"
#: The reward of a chest / shrine failed half-way: the event is used up all the same.
MSG_REWARD_FAILED = ("Coś poszło nie tak przy wydawaniu nagrody <:AlterOMG:1587134856951767160> "
                     "Administracja dostała już znać.")
LOG_REWARD_FAILED = ("{what}: błąd przy wydawaniu nagrody graczowi <@{player_id}> (`{error}`). Wydarzenie "
                     "zostało zamknięte (nie da się go użyć drugi raz) - sprawdź w logu, co gracz dostał.")
MSG_SHRINE_USED = "🕯️ W kapliczce modli się {mention}."
#: ``!SpawnEvent training`` before the owner has supplied the picture of the event
#: (the folder is ``features/training.PICTURES_DIR``, named here as the owner knows it).
MSG_TRAINING_NO_PICTURE = ("Trening towarzyszy nie ma jeszcze obrazka, więc nie da się go uruchomić (i nie jest "
                           "losowany). Wrzuć obrazek do folderu bota jako `assets/events/training/0.png` "
                           "(kolejne: `1.png`, `.jpg`, `.gif`...) - restart bota nie jest potrzebny.")
#: ``!SpawnEvent spelling`` / ``meanings`` while the bank has too few questions (``config/wordQuiz/``).
MSG_QUIZ_NO_QUESTIONS = ("Ten quiz skryby nie ma dość pytań, więc nie da się go uruchomić (i nie jest losowany) - "
                         "sprawdź pliki w `config/wordQuiz/` (błędy w plikach trafiają do logu).")
#: ``!SpawnEvent story`` without a playable story file (``config/stories/*.json``).
MSG_NO_STORY = ("Nie ma żadnej historii, którą da się pokazać - sprawdź pliki w `config/stories/` (błędy w plikach "
                "trafiają do logu dla administracji).")
#: ``!SpawnEvent story <id>`` with an id no playable story has.
MSG_UNKNOWN_STORY = "Nie znam historii `{wanted}`. Dostępne: {names}"
#: ``!SpawnEvent hunting <id>`` with a place that is not there or has no entry picture yet (``features/expeditions.py``).
MSG_UNKNOWN_PLACE = ("Nie znam miejsca `{wanted}` albo nie ma jeszcze jego obrazka wejścia "
                     "(`assets/events/expeditions/<id>/0.png`). Dostępne: {names}")
#: ``!SpawnEvent hunting <id>!`` for a place without a special monster (or without its picture ``2.png``).
MSG_NO_MONSTER = ("Miejsce `{wanted}` nie ma wyjątkowego potwora albo nie ma jeszcze jego obrazka "
                  "(`assets/events/expeditions/{wanted}/2.png`).")

PRAYGE = "<a:AlterProsze:1587501455219363922>"
LOOT = "<:Loot:1587135561733382327>"
CHEST_BUTTON_ID = ui.PREFIX + "events:chest"
SHRINE_BUTTON_ID = ui.PREFIX + "events:pray"
CHEST_BUTTON = "Otwórz skrzynię"
SHRINE_BUTTON = "Pomódl się"


class ChestView(ui.GameView):
    """The "Otwórz skrzynię" button under a chest (permanent, stateless)."""

    def __init__(self, cog: "EventsCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label=CHEST_BUTTON, emoji=LOOT, style=discord.ButtonStyle.primary,
                       custom_id=CHEST_BUTTON_ID)
    async def open_chest_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.passive_clicked(interaction, EventType.CHEST)


class ShrineView(ui.GameView):
    """The "Pomódl się" button under a shrine (permanent, stateless)."""

    def __init__(self, cog: "EventsCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label=SHRINE_BUTTON, emoji=PRAYGE, style=discord.ButtonStyle.primary,
                       custom_id=SHRINE_BUTTON_ID)
    async def pray_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.passive_clicked(interaction, EventType.SHRINE)


def pick_event(now, *, debug: bool, exclude: tuple[EventType, ...] = ()) -> EventType | None:
    """Draw the next event type (legacy weights); None when nothing is left to draw."""
    if debug:
        weights = DEBUG_WEIGHTS
    elif now.hour in PEAK_HOURS or clock.is_weekend(now):
        weights = PEAK_WEIGHTS
    else:
        weights = OFF_PEAK_WEIGHTS
    weights = tuple(0 if event in exclude else weight for event, weight in zip(EVENT_ORDER, weights))
    if not any(weights):
        return None
    return random.choices(EVENT_ORDER, weights=weights)[0]


class EventsCog(commands.Cog, name="Events"):
    def __init__(self, bot) -> None:
        self.bot = bot
        #: The panel of the open chest / shrine (its button is taken off when the event ends).
        self._panel: Any = None
        self._panel_type: EventType | None = None
        #: The chest / shrine whose panel is being posted right now (see :data:`PANEL_WAIT`).
        self._posting_panel: EventType | None = None
        #: When the event loop wakes up for its next event (None: not known - the loop is not
        #: sleeping).  That slot closes every passive event, so an open mine closes then at the
        #: latest; the mine shows the moment to its players (see :meth:`closing_slot`).
        self.next_event_at: datetime | None = None
        #: The story ``!SpawnEvent story <id>`` asked for (None: drawn by the stories' weights).
        self._story_wanted: str | None = None
        #: The place ``!SpawnEvent hunting <id>`` asked for (None: drawn, ``features/expeditions.py``).
        self._hunt_wanted: str | None = None
        #: ``!SpawnEvent hunting <id>!``: that place's special monster comes for sure.
        self._hunt_monster: bool = False

    def register_views(self) -> None:
        """Make the chest / shrine buttons work, also under panels posted before a restart."""
        ui.register(self.bot, ChestView(self))
        ui.register(self.bot, ShrineView(self))

    async def cog_load(self) -> None:
        from ..features import dungeon

        self.register_views()
        self.bot.supervisor.start(LOOP_NAME, self.event_loop)
        # The mine's own look at itself: a mine left open by the previous run is closed once,
        # a closing nobody announced (!ResetBoss ...) is noticed, the closing summary is posted.
        self.bot.supervisor.start(dungeon.WATCH_NAME, lambda: dungeon.watch(self.bot))
        job = scheduler.weekly(TOURNAMENT_JOB, *TOURNAMENT_AT, self.run_tournament,
                               catch_up_within=timedelta(hours=2))
        self.bot.supervisor.start(TOURNAMENT_JOB, lambda: scheduler.run_job(job, self.bot.store))

    async def cog_unload(self) -> None:
        from ..features import dungeon

        self.bot.supervisor.stop(LOOP_NAME)
        self.bot.supervisor.stop(TOURNAMENT_JOB)
        self.bot.supervisor.stop(dungeon.WATCH_NAME)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """A click on a button an expedition of the mine / a story page / the Żniwiarz's fight no longer
        has (or does not have yet) is acknowledged - or, the Żniwiarz's new layout, handed to it (never raises)."""
        from ..features import dungeon, reaper, story

        await reaper.answer_orphan(interaction)  # (first: a click it hands on must not wait for the others)
        await dungeon.answer_orphan(interaction)
        await story.answer_orphan(interaction)

    # -- the loop -----------------------------------------------------------------

    async def event_loop(self) -> None:
        bot = self.bot
        await bot.wait_until_ready()
        log.info("Event loop started.")
        from ..features import pace, story

        await story.after_restart(bot)  # (a story's payment the previous run of the bot left unfinished)
        while True:
            timings = bot.timings
            # (Today's draw, quickened when more players play - features/pace.py; never raises.)
            gap = await pace.paced_gap(bot, random.uniform(timings.event_gap_min, timings.event_gap_max))
            self.next_event_at = clock.utcnow() + timedelta(seconds=gap)
            await self.tell_closing_time()
            # (Until the moment that was told - telling it took a moment itself.)
            try:
                await asyncio.sleep(max(0.0, clock.seconds_until(self.next_event_at)))
            finally:
                self.next_event_at = None  # (also when the loop is stopped: no slot is coming then)
            await self.run_one_event()

    def closing_slot(self) -> datetime | None:
        """The latest moment an open mine can still be open, or None when nobody knows one.

        An upper bound the code guarantees - the soonest of:

        * the next slot of the event loop, while the loop sleeps
          (:meth:`run_one_event` closes every passive event first, whatever it
          then plays or skips);
        * the end of the boss's quiet hour (``BossCycle.silence_at``): the
          boss cycle needs the channel for its "silence" then and closes the
          mine at once - it never waits for it;
        * the weekly tournament (:meth:`run_tournament` closes it first thing).

        The boss's ARRIVAL is left out on purpose: it is a secret of the
        game, so the moment is an "at the latest" - a boss on its way closes
        the mine sooner, as the mine's warning says ("następne wydarzenie albo
        boss").  Without the first two only the rule is shown (None): the
        tournament alone may be days away.  Never raises.
        """
        try:
            now = clock.utcnow()
            known = [when for when in (self.next_event_at, self.bot.boss_cycle.silence_at())
                     if when is not None and when > now]
            if not known:
                return None
            return min(*known, clock.next_weekly(*TOURNAMENT_AT, after=now).astimezone(clock.UTC))
        except Exception:  # noqa: BLE001 - a line on a panel is never worth an event
            log.exception("Could not work out when the open event closes.")
            return None

    async def tell_closing_time(self) -> None:
        """Tell an open mine the latest moment it closes (:meth:`closing_slot`).  Never raises."""
        from ..features import dungeon

        try:
            await dungeon.closing_time(self.bot, self.closing_slot())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a line on a panel is never worth the event loop
            log.exception("Could not tell the mine when it closes.")

    async def close_mine(self) -> None:
        """Settle the mine once its event is closed (``features/dungeon.close``).  Never raises.

        Only who took his loot has it: expeditions still in a chamber get
        nothing, undecided eggs are placed or lost.  A no-op without an open mine.
        """
        from ..features import dungeon

        try:
            if not dungeon.is_open(self.bot):
                await dungeon.close(self.bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next event must still run
            log.exception("Could not close the mine.")
            await self.bot.log_to_owner(f"Kopalnia Ostatniej Lampy: błąd przy zamykaniu "
                                        f"(`{type(exc).__name__}: {exc}`) - sprawdź log.")

    async def run_one_event(self, forced: EventType | None = None) -> EventType | None:
        """Close the previous passive event and (if the channel is free) run a new one.

        Returns the event that ran, or None when the slot was skipped.
        """
        bot = self.bot
        state = bot.state
        if state.event_alive and state.event_type in CLOSED_BY_NEXT:
            state.close_event()  # an unclaimed shrine/chest expires now, the merchant leaves
        await self.retire_panel()
        await self.close_mine()  # (the mine closes: only who took his loot has it)
        from ..features import reaper, story

        waiting = reaper.current()
        if (waiting is not None and waiting.stage == "waiting"
                and reaper.why_not_free(bot, waiting.channel) is None and waiting.may_play_now()):
            # The slot is his: a passive event opened now would be closed by him seconds later (a merchant
            # even counted as today's visit).  He takes the channel at his next look.  (A fallen hunter's
            # Reaper will not come: the slot plays.)
            log.info("Event slot skipped: the Reaper for %s takes the channel.", waiting.player_id)
            return None
        await story.report_broken(bot)  # (a story file that cannot be played is never drawn: say so once)
        left_out = self.not_drawable()
        not_drawn = (*left_out, *self.not_again_today(), *self.closed_at_once())
        event_type = forced or pick_event(clock.now(), debug=bot.debug, exclude=not_drawn)
        if forced is None and event_type is EventType.RITUAL and not self.ritual_fits():
            # The scheduled boss is too close: play something else in this slot.
            event_type = pick_event(clock.now(), debug=bot.debug, exclude=(EventType.RITUAL, *not_drawn))
            log.info("Ritual does not fit before the scheduled boss; drawn instead: %s.",
                     event_type.name if event_type else "nothing")
        if event_type is None:
            return None
        if event_type in left_out:  # (only when forced; ``_forced`` has told the administrator why)
            log.info("Event %s skipped: it cannot be played now (no picture / no questions).", event_type.name)
            return None
        if not state.free_for_activity:
            log.info("Event %s skipped (boss phase %s, busy=%s, event=%s).", event_type.name,
                     state.boss_phase.name, state.busy_owner, state.event_type.name)
            return None

        log.info("Event: %s", event_type.name)
        try:
            await self._run(event_type)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one broken event must not stop the others
            log.exception("Event %s failed.", event_type.name)
            await bot.log_to_owner(f"Event {event_type.name} przerwany przez błąd: "
                                   f"`{type(exc).__name__}: {exc}`")
            return None
        return event_type

    def not_drawable(self) -> tuple[EventType, ...]:
        """Events that cannot be played right now and are left out of the draw.

        The companion training, until the owner has put its picture into
        ``assets/events/training``.  The folder is looked at every time an
        event is drawn, so the first picture switches the event on without a
        restart.  The stories, while no story file can be played.  The scribe's quizzes, while
        their bank has too few questions (``wordquiz.available``).
        """
        from ..features import story, training, wordquiz

        left_out = () if training.has_picture() else (EventType.TRAINING,)
        if not story.available():
            left_out = (*left_out, EventType.STORY)
        for event_type, kind in ((EventType.SPELLING, wordquiz.SPELLING), (EventType.MEANINGS, wordquiz.MEANINGS)):
            if not wordquiz.available(kind):
                left_out = (*left_out, event_type)
        return left_out

    def not_again_today(self) -> tuple[EventType, ...]:
        """Events left out of the draw for the rest of the day: the merchant once he has come.

        Owner, 2026-11-23: "Jeden kupiec na dzień jest wystarczający".  Only the
        draw: ``!SpawnEvent merchant`` still calls him.
        """
        from ..features import merchant

        return (EventType.MERCHANT,) if merchant.came_today(self.bot) else ()

    def closed_at_once(self) -> tuple[EventType, ...]:
        """Events left out of the draw because the boss would close them within seconds: the mine.

        The boss never waits for the mine (owner's rule): while the boss cycle
        is taking the channel (``BossCycle.wants_the_channel`` - e.g. it waits
        for a hunt to end before its "silence") a mine would be closed at its
        next look.  Only the draw: ``!SpawnEvent dungeon`` still calls it.
        Never raises.
        """
        try:
            return (EventType.DUNGEON,) if self.bot.boss_cycle.wants_the_channel() else ()
        except Exception:  # noqa: BLE001 - the draw goes on without this rule
            log.exception("Could not ask the boss cycle whether it is taking the channel.")
            return ()

    def ritual_fits(self) -> bool:
        """True when a whole ritual can be played before the scheduled boss arrives.

        The ritual puts its own boss on the channel; that is only possible while
        no boss is there or on its way.  A ritual that ends after the "wind"
        announcement would be wasted, so it is not started that late.
        """
        from ..features import events

        cycle = self.bot.boss_cycle
        if not cycle.enabled or not cycle.can_summon():
            return False  # (!stopSpawnBoss means no bosses at all, ritual ones included)
        remaining = cycle.seconds_to_arrival()
        margin = RITUAL_MARGIN_DEBUG if self.bot.debug else RITUAL_MARGIN
        return remaining is None or remaining > events.ritual_duration(self.bot) + margin

    async def _run(self, event_type: EventType) -> None:
        from ..features import chaos, dungeon, events, merchant, modifiers, story, training, wordquiz

        bot = self.bot
        state = bot.state
        scene = bot.boss_scene()

        if event_type is EventType.DUNGEON:
            # Passive like the merchant: the channel is held only while the announcement is
            # posted; the expeditions are driven by their buttons (see features/dungeon.py).
            await dungeon.spawn_dungeon(scene, closes_at=self.closing_slot())
            return

        if event_type is EventType.MERCHANT:
            # Passive like the chest, but he sells on his own: he holds the channel only while
            # his panel is posted, then waits with the channel free (see features/merchant.py).
            await merchant.spawn_merchant(scene)
            return

        if event_type in PASSIVE:
            self._posting_panel = event_type  # (an early click waits for the panel: PANEL_WAIT)
            try:
                with state.hold_busy(f"event-spawn:{event_type.name}"):
                    await io.clear_channel(scene.channel)
                    view: ui.GameView
                    if event_type is EventType.SHRINE:
                        view = ShrineView(self)
                        panel = await modifiers.spawn_modifier_shrine(scene, view=view)
                    else:
                        view = ChestView(self)
                        panel = await events.spawn_chest(scene, view=view)
                    # Clicks are answered by the views registered in cog_load (same custom_id);
                    # discord.py would otherwise keep one view per panel for ever.
                    view.stop()
                self._panel, self._panel_type = panel, event_type
                state.open_event(event_type)
            finally:
                self._posting_panel = None
            return

        runners = {
            EventType.MEMORY: events.spawn_memory,
            EventType.INVASION: events.spawn_invasion,
            EventType.PARTY: events.spawn_party,
            EventType.HUNTING: lambda scene: events.spawn_hunting(scene, self._hunt_wanted,
                                                                  **({"force_monster": True} if self._hunt_monster
                                                                     else {})),
            EventType.HAZARD: events.spawn_hazard,
            EventType.DUEL: events.spawn_duel,
            EventType.TRAINING: training.spawn_training,
            EventType.STORY: lambda scene: story.spawn_story(scene, self._story_wanted),
        }
        # The duel, the ritual and (since 2026-12-02) the invasion keep the channel free
        # while they wait for volunteers (as the old bot did: hunts, the tower and pet
        # commands work meanwhile); they take the busy flag themselves for the fight / for
        # putting the summoned boss on the channel / for the invasion's opening and result.
        # (The companion training holds the channel from its first second; during its
        # sign-up only the stable works - see ``GameState.stable_open``.)
        # These clear the channel themselves, holding it meanwhile (nothing else may post then).
        self_clearing = {
            EventType.INVASION: events.spawn_invasion,
            EventType.CHAOS: chaos.spawn_chaos,
            EventType.SPELLING: lambda scene, **kw: wordquiz.spawn_quiz(scene, wordquiz.SPELLING, **kw),
            EventType.MEANINGS: lambda scene, **kw: wordquiz.spawn_quiz(scene, wordquiz.MEANINGS, **kw),
        }
        open_sign_up = event_type in OPEN_SIGN_UP_EVENTS
        with state.running_event(event_type, exclusive=not open_sign_up):
            if event_type in self_clearing:
                await self_clearing[event_type](scene, clear=True)
                return
            await io.clear_channel(scene.channel)
            if event_type is EventType.RITUAL:
                # (The fifth value, the special variant the boss was shown as, is read
                # tolerantly: '' - an ordinary boss - when it is not there.)
                success, rarity, is_player_boss, player_boss, *shown_as = await events.spawn_ritual(scene)
                variant = shown_as[0] if shown_as and isinstance(shown_as[0], str) else ""
            else:
                await runners[event_type](scene)
                return
        # The ritual summons a boss; hand it to the boss cycle once the event flags are free.
        if success:
            summoned = await bot.boss_cycle.summon(scene, rarity, show_image=False,
                                                   is_player_boss=is_player_boss,
                                                   player_boss=player_boss, variant=variant, origin="ritual")
            if not summoned:
                # Cannot happen in practice (spawn_ritual checked a moment ago and
                # nothing was awaited since); if it does, say that this boss is not real.
                log.warning("Ritual boss could not be summoned (boss phase %s).",
                            state.boss_phase.name)
                await io.send(scene.channel, MSG_RITUAL_BOSS_GONE)

    # -- weekly tournament --------------------------------------------------------

    async def run_tournament(self) -> None:
        """PvP tournament, Saturdays 19:00.

        Like the old bot it waits as long as needed for a free channel (a boss
        that nobody attacks, a running event); the owner is told once when the
        wait gets long.
        """
        from ..features import events

        bot = self.bot
        state = bot.state
        log.info("PvP Tournament time reached. Waiting for free state...")
        waiting_since = clock.monotonic()
        owner_told = False
        while not state.free_for_activity:
            if state.event_alive and state.event_type in CLOSED_BY_NEXT:
                state.close_event()
                await self.retire_panel()
                await self.close_mine()
                continue
            if not owner_told and clock.monotonic() - waiting_since >= 2 * 3600:
                owner_told = True
                log.warning("PvP tournament still waiting for a free channel (boss phase %s).",
                            state.boss_phase.name)
                await bot.log_to_owner("Turniej PvP czeka już 2 godziny na wolny kanał "
                                       f"(boss: {state.boss_phase.name}). Ruszy, gdy kanał się zwolni.")
            await asyncio.sleep(30)

        scene = bot.boss_scene()
        try:
            with state.running_event(EventType.PVPTOURNAMENT):
                await io.clear_channel(scene.channel)
                await events.spawn_pvp_tournament(scene)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - do not re-run a half-played tournament
            log.exception("PvP tournament failed.")
            await bot.log_to_owner(f"Turniej PvP przerwany przez błąd: `{type(exc).__name__}: {exc}`")
        log.info("Scheduled PvP Tournament finished.")

    # -- player commands; chest and shrine: the command and the button share one path

    async def _claim(self, event_type: EventType, scene: Scene, refuse: Callable[[str], Awaitable[Any]],
                     started: Callable[[], Awaitable[Any]], busy: Callable[[], Awaitable[Any]]) -> bool:
        """``scene.author`` opens the chest / prays at the shrine; True when it happened.

        ``refuse(text)`` answers a refusal, ``started()`` runs once the event is
        claimed (the command reacts to the message, a click is acknowledged).

        Owner's rule: not while a hunt / tower run plays on the channel -
        ``busy()`` says so and the chest / shrine stays for later.  (Only when
        there is something to claim: otherwise "there is no chest" is the answer.)
        """
        from ..features import events, modifiers, patrons

        state = self.bot.state
        may_claim = event_type is not EventType.SHRINE or patrons.check_if_patron(scene.author)
        if state.event_alive and state.event_type is event_type and state.activity_running and may_claim:
            # (Somebody who may never pray gets that answer below, not "try again in a moment".)
            await busy()
            return False
        if not state.try_claim_event(event_type):
            await refuse(MSG_NO_SHRINE if event_type is EventType.SHRINE else MSG_NO_CHEST)
            return False
        if event_type is EventType.SHRINE and not patrons.check_if_patron(scene.author):
            state.reopen_event(EventType.SHRINE)
            await refuse(MSG_NOT_A_BELIEVER)
            return False
        try:
            await started()
        except BaseException:
            state.reopen_event(event_type)  # nothing happened - the chest / shrine stays
            raise
        # From here on the chest / shrine is used up, whatever happens.  Owner's rule: it works
        # exactly once.  (It used to be put back when the reward raised - also after the loot
        # had been handed out, so on 2026-11-20 one chest was opened seven times.)
        failure: Exception | None = None
        try:
            if event_type is EventType.SHRINE:
                await modifiers.random_modifiers(scene, True, panel=True)  # (the end: "Wróć do Panelu gry")
            else:
                await events.open_chest(scene)
        except Exception as exc:  # noqa: BLE001 - reported below; the event is over all the same
            failure = exc
            log.exception("%s: the reward of %s failed.", event_type.name, scene.author.id)
        finally:
            state.close_event()  # (also when the task is cancelled)
        line = MSG_SHRINE_USED if event_type is EventType.SHRINE else MSG_CHEST_OPENED
        await self.retire_panel(line.format(mention=scene.author.mention))
        if failure is not None:
            await self.bot.log_to_owner(LOG_REWARD_FAILED.format(
                what="Kapliczka" if event_type is EventType.SHRINE else "Skrzynia",
                player_id=scene.author.id, error=type(failure).__name__), ping=True)
            try:
                await io.send(scene.channel, MSG_REWARD_FAILED)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("Could not tell the channel about the failed reward.")
        return True

    async def _panel_posted(self, event_type: EventType) -> None:
        """Wait (at most :data:`PANEL_WAIT`) while the panel of ``event_type`` is being posted.  Never raises."""
        deadline = asyncio.get_running_loop().time() + PANEL_WAIT
        while self._posting_panel is event_type and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(PANEL_POLL)

    async def passive_clicked(self, interaction: Any, event_type: EventType) -> None:
        """A click on "Otwórz skrzynię" / "Pomódl się"."""
        if not await ui.gate(interaction, unless_busy=False):  # "busy" is answered by _claim, as for the commands
            return
        if self._posting_panel is event_type and self._panel is None:
            # Clicked the moment the panel appeared, before Discord answered its send: wait for it.
            await ui.ack(interaction)
            await self._panel_posted(event_type)
        message = interaction.message
        if message is None or self._panel is None or message.id != self._panel.id:
            # A panel the cog no longer knows (a restart, an old message): nothing to claim there.
            await ui.reply(interaction, MSG_NO_SHRINE if event_type is EventType.SHRINE else MSG_NO_CHEST)
            await ui.retire(message)
            return
        log.info("%s button clicked by %s.", event_type.name, interaction.user.id)

        async def refuse(text: str) -> None:
            await ui.reply(interaction, text)
            await self.retire_panel()  # e.g. the boss closed the event: the button goes (no-op otherwise)

        await self._claim(event_type, ui.scene_of(interaction), refuse, lambda: ui.ack(interaction),
                          lambda: ui.reply(interaction, ui.MSG_BUSY))

    async def retire_panel(self, line: str | None = None) -> None:
        """Take the button off the chest / shrine panel once that event is over.  Never raises.

        ``line`` (who opened / prayed) is added to the panel.  Nothing happens
        while the event is still open or being claimed.
        """
        if self._panel is None or self.bot.state.event_type is self._panel_type:
            return
        panel, self._panel, self._panel_type = self._panel, None, None
        changes: dict[str, Any] = {}
        embeds = getattr(panel, "embeds", None) or []
        if line is not None and embeds:
            embed = embeds[0].copy()
            embed.description = f"{embed.description or ''}\n\n{line}"
            changes["embed"] = embed
        await ui.retire(panel, **changes)

    @commands.command(name="modlitwa", brief="Supporters can pray at the shrine.")
    @guards.boss_channel_only()
    async def pray(self, ctx: commands.Context) -> None:
        await self._claim(EventType.SHRINE, Scene.from_ctx(ctx), lambda text: io.send(ctx.channel, text),
                          lambda: io.safe_react(ctx.message, PRAYGE), lambda: guards.notify_busy(ctx))

    @commands.command(name="skrzynia", brief="Everyone can open a chest.")
    @guards.boss_channel_only()
    async def open_chest(self, ctx: commands.Context) -> None:
        await self._claim(EventType.CHEST, Scene.from_ctx(ctx), lambda text: io.send(ctx.channel, text),
                          lambda: asyncio.sleep(0), lambda: guards.notify_busy(ctx))

    @commands.command(name="zabojca", aliases=["asasyn", "zabójca"], brief="Assinate the ranking player.")
    @commands.cooldown(1, 60 * 60 * 23, commands.BucketType.user)
    async def assassinate(self, ctx: commands.Context) -> None:
        from ..features import events

        if ctx.channel.id != self.bot.ids.boss_channel:
            ctx.command.reset_cooldown(ctx)
            return
        # The 23 h cooldown is only spent on an order that was really placed.
        placed = False
        try:
            placed = bool(await events.assasinate(Scene.from_ctx(ctx)))
        finally:
            if not placed:
                ctx.command.reset_cooldown(ctx)

    # -- admin --------------------------------------------------------------------

    @commands.command(name="SpawnParty", brief="Spawn a party.")
    @guards.owner_or_admin()
    async def spawn_party(self, ctx: commands.Context) -> None:
        await self._forced(ctx, EventType.PARTY)

    @commands.command(name="SpawnMemory", brief="Spawn a memory game.")
    @guards.owner_or_admin()
    async def spawn_memory(self, ctx: commands.Context) -> None:
        await self._forced(ctx, EventType.MEMORY)

    @commands.command(name="SpawnShrine", brief="Spawn a shrine.")
    @guards.owner_or_admin()
    async def spawn_shrine(self, ctx: commands.Context) -> None:
        await self._forced(ctx, EventType.SHRINE)

    @commands.command(name="SpawnReaper", brief="Bring the Żniwiarz to a player (as after a sacrifice).")
    @guards.owner_or_admin()
    async def spawn_reaper(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        """``!SpawnReaper [@gracz]``: the Żniwiarz comes for ``member`` (default: the author) on the boss channel.

        The same path as a hit after a sacrifice (``features/reaper.py``; the
        class of the pet is "" - an ordinary one): he waits for a free
        channel, shows himself, and the player may fight him.  For trying it
        out live; not in ``!pomoc`` (administrators only).
        """
        from ..features import reaper

        player = member or ctx.author
        started = reaper.start(self.bot.boss_scene().with_author(player), player, "", forced=True)
        config, _problem = reaper.load_config()
        text = (reaper.MSG_SPAWN_COMING.format(player_id=player.id, minutes=round(config.max_wait_seconds / 60))
                if started else reaper.MSG_SPAWN_ALREADY)
        log.info("!SpawnReaper by %s for %s: %s.", ctx.author, player, "on his way" if started else "one is there")
        await io.send(ctx.channel, text, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="SpawnEvent", brief="Spawn any event by name.")
    @guards.owner_or_admin()
    async def spawn_event(self, ctx: commands.Context, name: str, which: str | None = None) -> None:
        """``!SpawnEvent <name>``; ``!SpawnEvent story <id>`` calls that story (without an id: one is drawn),
        ``!SpawnEvent hunting <id>`` that place (``las``: the Mroczny las; without an id: one is drawn),
        ``!SpawnEvent hunting <id>!`` that place with its special monster."""
        try:
            event_type = EventType[name.upper()]
        except KeyError:
            names = ", ".join(e.name for e in EVENT_ORDER)
            await io.send(ctx.channel, f"Nieznany event. Dostępne: {names}")
            return
        if event_type not in EVENT_ORDER:
            await io.send(ctx.channel, "Tego eventu nie da się wywołać ręcznie.")
            return
        await self._forced(ctx, event_type, which)

    async def _forced(self, ctx: commands.Context, event_type: EventType, which: str | None = None) -> None:
        if event_type is EventType.TRAINING and event_type in self.not_drawable():
            await io.send(ctx.channel, MSG_TRAINING_NO_PICTURE)
            return
        if event_type in (EventType.SPELLING, EventType.MEANINGS) and event_type in self.not_drawable():
            await io.send(ctx.channel, MSG_QUIZ_NO_QUESTIONS)
            return
        if event_type is EventType.STORY:
            from ..features import story

            stories, broken = story.load_all()
            await story.report_broken(self.bot, broken)
            if not stories:
                await io.send(ctx.channel, MSG_NO_STORY)
                return
            if which and story.choose(stories, which) is None:
                await io.send(ctx.channel, MSG_UNKNOWN_STORY.format(
                    wanted=which, names=", ".join(f"`{known.id}`" for known in stories)))
                return
        monster = False
        if event_type is EventType.HUNTING and which:
            from ..features import expeditions

            if which.endswith("!"):
                which, monster = which[:-1], True
            places, problems = expeditions.places()
            if not which:  # ("!" alone: a forced monster must name its place - review 2026-12-03)
                await io.send(ctx.channel, MSG_UNKNOWN_PLACE.format(
                    wanted="!", names=", ".join(f"`{place.id}`" for place in places)))
                return
            await expeditions.report_broken(self.bot, problems)
            place = expeditions.choose(places, which)
            if place is None:
                await io.send(ctx.channel, MSG_UNKNOWN_PLACE.format(
                    wanted=which, names=", ".join(f"`{place.id}`" for place in places)))
                return
            if monster and place.active_monster is None:
                await io.send(ctx.channel, MSG_NO_MONSTER.format(wanted=place.id))
                return
        self._story_wanted = which if event_type is EventType.STORY else None
        self._hunt_wanted = which if event_type is EventType.HUNTING else None
        self._hunt_monster = monster
        try:
            ran = await self.run_one_event(forced=event_type)
        finally:
            self._story_wanted = None
            self._hunt_wanted = None
            self._hunt_monster = False
        if ran is None:
            await io.send(ctx.channel, "Nie mogę teraz uruchomić eventu (boss albo inna aktywność w toku, "
                                       "albo event zakończył się błędem - sprawdź logi).")


async def setup(bot) -> None:
    await bot.add_cog(EventsCog(bot))
