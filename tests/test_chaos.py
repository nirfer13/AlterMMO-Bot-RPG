"""features/chaos.py: the bandits' raid - every defender fights his own bandits at his own pace (owner,
2026-12-02: "Wszystkie walki toczą się jednocześnie [...] trudnością jest dostrzeżenie, która komenda w ogóle
tyczy się nas", then "pierwsza wiadomość może rozdysponować słowa, a później w zależności kto pierwszy wpisze,
ten dostaje kolejne słowo i kolejne i w pewnym momencie cała walka się desynchronizuje")."""

from __future__ import annotations

import asyncio
import time

import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import challenge, timing
from altermmo.core.state import OPEN_SIGN_UP_EVENTS, EventType
from altermmo.features import chaos, daily

from fakes import FakeMessage, requested_word
from test_events import loot, quick  # noqa: F401 - fixtures


@pytest.fixture
def fast(monkeypatch):
    """A word lasts 0.5 s (+0.1 s of grace), new lines are posted at once; a loaded machine is no stall."""
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)
    monkeypatch.setattr(chaos, "TICK", 0.02)
    monkeypatch.setattr(challenge, "MIN_GRACE", 0.1)
    monkeypatch.setattr(challenge, "MAX_GRACE", 0.1)
    monkeypatch.setattr(challenge, "STALL_LIMIT", 30.0)


def word_messages(game) -> list:
    return [m for m in game.channel.sent if "Wpisz **" in m.text]


def word_of(text: str, name: str) -> str | None:
    """The word ``name``'s line of a message asks for (None: no line for him there)."""
    for line in text.splitlines():
        if f"**{name}**, " in line:
            return requested_word(line)
    return None


def lines_of(game, name: str) -> list[str]:
    return [line for m in word_messages(game) for line in m.text.splitlines() if f"**{name}**, " in line]


def answers(game, member, *, how=lambda number, mine, text: mine, delay: float = 0.01):
    """``member`` answers every line the bot gives him: ``how(his line number, his word, the message)``."""
    counter = iter(range(1, 1000))

    def hook(message) -> None:
        mine = word_of(message.text, member.name)
        if mine is None:
            return
        answer = how(next(counter), mine, message.text)
        if answer is not None:
            game.say_later(member, answer, delay)

    game.channel.send_hooks.append(hook)


def test_the_raid_is_an_open_sign_up_event_drawn_in_the_evenings():
    assert EventType.CHAOS in OPEN_SIGN_UP_EVENTS
    order = events_cog.EVENT_ORDER
    here, duel = order.index(EventType.CHAOS), order.index(EventType.DUEL)
    assert events_cog.PEAK_WEIGHTS[here] == events_cog.PEAK_WEIGHTS[duel] == 4  # (2 until 2026-12-03)
    assert events_cog.OFF_PEAK_WEIGHTS[here] == events_cog.OFF_PEAK_WEIGHTS[duel] == 0
    assert events_cog.DEBUG_WEIGHTS[here] == 0 and order[-1] is EventType.RITUAL
    assert chaos.events.EVENTS_DIR.joinpath("chaos", "0.png").is_file()
    # Every word on the channel at a time differs: twelve defenders, a villager and his last two words.
    assert len(chaos.WORDS) >= chaos.MAX_PLAYERS + 3


def test_two_defenders_with_the_same_name_are_told_apart():
    one = type("M", (), {"id": 1, "name": "ala1", "display_name": "Ala"})()
    two = type("M", (), {"id": 2, "name": "ala2", "display_name": "Ala"})()
    assert chaos.names_of([chaos.Defender(one), chaos.Defender(two)]) == ["Ala", "Ala (ala2)"]
    three = type("M", (), {"id": 3, "name": "x1", "display_name": "a_b"})()
    four = type("M", (), {"id": 4, "name": "x2", "display_name": "a_b"})()
    first, second = chaos.names_of([chaos.Defender(three), chaos.Defender(four)])
    assert first != second and "x2" in second                               # (markdown: review 2026-12-02)


def test_long_messages_are_split_without_cutting_a_line():
    lines = [(f"{index:02d} " + "x" * 150, index) for index in range(30)]
    groups = chaos.chunks(lines)
    assert [line for group in groups for line in group] == lines
    assert all(len("\n".join(text for text, _ in group)) <= chaos.MESSAGE_MAX for group in groups)
    assert len(groups) > 1


