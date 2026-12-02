"""features/chaos.py: the bandits' raid - everybody fights at once, each with his own word (owner, 2026-12-02:
"Minimum 2 graczy. Wszystkie walki toczą się jednocześnie. Dużo czasu stosunkowo na wpisanie, ale trudnością
jest dostrzeżenie, która komenda w ogóle tyczy się nas")."""

from __future__ import annotations

import asyncio
import re
import time

import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import challenge, timing
from altermmo.core.state import OPEN_SIGN_UP_EVENTS, EventType
from altermmo.features import chaos, daily

from fakes import requested_word
from test_events import loot, quick  # noqa: F401 - fixtures


@pytest.fixture
def roomy(monkeypatch):
    """A round of the raid lasts ~0.4-0.8 s (time enough for the fakes' answers), the sign-up a moment."""
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)


def rounds(game) -> list:
    return [message for message in game.channel.sent if message.text.startswith("**Tura ")]


def word_of(text: str, name: str) -> str | None:
    """The word the round asks of ``name`` (from his line)."""
    for line in text.splitlines():
        if f"**{name}**, " in line:
            return requested_word(line)
    return None


def answers(game, member, *, how=lambda round_no, mine, text: mine):
    """``member`` answers every round: ``how(round number, his word, the prompt)`` (None: silent)."""
    counter = iter(range(1, 1000))

    def hook(message) -> None:
        if not message.text.startswith("**Tura "):
            return
        round_no = next(counter)
        mine = word_of(message.text, member.name)
        if mine is None:
            return
        answer = how(round_no, mine, message.text)
        if answer is not None:
            game.say_later(member, answer, 0.01)

    game.channel.send_hooks.append(hook)


def test_the_raid_is_an_open_sign_up_event_drawn_in_the_evenings():
    assert EventType.CHAOS in OPEN_SIGN_UP_EVENTS
    order = events_cog.EVENT_ORDER
    here, duel = order.index(EventType.CHAOS), order.index(EventType.DUEL)
    assert events_cog.PEAK_WEIGHTS[here] == events_cog.PEAK_WEIGHTS[duel] == 2
    assert events_cog.OFF_PEAK_WEIGHTS[here] == events_cog.OFF_PEAK_WEIGHTS[duel] == 0
    assert events_cog.DEBUG_WEIGHTS[here] == 0 and order[-1] is EventType.RITUAL
    assert chaos.events.EVENTS_DIR.joinpath("chaos", "0.png").is_file()


def test_a_round_has_a_line_for_every_defender_and_a_decoy_all_words_different():
    members = [type("M", (), {"id": index, "name": f"P{index}", "display_name": f"Gracz{index}"})()
               for index in range(1, 6)]
    defenders = [chaos.Defender(member) for member in members]
    defenders[4].hearts = 0                                                  # knocked out: no line
    text, expected = chaos.build_round(defenders)
    lines = text.splitlines()
    assert len(lines) == 4 + chaos.DECOYS and set(expected) == {1, 2, 3, 4}
    words = [requested_word(line) for line in lines]
    assert len(set(words)) == len(words) and set(expected.values()) < set(words)
    assert sum(any(f"**{decoy}**" in line for decoy in chaos.DECOY_NAMES) for line in lines) == chaos.DECOYS
    assert "Gracz5" not in text and "<@" not in text                         # nobody is pinged
    # The time is generous and grows with the lines, up to the cap.
    assert chaos.round_time(3) == 9.0 and chaos.round_time(40) == chaos.ROUND_CAP


def test_two_defenders_with_the_same_name_are_told_apart():
    one = type("M", (), {"id": 1, "name": "ala1", "display_name": "Ala"})()
    two = type("M", (), {"id": 2, "name": "ala2", "display_name": "Ala"})()
    assert chaos.names_of([chaos.Defender(one), chaos.Defender(two)]) == ["Ala", "Ala (ala2)"]


async def test_one_defender_is_not_enough(game, loot, roomy):
    ala = game.add_member("Ala")
    await chaos.play(game.scene(), [ala])
    assert game.channel.contains("Obrońców jest za mało (1/2)")
    assert loot == [] and rounds(game) == []


async def test_defenders_who_keep_their_hearts_get_the_better_loot(game, loot, roomy):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    await chaos.play(game.scene(), [ala, bob])
    played = rounds(game)
    assert len(played) == chaos.ROUNDS
    for message in played:
        assert "**Ala**, " in message.text and "**Bob**, " in message.text
        assert word_of(message.text, "Ala") != word_of(message.text, "Bob")
    assert loot == [(2, ala, 20), (2, bob, 20)]
    assert game.channel.contains("Wioska ocalona")


