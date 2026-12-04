"""The fight round: no lost answers, fair timing, no punishment for outages."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from altermmo.core import challenge
from altermmo.core.challenge import Outcome

from fakes import FakeMessage, requested_word


async def test_answer_in_time_is_returned(game):
    player = game.add_member("Ala")
    game.say_later(player, "UNIK", 0.05)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**",
                                 players=[player], timeout=1.0)
    assert result.outcome is Outcome.ANSWERED
    assert result.is_correct("unik", by=player)
    assert 0.0 <= result.elapsed < 1.0


async def test_answer_sent_while_prompt_is_still_being_delivered_is_not_lost(game):
    """Regression for the legacy race: the answer arrives before ``send`` returns."""
    player = game.add_member("Szybki")
    original_send = game.channel.send

    async def slow_send(*args, **kwargs):
        message = await original_send(*args, **kwargs)
        # Discord already shows the prompt; the player answers at once, but our
        # HTTP call needs another 300 ms to return.
        game.say(player, "atak")
        await asyncio.sleep(0.3)
        return message

    game.channel.send = slow_send
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **A T A K**",
                                 players=[player], timeout=0.2)
    assert result.outcome is Outcome.ANSWERED
    assert result.is_correct("atak")
    assert result.elapsed < 0.2


async def test_message_written_before_the_prompt_is_ignored(game):
    player = game.add_member("Ala")
    original_send = game.channel.send

    async def send_after_stale(*args, **kwargs):
        game.say(player, "unik")  # leftover from the previous round
        await asyncio.sleep(0.01)
        return await original_send(*args, **kwargs)

    game.channel.send = send_after_stale
    result = await challenge.ask(game.bot, game.channel, "2. Wpisz **U N I K**",
                                 players=[player], timeout=0.2)
    assert result.outcome is Outcome.TIMEOUT


async def test_timeout_when_nobody_answers(game):
    player = game.add_member("Ala")
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=0.1)
    assert result.outcome is Outcome.TIMEOUT
    assert not result.is_correct("blok")


async def test_other_people_and_other_channels_do_not_count(game):
    player = game.add_member("Ala")
    stranger = game.add_member("Obcy")
    game.say_later(stranger, "blok", 0.02)
    game.say_later(player, "blok", 0.03, channel=game.log_channel)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=0.15)
    assert result.outcome is Outcome.TIMEOUT


async def test_wrong_word_still_ends_the_round(game):
    player = game.add_member("Ala")
    game.say_later(player, "zle", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=1.0)
    assert result.outcome is Outcome.ANSWERED
    assert not result.is_correct("blok")


async def test_answer_after_the_deadline_is_too_late_even_if_delivered_in_grace(game, monkeypatch):
    monkeypatch.setattr(challenge, "MIN_GRACE", 1.0)
    player = game.add_member("Wolny")
    game.say_later(player, "blok", 0.6)  # inside the old local grace period, but too slow
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=0.1)
    assert result.outcome is Outcome.TIMEOUT


async def test_the_timeout_is_declared_at_the_limit_plus_the_tolerance(game, monkeypatch):
    """Owner, 2026-12-04: "nie zdążyłeś" came after the player's answer - the round listened a second more.

    Now the verdict comes TOLERANCE (0.25 s) after the limit, counted from the send's return: not +1 s.
    """
    from altermmo.core import fightlog

    monkeypatch.setattr(challenge, "MIN_GRACE", 1.0)       # (what the round waited on top until then: no more)
    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    started = time.monotonic()
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.3, word="blok", asked=player, turn=1)
    took = time.monotonic() - started
    assert result.outcome is Outcome.TIMEOUT
    assert 0.3 + challenge.TOLERANCE - 0.02 <= took < 0.3 + challenge.TOLERANCE + 0.3   # was: 0.3 + 1.0 at least
    [entry] = fight.rounds
    assert entry.grace == pytest.approx(challenge.TOLERANCE)       # (the journal: how long it listened past the limit)
    assert challenge.TOLERANCE == fightlog.IN_TIME_TOLERANCE        # (the journal judges "in time" by the same number)
    fightlog.lost(game.channel, timed_out=True)


async def test_an_answer_just_inside_the_tolerance_still_counts(game):
    player = game.add_member("Ala")
    game.say_later(player, "blok", 0.3 + challenge.TOLERANCE - 0.1)   # after the limit, within the tolerance
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=0.3)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("blok")


def _in_time_but_delivered_late(game, player, text, *, written: float, delivered: float) -> asyncio.Task:
    """``player`` writes ``text`` ``written`` s from now (Discord stamps it then); Discord hands it to the bot
    (and puts it into the channel's history) only ``delivered`` s from now."""

    async def types() -> None:
        await asyncio.sleep(written)
        message = FakeMessage(game.channel, player, text)        # (stamped now)
        await asyncio.sleep(delivered - written)
        game.channel.messages.append(message)
        game.bot.dispatch("message", message)

    return asyncio.ensure_future(types())


async def test_an_answer_written_in_time_that_comes_after_the_verdict_alerts_the_owner(game, monkeypatch, caplog):
    """The removed grace: the owner wants to know if it ever mattered - a WARNING and a line for him."""
    import logging

    from altermmo.core import fightlog

    told: list[str] = []
    monkeypatch.setattr(fightlog, "owner_hook", told.append)
    monkeypatch.setattr(fightlog, "LATE_WATCH", 5.0)
    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    with caplog.at_level(logging.WARNING, logger="altermmo.core.fightlog"):
        task = _in_time_but_delivered_late(game, player, "unik", written=0.05, delivered=0.6)
        result = await challenge.ask(game.bot, game.channel, "7. **Ala**: wpisz **U N I K**", players=[player],
                                     timeout=0.1, word="unik", asked=player, turn=7)
        assert result.outcome is Outcome.TIMEOUT                 # (the verdict came at 0.35 s: nothing yet)
        assert told == []
        await task
        await game.settle()
    [entry] = fight.rounds
    assert entry.late is not None and entry.late.after < 0.1 + challenge.TOLERANCE and not entry.late.in_grace
    assert fightlog.written_in_time(entry) and 0.1 < entry.late.heard_after < 0.6
    assert len(told) == 1
    assert told[0].startswith("⏱️ Odpowiedź napisana NA CZAS dotarła do bota dopiero po końcu nasłuchu rundy "
                              "(werdykt: „nie zdążyłeś”): hunt (rarity 1) | Ala (")
    assert "runda 7, słowo `unik`, wpisano `unik` (dobre słowo)" in told[0]
    # (timed from the end of the round's listening - the message says so, not "after the verdict was posted")
    assert " s po końcu nasłuchu rundy, już po werdykcie. Dawna dodatkowa sekunda nasłuchu by ją złapała." in told[0]
    assert "In-time answer after the round stopped listening" in caplog.text and "after the verdict" in caplog.text
    assert "written IN TIME, it reached the bot only after the verdict" in caplog.text
    fightlog.lost(game.channel, timed_out=True)
    game.say(player, "unik")                                     # (once per round)
    await game.settle()
    assert len(told) == 1


def _history_meanwhile(game, monkeypatch, how: str, seen: list) -> None:
    """The channel's history takes 0.4 s to read - and then misses the answer (``missed``) or fails."""

    async def slow_history(**kwargs):
        await asyncio.sleep(0.4)                                 # (the answer is delivered meanwhile...)
        seen.append("read")
        if how == "fails":
            raise RuntimeError("Discord is slow")
        for message in []:                                       # (... but the history does not have it yet)
            yield message

    monkeypatch.setattr(game.channel, "history", slow_history)


@pytest.mark.parametrize("how", ["missed", "fails"])
async def test_an_in_time_answer_delivered_while_the_history_is_read_is_taken(game, monkeypatch, how):
    """Review of 2026-12-04: the round's queue stays open through the history read - an answer written in time
    that the gateway hands over meanwhile counts (the verdict was not given yet), whatever the history says."""
    from altermmo.core import fightlog

    told: list[str] = []
    monkeypatch.setattr(fightlog, "owner_hook", told.append)
    monkeypatch.setattr(fightlog, "LATE_WATCH", 5.0)
    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    seen: list[str] = []
    _history_meanwhile(game, monkeypatch, how, seen)
    task = _in_time_but_delivered_late(game, player, "unik", written=0.05, delivered=0.5)
    result = await challenge.ask(game.bot, game.channel, "3. **Ala**: wpisz **U N I K**", players=[player],
                                 timeout=0.1, word="unik", asked=player, turn=3)
    await task
    assert seen == ["read"]
    assert result.outcome is Outcome.ANSWERED and result.is_correct("unik")
    assert result.message.content == "unik" and result.elapsed < 0.1 + challenge.TOLERANCE
    [entry] = fight.rounds
    assert entry.outcome is fightlog.Outcome.CORRECT and entry.late is None and told == []
    fightlog.won(game.channel)


async def test_should_the_round_still_miss_it_the_alert_says_it_came_before_the_verdict(game, monkeypatch):
    """(A fallback: the round takes such an answer itself.)  One the journal heard during the history read is
    told at the TIMEOUT verdict - "jeszcze przed ogłoszeniem wyniku", not "after the verdict"."""
    from altermmo.core import fightlog

    told: list[str] = []
    monkeypatch.setattr(fightlog, "owner_hook", told.append)
    monkeypatch.setattr(fightlog, "LATE_WATCH", 5.0)
    monkeypatch.setattr(challenge, "_heard_in_time", lambda *args: None)     # (the round misses it)
    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    seen: list[str] = []
    _history_meanwhile(game, monkeypatch, "missed", seen)
    task = _in_time_but_delivered_late(game, player, "unik", written=0.05, delivered=0.5)
    result = await challenge.ask(game.bot, game.channel, "3. **Ala**: wpisz **U N I K**", players=[player],
                                 timeout=0.1, word="unik", asked=player, turn=3)
    await task
    assert result.outcome is Outcome.TIMEOUT
    [entry] = fight.rounds
    assert entry.late_state is fightlog.LateState.FOUND and fightlog.written_in_time(entry)
    assert entry.late.before_verdict
    assert len(told) == 1 and "runda 3" in told[0]
    assert (" s po końcu nasłuchu rundy, jeszcze przed ogłoszeniem wyniku (runda czytała wtedy historię kanału)."
            in told[0])
    fightlog.lost(game.channel, timed_out=True)


async def test_an_answer_delivered_as_the_timer_ends_is_still_looked_at(game, monkeypatch):
    """Review of 2026-12-04: the round's timer and the answer's delivery in the same turn of the event loop -
    the queue is emptied before the round stops listening (it used to stay there unseen)."""
    monkeypatch.setattr(challenge, "fanout_baseline", lambda now=None: None)  # (no ECHO_WAIT to hide the race)
    player = game.add_member("Ala")
    written: list = []

    async def writes() -> None:
        await asyncio.sleep(0.05)
        written.append(FakeMessage(game.channel, player, "blok"))   # (stamped in time, not delivered yet)

    real_wait_for = asyncio.wait_for
    raced: list = []

    async def wait_for(awaitable, timeout):
        try:
            return await real_wait_for(awaitable, timeout)
        except asyncio.TimeoutError:
            if written and not raced:
                raced.append(True)
                game.bot.dispatch("message", written[0])            # (delivered as the timer ends...)
                for _ in range(5):
                    await asyncio.sleep(0)                         # (... queued, not in the history)
            raise

    names = {name: getattr(asyncio, name) for name in dir(asyncio) if not name.startswith("__")}
    monkeypatch.setattr(challenge, "asyncio", SimpleNamespace(**{**names, "wait_for": wait_for}))  # (the round's)
    task = asyncio.ensure_future(writes())
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=0.2)
    await task
    assert raced == [True]
    assert result.outcome is Outcome.ANSWERED and result.is_correct("blok")


