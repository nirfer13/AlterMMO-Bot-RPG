"""A decided fight frees the channel at once; a click under a drop waits for a free channel.

Owner's report of 2026-12-02: "czasami jak zrobisz przyciski, na przykład pokaż towarzysza po dropie, to te
przyciski nie działają od razu, tylko dopiero po jakimś czasie i ktoś wtedy zaczyna wpisywać komendę".  The
log of that day: a drop at 16:48:01 after a word quiz, "Pokaż towarzysza" clicked at :06 and :13 - nothing -
and at :17 the card was shown.  ``challenge.FIGHT_LINGER`` (15 s after the last round) kept the channel "in a
fight": the clicks and the typed commands of those seconds were swallowed silently.

Every test here uses the production linger (the other tests run with 0: tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import random

import pytest

from altermmo.core import challenge, ui
from altermmo.features import boss, chaos, daily, hub, shortcuts, wordquiz

from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here
from test_shortcuts import EGG, drop_embed, pet_key, table


@pytest.fixture(autouse=True)
def linger(monkeypatch):
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 15.0)                    # the production value


@pytest.fixture
def quick_wait(monkeypatch):
    monkeypatch.setattr(shortcuts, "FREE_POLL", 0.005)


# -- challenge.fight_over --------------------------------------------------------------------------

async def test_a_decided_fight_frees_the_channel_at_once(game):
    challenge._mark_fight(game.channel)
    assert challenge.fight_on(game.channel)                                  # the linger: 15 s
    challenge.fight_over(game.channel)
    assert not challenge.fight_on(game.channel)
    challenge.fight_over(game.channel)                                       # twice: nothing more
    challenge.fight_over(None)                                               # never raises
    challenge.fight_over(object())


async def test_a_round_still_running_keeps_the_fight_on(game):
    with challenge.round_running(game.channel):
        challenge.fight_over(game.channel)                                   # (another contest's round)
        assert challenge.fight_on(game.channel)
    assert challenge.fight_on(game.channel)                                  # its own linger, as before
    challenge.fight_over(game.channel)
    assert not challenge.fight_on(game.channel)


async def test_another_channel_keeps_its_fight(game):
    challenge._mark_fight(game.channel)
    challenge._mark_fight(game.notice_channel)
    challenge.fight_over(game.notice_channel)
    assert challenge.fight_on(game.channel) and not challenge.fight_on(game.notice_channel)


# -- the fights: the drop comes after the end --------------------------------------------------------

def spy_drops(monkeypatch, module):
    """Record ``challenge.fight_on`` at each drop of ``module`` (its ``rand_loot``)."""
    seen: list[bool] = []

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        seen.append(challenge.fight_on(scene.channel))
        return ""

    monkeypatch.setattr(module, "rand_loot", rand_loot)
    return seen


async def test_a_won_hunt_frees_the_channel_before_the_drop(game_db, monkeypatch):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    seen = spy_drops(monkeypatch, daily)
    game_db.auto_answer(hunter)
    assert await daily.hunt_mobs(game_db.scene(hunter), 1, False, None) is True
    assert seen == [False]                                                   # was: True (15 s more)
    assert not challenge.fight_on(game_db.channel)


async def test_a_lost_hunt_frees_the_channel_before_its_last_message(game_db, monkeypatch):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    seen: list[bool] = []
    real = daily.say_lost

    async def say_lost(scene, text, **kwargs):
        seen.append(challenge.fight_on(scene.channel))
        return await real(scene, text, **kwargs)

    monkeypatch.setattr(daily, "say_lost", say_lost)
    game_db.auto_answer(hunter, wrong_on_round=1)
    assert await daily.hunt_mobs(game_db.scene(hunter), 1, False, None) is False
    assert seen == [False]


async def test_a_won_boss_fight_frees_the_channel_before_the_drop(game_db, monkeypatch):
    hunter = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    seen = spy_drops(monkeypatch, boss)
    game_db.auto_answer(hunter)
    result = await boss.single_fight(game_db.scene(hunter), hunter, 0, False, None)
    assert result.won and seen and not any(seen)


async def test_a_word_quiz_frees_the_channel_before_its_drop(game, monkeypatch):
    seen: list[bool] = []

    async def ask(scene, kind, question, player, *, last=False):
        with challenge.round_running(scene.channel):
            pass                                                             # the question was asked
        return wordquiz.Answer("hit", 1.0, "a")

    async def finish(scene, player, answer):
        seen.append(challenge.fight_on(scene.channel))

    monkeypatch.setattr(wordquiz, "ask", ask)
    monkeypatch.setattr(wordquiz, "_finish", finish)
    monkeypatch.setattr(wordquiz, "draw", lambda kind, count, exclude=frozenset(): [
        wordquiz.Question("a", ("b",), "słowo")])
    player = game.add_member("Ala")
    await wordquiz.play(game.scene(player), wordquiz.MEANINGS, player)
    assert seen == [False]


async def test_the_raid_frees_the_channel_before_its_drops(game, monkeypatch):
    seen: list[bool] = []

    async def run(self):
        with challenge.round_running(self.scene.channel):
            pass

    async def finish(scene, defenders, *, signed_up):
        seen.append(challenge.fight_on(scene.channel))

    monkeypatch.setattr(chaos._Fight, "run", run)
    monkeypatch.setattr(chaos, "_finish", finish)
    users = [game.add_member("Ala"), game.add_member("Ola")]
    await chaos.play(game.scene(users[0]), users)
    assert seen == [False]


# -- "Pokaż towarzysza" clicked while the fight is closing --------------------------------------------

async def drop_for(game, monkeypatch):
    table(monkeypatch, daily, EGG)
    ala = game.add_member("Ala")
    await daily.rand_loot(game.scene(ala), 1, ala, 0)
    return ala, drop_embed(game)


async def test_a_click_in_the_fights_last_seconds_is_shown_once_it_is_over(game_db, monkeypatch, quick_wait):
    game = game_db
    ala, message = await drop_for(game, monkeypatch)
    challenge._mark_fight(game.channel)                                      # the fight is still closing
    before = len(game.channel.sent)
    click = asyncio.ensure_future(game.click(message, ala, pet_key(ala)))
    for _ in range(20):
        await asyncio.sleep(0.005)
    assert not click.done() and game.channel.sent[before:] == []             # waits; nothing posted yet
    challenge.fight_over(game.channel)
    interaction = await asyncio.wait_for(click, 5)
    assert interaction.response.deferred                                     # no "interaction failed"
    (shown,) = game.channel.sent[before:]
    assert f"Oto Twój towarzysz, <@{ala.id}>" in shown.text


async def test_a_click_while_the_hunt_hands_out_the_drops_is_shown_after_it(game_db, monkeypatch, quick_wait):
    game = game_db
    ala, message = await drop_for(game, monkeypatch)
    before = len(game.channel.sent)
    with game.bot.state.hold_busy("hunt"):                                   # the other hunters' drops
        click = asyncio.ensure_future(game.click(message, ala, pet_key(ala)))
        for _ in range(20):
            await asyncio.sleep(0.005)
        assert not click.done() and game.channel.sent[before:] == []
    await asyncio.wait_for(click, 5)
    (shown,) = game.channel.sent[before:]
    assert f"Oto Twój towarzysz, <@{ala.id}>" in shown.text


async def test_a_channel_still_taken_after_the_wait_gets_the_usual_answer(game_db, monkeypatch, quick_wait):
    game = game_db
    monkeypatch.setattr(shortcuts, "FREE_WAIT", 0.05)
    ala, message = await drop_for(game, monkeypatch)
    before = len(game.channel.sent)
    with game.bot.state.hold_busy("event:TEST"):                             # a long event began meanwhile
        interaction = await game.click(message, ala, pet_key(ala))
    assert interaction.response.deferred
    assert not any(m.embeds for m in game.channel.sent[before:])             # nothing shown into it
    assert all(ui.MSG_BUSY in m.text for m in game.channel.sent[before:])    # at most the busy notice


async def test_a_free_channel_shows_at_once(game_db, monkeypatch):
    game = game_db
    ala, message = await drop_for(game, monkeypatch)
    calls = []
    real = asyncio.sleep

    async def sleep(delay, *args, **kwargs):
        calls.append(delay)
        return await real(delay, *args, **kwargs)

    monkeypatch.setattr(shortcuts.asyncio, "sleep", sleep)
    before = len(game.channel.sent)
    await game.click(message, ala, pet_key(ala))
    assert shortcuts.FREE_POLL not in calls                                  # no waiting at all
    assert any(m.embeds for m in game.channel.sent[before:])


async def test_the_key_never_waits(game, monkeypatch):
    """"Użyj klucza" starts a tower run: it is refused as before, never started some seconds later."""
    started = []

    async def tower_clicked(interaction, *, use_key=False):
        started.append(challenge.fight_on(interaction.channel))
        return False

    monkeypatch.setattr(hub, "tower_clicked", tower_clicked)
    ala = game.add_member("Ala")
    message = await game.channel.send("Drzwi ani drgną.", view=shortcuts.key_view(ala))
    challenge._mark_fight(game.channel)
    await asyncio.wait_for(game.click(message, ala, shortcuts.KEY_ID.format(player_id=ala.id)), 1)
    assert started == [True]


def test_the_wait_covers_a_big_events_drops_and_stays_short():
    assert 20 <= shortcuts.FREE_WAIT <= 30 and 0 < shortcuts.FREE_POLL < 1


async def test_clicking_again_while_waiting_shows_the_pet_once(game_db, monkeypatch, quick_wait):
    """Review 2026-12-02: three clicks while the channel was taken posted three identical cards."""
    game = game_db
    ala, message = await drop_for(game, monkeypatch)
    before = len(game.channel.sent)
    with game.bot.state.hold_busy("hunt"):
        first = asyncio.ensure_future(game.click(message, ala, pet_key(ala)))
        await asyncio.sleep(0.02)
        second = await asyncio.wait_for(game.click(message, ala, pet_key(ala)), 1)   # answered at once
        third = await asyncio.wait_for(game.click(message, ala, pet_key(ala)), 1)
        assert second.response.deferred and third.response.deferred and not first.done()
    await asyncio.wait_for(first, 5)
    shown = [m for m in game.channel.sent[before:] if f"Oto Twój towarzysz, <@{ala.id}>" in m.text]
    assert len(shown) == 1
    assert shortcuts._answering == set()
    await game.click(message, ala, pet_key(ala))                             # later on: shown again, as always
    assert len([m for m in game.channel.sent[before:] if f"Oto Twój towarzysz, <@{ala.id}>" in m.text]) == 2


# -- a series of fights: nothing between them, free at its end ----------------------------------------

async def test_a_series_keeps_the_channel_between_its_fights_and_frees_it_at_the_end(game):
    with challenge.series(game.channel):
        challenge._mark_fight(game.channel)                                  # floor 1 ...
        challenge.fight_over(game.channel)                                   # ... cleared
        assert challenge.fight_on(game.channel)                              # the linger bridges to floor 2
    assert not challenge.fight_on(game.channel)                              # the run is over
    with pytest.raises(RuntimeError):
        with challenge.series(game.channel):
            challenge._mark_fight(game.channel)
            raise RuntimeError("test: broken run")
    assert not challenge.fight_on(game.channel) and challenge._series_running == {}


async def test_the_tower_keeps_the_channel_between_floors(game_db, monkeypatch):
    from altermmo.features import tower

    hunter = game_db.add_member("Ala")
    between: list[bool] = []

    async def tower_fight(scene, level, player, *, progress=None):
        if level > 1:
            between.append(challenge.fight_on(scene.channel))                # what the gap looked like
        challenge._mark_fight(scene.channel)
        challenge.fight_over(scene.channel)                                  # (as the real floor does)
        return level < 3

    async def tower_image(scene, level):
        return None

    monkeypatch.setattr(tower, "tower_fight", tower_fight)
    monkeypatch.setattr(tower, "tower_image", tower_image)
    assert await tower._explore_tower(game_db.scene(hunter)) == 2
    assert between == [True, True]                                           # nothing posted between floors
    assert not challenge.fight_on(game_db.channel)                           # free once the run is over


# -- a chest / a boss clicked the moment it appears ---------------------------------------------------

@pytest.mark.parametrize("typed", [False, True], ids=["clicked", "typed !skrzynia"])
async def test_a_chest_claimed_while_its_panel_is_being_posted(game, monkeypatch, typed):
    """Review 2026-12-02: the click came before Discord answered the panel's send - "Czy ta skrzynia jest
    tutaj z nami w pokoju?", the button taken off, the chest opening a moment later out of reach."""
    from altermmo.cogs import events as events_cog
    from altermmo.core.state import EventType
    from altermmo.features import events

    cog = events_cog.EventsCog(game.bot)
    cog.register_views()
    opened = []

    async def open_chest(scene):
        opened.append(scene.author.id)

    monkeypatch.setattr(events, "open_chest", open_chest)
    monkeypatch.setattr(events_cog, "PANEL_POLL", 0.005, raising=False)
    ala = game.add_member("Ala")
    real = events.spawn_chest
    early = []

    async def spawn_chest(scene, view):
        panel = await real(scene, view=view)                                 # the players see it ...
        if typed:
            early.append(asyncio.ensure_future(cog.open_chest.callback(cog, ctx_of(game, ala, "!skrzynia"))))
        else:
            early.append(asyncio.ensure_future(game.click(panel, ala, events_cog.CHEST_BUTTON_ID)))
        await asyncio.sleep(0.05)                                            # ... before the send returns
        return panel

    monkeypatch.setattr(events, "spawn_chest", spawn_chest)
    assert await cog.run_one_event(forced=EventType.CHEST) is EventType.CHEST
    (answer,) = [await asyncio.wait_for(task, 5) for task in early]
    if typed:
        # A typed command does not wait (second review): it could open a chest nobody has seen yet.
        assert opened == [] and game.channel.contains(events_cog.MSG_NO_CHEST)
        assert game.bot.state.event_alive                                    # the chest waits for the players
        return
    assert answer.response.deferred and events_cog.MSG_NO_CHEST not in answer.answers
    assert opened == [ala.id]
    assert not game.channel.contains(events_cog.MSG_NO_CHEST)                # nobody was told "no chest"
    assert getattr(cog, "_posting_panel", None) is None