async def test_a_wrong_word_costs_a_heart_and_three_knock_a_defender_out(game, loot, roomy):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    # Bob types Ala's word in round 1, the right one in round 2, nothing in rounds 3 and 4.
    answers(game, bob, how=lambda round_no, mine, text: (word_of(text, "Ala") if round_no == 1
                                                          else mine if round_no == 2 else None))
    await chaos.play(game.scene(), [ala, bob])
    played = rounds(game)
    assert len(played) == chaos.ROUNDS
    assert all("**Bob**, " not in message.text for message in played[4:])   # knocked out after round 4
    assert game.channel.contains("☠️ Padają: **Bob**")
    assert loot == [(2, ala, 20)]


async def test_only_the_first_message_counts(game, loot, roomy):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)

    def wrong_then_right(round_no, mine, text):
        game.say_later(bob, "ojej", 0.005)
        return mine                                                          # (0.01 s: after the slip)

    answers(game, bob, how=wrong_then_right)
    await chaos.play(game.scene(), [ala, bob])
    assert loot == [(2, ala, 20)]                                            # Bob fell after three rounds
    assert game.channel.contains("☠️ Padają: **Bob**")


async def test_when_everybody_falls_the_bandits_get_away(game, loot, roomy, monkeypatch):
    # (Silent rounds wait their whole time: a loaded test machine must not look like a stalled bot.)
    monkeypatch.setattr(challenge, "STALL_LIMIT", 30.0)
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    await chaos.play(game.scene(), [ala, bob])
    assert len(rounds(game)) == chaos.HEARTS and loot == []
    assert game.channel.contains("Zbóje odjeżdżają z wozem")


async def test_a_disrupted_round_punishes_nobody_and_is_played_again(game, loot, roomy, monkeypatch):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    answers(game, ala)
    answers(game, bob)
    real = challenge.ask_many
    calls = [0]

    async def flaky(*args, **kwargs):
        calls[0] += 1
        result = await real(*args, **kwargs)
        if calls[0] == 2:
            result.outcome = challenge.Outcome.DISRUPTED
        return result

    monkeypatch.setattr(challenge, "ask_many", flaky)
    await chaos.play(game.scene(), [ala, bob])
    assert calls[0] == chaos.ROUNDS + 1 and loot == [(2, ala, 20), (2, bob, 20)]
    assert game.channel.contains("Ta tura się nie liczy")


async def test_through_the_event_loop_the_sign_up_leaves_the_channel_free(game, loot, roomy, monkeypatch):
    state = game.bot.state
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    held: list = []

    async def play(scene, users):
        held.append((state.busy_owner, [user.id for user in users]))

    monkeypatch.setattr(chaos, "play", play)
    task = asyncio.ensure_future(events_cog.EventsCog(game.bot)._run(EventType.CHAOS))
    deadline = time.monotonic() + 3
    board = None
    while board is None:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
        board = next((m for m in game.channel.sent if m.embeds and m.embeds[0].title == chaos.TITLE
                      and m.view is not None), None)
    assert state.event_alive and state.event_type is EventType.CHAOS and not state.busy
    assert any(m.files for m in game.channel.sent)                          # the owner's picture
    await game.click(board, ala, "join")
    await game.click(board, bob, "join")
    await asyncio.wait_for(task, 5)
    assert held == [(chaos.BUSY, [ala.id, bob.id])]
    assert not state.busy and not state.event_alive


# -- challenge.ask_many --------------------------------------------------------------------------

async def test_ask_many_takes_each_players_first_message_and_ends_when_all_answered(game):
    ala, bob, eve = game.add_member("Ala"), game.add_member("Bob"), game.add_member("Eve")
    game.say_later(eve, "unik", 0.01)                                        # not fighting: never heard
    game.say_later(ala, "unik", 0.02)
    game.say_later(ala, "blok", 0.03)                                        # a second message: ignored
    game.say_later(bob, "BLOK ", 0.04)
    started = time.monotonic()
    result = await challenge.ask_many(game.bot, game.channel, "prompt", players=[ala, bob], timeout=5)
    assert time.monotonic() - started < 1                                   # did not wait for the time
    assert result.outcome is challenge.Outcome.ANSWERED
    assert set(result.answers) == {ala.id, bob.id}
    assert result.is_correct(ala, "unik") and result.is_correct(bob, "blok") and not result.is_correct(eve, "unik")