async def test_a_late_answer_written_late_is_no_alert(game, monkeypatch):
    from altermmo.core import fightlog

    told: list[str] = []
    monkeypatch.setattr(fightlog, "owner_hook", told.append)
    monkeypatch.setattr(fightlog, "LATE_WATCH", 5.0)
    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    result = await challenge.ask(game.bot, game.channel, "1. **Ala**: wpisz **U N I K**", players=[player],
                                 timeout=0.1, word="unik", asked=player, turn=1)
    assert result.outcome is Outcome.TIMEOUT
    game.say(player, "unik")                                     # (written now: after the limit + the tolerance)
    await game.settle()
    [entry] = fight.rounds
    assert entry.late is not None and not fightlog.written_in_time(entry) and told == []
    fightlog.lost(game.channel, timed_out=True)


async def test_a_timeout_while_the_bot_stalled_is_still_not_trusted(game):
    """The verdict comes at the nominal end - but a round whose end the bot's event loop missed (held up)
    does not punish the player: DISRUPTED, as before."""
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player], detail=1)
    asyncio.get_running_loop().call_later(0.05, time.sleep, 1.0)    # (the loop is held up past the round's end)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.1, word="blok", asked=player, turn=1)
    assert result.outcome is Outcome.DISRUPTED
    [entry] = fight.rounds
    assert entry.outcome is fightlog.Outcome.DISRUPTED and entry.stall > challenge.STALL_LIMIT
    fightlog.interrupted(game.channel, "test")


