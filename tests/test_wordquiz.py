"""features/wordquiz.py: the scribe's quizzes - the right spelling and the meaning of an old word, clicked
before anybody can look it up (owner, 2026-12-02); for ONE player and ONE word ("Chciałbym, żeby wydarzenia
z skryby były tylko dla jednego gracza", "niech będzie to tylko po jednym słowie, czyli jedna runda i tyle")."""

from __future__ import annotations

import asyncio
import json
import time

import discord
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


def is_question(text: str) -> bool:
    return "**jak to się pisze?**" in text or "**co znaczy słowo " in text


def questions_posted(game) -> list:
    return [m for m in game.channel.sent if is_question(m.text)]


def clicks(game, member, pick, *, delay: float = 0.0):
    """``member`` clicks every question: ``pick(question number, the labels)`` -> the label (None: no click)."""
    counter = iter(range(1, 100))

    def hook(message) -> None:
        if not is_question(message.text) or message.view is None:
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


def style_of(message, label):
    return next(child.style for child in message.view.children if child.label == label)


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


def test_draw_avoids_the_recently_asked_and_never_repeats_a_quizs_own(monkeypatch):
    kind = wordquiz.Kind(name="t", file="x", pictures="x", title="", descr="", seconds=5, emoji="", colour=0, ask="")
    monkeypatch.setattr(wordquiz, "load", lambda k: QUESTIONS[:16])
    first = wordquiz.draw(kind, 8)
    second = wordquiz.draw(kind, 8)
    assert len(set(first)) == 8 and not set(first) & set(second)
    again = wordquiz.draw(kind, 16, exclude=frozenset(question.key for question in first))
    assert not set(again) & set(first)


def test_the_quizzes_are_open_events_drawn_at_every_hour():
    order = events_cog.EVENT_ORDER
    for event_type in (EventType.SPELLING, EventType.MEANINGS):
        assert event_type in OPEN_SIGN_UP_EVENTS
        here = order.index(event_type)
        assert events_cog.PEAK_WEIGHTS[here] == events_cog.OFF_PEAK_WEIGHTS[here] == 1
        assert events_cog.DEBUG_WEIGHTS[here] == 0
    for kind in wordquiz.KINDS:
        assert wordquiz.events.EVENTS_DIR.joinpath(kind.pictures, "0.png").is_file()


# -- playing: one word -----------------------------------------------------------------------------

@pytest.fixture
def rare(monkeypatch):
    """The right answer's loot table is decided: table 2."""
    monkeypatch.setattr(wordquiz.events, "_chest_rarity", lambda rare_from: 2)


async def test_one_word_and_the_right_answer_gets_loot(game, loot, roomy, fixed, rare):
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    await wordquiz.play(game.scene(), wordquiz.MEANINGS, ala)
    (posted,) = questions_posted(game)                                       # "tylko po jednym słowie"
    assert "co znaczy słowo słowo1?" in posted.text and "✅ Dobrze! **dobrze1**" in posted.edits[-1]["content"]
    assert style_of(posted, "dobrze1") is discord.ButtonStyle.success
    assert [(rarity, member) for rarity, member, boost in loot] == [(2, ala)]
    assert 0 <= loot[0][2] <= wordquiz.MAX_BOOST and game.channel.contains(wordquiz.MSG_LOOT)


async def test_the_loot_table_is_drawn_as_sanczos(game, loot, roomy, fixed, monkeypatch):
    ala = game.add_member("Ala")
    seen = []
    monkeypatch.setattr(wordquiz.events, "_chest_rarity", lambda rare_from: seen.append(rare_from) or 1)
    clicks(game, ala, right)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert seen == [wordquiz.RARE_FROM] == [50] and loot[0][0] == 1


async def test_a_wrong_answer_gets_nothing(game, loot, roomy, fixed):
    ala = game.add_member("Ala")
    clicks(game, ala, wrong)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    (posted,) = questions_posted(game)
    assert "❌ Pudło - poprawnie: **dobrze1**" in posted.edits[-1]["content"]
    assert style_of(posted, "źle1") is discord.ButtonStyle.danger
    assert style_of(posted, "dobrze1") is discord.ButtonStyle.success
    assert loot == [] and game.channel.sent[-1].text == wordquiz.MSG_NO_LOOT


async def test_only_the_first_click_counts(game, loot, roomy, fixed):
    ala = game.add_member("Ala")
    clicks(game, ala, wrong)
    clicks(game, ala, right, delay=0.05)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert loot == []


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
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert loot == [] and "⏱️ Za późno" in questions_posted(game)[0].edits[-1]["content"]


async def test_nobody_else_may_answer(game, loot, roomy, fixed):
    ala, eve = game.add_member("Ala"), game.add_member("Eve")
    clicks(game, eve, right)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert loot == [] and "⏱️ Czas minął" in questions_posted(game)[0].edits[-1]["content"]


async def test_the_question_names_its_player_and_tells_anybody_else_privately(game, loot, roomy, fixed):
    # Owner's report 2026-12-08: another player clicked the right answer at once, his click was refused in
    # silence (nothing is posted during a round) and he took it for a broken button.
    ala, eve = game.add_member("Ala"), game.add_member("Eve")
    refused: list = []

    def hook(message) -> None:
        if is_question(message.text) and message.view is not None:
            refused.append(game.click_later(message, eve, right(1, [c.label for c in message.view.children])))

    game.channel.send_hooks.append(hook)
    clicks(game, ala, right, delay=0.05)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    (posted,) = questions_posted(game)
    assert posted.text.startswith(f"<a:AlterPisarz:1587508068827271209> {ala.mention}, **jak to się pisze?**")
    assert posted.allowed_mentions is not None and not posted.allowed_mentions.users       # named, not pinged
    interaction = await refused[0]
    assert interaction.whispers == [wordquiz.MSG_NOT_YOURS.format(player_id=ala.id)] and not interaction.public
    assert [member for _, member, _ in loot] == [ala]                                       # Eve's click: nothing


