"""The invasion's sign-up leaves the channel free (owner, 2026-12-02: "Przy inwazji na wioskę pozwalaj
na użycie komend jak towarzysz albo polowanie. One nie są wymagające pod kątem czasowym")."""

from __future__ import annotations

import asyncio
import random
import time

import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import challenge, io, timing
from altermmo.core.state import OPEN_SIGN_UP_EVENTS, BossPhase, EventType
from altermmo.features import branch, daily, deity, events, missions

from test_events import loot, quick  # noqa: F401 - fixtures


async def _wait_until(condition, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.005)


def _board(game):
    return next((m for m in game.channel.sent if "Inwazja na wioskę!" in m.text and m.view is not None), None)


def test_the_invasion_is_an_open_sign_up_event():
    assert EventType.INVASION in OPEN_SIGN_UP_EVENTS
    assert {EventType.DUEL, EventType.RITUAL} <= set(OPEN_SIGN_UP_EVENTS)
    # The training keeps the channel (only the stable works there); the party and the memory are typed.
    for held in (EventType.TRAINING, EventType.PARTY, EventType.MEMORY, EventType.HAZARD):
        assert held not in OPEN_SIGN_UP_EVENTS


async def test_the_channel_is_free_during_the_sign_up_and_held_for_the_result(game, loot, monkeypatch):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)
    monkeypatch.setattr(random, "randint", lambda low, high: low)       # picture 0, chance 0: repelled
    state = game.bot.state
    ala = game.add_member("Ala")
    held_at_result: list = []
    real_result = events._invasion_result

    async def result(scene, users):
        held_at_result.append(state.busy_owner)
        await real_result(scene, users)

    monkeypatch.setattr(events, "_invasion_result", result)
    cog = events_cog.EventsCog(game.bot)
    task = asyncio.ensure_future(cog._run(EventType.INVASION))
    await _wait_until(lambda: _board(game) is not None)
    # The sign-up is open: the event is alive, the channel is NOT busy - !towarzysz, !polowanie work.
    assert state.event_alive and state.event_type is EventType.INVASION
    assert not state.busy and not state.free_for_activity
    await game.click(_board(game), ala, "join")
    await task
    assert held_at_result == [events.INVASION_BUSY] and loot == [(1, ala, 10)]
    assert not state.busy and not state.event_alive and state.event_type is EventType.NONE


async def test_the_opening_clears_the_channel_while_holding_it(game, loot, quick, monkeypatch):
    state = game.bot.state
    seen: list = []
    real_clear = io.clear_channel

    async def clear_channel(channel, *args, **kwargs):
        seen.append(state.busy_owner)
        return await real_clear(channel, *args, **kwargs)

    monkeypatch.setattr(io, "clear_channel", clear_channel)
    await events_cog.EventsCog(game.bot)._run(EventType.INVASION)
    assert seen == [events.INVASION_BUSY]


async def test_the_result_waits_for_a_hunt_that_runs_when_the_sign_up_ends(game, loot, monkeypatch):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.02)
    monkeypatch.setattr(random, "randint", lambda low, high: low)
    state = game.bot.state
    ala = game.add_member("Ala")
    task = asyncio.ensure_future(events.spawn_invasion(game.scene()))
    await _wait_until(lambda: _board(game) is not None)
    await game.click(_board(game), ala, "join")
    with state.hold_busy("hunt"):                                         # a hunt started during the sign-up
        await _wait_until(lambda: events.MSG_SIGN_UP_CLOSED in _closed_text(game), 5)
        posted = len(game.channel.sent)
        await asyncio.sleep(1.5)                                          # the sign-up is over, the hunt is not
        assert loot == [] and game.channel.sent[posted:] == [] and not task.done()
    await asyncio.wait_for(task, 5)                                        # the hunt is over: the result comes
    assert loot == [(1, ala, 10)] and not state.busy


def _closed_text(game) -> str:
    board = next((m for m in game.channel.sent if "Inwazja na wioskę!" in m.text), None)
    return board.text if board is not None else ""


