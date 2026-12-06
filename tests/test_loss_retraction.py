"""'Jednak zdążyłeś': a timed-out loss retracted when the word was typed in time but got stuck (owner, 2026-12-06).

Owner: sometimes a player presses Enter IN TIME, but his message hangs about 2.2-2.4 s between his device and
Discord, arrives after the round's limit and he loses a fight he had won.  The archive has three such cases
among 19 timeouts (eglerio_ twice, okamishii once).  The player's app stamps the message (its nonce) when
Enter is pressed: Discord's stamp minus that one, over the same player's best in the same fight, is how long
the message hung (``fightlog.judge_stuck``).  A timeout's loss message is posted at once as before; its
consequences wait ``lossmsg.RETRACT_WINDOW`` s for such an answer, which retracts the loss: "✅ Jednak
zdążyłeś!" and the fight goes on (``lossmsg.lose``).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from datetime import timedelta

import pytest

from altermmo.core import challenge, fightlog
from altermmo.core.fightlog import End, Late, Outcome
from altermmo.features import boss, daily, deity, lossmsg, tower
from altermmo.features.traits import core as traits_core

from fakes import FakeMessage, requested_word
from test_deity import fighter, loot, panel, sentence_in  # noqa: F401 - (loot: a fixture)
from test_fight_archive import Fight as Journal
from test_fight_archive import snowflake
from test_panel_link import links, plain_loot, remember  # noqa: F401 - (plain_loot: autouse)
from test_tower import drops, skills  # noqa: F401 - (fixtures)


# -- the maths: the three real cases of the archive and what must never count ---------------------------------

#: ``(who, limit, created after the prompt, its send time, the player's send times before it in the fight)`` -
#: the three answers typed in time that got stuck, as the archive (logs/fights) has them.
STUCK = [
    ("okamishii, boss 2026-11-26 21:02, round 9", 2.82, 4.027, 2.691,
     [0.344, 0.339, 0.296, 0.259, 0.328, 0.345, 0.33, 0.33]),
    ("eglerio_, boss 2026-12-03 16:06, round 14", 2.565, 3.803, 2.536,
     [0.35, 0.295, 0.371, 0.317, 0.258, 0.273, 0.23, 0.253, 0.199, 0.457, 0.357, 0.293]),
    ("eglerio_, tower 2026-12-05 23:24, round 12", 2.023, 3.714, 2.535,
     [0.439, 0.367, 0.55, 0.455, 0.313, 0.375, 0.337, 0.333, 0.395, 0.497, 0.447]),
]


@pytest.mark.parametrize(("who", "limit", "after", "upload", "uploads"), STUCK, ids=[case[0] for case in STUCK])
def test_the_three_stuck_answers_of_the_archive_were_typed_in_time(who, limit, after, upload, uploads):
    found = fightlog.judge_stuck(upload, uploads, after, limit)
    assert found is not None, who
    assert 2.2 <= found.excess <= 2.45 and 1.45 <= found.press <= 1.6          # (Enter at ~1.5 s, ~2.3 s stuck)
    assert found.press <= limit and found.samples == len(uploads) and found.best == min(uploads)
    assert found.after == after and found.limit == limit and found.upload == upload


def test_the_other_late_answers_of_the_archive_were_not():
    # kula422, boss 2026-12-04 10:49: only 0.46 s slower than his best - he really was late.
    assert fightlog.judge_stuck(-0.2, [-0.661, -0.604, -0.622], 4.533, 4.0) is None
    # afrus, tower 2026-11-28 15:58: two earlier send times only (and 0.30 s slower).
    assert fightlog.judge_stuck(0.582, [0.278, 0.306], 2.964, 2.667) is None


def test_too_few_earlier_answers_never_count():
    _, limit, after, upload, uploads = STUCK[0]
    assert fightlog.judge_stuck(upload, uploads[:2], after, limit) is None
    assert fightlog.judge_stuck(upload, uploads[:3], after, limit) is not None  # (STUCK_MIN_SAMPLES)
    assert fightlog.judge_stuck(upload, [None, None, 0.3, 0.3], after, limit) is None  # (no send time: no sample)
    assert fightlog.judge_stuck(None, uploads, after, limit) is None              # (no nonce: no send time)


def test_an_excess_over_the_cap_is_not_believed():
    best = [0.3, 0.3, 0.3]
    assert fightlog.judge_stuck(0.3 + fightlog.STUCK_MAX_EXCESS + 0.2, best, 4.5, 2.0) is None
    assert fightlog.judge_stuck(0.3 + fightlog.STUCK_MAX_EXCESS - 0.01, best, 4.5, 2.0) is not None


def test_a_small_excess_is_ordinary_jitter():
    best = [0.3, 0.3, 0.3]
    assert fightlog.judge_stuck(0.3 + fightlog.STUCK_MIN_EXCESS - 0.05, best, 2.6, 2.0) is None
    assert fightlog.judge_stuck(0.3 + fightlog.STUCK_MIN_EXCESS + 0.05, best, 2.6, 2.0) is not None


def test_enter_pressed_after_the_limit_is_too_late():
    best = [0.3, 0.3, 0.3]
    tolerance = fightlog.IN_TIME_TOLERANCE
    # Stuck 2.0 s; pressed at limit + tolerance + 0.05 s: late, however stuck.
    assert fightlog.judge_stuck(2.3, best, 2.0 + tolerance + 0.05 + 2.0, 2.0) is None
    assert fightlog.judge_stuck(2.3, best, 2.0 + tolerance - 0.05 + 2.0, 2.0) is not None
    # Pressed "before the word existed": a nonce that cannot be true.
    assert fightlog.judge_stuck(2.3, best, 1.9, 2.0) is None


# -- the journal: the asked player's RIGHT word only --------------------------------------------------------

def answered_three(fight: Journal, *, upload: float = 0.3) -> None:
    for turn in (1, 2, 3):
        fight.answer(turn, "unik", 2.5, 1.2, upload=upload)


async def test_a_wrong_word_is_never_retracted(game):
    ala = game.add_member("Ala")
    fight = Journal(game, ala)
    answered_three(fight)
    entry = fight.timeout(4, "parada", 2.5)
    assert fightlog.may_be_stuck(fight.fight, entry)
    waiting = fightlog.late_answer(entry)
    assert waiting is not None and not waiting.done()
    await fight.late(4, "zla", 3.8, upload=2.6)                          # (stuck too - but the wrong word)
    late = waiting.result()
    assert late.text == "zla" and late.message is not None
    assert fightlog.stuck_in_time(fight.fight, entry, late) is None


async def test_the_right_word_stuck_on_its_way_is_retracted_in_the_journal(game):
    ala = game.add_member("Ala")
    fight = Journal(game, ala)
    answered_three(fight)
    entry = fight.timeout(4, "parada", 2.5)
    waiting = fightlog.late_answer(entry)
    await fight.late(4, "Parada", 3.8, upload=2.6)                       # (pressed at 3.8 - 2.3 = 1.5 s)
    found = fightlog.stuck_in_time(fight.fight, entry, waiting.result())
    assert found is not None and found.press == pytest.approx(1.5, abs=0.01) and found.samples == 3
    fightlog.retract(fight.fight, entry, found)
    assert entry.outcome is Outcome.CORRECT and entry.retracted is found and entry.typed_by_id == ala.id
    assert entry.elapsed == pytest.approx(3.8) and entry.arrival is entry.late.arrival
    record = fightlog.round_record(entry)
    assert record["outcome"] == "correct" and record["retracted"]["press"] == pytest.approx(1.5, abs=0.01)
    assert "retracted" not in fightlog.round_record(fight.fight.rounds[0])   # (only where it happened)
    assert not fightlog.may_be_stuck(fight.fight, entry)                  # (once)


async def test_without_three_earlier_send_times_nothing_is_awaited(game):
    ala = game.add_member("Ala")
    fight = Journal(game, ala)
    fight.answer(1, "unik", 2.5, 1.2)
    fight.answer(2, "unik", 2.5, 1.2, nonce=None)                         # (an app without a nonce)
    fight.answer(3, "unik", 2.5, 1.2)
    entry = fight.timeout(4, "parada", 2.5)
    assert not fightlog.may_be_stuck(fight.fight, entry)


async def test_in_a_party_only_the_asked_members_word_counts(game):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    fight = Journal(game, ala, kind=fightlog.KIND_GROUP, detail=3)
    fight.fight.fighters.append((bob.id, str(bob)))
    answered_three(fight)
    entry = fight.timeout(4, "parada", 2.5)
    waiting = fightlog.late_answer(entry)
    word = FakeMessage(game.channel, bob, "parada")                      # (Bob's word, as stuck as can be)
    word.created_at = fight.prompts[4].created_at + timedelta(seconds=3.8)
    word.nonce = str(snowflake(word.created_at - timedelta(seconds=2.6)))
    game.channel.messages.append(word)
    game.bot.dispatch("message", word)
    await game.settle()
    assert not waiting.done()                                             # (only Ala is listened to)
    forged = Late(after=3.8, text="parada", arrival=fightlog.arrival_of(word), message=word)
    assert fightlog.stuck_in_time(fight.fight, entry, forged) is None


# -- the fights ---------------------------------------------------------------------------------------------

class Stuck:
    """``member`` answers every prompt in time (his app's nonce :data:`BEST` s before Discord's stamp), except
    round ``stuck_on``: Discord stamps that word ``after`` s after its prompt, ``upload`` s after his Enter,
    and the bot gets it ``deliver`` s after the loss message ``loss`` was posted."""

    BEST = 0.2

    def __init__(self, game, member, *, stuck_on: int, loss: str, deliver: float, after: float = 2.3,
                 upload: float = 2.3, progress: dict | None = None, word_of=requested_word) -> None:
        self.game, self.member, self.stuck_on, self.loss = game, member, stuck_on, loss
        self.word_of = word_of
        self.deliver, self.after, self.upload, self.progress = deliver, after, upload, progress
        self.counter = itertools.count(1)
        self.pending = None
        self.tasks: list[asyncio.Task] = []
        #: What was true when the loss message was posted / 0.1 s later / when the stuck word came.
        self.at_loss: dict = {}
        self.in_window: dict = {}
        self.at_delivery: dict = {}
        self.loss_at: float | None = None
        game.channel.send_hooks.append(self.hook)

    def state(self) -> dict:
        return {"busy": challenge.fight_on(self.game.channel),
                "decided": None if self.progress is None else self.progress["decided"],
                "open": fightlog.open_fight(self.game.channel) is not None}

    def hook(self, message) -> None:
        if message.content.startswith(self.loss) and self.pending is not None and self.loss_at is None:
            self.loss_at = time.monotonic()
            self.at_loss = self.state()
            self.tasks.append(asyncio.ensure_future(self._look(0.1)))
            self.tasks.append(asyncio.ensure_future(self._stuck_word(*self.pending)))
            return
        if "~~" in message.content:
            return
        word = self.word_of(message.content)
        if word is None:
            return
        if next(self.counter) == self.stuck_on:
            self.pending = (message, word)
            return
        self.tasks.append(asyncio.ensure_future(self._answer(word)))

    async def _answer(self, word: str) -> None:
        await asyncio.sleep(0)
        message = FakeMessage(self.game.channel, self.member, word)
        message.nonce = str(snowflake(message.created_at - timedelta(seconds=self.BEST)))
        self.game.channel.messages.append(message)
        self.game.bot.dispatch("message", message)

    async def _look(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self.in_window = self.state()

    async def _stuck_word(self, prompt, word: str) -> None:
        await asyncio.sleep(self.deliver)
        message = FakeMessage(self.game.channel, self.member, word)
        message.created_at = prompt.created_at + timedelta(seconds=self.after)
        message.nonce = str(snowflake(message.created_at - timedelta(seconds=self.upload)))
        self.at_delivery = self.state()
        self.game.channel.messages.append(message)
        self.game.bot.dispatch("message", message)

    async def done(self) -> None:
        await asyncio.gather(*self.tasks)
        await self.game.settle()


@pytest.fixture
def finishes(monkeypatch):
    """Every ``TraitFight.finish(won)`` of the fights."""
    seen: list = []
    real = traits_core.TraitFight.finish

    async def finish(self, won):
        seen.append(won)
        return await real(self, won)

    monkeypatch.setattr(traits_core.TraitFight, "finish", finish)
    return seen


def retracted_round(player) -> fightlog.Round:
    fight = fightlog.last_fight(player.id)
    [entry] = [entry for entry in fight.rounds if entry.retracted is not None]
    return entry


def told(bot) -> list[str]:
    return [line for line in bot.owner_log if "Jednak zdążyłeś" in line]


def after_the_loss(channel, loss: str) -> list[str]:
    texts = [message.content for message in channel.sent]
    index = max(number for number, text in enumerate(texts) if text.startswith(loss))
    return texts[index:]


async def test_a_hunt_goes_on_when_the_missed_word_was_typed_in_time(game_db, monkeypatch, finishes, short_timeouts):
    """eglerio_'s case in a hunt: the word stuck ~2.3 s, the loss retracted, the hunt won."""
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 2.0)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 6)
    ala = game_db.add_member("Ala")
    progress = {"decided": False}
    player = Stuck(game_db, ala, stuck_on=4, loss=daily.MSG_TOO_SLOW_LOST, deliver=0.1, progress=progress)
    assert await daily.hunt_mobs(game_db.scene(ala), 0, False, None, progress=progress) is True
    await player.done()
    # The loss message stays, the retraction line under it, and the hunt went on from round 5.
    shown = after_the_loss(game_db.channel, daily.MSG_TOO_SLOW_LOST)
    assert shown[0] == daily.MSG_TOO_SLOW_LOST
    assert shown[1] == f"<@{ala.id}> ✅ Jednak zdążyłeś! Wykryto lag po stronie Discorda."
    assert shown[2].startswith("5. ")
    loss = next(message for message in game_db.channel.sent if message.content == daily.MSG_TOO_SLOW_LOST)
    assert loss.edits == [] and links(loss) == []                                     # (never completed)
    # Nothing of the loss happened in the window: the channel busy, the attempt undecided, the journal open.
    assert player.at_loss == player.in_window == player.at_delivery == {"busy": True, "decided": False,
                                                                        "open": True}
    assert finishes == [True]                                                          # (no finish(False))
    entry = retracted_round(ala)
    assert entry.number == 4 and entry.outcome is Outcome.CORRECT and entry.late is not None
    assert entry.retracted.excess == pytest.approx(2.1, abs=0.01) and entry.retracted.samples == 3
    assert fightlog.last_fight(ala.id).end is End.WON and fightlog.round_record(entry)["retracted"]
    [line] = told(game_db.bot)
    assert "runda 4" in line and "Ala" in line and f"{entry.retracted.excess:.2f} s dłużej" in line


