"""A newcomer who types the word with spaces is told how to type it, not beaten (core/challenge.py: coach).

Owner, 2026-12-02: "jak jest nowy gracz, czyli na przykład nie ma żadnych zwojów ani nic, jest to jego
pierwsza walka [...] a on wpisze jednak ze spacją w trakcie walki, to niech bot go upomni, że powinien to
wpisywać bez spacji, a nie, że od razu przegrywa tą walkę."  A newcomer: fewer than
``veterans.NEWCOMER_FIGHTS`` decided fights and no scroll.  (``tests/conftest.py`` reads nobody's fights:
every player of a test is a newcomer unless the ``known`` table says otherwise.)
"""

from __future__ import annotations

import asyncio

import pytest

from altermmo.core import challenge, fightlog
from altermmo.core.challenge import Outcome
from altermmo.features import boss, daily, patchnotes, tower, veterans

from fakes import requested_word
from test_veterans import known  # noqa: F401 - fixture

HINT = "wszystkie litery razem"  # (the rules say "bez spacji" too)


@pytest.fixture(autouse=True)
def short_extra(monkeypatch):
    monkeypatch.setattr(challenge, "COACH_EXTRA", 0.4)


def spaced(word: str) -> str:
    return " ".join(word)


# -- the word with spaces -----------------------------------------------------------------------

@pytest.mark.parametrize("answer", ["u n i k", "U N I K", "  u n i k ", "un ik", "u  n\ti k"])
def test_a_spread_out_word(answer):
    assert challenge.spread_out(answer, "unik")


@pytest.mark.parametrize("answer", ["unik", "u n i", "u n i k a", "a t a k", "", "   "])
def test_not_a_spread_out_word(answer):
    assert not challenge.spread_out(answer, "unik")


def test_no_word_is_never_spread_out():
    assert not challenge.spread_out("u n i k", "")
    assert not challenge.spread_out("u n i k", None)


# -- one round ----------------------------------------------------------------------------------

async def test_a_newcomers_spread_out_word_is_a_hint_not_a_mistake(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i k", 0.02)
    game.say_later(ala, "unik", 0.2)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("unik", by=ala)
    hint = game.channel.sent[-1].text
    assert HINT in hint and "bez spacji" in hint and "**Ala**" in hint and "**UNIK**" in hint and "**U N I K**" in hint


async def test_the_hint_gives_more_time(game):
    """The limit grows: an answer after the first limit, within the extra time, still counts."""
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "a t a k", 0.03)
    game.say_later(ala, "atak", 0.5)                      # after 0.1 + TOLERANCE, within 0.1 + 0.4 + TOLERANCE
    assert 0.1 + challenge.TOLERANCE < 0.5 < 0.1 + 0.4 + challenge.TOLERANCE
    result = await challenge.ask(game.bot, game.channel, "Wpisz **A T A K**", players=[ala], timeout=0.1,
                                 word="atak", asked=ala)
    assert result.outcome is Outcome.ANSWERED and result.is_correct("atak")
    assert result.message.content == "atak"


async def test_after_the_hint_the_time_still_runs_out(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "a t a k", 0.05)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **A T A K**", players=[ala], timeout=0.1,
                                 word="atak", asked=ala)
    # A timeout, not the spread-out word taken from the channel's history as a wrong answer.
    assert result.outcome is Outcome.TIMEOUT and result.message is None
    assert game.channel.count(HINT) == 1


async def test_without_a_coach_the_spread_out_word_is_a_mistake_as_before(game):
    ala = game.add_member("Ala")
    game.say_later(ala, "u n i k", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.answered and not result.is_correct("unik")
    assert game.channel.count(HINT) == 0


async def test_a_veteran_is_not_coached(game):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    challenge.coach(game.channel, [ola])                                     # Ala is not a newcomer
    game.say_later(ala, "u n i k", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala, ola], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.answered and not result.is_correct("unik")


async def test_only_the_asked_player_is_coached(game):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    challenge.coach(game.channel, [ala, ola])
    game.say_later(ola, "u n i k", 0.02)                                     # Ala was asked
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala, ola], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.answered and result.author is ola
    assert game.channel.count(HINT) == 0


