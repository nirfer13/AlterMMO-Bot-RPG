"""features/wordquiz.py: the scribe's quizzes - the right spelling and the meaning of an old word, clicked
before anybody can look it up (owner, 2026-12-02)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import timing
from altermmo.core.state import OPEN_SIGN_UP_EVENTS, EventType
from altermmo.features import wordquiz

from test_events import loot, quick  # noqa: F401 - fixtures


@pytest.fixture
def roomy(monkeypatch):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.1)                         # 5 s -> 0.5 s


QUESTIONS = [wordquiz.Question(f"dobrze{n}", (f"źle{n}", f"gorzej{n}"), word=f"słowo{n}")
             for n in range(1, 20)]


@pytest.fixture
def fixed(monkeypatch):
    """The quiz asks QUESTIONS in their order."""
    def draw(kind, count=wordquiz.QUESTIONS, *, exclude=frozenset()):
        return [question for question in QUESTIONS if question.key not in exclude][:count]

    monkeypatch.setattr(wordquiz, "draw", draw)
    return QUESTIONS


def questions_posted(game) -> list:
    return [m for m in game.channel.sent if "**Słowo " in m.text]


def clicks(game, member, pick, *, delay: float = 0.0):
    """``member`` clicks every question: ``pick(question number, the labels)`` -> the label (None: no click)."""
    counter = iter(range(1, 100))

    def hook(message) -> None:
        if "**Słowo " not in message.text or message.view is None:
            return
        number = next(counter)
        labels = [child.label for child in message.view.children]
        label = pick(number, labels)
        if label is not None:
            game.click_later(message, member, label, delay)

    game.channel.send_hooks.append(hook)


def right(number, labels):
    return next(label for label in labels if label.startswith("dobrze"))


def wrong(number, labels):
    return next(label for label in labels if label.startswith("źle"))


# -- the banks -----------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", wordquiz.KINDS, ids=lambda kind: kind.name)
def test_the_real_banks_are_large_and_every_item_can_be_asked(kind):
    raw = json.loads(kind.path.read_text(encoding="utf-8"))["items"]
    questions = wordquiz.load(kind)
    assert len(questions) == len(raw) >= 200                                 # "duża baza słów"
    for question in questions:
        options = [question.correct, *question.wrong]
        assert 2 <= len(options) <= 3 and all(len(option) <= wordquiz.LABEL_MAX for option in options)
        assert (question.word != "") is (kind is wordquiz.MEANINGS)
    if kind is wordquiz.MEANINGS:
        assert all(len(question.wrong) == 2 for question in questions)       # "na przykład 3" options
    assert wordquiz.available(kind)
    assert wordquiz.load(kind) is questions                                   # (read once while unchanged)


def test_broken_items_are_left_out():
    parse = wordquiz.parse_item
    assert parse({"correct": "na pewno", "wrong": ["napewno"]}, meaning=False).wrong == ("napewno",)
    assert parse({"correct": "a", "wrong": []}, meaning=False) is None
    assert parse({"correct": "a", "wrong": ["a"]}, meaning=False) is None    # the same answer twice
    assert parse({"correct": "Polska", "wrong": ["polska"]}, meaning=False) is not None   # (the capital letter)
    assert parse({"correct": "a", "wrong": ["b"], "context": "no gap"}, meaning=False) is None
    assert parse({"correct": "x" * 81, "wrong": ["b"]}, meaning=False) is None
    assert parse({"correct": "atrament", "wrong": ["b", "c"]}, meaning=True) is None   # no word
    assert parse({"word": "inkaust", "correct": "atrament", "wrong": ["b", "c"]}, meaning=True).word == "inkaust"
    assert parse("nonsense", meaning=False) is None


def test_a_bank_too_small_is_not_drawn(monkeypatch, tmp_path):
    monkeypatch.setattr(wordquiz, "QUIZ_DIR", tmp_path)
    (tmp_path / "spelling.json").write_text(json.dumps({"items": [{"correct": "a", "wrong": ["b"]}]}),
                                            encoding="utf-8")
    assert not wordquiz.available(wordquiz.SPELLING) and not wordquiz.available(wordquiz.MEANINGS)
    cog = events_cog.EventsCog.__new__(events_cog.EventsCog)
    assert {EventType.SPELLING, EventType.MEANINGS} <= set(cog.not_drawable())


def test_draw_avoids_the_recently_asked(monkeypatch):
    kind = wordquiz.Kind(name="t", file="x", pictures="x", title="", descr="", seconds=5, emoji="", colour=0, ask="")
    monkeypatch.setattr(wordquiz, "load", lambda k: QUESTIONS[:16])
    first = wordquiz.draw(kind, 8)
    second = wordquiz.draw(kind, 8)
    assert len(set(first)) == 8 and not set(first) & set(second)


def test_the_quizzes_are_open_sign_up_events_drawn_at_every_hour():
    order = events_cog.EVENT_ORDER
    for event_type in (EventType.SPELLING, EventType.MEANINGS):
        assert event_type in OPEN_SIGN_UP_EVENTS
        here = order.index(event_type)
        assert events_cog.PEAK_WEIGHTS[here] == events_cog.OFF_PEAK_WEIGHTS[here] == 1
        assert events_cog.DEBUG_WEIGHTS[here] == 0
    for kind in wordquiz.KINDS:
        assert wordquiz.events.EVENTS_DIR.joinpath(kind.pictures, "0.png").is_file()


# -- playing -------------------------------------------------------------------------------------

async def test_right_answers_score_and_a_perfect_score_gets_the_better_loot(game, loot, roomy, fixed):
    ala, bob, cid = game.add_member("Ala"), game.add_member("Bob"), game.add_member("Cid")
    clicks(game, ala, right)
    clicks(game, bob, wrong)
    clicks(game, cid, lambda number, labels: right(number, labels) if number <= wordquiz.LOOT_FROM else None)
    await wordquiz.play(game.scene(), wordquiz.MEANINGS, [ala, bob, cid])
    posted = questions_posted(game)
    assert len(posted) == wordquiz.QUESTIONS
    first = posted[0]
    assert "co znaczy **słowo1**" in first.text and "✅ Poprawnie: **dobrze1**" in first.edits[-1]["content"]
    assert ala.mention in first.edits[-1]["content"] and bob.mention not in first.edits[-1]["content"]
    assert [rarity for rarity, member, boost in loot] == [2, 1]
    assert [member for rarity, member, boost in loot] == [ala, cid]
    assert all(0 <= boost <= wordquiz.MAX_BOOST for rarity, member, boost in loot)
    ranking = next(m for m in game.channel.sent if m.embeds and m.embeds[0].title == wordquiz.RANKING_TITLE)
    assert ranking.embeds[0].description.index(ala.mention) < ranking.embeds[0].description.index(cid.mention)


async def test_only_the_first_click_counts(game, loot, roomy, fixed):
    ala = game.add_member("Ala")

    def wrong_then_right(number, labels):
        return wrong(number, labels)

    clicks(game, ala, wrong_then_right)
    clicks(game, ala, right, delay=0.05)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert loot == []
    assert game.channel.contains(wordquiz.MSG_NO_LOOT.format(need=wordquiz.LOOT_FROM))


async def test_a_click_after_the_time_scores_nothing(game, loot, roomy, fixed, monkeypatch):
    import fakes

    ala = game.add_member("Ala")
    real_next = wordquiz.ui.ClickView.next

    async def late_next(self, timeout):
        click = await real_next(self, timeout)
        if click is not None:
            click.interaction.created_at = fakes.discord_now().replace(year=2100)
        return click

    monkeypatch.setattr(wordquiz.ui.ClickView, "next", late_next)
    clicks(game, ala, right)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert loot == []


async def test_only_who_signed_up_may_answer(game, loot, roomy, fixed):
    ala, eve = game.add_member("Ala"), game.add_member("Eve")
    clicks(game, eve, right)
    clicks(game, ala, wrong, delay=0.02)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert loot == []


async def test_a_question_ends_as_soon_as_everybody_answered(game, loot, monkeypatch, fixed):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 2.0)                         # 10 s a question
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    started = time.monotonic()
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert time.monotonic() - started < 5 and loot == [(2, ala, loot[0][2])]


async def test_nobody_signed_up(game, loot, roomy):
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [])
    assert game.channel.contains("Skryba wzdycha") and questions_posted(game) == []


async def test_through_the_event_loop_the_sign_up_leaves_the_channel_free(game, loot, roomy, monkeypatch):
    state = game.bot.state
    ala = game.add_member("Ala")
    held: list = []

    async def play(scene, kind, users):
        held.append((kind.name, state.busy_owner, [user.id for user in users]))

    monkeypatch.setattr(wordquiz, "play", play)
    task = asyncio.ensure_future(events_cog.EventsCog(game.bot)._run(EventType.SPELLING))
    deadline = time.monotonic() + 3
    board = None
    while board is None:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
        board = next((m for m in game.channel.sent if m.embeds and m.embeds[0].title == wordquiz.SPELLING.title
                      and m.view is not None), None)
    assert state.event_alive and state.event_type is EventType.SPELLING and not state.busy
    assert "0.5 s" in board.embeds[0].description
    await game.click(board, ala, "join")
    await asyncio.wait_for(task, 5)
    assert held == [("spelling", "event:SPELLING", [ala.id])] and not state.busy



# -- review 2026-12-02 ---------------------------------------------------------------------------

async def test_spread_out_lag_still_asks_all_eight_questions(game, loot, roomy, fixed, monkeypatch):
    """Lag on every other question (never three in a row) used the drawn questions up: more are drawn."""
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    real_ask = wordquiz.ask
    calls = [0]

    async def flaky(scene, kind, question, number, players):
        calls[0] += 1
        if calls[0] % 2 == 1:
            return None                                                       # spoiled by Discord's lag
        return await real_ask(scene, kind, question, number, players)

    monkeypatch.setattr(wordquiz, "ask", flaky)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert calls[0] == 2 * wordquiz.QUESTIONS and loot and loot[0][0] == 2   # 8/8: the better loot
    assert not game.channel.contains(wordquiz.MSG_INTERRUPTED)


def test_the_loot_threshold_follows_the_questions_asked():
    assert wordquiz.loot_needs(wordquiz.QUESTIONS) == wordquiz.LOOT_FROM
    assert wordquiz.loot_needs(4) == 3 and wordquiz.loot_needs(1) == 1


async def test_a_stalled_event_loop_spoils_the_question(game, loot, roomy, fixed, monkeypatch):
    """Nobody clicked and the bot woke up long after the time: the question does not count."""
    ala = game.add_member("Ala")
    real_next = wordquiz.ui.ClickView.next

    async def stalled(self, timeout):
        click = await real_next(self, timeout)
        if click is None:
            time.sleep(0.7)                                                   # (blocks the loop, like a stall)
        return click

    monkeypatch.setattr(wordquiz.ui.ClickView, "next", stalled)
    right = await wordquiz.ask(game.scene(), wordquiz.SPELLING, QUESTIONS[0], 1, [ala])
    assert right is None and game.channel.contains(wordquiz.MSG_DISRUPTED)


async def test_every_click_is_acknowledged(game, loot, roomy, fixed):
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    clicks(game, ala, right)
    clicks(game, bob, wrong)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala, bob])
    interactions = [await task for task in list(game._tasks)]
    assert len(interactions) == 2 * wordquiz.QUESTIONS
    assert all(interaction.response.is_done() for interaction in interactions)   # (auto_ack is off: the flow acks)


async def test_when_the_last_drop_fails_the_closing_line_still_comes(game, roomy, fixed, monkeypatch):
    ala = game.add_member("Ala")
    clicks(game, ala, right)

    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(wordquiz.daily, "rand_loot", broken)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, [ala])
    assert game.channel.sent[-1].text == wordquiz.events.MSG_EVENT_OVER