async def test_a_word_stuck_longer_than_the_window_is_a_loss_as_before(game_db, monkeypatch, finishes,
                                                                       short_timeouts):
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 0.3)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 6)
    ala = game_db.add_member("Ala")
    progress = {"decided": False}
    player = Stuck(game_db, ala, stuck_on=4, loss=daily.MSG_TOO_SLOW_LOST, deliver=0.8, progress=progress)
    assert await daily.hunt_mobs(game_db.scene(ala), 0, False, None, progress=progress) is False
    await player.done()
    assert player.at_loss == player.in_window == {"busy": True, "decided": False, "open": True}
    assert player.at_delivery == {"busy": False, "decided": True, "open": False}     # (the window was over)
    loss = next(message for message in game_db.channel.sent if message.content.startswith(daily.MSG_TOO_SLOW_LOST))
    assert len(links(loss)) == 1 and not game_db.channel.ever_sent("Jednak zdążyłeś")
    assert finishes == [False] and told(game_db.bot) == []
    fight = fightlog.last_fight(ala.id)
    assert fight.end is End.LOST and fight.rounds[-1].outcome is Outcome.TIMEOUT
    assert fight.rounds[-1].retracted is None and fight.rounds[-1].late is not None   # (it came - too late)


async def test_a_tower_floor_goes_on_when_the_missed_word_was_typed_in_time(game, skills, drops, monkeypatch,
                                                                            finishes, short_timeouts):
    remember(game, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 2.0)
    monkeypatch.setattr(tower, "random_tower_hp", lambda level: 6)
    ala = game.add_member("Ala")
    player = Stuck(game, ala, stuck_on=4, loss=tower.MSG_TOO_SLOW_LOST, deliver=0.1)
    assert await tower.tower_fight(game.scene(ala), 3) is True
    await player.done()
    shown = after_the_loss(game.channel, tower.MSG_TOO_SLOW_LOST)
    assert shown[1] == lossmsg.MSG_RETRACTED.format(player_id=ala.id) and shown[2].startswith("5. ")
    assert player.at_delivery == {"busy": True, "decided": None, "open": True}
    assert finishes == [True] and drops and len(told(game.bot)) == 1
    assert retracted_round(ala).number == 4 and fightlog.last_fight(ala.id).end is End.WON