async def test_gateway_drop_during_round_is_not_the_players_fault(game):
    player = game.add_member("Ala")

    async def outage():
        await asyncio.sleep(0.05)
        game.bot.net.mark_disconnected()
        await asyncio.sleep(0.2)
        game.bot.net.mark_connected()

    task = asyncio.ensure_future(outage())
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=0.1)
    await task
    assert result.outcome is Outcome.DISRUPTED


async def test_undelivered_answer_is_recovered_from_history(game):
    """The gateway swallowed the event, but the message is on the channel."""
    player = game.add_member("Ala")
    original_send = game.channel.send

    async def send_then_silent_answer(*args, **kwargs):
        prompt = await original_send(*args, **kwargs)
        answer = FakeMessage(game.channel, player, "blok")
        answer.created_at = prompt.created_at + timedelta(seconds=0.05)
        game.channel.messages.append(answer)  # no dispatch: the bot never "hears" it
        return prompt

    game.channel.send = send_then_silent_answer
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                 players=[player], timeout=0.1)
    assert result.outcome is Outcome.ANSWERED
    assert result.is_correct("blok", by=player)


def _undelivered(channel, author, text, prompt, after: float) -> FakeMessage:
    """A message that is on the channel ``after`` s after the prompt but never reached the bot."""
    message = FakeMessage(channel, author, text)
    message.created_at = prompt.created_at + timedelta(seconds=after)
    channel.messages.append(message)
    return message


def _prompt_then(game, write) -> None:
    """Make the prompt be followed by what ``write(prompt, bot_send)`` puts on the channel."""
    bot_send = game.channel.send

    async def send(*args, **kwargs):
        prompt = await bot_send(*args, **kwargs)
        await write(prompt, bot_send)
        return prompt

    game.channel.send = send