async def test_nothing_is_posted_into_a_typed_fight(game, loot, monkeypatch):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.02)
    monkeypatch.setattr(random, "randint", lambda low, high: high)       # chance 100: the village burns
    bot = game.bot
    ala = game.add_member("Ala")
    task = asyncio.ensure_future(events.spawn_invasion(game.scene()))
    await _wait_until(lambda: _board(game) is not None)
    fight = asyncio.ensure_future(challenge.ask(bot, game.channel, "1. **Ala**: wpisz **miecz**",
                                                players=[ala], timeout=30))
    try:
        await _wait_until(lambda: challenge.fight_on(game.channel))
        await _wait_until(lambda: events.MSG_SIGN_UP_CLOSED in _closed_text(game), 5)
        posted = len(game.channel.sent)
        await asyncio.sleep(1.5)
        assert game.channel.sent[posted:] == [] and not task.done()
    finally:
        fight.cancel()
        await asyncio.gather(fight, return_exceptions=True)
    await asyncio.wait_for(task, 5)
    assert game.channel.contains("Niestety nie udało się obronić wioski")


async def test_a_hunt_can_start_during_the_sign_up(game, loot, monkeypatch):
    """The point of it all: !polowanie works while the village waits for defenders."""
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)
    bot = game.bot
    ala = game.add_member("Ala")
    hunted: list = []

    async def daily_hunt(scene, **kwargs):
        hunted.append(bot.state.busy_owner)

    monkeypatch.setattr(daily, "daily_hunt", daily_hunt)
    monkeypatch.setattr(daily, "load_daily_from_file", lambda bot, player_id: False)
    await bot.state.set_boss_phase(BossPhase.WAITING)
    task = asyncio.ensure_future(events_cog.EventsCog(bot)._run(EventType.INVASION))
    await _wait_until(lambda: _board(game) is not None)
    assert await daily.start_hunt(game.scene(ala, "!polowanie")) is True
    assert hunted == ["hunt"]
    await task


async def test_nothing_barges_into_the_invasions_sign_up(game, monkeypatch):
    """A summoned boss, a branch, a deity would wipe the sign-up: refused as during a duel's."""
    state = game.bot.state
    with state.running_event(EventType.INVASION, exclusive=False):
        assert not state.busy
        assert game.bot.boss_cycle.activity_in_the_way()
        assert branch._refusal(game.bot, game.channel) == branch.MSG_BUSY
        assert deity._refusal(game.bot, game.channel) == deity.MSG_BUSY
        assert missions._summon_refusal(game.bot) == missions.MSG_SUMMON_BUSY


async def test_a_hunt_typed_in_the_fights_linger_does_not_jump_the_queue(game, loot, monkeypatch):
    """The busy flag is free, the last hunt's fight still lingers: the invasion takes the channel FIRST,
    so a !polowanie typed now is refused instead of making the result wait through another hunt."""
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.02)
    monkeypatch.setattr(random, "randint", lambda low, high: high)       # the village burns
    bot = game.bot
    state = bot.state
    ala = game.add_member("Ala")
    lingering = [True]
    real_fight_on = challenge.fight_on
    monkeypatch.setattr(challenge, "fight_on", lambda channel: lingering[0] or real_fight_on(channel))
    task = asyncio.ensure_future(events.spawn_invasion(game.scene()))
    # The opening takes the flag at once and waits out the linger while holding it.
    await _wait_until(lambda: state.busy_owner == events.INVASION_BUSY)
    monkeypatch.setattr(daily, "load_daily_from_file", lambda bot, player_id: False)
    refused: list = []

    async def refuse(text, **kwargs):
        refused.append(text)

    assert await daily.start_hunt(game.scene(ala, "!polowanie"), refuse=refuse) is False
    assert refused and state.busy_owner == events.INVASION_BUSY
    lingering[0] = False
    await asyncio.wait_for(task, 10)
    assert game.channel.contains("Niestety nie udało się obronić wioski")