def ctx_of(game, member, content):
    from types import SimpleNamespace

    message = game.say(member, content)
    return SimpleNamespace(bot=game.bot, channel=game.channel, author=member, message=message)


async def test_attack_clicked_while_the_boss_is_being_posted_attacks_once_it_stands(game, monkeypatch):
    from altermmo.core.state import BossInfo, BossPhase
    from altermmo.features import boss_cycle
    from altermmo.features.fight_types import FightResult

    assert ui.register(game.bot, boss_cycle.AttackView())
    calls = []

    async def single_init(scene, rarity):
        return scene.author

    async def single_fight(scene, hunter, rarity, is_player_boss, player_boss):
        calls.append(hunter.id)
        return FightResult(won=True)

    async def reset_end(bot):
        return None

    monkeypatch.setattr(boss, "single_init", single_init)
    monkeypatch.setattr(boss, "single_fight", single_fight)
    monkeypatch.setattr(boss, "reset_end", reset_end)
    monkeypatch.setattr(boss_cycle, "SHOW_POLL", 0.005, raising=False)
    monkeypatch.setattr(random, "randint", lambda a, b: a)
    state = game.bot.state
    await state.set_boss_phase(BossPhase.PRE_SPAWN)
    ala = game.add_member("Ala")
    with state.hold_busy("boss-spawn"):
        await boss.send_boss_image(game.scene(), 0)                         # the players see "Zaatakuj"
        picture = game.channel.messages[-1]
        click = asyncio.ensure_future(game.click(picture, ala, "Zaatakuj"))
        await asyncio.sleep(0.05)
        state.boss = BossInfo(rarity=0)
    await state.set_boss_phase(BossPhase.VISIBLE)                            # (as _phase_pre_spawn does)
    interaction = await asyncio.wait_for(click, 5)
    assert interaction.response.deferred
    assert boss_cycle.MSG_NOT_ATTACKABLE.format(user_id=ala.id) not in " ".join(interaction.answers)
    assert calls == [ala.id]