async def test_the_question_ends_with_the_click(game, loot, monkeypatch, fixed):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 2.0)                         # 10 s for the word
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    started = time.monotonic()
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert time.monotonic() - started < 3 and len(loot) == 1


async def test_the_click_is_acknowledged(game, loot, roomy, fixed):
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    (interaction,) = [await task for task in list(game._tasks)]
    assert interaction.response.is_done()                                    # (auto_ack is off: the flow acks)


async def test_nobody_came(game, loot, roomy):
    await wordquiz.play(game.scene(), wordquiz.SPELLING, None)
    assert game.channel.contains("Skryba wzdycha") and questions_posted(game) == []


async def test_a_word_spoiled_by_lag_is_replaced(game, loot, roomy, fixed, rare, monkeypatch):
    ala = game.add_member("Ala")
    clicks(game, ala, right)
    real_ask = wordquiz.ask
    calls = [0]

    async def flaky(scene, kind, question, player, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            return None                                                       # spoiled by Discord's lag
        return await real_ask(scene, kind, question, player, **kwargs)

    monkeypatch.setattr(wordquiz, "ask", flaky)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert calls[0] == 2 and len(loot) == 1


async def test_three_spoiled_words_in_a_row_end_it(game, loot, roomy, fixed, monkeypatch):
    ala = game.add_member("Ala")

    async def spoiled(scene, kind, question, player, **kwargs):
        return None

    monkeypatch.setattr(wordquiz, "ask", spoiled)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert loot == [] and game.channel.sent[-1].text == wordquiz.MSG_INTERRUPTED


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
    assert await wordquiz.ask(game.scene(), wordquiz.SPELLING, QUESTIONS[0], ala) is None
    assert game.channel.contains(wordquiz.MSG_DISRUPTED)


async def test_when_the_drop_fails_the_closing_line_still_comes(game, roomy, fixed, monkeypatch):
    ala = game.add_member("Ala")
    clicks(game, ala, right)

    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(wordquiz.daily, "rand_loot", broken)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    assert game.channel.sent[-1].text == wordquiz.events.MSG_EVENT_OVER


# -- the helper ----------------------------------------------------------------------------------

async def _panel(game, kind):
    deadline = time.monotonic() + 3
    while True:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
        panel = next((m for m in game.channel.sent if m.embeds and m.embeds[0].title == kind.title
                      and m.view is not None), None)
        if panel is not None:
            return panel


async def test_the_first_who_clicks_helps_and_the_channel_is_free_while_the_scribe_waits(game, loot, roomy,
                                                                                         monkeypatch):
    state = game.bot.state
    ala, bob = game.add_member("Ala"), game.add_member("Bob")
    held: list = []

    async def play(scene, kind, player):
        held.append((kind.name, state.busy_owner, player.id))

    monkeypatch.setattr(wordquiz, "play", play)
    task = asyncio.ensure_future(events_cog.EventsCog(game.bot)._run(EventType.SPELLING))
    panel = await _panel(game, wordquiz.SPELLING)
    assert state.event_alive and state.event_type is EventType.SPELLING and not state.busy
    assert "0.5 s" in panel.embeds[0].description and any(m.files for m in game.channel.sent)
    assert [child.label for child in panel.view.children] == [wordquiz.HELP_LABEL]
    await game.click(panel, ala, wordquiz.HELP_LABEL)
    await game.click(panel, bob, wordquiz.HELP_LABEL)
    await asyncio.wait_for(task, 5)
    assert held == [("spelling", "event:SPELLING", ala.id)] and not state.busy
    assert f"Skrybie pomaga {ala.mention}" in panel.embeds[0].description


async def test_nobody_helps_within_the_time(game, loot, monkeypatch):
    monkeypatch.setattr(wordquiz.events, "_wait", lambda bot, seconds: 0.2)
    await wordquiz.spawn_quiz(game.scene(), wordquiz.MEANINGS)
    assert game.channel.contains("Skryba wzdycha") and questions_posted(game) == []


async def test_words_are_drawn_one_by_one_and_the_last_spoiled_one_promises_nothing(game, loot, roomy, monkeypatch):
    ala = game.add_member("Ala")
    counts = []

    def draw(kind, count=wordquiz.QUESTIONS, *, exclude=frozenset()):
        counts.append(count)
        return [question for question in QUESTIONS if question.key not in exclude][:count]

    monkeypatch.setattr(wordquiz, "draw", draw)
    real_next = wordquiz.ui.ClickView.next

    async def stalled(self, timeout):
        click = await real_next(self, timeout)
        if click is None:
            time.sleep(0.7)                                                   # (a stall: the word does not count)
        return click

    monkeypatch.setattr(wordquiz.ui.ClickView, "next", stalled)
    await wordquiz.play(game.scene(), wordquiz.SPELLING, ala)
    posted = questions_posted(game)
    labels = {tuple(sorted(child.label for child in m.view.children)) for m in posted}
    assert counts == [1, 1, 1] and len(posted) == len(labels) == 3            # three different words
    assert [m.edits[-1]["content"].endswith(wordquiz.MSG_DISRUPTED) for m in posted] == [True, True, False]
    assert posted[-1].edits[-1]["content"].endswith(wordquiz.MSG_DISRUPTED_LAST)
    assert game.channel.sent[-1].text == wordquiz.MSG_INTERRUPTED and loot == []