async def test_one_defender_is_not_enough(game, loot, fast):
    ala = game.add_member("Ala")
    await chaos.play(game.scene(), [ala])
    assert game.channel.contains("Obrońców jest za mało (1/2)")
    assert loot == [] and word_messages(game) == []


async def test_the_first_message_gives_everybody_a_word_and_a_villager_one(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    await chaos.play(game.scene(), [ala, bob])
    first = word_messages(game)[0]
    assert chaos.MSG_FIRST.format(seconds="10") in first.text
    words = [requested_word(line) for line in first.text.splitlines() if "Wpisz" in line]
    assert len(words) == 3 == len(set(words)) and word_of(first.text, "Ala") and word_of(first.text, "Bob")
    assert sum(any(f"**{name}**, " in line for name in chaos.DECOY_NAMES) for line in first.text.splitlines()) == 1
    assert "<@" not in first.text                                           # nobody is pinged


async def test_who_types_his_word_gets_the_next_and_wins_after_six(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    await chaos.play(game.scene(), [ala, bob])
    assert len(lines_of(game, "Ala")) == len(lines_of(game, "Bob")) == chaos.WORDS_TO_WIN
    assert game.channel.contains("🛡️ **Ala** odparł(a)") and game.channel.contains("🛡️ **Bob** odparł(a)")
    assert loot == [(2, ala, 20), (2, bob, 20)]
    assert game.channel.contains("Wioska ocalona")
    for message in word_messages(game):                                     # never a word twice at once
        words = [requested_word(line) for line in message.text.splitlines() if "Wpisz" in line]
        assert len(words) == len(set(words))
    for name in ("Ala", "Bob"):                                             # nor the same word twice in a row
        his = [requested_word(line) for line in lines_of(game, name)]
        assert all(first != second for first, second in zip(his, his[1:]))


async def test_the_quick_run_ahead_and_the_fight_drifts_apart(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala, delay=0.01)
    answers(game, bob, delay=0.15)
    await chaos.play(game.scene(), [ala, bob])
    messages = word_messages(game)
    alone = [m for m in messages if word_of(m.text, "Ala") and not word_of(m.text, "Bob")]
    assert alone                                                            # Ala's next bandit came without Bob's
    done_at = next(i for i, m in enumerate(game.channel.sent) if "🛡️ **Ala** odparł(a)" in m.text)
    bob_last = max(i for i, m in enumerate(game.channel.sent) if word_of(m.text, "Bob"))
    assert done_at < bob_last                                               # Ala had finished, Bob still fought
    assert loot == [(2, ala, 20), (2, bob, 20)]


async def test_a_wrong_word_costs_a_heart_and_brings_the_next_bandit(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala, delay=0.05)

    def villager(text):
        return next(requested_word(line) for line in text.splitlines()
                    if any(f"**{name}**, " in line for name in chaos.DECOY_NAMES))

    # Bob types the villager's word for his first bandit: a heart, then he plays on and wins.
    answers(game, bob, how=lambda number, mine, text: villager(text) if number == 1 else mine)
    await chaos.play(game.scene(), [ala, bob])
    assert game.channel.contains("💥 **Bob** obrywa ❤️❤️🤍")
    assert len(lines_of(game, "Bob")) == chaos.WORDS_TO_WIN + 1
    assert loot == [(2, ala, 20), (1, bob, 20)]


async def test_only_the_first_message_counts(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)

    def slip_then_right(number, mine, text):
        game.say_later(bob, "ojej", 0.005)                                  # (before his word: it decides)
        return mine

    answers(game, bob, how=slip_then_right)
    await chaos.play(game.scene(), [ala, bob])
    assert game.channel.contains("☠️ **Bob** pada!") and loot == [(2, ala, 20)]
    assert len(lines_of(game, "Bob")) == chaos.HEARTS


async def test_silence_costs_a_heart_per_word_and_when_everybody_falls_the_bandits_get_away(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    await chaos.play(game.scene(), [ala, bob])
    assert len(lines_of(game, "Ala")) == len(lines_of(game, "Bob")) == chaos.HEARTS
    assert game.channel.contains("☠️ **Ala** pada!") and game.channel.contains("☠️ **Bob** pada!")
    assert loot == [] and game.channel.contains("Zbóje odjeżdżają z wozem")


async def test_lag_punishes_nobody(game, loot, fast, monkeypatch):
    """The gateway was down while the words ran out: they are replaced, no heart is lost."""
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    monkeypatch.setattr(game.bot.net, "disrupted_since", lambda since: True)
    monkeypatch.setattr(chaos, "FIGHT_CAP", 40.0)                          # (2 s: nobody answers at all)
    await chaos.play(game.scene(), [ala, bob])
    assert len(lines_of(game, "Ala")) > chaos.HEARTS and not game.channel.contains("obrywa")
    assert [member for rarity, member, boost in loot] == [ala, bob]       # still standing


async def test_an_answer_the_gateway_lost_is_found_in_the_history(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)

    def undelivered(message) -> None:
        mine = word_of(message.text, "Bob")
        if mine is not None:                                                # written, never dispatched
            game.channel.messages.append(FakeMessage(game.channel, bob, mine))

    game.channel.send_hooks.append(undelivered)
    await chaos.play(game.scene(), [ala, bob])
    assert not game.channel.contains("💥 **Bob**") and loot == [(2, ala, 20), (2, bob, 20)]


async def test_more_users_than_the_limit_fight_as_the_first_twelve(game, loot, fast):
    members = [game.add_member(f"P{index}") for index in range(30)]
    for member in members:
        answers(game, member)
    await chaos.play(game.scene(), members)
    first = word_messages(game)[0]
    assert first.text.count("Wpisz") == chaos.MAX_PLAYERS + 1 and "**P12**" not in first.text
    assert len(first.text) <= 2000 and len(loot) == chaos.MAX_PLAYERS


async def test_when_the_last_drop_fails_the_closing_line_still_comes(game, fast, monkeypatch):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    calls = []

    async def rand_loot(scene, rarity, member, boost, **kwargs):
        calls.append(member)
        if member is bob:
            raise RuntimeError("database down")

    monkeypatch.setattr(daily, "rand_loot", rand_loot)
    await chaos.play(game.scene(), [ala, bob])
    assert calls == [ala, bob] and game.channel.sent[-1].text == chaos.events.MSG_EVENT_OVER


# -- the sign-up -----------------------------------------------------------------------------------

async def _board(game):
    deadline = time.monotonic() + 3
    while True:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
        board = next((m for m in game.channel.sent if m.embeds and m.embeds[0].title == chaos.TITLE
                      and m.view is not None), None)
        if board is not None:
            return board


async def test_through_the_event_loop_the_sign_up_leaves_the_channel_free(game, loot, fast, monkeypatch):
    state = game.bot.state
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    held: list = []

    async def play(scene, users):
        held.append((state.busy_owner, [user.id for user in users]))

    monkeypatch.setattr(chaos, "play", play)
    task = asyncio.ensure_future(events_cog.EventsCog(game.bot)._run(EventType.CHAOS))
    board = await _board(game)
    assert state.event_alive and state.event_type is EventType.CHAOS and not state.busy
    assert any(m.files for m in game.channel.sent)                          # the owner's picture
    await game.click(board, ala, "join")
    await game.click(board, bob, "join")
    await asyncio.wait_for(task, 5)
    assert held == [(chaos.BUSY, [ala.id, bob.id])]
    assert not state.busy and not state.event_alive


async def test_the_sign_up_is_full_at_the_limit(game, loot, fast, monkeypatch):
    held: list = []

    async def play(scene, users):
        held.append(len(users))

    monkeypatch.setattr(chaos, "play", play)
    monkeypatch.setattr(chaos.events, "_wait", lambda bot, seconds: 1.0)
    members = [game.add_member(f"P{index}") for index in range(chaos.MAX_PLAYERS + 2)]
    task = asyncio.ensure_future(chaos.spawn_chaos(game.scene()))
    board = await _board(game)
    for member in members:
        await game.click(board, member, "join")
    await asyncio.wait_for(task, 5)
    assert held == [chaos.MAX_PLAYERS]
    assert game.channel.contains(chaos.events.MSG_SIGN_UP_FULL)


# -- review 2026-12-02 (the asynchronous fight) ------------------------------------------------------

async def test_the_bots_own_slow_sends_are_no_stall(game, loot, fast, monkeypatch):
    """Silent defenders lose their hearts even when every message of the bot takes long to send."""
    monkeypatch.setattr(challenge, "STALL_LIMIT", 0.5)
    real_send = chaos.io.send

    async def slow_send(channel, content=None, **kwargs):
        await asyncio.sleep(1.2)
        return await real_send(channel, content, **kwargs)

    monkeypatch.setattr(chaos.io, "send", slow_send)
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)                                                      # her answers keep the bot sending
    await chaos.play(game.scene(), [ala, bob])
    assert game.channel.contains("☠️ **Bob** pada!") and [m for _, m, _ in loot] == [ala]
    assert len(lines_of(game, "Bob")) == chaos.HEARTS                       # no word of his was "forgiven"


async def test_a_message_that_cannot_be_sent_ends_nothing(game, loot, fast, monkeypatch):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    real_send = chaos.io.send
    calls = [0]

    async def flaky_send(channel, content=None, **kwargs):
        calls[0] += 1
        if calls[0] == 3:
            raise RuntimeError("Discord said 503")
        return await real_send(channel, content, **kwargs)

    monkeypatch.setattr(chaos.io, "send", flaky_send)
    await chaos.play(game.scene(), [ala, bob])
    assert loot == [(2, ala, 20), (2, bob, 20)] and not game.channel.contains("obrywa")


async def test_a_broken_fight_still_gives_the_loot_and_the_closing(game, loot, fast, monkeypatch):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")

    async def broken(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(chaos._Fight, "run", broken)
    await chaos.play(game.scene(), [ala, bob])
    assert game.channel.contains(chaos.MSG_FIGHT_BROKEN) and [m for _, m, _ in loot] == [ala, bob]


async def test_at_the_cap_no_new_bandit_is_shown_and_a_wrong_answer_after_a_gateway_drop_is_forgiven(
        game, loot, fast, monkeypatch):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    monkeypatch.setattr(game.bot.net, "disrupted_since", lambda since: True)
    monkeypatch.setattr(chaos, "FIGHT_CAP", 40.0)                          # (2 s)
    answers(game, ala, how=lambda number, mine, text: "ojej")               # always wrong - but after a drop
    await chaos.play(game.scene(), [ala, bob])
    assert not game.channel.contains("obrywa")
    cap = next(i for i, m in enumerate(game.channel.sent) if chaos.MSG_CAP in m.text)
    assert "Wpisz" not in game.channel.sent[cap].text
    assert not any("Wpisz" in m.text for m in game.channel.sent[cap + 1:])


# -- a late fan-out lengthens a raid word like every typed round's (owner, 2026-12-04; review) ---------------

def echoes_after(game, delay: float) -> None:
    """Discord hands every message the bot sends back to it over the gateway ``delay`` s after creating it."""
    original_send = game.channel.send

    async def send(*args, **kwargs):
        message = await original_send(*args, **kwargs)
        asyncio.get_running_loop().call_later(delay, game.bot.dispatch, "message", message)
        return message

    game.channel.send = send


def usual_baseline() -> None:
    """Ten recent prompts whose echo came the moment Discord stamped them (the fakes' clocks)."""
    from fakes import discord_now

    usual = challenge.steady_now() - discord_now().timestamp()
    now = time.monotonic()
    for index in range(10):
        challenge.note_fanout(usual, now - index)


async def test_a_late_fan_out_lengthens_the_raid_words(game, loot, fast):
    """Every word message reaches the defenders 0.7 s late; they answer 0.9 s after it - over the word's
    0.5 s + tolerance, within the time the late fan-out adds: nobody loses a heart."""
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    usual_baseline()
    echoes_after(game, 0.7)
    answers(game, ala, delay=0.9)
    answers(game, bob, delay=0.9)
    assert 0.9 > timing.timeout(chaos.WORD_TIME) + challenge.TOLERANCE    # (late by the slow-send rule alone)
    await chaos.play(game.scene(), [ala, bob])
    assert not game.channel.contains("obrywa") and not game.channel.contains("** pada!")
    assert loot == [(2, ala, 20), (2, bob, 20)]


async def test_without_the_echo_a_raid_word_keeps_the_slow_send_rule(game, loot, fast):
    """The same answers without a late fan-out (the echo comes at once): late - a heart each time."""
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    usual_baseline()
    echoes_after(game, 0.0)
    answers(game, ala, delay=0.9)
    answers(game, bob)
    await chaos.play(game.scene(), [ala, bob])
    assert game.channel.contains("☠️ **Ala** pada!") and loot == [(2, bob, 20)]


async def test_the_bots_own_messages_are_never_a_raid_answer_and_never_break_it(game, loot, fast):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    echoes_after(game, 0.0)                                               # (no baseline: noted, not judged)
    answers(game, ala)
    answers(game, bob)
    await chaos.play(game.scene(), [ala, bob])
    assert loot == [(2, ala, 20), (2, bob, 20)] and len(lines_of(game, "Ala")) == chaos.WORDS_TO_WIN