async def test_attack_without_a_boss_being_posted_is_refused_at_once(game):
    from altermmo.features import boss_cycle

    ala = game.add_member("Ala")
    started = asyncio.get_running_loop().time()
    await game.bot.boss_cycle.attack(game.scene(ala))
    assert asyncio.get_running_loop().time() - started < 0.5
    assert game.channel.contains(boss_cycle.MSG_NOT_ATTACKABLE.format(user_id=ala.id))


# -- the owner's own case: the scribe's quiz, an egg, "Pokaż towarzysza" at once ------------------------

async def test_the_scribes_egg_is_shown_when_the_button_is_clicked_at_once(game_db, monkeypatch, quick_wait):
    """2026-12-02 16:48 (the owner): the right spelling, an egg in the drop, "Pokaż towarzysza" clicked at
    once - nothing until the third click 16 s later.  Now the click made the moment the drop appears is
    shown as soon as the event has let the channel go - not 15 s later."""
    from altermmo.cogs import events as events_cog
    from altermmo.core import timing
    from altermmo.core.state import EventType

    game = game_db
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.1)
    monkeypatch.setattr(wordquiz.events, "_chest_rarity", lambda rare_from: 1)
    monkeypatch.setattr(wordquiz, "draw", lambda kind, count=1, *, exclude=frozenset(): [
        wordquiz.Question("dobrze", ("źle",), context="Piszę ___.")][:count])
    table(monkeypatch, daily, EGG)
    ala = game.add_member("Ala")
    drops: list = []

    def hook(message) -> None:
        if message.view is None:
            return
        labels = [getattr(child, "label", None) for child in message.view.children]
        if wordquiz.HELP_LABEL in labels:
            game.click_later(message, ala, wordquiz.HELP_LABEL, 0.0)
        elif "dobrze" in labels and "źle" in labels:
            game.click_later(message, ala, "dobrze", 0.0)
        elif any(isinstance(child, shortcuts.PetButton) for child in message.view.children):
            drops.append(message)
            game.click_later(message, ala, pet_key(ala), 0.0)                # the moment it appears

    game.channel.send_hooks.append(hook)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(events_cog.EventsCog(game.bot)._run(EventType.SPELLING), 10)
    assert drops, "the drop had no 'Pokaż towarzysza'"
    for _ in range(400):
        if game.channel.contains(f"Oto Twój towarzysz, <@{ala.id}>"):
            break
        await asyncio.sleep(0.01)
    assert game.channel.contains(f"Oto Twój towarzysz, <@{ala.id}>")
    assert asyncio.get_running_loop().time() - started < challenge.FIGHT_LINGER  # not after the linger
    assert not challenge.fight_on(game.channel) and not game.bot.state.busy