async def test_safety_net_finds_an_answer_behind_later_messages(game):
    """A bot message and a bystander's message written after the answer do not hide it."""
    player, stranger = game.add_member("Ala"), game.add_member("Obcy")

    async def write(prompt, bot_send):
        _undelivered(game.channel, player, "blok", prompt, 0.05)
        game.say(stranger, "hej")                                    # heard, but not a fighter
        await bot_send("Ola dołącza do walki!")                       # the bot writes last

    _prompt_then(game, write)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=0.1)
    assert game.channel.messages[-1].author.bot                     # the newest message is the bot's
    assert result.outcome is Outcome.ANSWERED and result.is_correct("blok", by=player)
    assert result.elapsed == pytest.approx(0.05, abs=0.001)


async def test_safety_net_takes_the_first_undelivered_answer(game):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")

    async def write(prompt, bot_send):
        _undelivered(game.channel, ola, "zle", prompt, 0.03)
        _undelivered(game.channel, ala, "blok", prompt, 0.05)

    _prompt_then(game, write)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[ala, ola], timeout=0.1)
    assert result.answered and result.author is ola and result.text == "zle"
    assert not result.is_correct("blok")


async def test_safety_net_ignores_an_answer_written_too_late(game):
    player = game.add_member("Ala")

    async def write(prompt, bot_send):
        _undelivered(game.channel, player, "blok", prompt, 0.1 + challenge.TOLERANCE + 0.2)

    _prompt_then(game, write)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=0.1)
    assert result.outcome is Outcome.TIMEOUT and result.message is None


async def test_a_fight_is_on_while_a_round_runs_and_for_a_while_after(game, monkeypatch):
    player = game.add_member("Ala")
    assert not challenge.fight_on(game.channel) and not challenge.fight_on(None)
    task = asyncio.ensure_future(challenge.ask(game.bot, game.channel, "Wpisz **B L O K**",
                                               players=[player], timeout=2))
    while not game.channel.contains("B L O K"):
        await asyncio.sleep(0)
    assert challenge.fight_on(game.channel) and not challenge.fight_on(game.notice_channel)
    game.say(player, "blok")
    await task
    ended = time.monotonic()
    assert not challenge.fight_on(game.channel)                     # FIGHT_LINGER is 0 in the tests

    clock = [ended + 14.0]
    monkeypatch.setattr(challenge, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 15.0)
    assert challenge.fight_on(game.channel) and not challenge.fight_on(game.notice_channel)
    clock[0] = ended + 15.0
    assert not challenge.fight_on(game.channel)                     # the linger is over

    clock[0] = ended + 100.0
    await challenge.countdown(game.channel, pause=0)                # "Uwaga!!! 3..." starts a fight
    assert challenge.fight_on(game.channel) and not challenge.fight_on(game.notice_channel)
    clock[0] += 14.9
    assert challenge.fight_on(game.channel)
    clock[0] += 0.1
    assert not challenge.fight_on(game.channel)


async def test_listener_is_removed_after_the_round(game):
    player = game.add_member("Ala")
    before = len(game.bot.extra_events.get("on_message", []))
    await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=0.05)
    assert len(game.bot.extra_events.get("on_message", [])) == before


# -- counting down in one line --------------------------------------------------------

@pytest.fixture
def pauses(monkeypatch, game):
    """Record every pause of the count (seconds, and what the channel shows at that moment)."""
    seen: list[tuple[float, list[str]]] = []

    async def pause(seconds):
        seen.append((seconds, [message.content for message in game.channel.bot_messages[1:]]))

    monkeypatch.setattr(challenge, "_pause", pause)
    return seen


async def test_count_in_line_is_one_message_that_grows(game, pauses):
    message = await challenge.count_in_line(game.channel, (("... 20...", 10), ("10...", 5), ("5...", 5)))
    assert pauses == [(10, ["... 20..."]), (5, ["... 20... 10..."]), (5, ["... 20... 10... 5..."])]
    assert [m.content for m in game.channel.bot_messages[1:]] == ["... 20... 10... 5..."]
    assert message is game.channel.bot_messages[-1] and len(message.edits) == 2


async def test_count_in_line_goes_on_when_a_step_cannot_be_added(game, pauses, monkeypatch):
    recorded = challenge._pause

    async def pause(seconds):
        await recorded(seconds)
        if len(pauses) > 1:
            return
        message = game.channel.bot_messages[-1]
        real_edit, failures = message.edit, [RuntimeError("test: Discord refused the edit")]

        async def flaky_edit(**kwargs):                              # the second step will not show
            if failures:
                raise failures.pop()
            return await real_edit(**kwargs)

        monkeypatch.setattr(message, "edit", flaky_edit, raising=False)

    monkeypatch.setattr(challenge, "_pause", pause)
    message = await challenge.count_in_line(game.channel, (("Uwaga!!! 3...", 1), ("2...", 2), ("1...", 3)))
    assert [seconds for seconds, _shown in pauses] == [1, 2, 3]       # every pause all the same
    assert [shown for _seconds, shown in pauses] == [
        ["Uwaga!!! 3..."], ["Uwaga!!! 3..."], ["Uwaga!!! 3... 2... 1..."]]
    assert message.content == "Uwaga!!! 3... 2... 1..." and len(game.channel.bot_messages) == 2