async def test_ask_many_a_late_answer_is_no_answer(game, monkeypatch):
    import fakes

    ala, bob = game.add_member("Ala"), game.add_member("Bob")

    def late(message):
        if message.text == "prompt":
            fakes.advance_discord_clock(3)                                   # Discord stamps Bob 3 s later
            game.say_later(bob, "blok", 0.0)

    game.channel.send_hooks.append(late)
    try:
        result = await challenge.ask_many(game.bot, game.channel, "prompt", players=[ala, bob], timeout=0.2)
    finally:
        fakes.reset_discord_clock()
    assert result.answers == {} and not result.is_correct(bob, "blok") and result.text_of(ala) == ""



# -- review 2026-12-02 ---------------------------------------------------------------------------

def test_names_with_markdown_twice_are_told_apart():
    one = type("M", (), {"id": 1, "name": "x1", "display_name": "a_b"})()
    two = type("M", (), {"id": 2, "name": "x2", "display_name": "a_b"})()
    first, second = chaos.names_of([chaos.Defender(one), chaos.Defender(two)])
    assert first != second and "x2" in second


def test_a_full_round_fits_in_one_discord_message():
    members = [type("M", (), {"id": index, "name": f"u{index}", "display_name": "W" * 32})()
               for index in range(chaos.MAX_PLAYERS)]
    for _ in range(50):
        text, expected = chaos.build_round([chaos.Defender(member) for member in members])
        header = chaos.MSG_ROUND.format(round=6, rounds=6, seconds="16")
        assert len(f"{header}\n{text}") <= 2000 and len(expected) == chaos.MAX_PLAYERS
    assert len(chaos.WORDS) >= chaos.MAX_PLAYERS + chaos.DECOYS


async def test_the_sign_up_is_full_at_the_limit(game, loot, roomy, monkeypatch):
    held: list = []

    async def play(scene, users):
        held.append(len(users))

    monkeypatch.setattr(chaos, "play", play)
    monkeypatch.setattr(chaos.events, "_wait", lambda bot, seconds: 1.0)
    members = [game.add_member(f"P{index}") for index in range(chaos.MAX_PLAYERS + 2)]
    task = asyncio.ensure_future(chaos.spawn_chaos(game.scene()))
    deadline = time.monotonic() + 3
    board = None
    while board is None:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
        board = next((m for m in game.channel.sent if m.embeds and m.embeds[0].title == chaos.TITLE
                      and m.view is not None), None)
    for member in members:
        await game.click(board, member, "join")
    await asyncio.wait_for(task, 5)
    assert held == [chaos.MAX_PLAYERS]
    assert game.channel.contains(chaos.events.MSG_SIGN_UP_FULL)


async def test_more_users_than_the_limit_fight_as_the_first_twelve(game, loot, roomy):
    members = [game.add_member(f"P{index}") for index in range(30)]
    for member in members:
        answers(game, member)
    await chaos.play(game.scene(), members)
    first = rounds(game)[0].text
    assert first.count("Wpisz") == chaos.MAX_PLAYERS + chaos.DECOYS and "**P12**" not in first
    assert len(loot) == chaos.MAX_PLAYERS


async def test_when_the_last_drop_fails_the_closing_line_still_comes(game, roomy, monkeypatch):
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


async def test_the_history_net_reads_past_every_other_answer(game, monkeypatch):
    """Ten players answered after the one whose answer the gateway lost: it is still found."""
    players = [game.add_member(f"P{index}") for index in range(11)]
    lost = players[0]
    seen_limits = []
    real_history = game.channel.history

    def history(limit=100, **kwargs):
        seen_limits.append(limit)
        return real_history(limit=limit, **kwargs)

    monkeypatch.setattr(game.channel, "history", history)
    result = challenge.GroupRound(challenge.Outcome.ANSWERED)
    prompt = await game.channel.send("prompt")
    from fakes import FakeMessage
    answer = FakeMessage(game.channel, lost, "unik")
    game.channel.messages.append(answer)
    for player in players[1:]:
        game.channel.messages.append(FakeMessage(game.channel, player, "blok"))
    await challenge._undelivered_answers(game.channel, prompt, {lost.id}, 5.0, result, everybody=len(players))
    assert result.answers.get(lost.id) is answer and seen_limits[0] >= len(players) + 1