# -- second review (2026-12-02) ---------------------------------------------------------------------

def attack_stubs(monkeypatch, calls):
    from altermmo.features.fight_types import FightResult

    async def single_init(scene, rarity):
        return scene.author

    async def single_fight(scene, hunter, rarity, is_player_boss, player_boss):
        calls.append(hunter.id)
        return FightResult(won=True)

    async def reset_end(bot):
        return None

    monkeypatch.setattr(boss, "single_init", single_init)
    monkeypatch.setattr(boss, "single_fight", single_fight)
    monkeypatch.setattr(boss, "reset_end", reset_end)


async def test_a_typed_attack_while_the_boss_is_being_posted_is_refused_at_once(game, monkeypatch):
    """A typed !zaatakuj may come before the boss is on the channel at all: it must not wait and win the boss
    before anybody saw it - it gets the old answer at once."""
    from altermmo.core.state import BossPhase
    from altermmo.features import boss_cycle

    calls = []
    attack_stubs(monkeypatch, calls)
    state = game.bot.state
    await state.set_boss_phase(BossPhase.PRE_SPAWN)
    ala = game.add_member("Ala")
    with state.hold_busy("boss-spawn"):
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(game.bot.boss_cycle.attack(game.scene(ala)), 1)
        assert asyncio.get_running_loop().time() - started < 0.5
    assert game.channel.contains(boss_cycle.MSG_NOT_ATTACKABLE.format(user_id=ala.id)) and calls == []