async def test_count_in_line_raises_when_the_first_step_cannot_be_sent(game, pauses):
    game.channel.fail_with, game.channel.fail_sends = RuntimeError("test: cannot send"), 1
    with pytest.raises(RuntimeError):
        await challenge.count_in_line(game.channel, (("... 20...", 10), ("10...", 5)))
    assert pauses == [] and len(game.channel.bot_messages) == 1      # (only the pinned rules)


async def test_countdown_marks_the_fight_and_is_one_line(game, pauses, monkeypatch):
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 15.0)
    assert not challenge.fight_on(game.channel)
    await challenge.countdown(game.channel, pause=0.5)
    assert challenge.fight_on(game.channel)
    assert [m.content for m in game.channel.bot_messages[1:]] == ["Uwaga!!! 3... 2... 1..."]
    assert pauses == [(0.5, ["Uwaga!!! 3..."]), (0.5, ["Uwaga!!! 3... 2..."]), (0.5, ["Uwaga!!! 3... 2... 1..."])]


def test_requested_word_helper():
    assert requested_word("3. Boss szarżuje na Ciebie! Wpisz **U N I K**") == "unik"
    assert requested_word("Boss rzuca klątwę, wpisz **Z A K L Ę C I E**") == "zaklęcie"
    assert requested_word("5. **Ala**: Boss atakuje, wpisz **P A R U J**") == "paruj"
    assert requested_word("Brawo **Ala**!") is None


# -- a prompt that Discord handed on slowly (owner, 2026-11-30) -----------------------------------

def test_the_bonus_for_a_slow_send():
    assert challenge.slow_send_bonus(0.53) == 0 and challenge.slow_send_bonus(challenge.NORMAL_SEND) == 0
    assert challenge.slow_send_bonus(4.3) == pytest.approx(4.3 - challenge.NORMAL_SEND)
    assert challenge.slow_send_bonus(60) == challenge.MAX_SLOW_SEND_BONUS


async def test_a_slowly_sent_prompt_gives_the_player_more_time(game, monkeypatch):
    """Cheriso's hunt: Discord stamped "paruj" at once but answered the bot's send 4.3 s later - the word
    reached him late and he was 0.29 s over the limit.  The excess of the send now lengthens the round."""
    from altermmo.core import fightlog

    monkeypatch.setattr(challenge, "NORMAL_SEND", 0.1)
    player = game.add_member("Cheriso")
    original_send = game.channel.send

    async def slow_send(*args, **kwargs):
        message = await original_send(*args, **kwargs)     # Discord stamps the prompt now...
        await asyncio.sleep(0.5)                            # ...and answers the bot half a second later
        return message

    game.channel.send = slow_send
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    game.say_later(player, "paruj", 0.6)                    # over 0.2 s + tolerance, within the stretched limit
    result = await challenge.ask(game.bot, game.channel, "2. Wpisz **P A R U J**", players=[player],
                                 timeout=0.2, word="paruj", asked=player, turn=2)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("paruj", by=player)
    [entry] = fight.rounds
    assert 0.35 < entry.stretch <= 0.5 and entry.limit == pytest.approx(0.2 + entry.stretch)
    assert fightlog.round_record(entry)["stretch"] == pytest.approx(entry.stretch, abs=0.001)
    fightlog.won(game.channel, winner=player)


async def test_a_prompt_sent_at_the_usual_speed_keeps_its_limit(game):
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    game.say_later(player, "blok", 0.6)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.2, word="blok", asked=player, turn=1)
    assert result.outcome is Outcome.TIMEOUT
    assert fight.rounds[0].stretch == 0 and fight.rounds[0].limit == 0.2
    fightlog.lost(game.channel)

# -- when the prompt really reached the players' apps (owner, 2026-12-04) ------------------------

#: afrus's hunt 2026-12-04 13:05 (archive serial 11): the bot's clock when sending returned minus Discord's
#: stamp of the prompt, rounds 1-8 (the same offset-laden kind of value as the echo's raw fan-out) ...
AFRUS_RAW = [-0.035, -0.384, -0.486, -0.011, 1.759, -0.103, -0.389, 0.035]
#: ... and round 9 ("czaruj", limit 3 s): sending took 1.172 s, he answered 3.897 s after the prompt.
AFRUS_RAW_9, AFRUS_SEND_9, AFRUS_AFTER_9 = 0.159, 1.172, 3.897


def fill_baseline(raw: float, count: int = 10) -> None:
    """``count`` recent prompts whose raw fan-out was ``raw``."""
    now = time.monotonic()
    for index in range(count):
        challenge.note_fanout(raw, now - index)


def usual_raw() -> float:
    """The raw fan-out of a prompt whose echo comes the moment Discord stamps it (the fakes' clocks)."""
    from fakes import discord_now

    return challenge.steady_now() - discord_now().timestamp()