async def test_another_wrong_word_is_a_mistake(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.answered and result.text == "u n i"
    assert game.channel.count(HINT) == 0


async def test_a_sentence_round_is_never_coached(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "a l a m a k o t a", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Przepisz", players=[ala], timeout=1.0,
                                 word="alamakota", asked=ala, loose=True)
    assert result.answered
    assert game.channel.count(HINT) == 0


async def test_the_hints_of_a_fight_run_out(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    for number in range(challenge.COACH_HINTS):
        game.say_later(ala, "u n i k", 0.02)
        game.say_later(ala, "unik", 0.1)
        result = await challenge.ask(game.bot, game.channel, f"{number}. Wpisz **U N I K**", players=[ala],
                                     timeout=1.0, word="unik", asked=ala)
        assert result.is_correct("unik")
    game.say_later(ala, "u n i k", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.answered and not result.is_correct("unik")
    assert game.channel.count(HINT) == challenge.COACH_HINTS


async def test_a_decided_fight_forgets_its_newcomers(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    challenge.coach(game.notice_channel, [ala])
    challenge.fight_over(game.channel)
    assert game.channel.id not in challenge._coached
    assert game.notice_channel.id in challenge._coached                     # another channel's fight
    challenge.coach(game.notice_channel, [])
    assert game.notice_channel.id not in challenge._coached
    challenge.coach(None, [ala])                                             # never raises
    challenge.coach(game.channel, ["x", None])
    assert game.channel.id not in challenge._coached


async def test_a_hint_that_cannot_be_posted_keeps_the_round(game, monkeypatch, caplog):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    real = challenge.io.send

    async def send(channel, text, **kwargs):
        if HINT in str(text):
            raise RuntimeError("discord")
        return await real(channel, text, **kwargs)

    monkeypatch.setattr(challenge.io, "send", send)
    game.say_later(ala, "u n i k", 0.02)
    game.say_later(ala, "unik", 0.2)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala)
    assert result.is_correct("unik")
    assert "no-spaces hint" in caplog.text


# -- the fights ---------------------------------------------------------------------------------

def first_spread_out(word_of=requested_word):
    """An auto_answer responder: the first prompt answered with spaces, the rest (and the hint) as asked."""
    state = {"spread": False}

    def respond(message):
        if "~~" in message.content:
            return None
        word = word_of(message.content)
        if word is None:
            return None
        if HINT in message.content:
            return word
        if not state["spread"]:
            state["spread"] = True
            return spaced(word)
        return word

    return respond


async def test_a_newcomers_first_hunt_is_not_lost_for_the_spaces(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(ala, responder=first_spread_out())
    assert await daily.hunt_mobs(game_db.scene(ala), 1, False, None) is True
    assert game_db.channel.count(HINT) == 1
    assert game_db.bot is not None and game_db.channel.id not in challenge._coached   # forgotten at the end


async def test_a_veterans_hunt_is_lost_for_the_spaces_as_before(game_db, monkeypatch, known):
    ala = game_db.add_member("Ala")
    known[ala.id] = (veterans.NEWCOMER_FIGHTS, 0)                            # three fights: no newcomer
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(ala, responder=first_spread_out())
    assert await daily.hunt_mobs(game_db.scene(ala), 1, False, None) is False
    assert game_db.channel.count(HINT) == 0


async def test_a_scroll_makes_no_newcomer(game_db, monkeypatch, known):
    ala = game_db.add_member("Ala")
    known[ala.id] = (0, 1)
    monkeypatch.setattr(daily, "random_boss_hp", lambda rarity: 3)
    game_db.auto_answer(ala, responder=first_spread_out())
    assert await daily.hunt_mobs(game_db.scene(ala), 1, False, None) is False


async def test_a_newcomers_first_boss_fight_is_not_lost_for_the_spaces(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    monkeypatch.setattr(boss, "rand_loot", _no_loot)
    game_db.auto_answer(ala, responder=first_spread_out())
    result = await boss.single_fight(game_db.scene(ala), ala, 0, False, None)
    assert result.won
    assert game_db.channel.count(HINT) == 1


async def test_a_party_hunt_coaches_only_its_newcomer(game_db, monkeypatch, known):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    known[ola.id] = (50, 0)
    await veterans.experienced(game_db.bot, [ala, ola], channel=game_db.channel)
    assert challenge._coached[game_db.channel.id] == {ala.id: challenge.COACH_HINTS}


async def test_when_the_check_fails_nobody_is_coached(game, monkeypatch):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])                                    # (left by an earlier fight)

    async def read(bot, ids):
        raise RuntimeError("no database")

    monkeypatch.setattr(veterans, "_read", read)
    assert await veterans.experienced(game.bot, [ala], channel=game.channel) is False
    assert game.channel.id not in challenge._coached


async def test_the_check_without_a_channel_coaches_nobody(game):
    ala = game.add_member("Ala")
    await veterans.experienced(game.bot, [ala])
    assert not challenge._coached


def test_newcomer_numbers():
    assert veterans.is_newcomer(0, 0) and veterans.is_newcomer(veterans.NEWCOMER_FIGHTS - 1, 0)
    assert not veterans.is_newcomer(veterans.NEWCOMER_FIGHTS, 0)
    assert not veterans.is_newcomer(0, 1)
    assert veterans.is_newcomer(None, None)


async def test_the_journal_notes_the_extra_time(game):
    ala = game.add_member("Ala")
    fightlog.begin(game.channel, fightlog.KIND_HUNT, [ala], detail=0)
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i k", 0.02)
    game.say_later(ala, "unik", 0.2)
    await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**", players=[ala], timeout=1.0,
                        word="unik", asked=ala, turn=1)
    entry = fightlog.open_fight(game.channel).rounds[-1]
    assert entry.outcome is fightlog.Outcome.CORRECT
    assert entry.coach_extra >= 0.4 and entry.stretch == 0.0                 # no slow prompt
    assert entry.limit == pytest.approx(1.0 + entry.coach_extra)
    assert fightlog.round_record(entry)["coach_extra"] == pytest.approx(entry.coach_extra, abs=0.01)
    fightlog.won(game.channel)


async def test_a_coached_round_is_no_slow_prompt_in_the_lag_report(game):
    """The extra time of a hint is no bot trouble: "lag" after a lost coached round says nothing of a slow prompt."""
    from altermmo.features import fightreport

    ala = game.add_member("Ala")
    fightlog.begin(game.channel, fightlog.KIND_HUNT, [ala], detail=0)
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i k", 0.02)
    game.say_later(ala, "zle", 0.1)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik", asked=ala, turn=1)
    assert result.answered and not result.is_correct("unik")
    fight = fightlog.lost(game.channel)
    text = " ".join(fightreport.troubles(fight))
    assert "wydłużyłem" not in text and "opóźnieniem" not in text


async def test_a_coached_round_that_times_out_is_explained_honestly(game):
    """His spread-out word did arrive: the report says so, not "no message of yours came"."""
    from altermmo.features import fightreport

    ala = game.add_member("Ala")
    fightlog.begin(game.channel, fightlog.KIND_HUNT, [ala], detail=0)
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i k", 0.02)
    result = await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**", players=[ala], timeout=0.1,
                                 word="unik", asked=ala, turn=1)
    assert result.outcome is Outcome.TIMEOUT
    fight = fightlog.lost(game.channel, timed_out=True)
    verdict, detail = fightreport._detail(fight.decisive, ala.id)
    assert verdict == fightreport.VERDICT_COACHED and "nie dotarła żadna" not in detail
    assert "wydłużyłem" in detail
    assert fightlog.round_record(fight.decisive)["coach_extra"] > 0


async def test_the_lag_study_does_not_count_a_coached_round_as_silent(game):
    from test_fight_archive import load_report

    ala = game.add_member("Ala")
    records = []
    for coached in (True, False):
        fightlog.begin(game.channel, fightlog.KIND_HUNT, [ala], detail=0)
        challenge.coach(game.channel, [ala] if coached else [])
        game.say_later(ala, "u n i k", 0.02)
        await challenge.ask(game.bot, game.channel, "1. Wpisz **U N I K**", players=[ala], timeout=0.1,
                            word="unik", asked=ala, turn=1)
        fight = fightlog.lost(game.channel, timed_out=True)
        records.append(fightlog.fight_record(fight))
    coached_record, plain_record = records
    assert coached_record["rounds"][0]["outcome"] == "timeout"             # (hinted, then no word in time)
    assert plain_record["rounds"][0]["outcome"] == "wrong word"
    report = load_report()
    assert "rundy bez żadnej odpowiedzi" not in report.report([coached_record], None)
    silent = dict(coached_record, rounds=[dict(coached_record["rounds"][0], coach_extra=None)])
    assert "rundy bez żadnej odpowiedzi w 20 s: 1" in report.report([silent], None)


async def test_a_round_open_to_everybody_is_never_coached(game):
    ala = game.add_member("Ala")
    challenge.coach(game.channel, [ala])
    game.say_later(ala, "u n i k", 0.02)
    result = await challenge.ask(game.bot, game.channel, "Wpisz **U N I K**", players=[ala], timeout=1.0,
                                 word="unik")
    assert result.answered and not result.is_correct("unik")
    assert game.channel.count(HINT) == 0


async def test_a_duel_forgets_the_newcomers_of_a_broken_fight(game_db, monkeypatch):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    challenge.coach(game_db.channel, [ala, ola])                           # (a hunt that broke off)
    seen = []
    real = fightlog.begin

    def begin(channel, kind, fighters, **kwargs):
        seen.append(dict(challenge._coached))
        return real(channel, kind, fighters, **kwargs)

    monkeypatch.setattr(fightlog, "begin", begin)
    game_db.auto_answer(ala)
    game_db.auto_answer(ola)
    try:
        await asyncio.wait_for(boss.duel_fight(game_db.scene(ala), [ala, ola], ban=False), 30)
    except Exception:  # noqa: BLE001 - only the start matters here
        pass
    assert seen and seen[0] == {}


def test_the_patch_note():
    note = {item.id: item for item in patchnotes.load_notes()}[27]
    assert len(note.changes) == 1 and patchnotes.spoiler_in(note) is None
    assert not note.ping


async def _no_loot(scene, *args, **kwargs):
    return ""


def test_the_tower_names_its_newcomers():
    import inspect

    assert "channel=channel" in inspect.getsource(tower.tower_fight)