@pytest.mark.parametrize("owner, phase", [("event:RITUAL", "SCHEDULED"), ("dova", "VISIBLE")],
                         ids=["ritual", "dova changes the boss"])
async def test_attack_clicked_while_a_ritual_or_dova_shows_the_boss_waits(game, monkeypatch, owner, phase):
    from altermmo.core.state import BossInfo, BossPhase
    from altermmo.features import boss_cycle

    assert ui.register(game.bot, boss_cycle.AttackView())
    calls = []
    attack_stubs(monkeypatch, calls)
    monkeypatch.setattr(boss_cycle, "SHOW_POLL", 0.005, raising=False)
    monkeypatch.setattr(random, "randint", lambda a, b: a)
    state = game.bot.state
    await state.set_boss_phase(BossPhase[phase])
    state.boss = BossInfo(rarity=0)
    ala = game.add_member("Ala")
    with state.hold_busy(owner):
        await boss.send_boss_image(game.scene(), 0)
        picture = game.channel.messages[-1]
        click = asyncio.ensure_future(game.click(picture, ala, "Zaatakuj"))
        await asyncio.sleep(0.05)
        assert not click.done()
    await state.set_boss_phase(BossPhase.VISIBLE)
    interaction = await asyncio.wait_for(click, 5)
    assert interaction.response.deferred and ui.MSG_BUSY not in " ".join(interaction.answers)
    assert calls == [ala.id]