def echo_after(game, delay: float) -> None:
    """Discord hands every prompt the bot sends back to it over the gateway ``delay`` s after creating it."""
    original_send = game.channel.send

    async def send(*args, **kwargs):
        message = await original_send(*args, **kwargs)
        asyncio.get_running_loop().call_later(delay, game.bot.dispatch, "message", message)
        return message

    game.channel.send = send


def test_the_baseline_is_a_low_percentile_of_recent_prompts():
    assert challenge.fanout_baseline() is None                                  # nothing heard yet
    now = time.monotonic()
    for index, raw in enumerate(AFRUS_RAW):
        challenge.note_fanout(raw, now - 60 + index)
    assert challenge.fanout_baseline(now) == pytest.approx(-0.387, abs=0.001)   # the 20th percentile
    # Too old prompts do not count; too few recent ones give no baseline.
    assert challenge.fanout_baseline(now + challenge.FANOUT_WINDOW + 1) is None
    challenge._fanouts.clear()
    for raw in AFRUS_RAW[:challenge.FANOUT_MIN_SAMPLES - 1]:
        challenge.note_fanout(raw, now)
    assert challenge.fanout_baseline(now) is None
    # Only the last FANOUT_SAMPLES prompts make it.
    challenge._fanouts.clear()
    fill_baseline(5.0, challenge.FANOUT_SAMPLES)
    fill_baseline(0.0, challenge.FANOUT_SAMPLES)
    assert challenge.fanout_baseline() == 0.0


def test_afrus_round_nine_gets_the_late_fan_out_added():
    """Regression: 1.17 s to send gave him 0.17 s; most of it was after Discord had created the word."""
    now = time.monotonic()
    for index, raw in enumerate(AFRUS_RAW):
        challenge.note_fanout(raw, now - 60 + index)
    excess = challenge.fanout_excess(AFRUS_RAW_9, challenge.fanout_baseline(now))
    assert excess == pytest.approx(0.546, abs=0.001)                            # 0.55 s later than usual
    assert challenge.slow_send_bonus(AFRUS_SEND_9) == pytest.approx(0.172)      # what the old rule gave
    bonus = challenge.round_bonus(AFRUS_SEND_9, excess)
    assert bonus == pytest.approx(excess - challenge.FANOUT_TOLERANCE)          # 0.45 s: well over 0.17 s
    # (with it he would have missed by 0.20 s instead of 0.48 s past the tolerance)
    assert AFRUS_AFTER_9 - (3.0 + bonus + challenge.TOLERANCE) == pytest.approx(0.201, abs=0.001)


def test_the_round_never_gets_less_than_the_slow_send_rule():
    for send in (0.4, 1.0, 1.6, 4.3, 60.0):
        today = challenge.slow_send_bonus(send)
        for excess in (None, -3.0, 0.0, challenge.FANOUT_TOLERANCE, 0.3, 2.5, 100.0):
            assert challenge.round_bonus(send, excess) >= today
    assert challenge.round_bonus(0.5, None) == 0 and challenge.round_bonus(0.5, 0.05) == 0
    assert challenge.round_bonus(0.5, 2.1) == pytest.approx(2.0)
    assert challenge.round_bonus(0.5, 100.0) == challenge.MAX_SLOW_SEND_BONUS   # capped
    assert challenge.round_bonus(4.3, 1.0) == pytest.approx(3.3)                # the slow send gives more


def test_the_raw_fan_out_and_its_fallbacks():
    from datetime import datetime, timezone

    stamp = datetime(2026, 12, 4, 12, 5, 59, 800000, tzinfo=timezone.utc)
    echo = stamp.timestamp() + 0.9 - challenge._ANCHOR                          # heard 0.9 s later
    assert challenge.fanout_raw(stamp, echo) == pytest.approx(0.9, abs=1e-6)
    assert challenge.fanout_raw(stamp.replace(tzinfo=None), echo) == pytest.approx(0.9, abs=1e-6)
    assert challenge.fanout_raw(None, echo) is None and challenge.fanout_raw("13:05", echo) is None
    assert challenge.fanout_excess(None, 0.1) is None and challenge.fanout_excess(0.5, None) is None


def test_an_odd_message_never_breaks_the_echo_listener():
    echoes = challenge._Echoes(7)
    assert not echoes.hear(SimpleNamespace(author=None, id=1))
    assert not echoes.hear(SimpleNamespace(author=SimpleNamespace(id=7), id="not a number")) and not echoes.heard
    assert challenge._Echoes(None).hear(SimpleNamespace(author=SimpleNamespace(id=None), id=1)) is False