async def test_a_boss_fight_goes_on_and_the_boss_was_never_decided(game_db, monkeypatch, finishes, short_timeouts):
    """okamishii's case: the boss is not marked "decided" before the window is over - and here never."""
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 2.0)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 6)
    decided: list = []
    monkeypatch.setattr(boss, "_decide", lambda bot, result: decided.append(result))
    won: list = []
    monkeypatch.setattr(boss, "_decided", lambda bot, result: won.append(result) or asyncio.sleep(0))
    ala = game_db.add_member("Ala")
    player = Stuck(game_db, ala, stuck_on=4, loss=boss.MSG_TOO_SLOW_LOST, deliver=0.1)
    result = await boss.single_fight(game_db.scene(ala), ala, 0, False, None)
    await player.done()
    assert result.won and decided == [] and [item.won for item in won] == [True]
    assert player.at_delivery == {"busy": True, "decided": None, "open": True}
    shown = after_the_loss(game_db.channel, boss.MSG_TOO_SLOW_LOST)
    assert shown[1] == lossmsg.MSG_RETRACTED.format(player_id=ala.id) and shown[2].startswith("5. ")
    assert boss.MSG_SINGLE_WON.format(user_id=ala.id) in game_db.channel.transcript
    assert finishes == [True] and len(told(game_db.bot)) == 1 and retracted_round(ala).number == 4