async def test_a_word_just_after_the_fight_is_still_no_feedback(game, monkeypatch):
    """The feedback log and Echa rozmów keep the old 15 s: a late one-word answer is not chatter."""
    from altermmo.features import feedback

    challenge._mark_fight(game.channel)
    challenge.fight_over(game.channel)
    assert not challenge.fight_on(game.channel)                              # buttons work at once ...
    assert challenge.answers_heard(game.channel)                             # ... a late word is a fight's
    ala = game.add_member("Ala")
    late = game.say(ala, "unik")
    assert not feedback.wanted(game.bot, late)
    assert feedback.MARK_FIGHT in feedback.line(game.say(ala, "ale lag dzisiaj"))


async def test_a_hunter_who_joins_while_the_monster_is_being_shown_hunts_along(game_db, monkeypatch):
    """Second review: the players see the monster's picture before its card is posted; a !polowanie or the
    hub's "Polowanie" in that moment got the busy notice and the join was lost."""
    from test_daily import team_answers, take_turns

    game = game_db
    monkeypatch.setattr(daily, "JOIN_TIME", 0.3)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    take_turns(monkeypatch)
    ala, ola, ela = game.add_member("Ala"), game.add_member("Ola"), game.add_member("Ela")
    team_answers(game, [ala, ola, ela])
    early = []

    def hook(message) -> None:
        if not early and (message.files or message.attachments or "http" in str(message.content)):
            early.append((daily.is_gathering(game.channel), daily.join_early(game.channel, ola),
                          daily.request_join(game.channel, ela)))

    game.channel.send_hooks.append(hook)
    with game.bot.state.hold_busy("hunt"):
        await daily.send_mob_image(game.scene(ala), 1)
        assert early == [(True, True, True)]
        assert await daily.hunt_mobs(game.scene(ala), 1, False, None) is True
    assert game.channel.contains(f"Rozpoczęliście polowanie <@{ala.id}> <@{ola.id}> <@{ela.id}> ")
    assert not daily.is_gathering(game.channel) and daily._announced == {}