async def test_a_late_echo_lengthens_the_round_even_after_its_time_ran_out(game):
    """The word reached the players 0.7 s late: an answer 0.75 s after it (limit 0.3 s) counts."""
    from altermmo.core import fightlog

    player = game.add_member("Afrus")
    fill_baseline(usual_raw())
    echo_after(game, 0.7)                    # (after the round's own time + tolerance: it listens on for the echo)
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    game.say_later(player, "czaruj", 0.75)   # (the round then lasts 0.3 + 0.6 + tolerance - not ECHO_WAIT more)
    result = await challenge.ask(game.bot, game.channel, "9. Wpisz **C Z A R U J**", players=[player],
                                 timeout=0.3, word="czaruj", asked=player, turn=9)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("czaruj", by=player)
    assert result.elapsed > 0.3 + challenge.TOLERANCE                          # late by the old rule
    [entry] = fight.rounds
    assert 0.6 <= entry.fanout_excess < 0.9 and entry.echo_at is not None and entry.echo_loop < 0.1
    assert entry.fanout_extra == pytest.approx(entry.fanout_excess - challenge.FANOUT_TOLERANCE)
    assert entry.stretch == entry.fanout_extra and entry.limit == pytest.approx(0.3 + entry.stretch)
    record = fightlog.round_record(entry)
    assert record["fanout_excess"] == pytest.approx(entry.fanout_excess, abs=0.001)
    assert record["fanout_extra"] == pytest.approx(entry.fanout_extra, abs=0.001)
    assert record["echo_at"] and record["fanout"] is not None and record["fanout_base"] is not None
    assert fightlog.ARCHIVE_VERSION == 3
    fightlog.won(game.channel, winner=player)


async def test_an_echo_within_the_round_lengthens_it_and_says_so(game, caplog):
    import logging

    player = game.add_member("Ala")
    fill_baseline(usual_raw())
    echo_after(game, 0.6)
    game.say_later(player, "blok", 1.45)                 # over 1.0 s + tolerance, within 1.0 + 0.5
    with caplog.at_level(logging.INFO, logger="altermmo.core.challenge"):
        result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=[player], timeout=1.0)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("blok")
    assert "Late fan-out: Discord handed the prompt on 0." in caplog.text
    assert len(challenge._fanouts) == 11                 # (this prompt joined the baseline)


async def test_an_echo_on_time_keeps_the_slow_send_bonus(game, monkeypatch):
    """Never less than today: sending was slow, the fan-out was not - the slow-send bonus stays."""
    from altermmo.core import fightlog

    monkeypatch.setattr(challenge, "NORMAL_SEND", 0.1)
    player = game.add_member("Cheriso")
    fill_baseline(usual_raw())
    original_send = game.channel.send

    async def slow_send(*args, **kwargs):
        message = await original_send(*args, **kwargs)
        game.bot.dispatch("message", message)          # handed on at once...
        await asyncio.sleep(0.5)                        # ...but Discord answered the bot half a second later
        return message

    game.channel.send = slow_send
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    game.say_later(player, "paruj", 0.6)
    result = await challenge.ask(game.bot, game.channel, "2. Wpisz **P A R U J**", players=[player],
                                 timeout=0.2, word="paruj", asked=player, turn=2)
    assert result.outcome is Outcome.ANSWERED
    [entry] = fight.rounds
    assert entry.fanout_excess is not None and abs(entry.fanout_excess) < 0.1
    assert entry.fanout_extra == 0 and 0.35 < entry.stretch <= 0.5
    fightlog.won(game.channel, winner=player)


async def test_without_a_baseline_the_echo_is_only_noted(game):
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    echo_after(game, 0.0)
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    game.say_later(player, "blok", 0.6)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.2, word="blok", asked=player, turn=1)
    assert result.outcome is Outcome.TIMEOUT                       # judged as before
    [entry] = fight.rounds
    assert entry.echo_at is not None and entry.fanout is not None and entry.fanout_base is None
    assert entry.fanout_excess is None and entry.stretch == 0 and entry.limit == 0.2
    assert len(challenge._fanouts) == 1                             # (it starts the baseline)
    fightlog.lost(game.channel)


async def test_an_echo_that_never_comes_falls_back_to_the_slow_send_rule(game, monkeypatch):
    from altermmo.core import fightlog

    monkeypatch.setattr(challenge, "ECHO_WAIT", 0.2)
    player = game.add_member("Ala")
    fill_baseline(usual_raw())                                      # (echoes did come before)
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    started = time.monotonic()
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.1, word="blok", asked=player, turn=1)
    assert result.outcome is Outcome.TIMEOUT
    assert time.monotonic() - started >= 0.3                        # it listened ECHO_WAIT longer for the echo
    [entry] = fight.rounds
    assert entry.echo_at is None and entry.fanout_excess is None and entry.stretch == 0 and entry.limit == 0.1
    fightlog.lost(game.channel)


async def test_the_bots_own_prompt_is_never_an_answer(game):
    player = game.add_member("Ala")
    fill_baseline(usual_raw())
    echo_after(game, 0.0)
    game.say_later(player, "blok", 0.1)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **B L O K**", players=None, timeout=1.0)
    assert result.outcome is Outcome.ANSWERED and result.author is player


async def test_a_round_outside_a_fight_hears_its_echo_too(game):
    """No journal (a question that is not a fight round): the late fan-out still lengthens it."""
    player = game.add_member("Ala")
    fill_baseline(usual_raw())
    echo_after(game, 0.7)
    game.say_later(player, "tak", 0.75)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **T A K**", players=[player], timeout=0.3)
    assert result.outcome is Outcome.ANSWERED