async def test_a_deity_fight_goes_on_when_the_missed_sentence_was_typed_in_time(game_db, loot, monkeypatch,
                                                                                 short_timeouts):
    panel(game_db)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 2.0)
    decided: list = []
    monkeypatch.setattr(boss, "_decide", lambda bot, result: decided.append(result))
    ala = await fighter(game_db)
    lost = deity.MSG_LOST.format(name=deity.KRONIKARZ.name, player_id=ala.id)
    player = Stuck(game_db, ala, stuck_on=4, loss=lost, deliver=0.1, word_of=sentence_in)
    result = await deity.fight(game_db.scene(ala), ala, None)
    await player.done()
    assert result.won and decided == [] and loot.calls
    assert player.at_delivery == {"busy": True, "decided": None, "open": True}
    shown = after_the_loss(game_db.channel, lost)
    assert shown[1] == lossmsg.MSG_RETRACTED.format(player_id=ala.id) and shown[2].startswith("5. ")
    entry = retracted_round(ala)
    assert entry.number == 4 and entry.loose and len(told(game_db.bot)) == 1


async def test_a_lost_boss_fight_is_decided_only_after_the_window(game_db, monkeypatch, finishes, short_timeouts):
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 0.3)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 6)
    decided: list = []
    monkeypatch.setattr(boss, "_decide", lambda bot, result: decided.append((time.monotonic(), result)))
    ala = game_db.add_member("Ala")
    player = Stuck(game_db, ala, stuck_on=4, loss=boss.MSG_TOO_SLOW_LOST, deliver=0.8)
    result = await boss.single_fight(game_db.scene(ala), ala, 0, False, None)
    await player.done()
    assert not result.won and len(decided) == 1 and decided[0][1] is result
    assert decided[0][0] - player.loss_at >= 0.2                         # (the window, not the moment of the loss)
    assert player.in_window["busy"] and not player.at_delivery["busy"]
    assert finishes == [False] and told(game_db.bot) == [] and not game_db.channel.ever_sent("Jednak zdążyłeś")