async def test_a_broken_hunt_forgets_its_monster(game, monkeypatch):
    from altermmo.features.daily import _JoinPanel

    import discord

    panel = _JoinPanel(game.bot, discord.Embed(title="potwór"))
    daily._announced[game.channel.id] = (panel, 0.0)                        # long ago
    assert not daily.is_gathering(game.channel) and game.channel.id not in daily._announced
    with game.bot.state.hold_busy("hunt"):
        daily._announced[game.channel.id] = (panel, __import__("time").monotonic())
        assert daily.is_gathering(game.channel)
    assert not daily.is_gathering(game.channel)                              # the hunt let the channel go


# -- third review (2026-12-02) ----------------------------------------------------------------------

async def test_a_typed_polowanie_while_the_monster_is_shown_joins_without_the_busy_notice(game_db, monkeypatch):
    """The checks of !polowanie are ONE check in order: the join comes before the busy notice (stacked checks
    run bottom to top in the running bot - the busy notice came first and the join was lost)."""
    from altermmo.core import guards
    from altermmo.features.daily import _JoinPanel

    import discord
    from test_daily import make_ctx, run_checks

    bot = game_db.bot
    await bot.load_extension("altermmo.cogs.hunting")
    command = bot.get_command("polowanie")
    assert len(command.checks) == 1
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    panel = _JoinPanel(bot, discord.Embed(title="potwór"))
    guards._last_notice.clear()
    with bot.state.hold_busy("hunt"):
        daily._announced[game_db.channel.id] = (panel, __import__("time").monotonic())
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ola, "!polowanie"))
        assert not game_db.channel.contains(guards.BUSY_NOTICE)              # silent ...
        request = panel.requests.get_nowait()                                # ... and queued for the hunt
        assert request.member is ola
        daily._announced.clear()
        with pytest.raises(guards.SilentCheckFailure):                       # busy otherwise: the notice
            await run_checks(command, make_ctx(game_db, ala, "!polowanie"))
    assert game_db.channel.contains(guards.BUSY_NOTICE)


async def test_a_click_that_waited_for_the_boss_joins_the_lobby_like_any_other(game, monkeypatch):
    """Review 3: the click that waited saw the lobby only after the first attacker opened it - and was told
    "somebody fights this boss already" instead of being let in."""
    from altermmo.core.state import BossInfo, BossPhase
    from altermmo.features import boss_cycle

    assert ui.register(game.bot, boss_cycle.AttackView())
    monkeypatch.setattr(boss_cycle, "SHOW_POLL", 0.005, raising=False)
    monkeypatch.setattr(random, "randint", lambda a, b: a)
    cycle = game.bot.boss_cycle
    doors = []
    entered = asyncio.Event()

    async def door(interaction):
        doors.append(interaction.user.id)
        await ui.ack(interaction)

    async def attack(scene, *, interaction=None):
        cycle.lobby_door = door                                              # the first one opens the lobby
        await game.bot.state.set_boss_phase(BossPhase.ENGAGED)
        entered.set()
        if interaction is not None:
            await ui.ack(interaction)

    state = game.bot.state
    await state.set_boss_phase(BossPhase.PRE_SPAWN)
    state.boss = BossInfo(rarity=3)
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    with state.hold_busy("boss-spawn"):
        await boss.send_boss_image(game.scene(), 3)
        picture = game.channel.messages[-1]
        first = asyncio.ensure_future(game.click(picture, ala, "Zaatakuj"))
        second = asyncio.ensure_future(game.click(picture, ola, "Zaatakuj"))
        await asyncio.sleep(0.03)
        monkeypatch.setattr(cycle, "attack", attack)
    await state.set_boss_phase(BossPhase.VISIBLE)
    done = [await asyncio.wait_for(task, 5) for task in (first, second)]
    assert len(doors) == 1 and entered.is_set()                              # one attacked, the other knocked
    assert all(boss_cycle.MSG_BOSS_TAKEN not in " ".join(i.answers) for i in done)