#: afrus's hunt, rounds 1-8: his answers' arrival over the gateway minus Discord's stamp - the same path
#: (and the same clocks) as the echo of a prompt; the gateway's ordinary jitter (review 2026-12-04).
AFRUS_DELIVERY = [-0.561, -0.59, -0.533, -0.542, -0.465, -0.53, -0.564, -0.531]


def test_the_gateways_ordinary_jitter_gets_no_extra_time():
    now = time.monotonic()
    for index, raw in enumerate(AFRUS_DELIVERY):
        challenge.note_fanout(raw, now - 60 + index)
    baseline = challenge.fanout_baseline(now)
    for raw in AFRUS_DELIVERY:                                   # the slowest of them included
        assert challenge.round_bonus(0.5, challenge.fanout_excess(raw, baseline)) == 0
    # afrus's round 9 by the same measure: most of his 1.17 s came after the stamp (about 0.75 s).
    assert challenge.round_bonus(1.172, challenge.fanout_excess(baseline + 0.75, baseline)) == pytest.approx(0.65)


async def test_a_late_echo_ends_the_echo_wait_at_once(game):
    """The round waited ECHO_WAIT (2 s) for its echo; it came 0.5 s after the prompt: the round lasts what
    the fan-out justifies, not the 2 s more (no pause in the fight)."""
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    fill_baseline(usual_raw())
    echo_after(game, 0.5)
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    started = time.monotonic()
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.1, word="blok", asked=player, turn=1)
    took = time.monotonic() - started
    assert result.outcome is Outcome.TIMEOUT                          # (not a "stall": no DISRUPTED)
    [entry] = fight.rounds
    assert 0.35 < entry.fanout_extra < 0.6
    assert took < 1.2                                                 # 0.1 + 0.4 + tolerance, not 2 s more
    fightlog.lost(game.channel)


async def test_a_late_echo_without_more_time_ends_the_round_when_it_comes(game):
    """The echo came late but no later than usual (a high baseline): nothing to add - the round ends then."""
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    fill_baseline(usual_raw() + 1.0)
    echo_after(game, 0.4)
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    started = time.monotonic()
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=0.1, word="blok", asked=player, turn=1)
    took = time.monotonic() - started
    assert result.outcome is Outcome.TIMEOUT
    [entry] = fight.rounds
    assert entry.fanout_excess < 0 and entry.fanout_extra == 0 and entry.limit == 0.1
    assert 0.35 < took < 1.0                                          # it waited for the echo, then no longer
    fightlog.lost(game.channel)


async def test_an_echo_heard_while_the_bot_was_busy_is_not_blamed_on_discord(game):
    """The event loop was held up 0.4 s right when the echo came in: the delay may be the bot's own - the
    fan-out is not judged (no time added for it, not in the baseline) and the round says why."""
    from altermmo.core import fightlog

    player = game.add_member("Ala")
    fill_baseline(usual_raw())
    original_send = game.channel.send

    async def send(*args, **kwargs):
        message = await original_send(*args, **kwargs)

        def busy_then_echo() -> None:
            time.sleep(0.4)                                           # (other work of the bot, synchronous)
            game.bot.dispatch("message", message)

        asyncio.get_running_loop().call_later(0.1, busy_then_echo)
        return message

    game.channel.send = send
    fight = fightlog.begin(game.channel, fightlog.KIND_HUNT, [player])
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **B L O K**", players=[player],
                                 timeout=1.0, word="blok", asked=player, turn=1)
    assert result.outcome is Outcome.TIMEOUT
    [entry] = fight.rounds
    assert entry.echo_at is not None and entry.fanout is not None and entry.fanout > usual_raw() + 0.4
    assert entry.echo_loop >= 0.3 and entry.fanout_excess is None and entry.fanout_base is None
    assert entry.stretch == 0 and entry.limit == 1.0
    assert len(challenge._fanouts) == 10                              # (it did not join the baseline)
    assert fightlog.round_record(entry)["echo_loop"] >= 0.3
    fightlog.lost(game.channel)
    assert ", prompt echo heard with the event loop 0." in fightlog.lost_line(fight)


def test_the_loop_probe_tells_how_late_the_loop_runs():
    async def scenario():
        probe = challenge._LoopProbe()
        probe.start()
        await asyncio.sleep(0.12)
        calm = probe.lateness()
        time.sleep(0.3)                                               # held up: the timer is overdue now
        held = probe.lateness()
        await asyncio.sleep(0)                                        # (the overdue timer runs and notes it)
        after = probe.lateness()
        probe.stop()
        return calm, held, after, probe.lateness()

    calm, held, after, stopped = asyncio.run(scenario())
    assert calm < challenge.LOOP_LAG_LIMIT and held >= 0.2 and after >= 0.2 and stopped == 0.0
    assert challenge._Echoes(7).hear(SimpleNamespace(author=SimpleNamespace(id=7), id=5))  # (no loop: no probe)