async def test_a_mistake_is_decided_and_settled_at_once(game_db, monkeypatch, short_timeouts):
    """A wrong word waits for nothing: decided before its message, as on 2026-12-04."""
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 5.0)
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 6)
    order: list[str] = []
    monkeypatch.setattr(boss, "_decide", lambda bot, result: order.append("decided"))
    real = boss._say_lost

    async def say_lost(scene, text, **kwargs):
        order.append("loss message")
        return await real(scene, text, **kwargs)

    monkeypatch.setattr(boss, "_say_lost", say_lost)
    ala = game_db.add_member("Ala")
    game_db.auto_answer(ala, wrong_on_round=2)
    started = time.monotonic()
    assert not (await boss.single_fight(game_db.scene(ala), ala, 0, False, None)).won
    assert order == ["decided", "loss message"] and time.monotonic() - started < 4.0


async def test_a_hunter_without_three_send_times_is_not_waited_for(game_db, monkeypatch, short_timeouts):
    """No nonce (the fakes' answers, a client without one): no retraction is possible - no hold either."""
    remember(game_db, True)
    monkeypatch.setattr(lossmsg, "RETRACT_WINDOW", 5.0)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 6)
    ala = game_db.add_member("Ala")
    game_db.auto_answer(ala, silent_on_round=4)
    started = time.monotonic()
    assert await daily.hunt_mobs(game_db.scene(ala), 0, False, None) is False
    assert time.monotonic() - started < 4.0 and not challenge.fight_on(game_db.channel)