async def test_an_old_attack_button_does_not_wait_for_the_new_boss(game, monkeypatch):
    """Review 3: a button left from an earlier picture must not wait and win the boss before anybody saw it."""
    from datetime import timedelta

    from altermmo.core import clock
    from altermmo.core.state import BossPhase
    from altermmo.features import boss_cycle

    assert ui.register(game.bot, boss_cycle.AttackView())
    calls = []
    attack_stubs(monkeypatch, calls)
    monkeypatch.setattr(random, "randint", lambda a, b: a)
    state = game.bot.state
    await state.set_boss_phase(BossPhase.PRE_SPAWN)
    await boss.send_boss_image(game.scene(), 0)
    old = game.channel.messages[-1]
    old.created_at = clock.utcnow() - timedelta(minutes=10)                  # posted long before the hold
    ala = game.add_member("Ala")
    with state.hold_busy("boss-spawn"):
        interaction = await asyncio.wait_for(game.click(old, ala, "Zaatakuj"), 1)   # answered at once
    assert boss_cycle.MSG_NOT_ATTACKABLE.format(user_id=ala.id) in " ".join(interaction.answers)
    assert calls == []


async def test_clicks_queued_for_a_monster_whose_card_failed_are_answered(game_db, monkeypatch):
    game = game_db
    answers = []

    async def answer(text):
        answers.append(text)

    real_send = game.channel.send

    async def send(content=None, **kwargs):
        if kwargs.get("embed") is not None and kwargs.get("view") is not None:
            daily.request_join(game.channel, game.add_member("Ola"), answer)   # clicked meanwhile
            raise RuntimeError("test: Discord broke")
        return await real_send(content, **kwargs)

    monkeypatch.setattr(game.channel, "send", send)
    ala = game.add_member("Ala")
    with game.bot.state.hold_busy("hunt"):
        with pytest.raises(Exception):
            await daily.send_mob_image(game.scene(ala), 1)
    for _ in range(50):
        if answers:
            break
        await asyncio.sleep(0.01)
    assert answers == [daily.MSG_JOIN_BROKEN] and daily._announced == {}


async def test_a_shortcut_typed_while_hunters_gather_joins_too(game_db):
    """Review 4: the gathering's listener hears only the full "!polowanie"; "!p" / "!pol" got the busy notice
    (and with the checks in order nothing at all).  Now they are queued; the full word is not queued twice."""
    from altermmo.core import guards

    from test_daily import make_ctx, run_checks

    bot = game_db.bot
    await bot.load_extension("altermmo.cogs.hunting")
    command = bot.get_command("polowanie")
    ala, ola, ela = game_db.add_member("Ala"), game_db.add_member("Ola"), game_db.add_member("Ela")
    queue: asyncio.Queue = asyncio.Queue()
    daily._gathering[game_db.channel.id] = daily._Gathering(queue, [ala])
    try:
        with bot.state.hold_busy("hunt"):
            for member, typed in ((ola, "!p"), (ela, "!polowanie")):
                with pytest.raises(guards.SilentCheckFailure):
                    await run_checks(command, make_ctx(game_db, member, typed))
    finally:
        del daily._gathering[game_db.channel.id]
    assert [queue.get_nowait().member for _ in range(queue.qsize())] == [ola]    # (Ela: the listener's)
    assert not game_db.channel.contains(guards.BUSY_NOTICE)
