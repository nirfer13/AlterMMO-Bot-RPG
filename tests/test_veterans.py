"""Experienced players skip the rules before the ordinary fights (features/veterans.py).

Owner (2026-12-01, evening): "Jeśli ktoś już zawalczył więcej niż 10 razy, albo ma więcej niż 15-20
zwojów, to już nie wyświetlaj mu tego komunikatu, tylko po prostu odliczaj 3, 2, 1".  Experienced =
10 decided typed fights or 15 Zwoje odrodzenia; a party skips only when everybody is; the wine's line
and the Wymiar Pustki's notice stay (with a short pause to read them); any trouble shows the rules.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from altermmo import schema
from altermmo.core import challenge, fightlog, timing
from altermmo.core.challenge import Outcome, RoundResult
from altermmo.features import daily, deity, patchnotes, petpowers, tower, veterans, wine

from test_pets import add_owner
from test_voiddim import COUNTDOWN, fight, notice_of, powers, rolls, skills  # noqa: F401 - fixtures

RULE = "- **Wielkość liter nie ma znaczenia**"

#: kind -> (the test_voiddim fight it runs, fighters, rarity / floor, wrong prompts, the rules' pause)
KINDS = {
    "single": ("single", 1, 0, (3,), 6),
    "mythic": ("single", 1, 4, (3,), 6),
    "group": ("group", 2, 0, (3, 4), 17),
    "hunt": ("hunt", 1, 1, (3,), 9),
    "hunt party": ("hunt", 2, 1, (3,), 9),
    "tower": ("tower", 1, 2, (3,), 8),
}


# -- helpers ------------------------------------------------------------------------------------

#: The fighters of every check before a fight (``known``): one read per fight.
_CALLS: list[list[int]] = []


@pytest.fixture
def known(monkeypatch):
    """``known[player id] = (fights, scrolls)``: what the check before a fight reads (no database)."""
    table: dict[int, tuple[int, int]] = {}
    _CALLS.clear()

    async def read(bot, ids):
        _CALLS.append(list(ids))
        return {player_id: table[player_id] for player_id in ids if player_id in table}

    monkeypatch.setattr(veterans, "_read", read)
    return table


@pytest.fixture
def pauses(monkeypatch):
    """Every gameplay pause, and the ones made before the countdown (``pauses.before``)."""
    class Pauses:
        all: list[float] = []
        before: list[float] | None = None

    Pauses.all = []

    async def pause(seconds):
        Pauses.all.append(seconds)

    real = challenge.countdown

    async def countdown(channel, **kwargs):
        if Pauses.before is None:
            Pauses.before = list(Pauses.all)
        return await real(channel, **kwargs)

    monkeypatch.setattr(timing, "pause", pause)
    monkeypatch.setattr(challenge, "countdown", countdown)
    return Pauses


async def run(game, kind, monkeypatch, *, names=("Ala", "Ola"), before=None):
    helper, count, rarity, wrong, _pause = KINDS[kind]
    players = [game.add_member(name) for name in names[:count]]
    if before is not None:
        before(players)
    await fight(game, helper, players, monkeypatch, rarity=rarity, wrong=wrong)
    return players


def index_of(channel, fragment: str) -> int:
    return next(index for index, message in enumerate(channel.sent) if fragment in message.text)


async def settled():
    """Wait for the journal's background work (the counter's writes)."""
    tasks = [task for task in fightlog._tasks if not task.done()]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def fights_of(db, player_id: int) -> int | None:
    return await db.fetchval("SELECT FIGHTS FROM PLAYER_FIGHTS WHERE PLAYER_ID = $1", player_id)


@pytest.fixture
def counting(monkeypatch, game_db):
    """The real counter, hooked into the journal as ``veterans.install`` does it."""
    monkeypatch.setattr(veterans, "_write", veterans._real_write)
    monkeypatch.setattr(fightlog, "decided_hook", lambda decided: veterans.on_decided(game_db.bot, decided))
    return game_db


# -- the numbers --------------------------------------------------------------------------------

def test_the_owners_numbers_in_one_place():
    assert veterans.MIN_FIGHTS == 10 and veterans.MIN_SCROLLS == 15
    assert veterans.NOTICE_PAUSE == 2.0
    assert not veterans.is_veteran(0, 0)
    assert not veterans.is_veteran(9, 14)
    assert veterans.is_veteran(10, 0) and veterans.is_veteran(0, 15) and veterans.is_veteran(250, 99)
    assert not veterans.is_veteran(None, "x")                               # (a strange row: not experienced)


def test_the_counted_kinds_are_the_typed_fights():
    assert veterans.COUNTED_KINDS == {fightlog.KIND_BOSS, fightlog.KIND_GROUP, fightlog.KIND_DUEL,
                                      fightlog.KIND_HUNT, fightlog.KIND_TOWER, fightlog.KIND_DEITY}
    assert fightlog.KIND_REAPER not in veterans.COUNTED_KINDS
    assert veterans.COUNTED_ENDS == {"won", "lost", "draw"}
    assert veterans.TEST_MARK == deity.TEST_MARK                              # (the owner's rehearsals)


def test_the_table_is_made_at_every_start():
    assert "altermmo.features.veterans" in schema.SCHEMA_MODULES
    assert veterans.NEW_TABLES == veterans.SCHEMA
    assert "CREATE TABLE IF NOT EXISTS PLAYER_FIGHTS" in veterans.SCHEMA[0]


def test_the_patch_note_has_one_line_without_numbers():
    note = {item.id: item for item in patchnotes.load_notes()}[24]
    line = next(change for change in note.changes if change.startswith("⚡"))
    assert line == ("⚡ Doświadczeni łowcy nie muszą już czytać zasad przed każdą walką - odliczanie zaczyna "
                    "się od razu.")
    assert patchnotes.spoiler_in(note) is None


# -- the fights ---------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", list(KINDS))
async def test_a_newcomer_reads_the_rules_and_gets_their_pause(game_db, monkeypatch, skills, powers, known,
                                                               pauses, kind):
    await run(game_db, kind, monkeypatch)
    channel = game_db.channel
    assert channel.count(RULE) == 1
    assert index_of(channel, RULE) < index_of(channel, COUNTDOWN)
    assert pauses.before == [KINDS[kind][4]]
    assert _CALLS and len(_CALLS) == 1                                       # one read for the whole fight


@pytest.mark.parametrize("kind", list(KINDS))
@pytest.mark.parametrize("by", ["fights", "scrolls"])
async def test_the_experienced_go_straight_to_the_countdown(game_db, monkeypatch, skills, powers, known, pauses,
                                                            kind, by):
    def experienced(players):
        for player in players:
            known[player.id] = (10, 0) if by == "fights" else (0, 15)

    players = await run(game_db, kind, monkeypatch, before=experienced)
    channel = game_db.channel
    assert not channel.contains(RULE) and not channel.contains("Przygotuj")
    assert channel.count(COUNTDOWN) == 1                                      # the countdown itself stays
    assert pauses.before == []                                                # ... with no pause before it
    assert sorted(_CALLS[0]) == sorted(player.id for player in players)
    # One line still says who fights (owner, 2026-12-01: "zostaw jedną linię, która mówi, że zaatakowałeś bossa
    # i @gracz"): the opening's first line, before the countdown, naming the fighter(s), without the rule bullets.
    opening = [m for m in channel.sent[:index_of(channel, COUNTDOWN)] if f"<@{players[0].id}>" in (m.content or "")]
    assert len(opening) == 1 and "\n" not in opening[0].content and "- **" not in opening[0].content


@pytest.mark.parametrize("kind", ["group", "hunt party"])
async def test_a_party_with_one_newcomer_reads_the_rules(game_db, monkeypatch, skills, powers, known, pauses, kind):
    def one_veteran(players):
        known[players[0].id] = (40, 30)
        known[players[1].id] = (9, 14)                                        # (one short of both)

    await run(game_db, kind, monkeypatch, before=one_veteran)
    assert game_db.channel.count(RULE) == 1
    assert pauses.before == [KINDS[kind][4]]


@pytest.mark.parametrize("kind", ["single", "group", "hunt", "tower"])
async def test_the_wine_is_still_told_and_read(game_db, monkeypatch, skills, powers, known, pauses, kind):
    def drunk_veterans(players):
        for player in players:
            known[player.id] = (12, 0)
        game_db.bot.store.runtime_set(wine._KEY, {str(players[0].id): 1})

    await run(game_db, kind, monkeypatch, before=drunk_veterans)
    channel = game_db.channel
    assert not channel.contains(RULE)
    felt = wine.MSG_FELT.split("{")[0]
    assert channel.count(felt) == 1 and index_of(channel, felt) < index_of(channel, COUNTDOWN)
    assert pauses.before == [veterans.NOTICE_PAUSE]


@pytest.mark.parametrize("kind", ["single", "group", "hunt", "tower"])
async def test_the_void_is_still_told_and_read(game_db, monkeypatch, skills, powers, rolls, known, pauses, kind):
    def void_veterans(players):
        for player in players:
            known[player.id] = (0, 20)
        powers[players[0].id] = petpowers.VOID

    players = await run(game_db, kind, monkeypatch, before=void_veterans)
    channel = game_db.channel
    assert not channel.contains(RULE)
    assert channel.count(notice_of(players[0])) == 1
    assert index_of(channel, notice_of(players[0])) < index_of(channel, COUNTDOWN)
    assert pauses.before == [veterans.NOTICE_PAUSE]


async def test_a_newcomer_with_the_void_keeps_the_usual_pause(game_db, monkeypatch, skills, powers, rolls, known,
                                                              pauses):
    players = await run(game_db, "single", monkeypatch,
                        before=lambda players: powers.__setitem__(players[0].id, petpowers.VOID))
    assert game_db.channel.count(RULE) == 1 and game_db.channel.count(notice_of(players[0])) == 1
    assert pauses.before == [6]                                              # (not 6 + 2)


async def test_the_tower_asks_on_every_floor(game_db, monkeypatch, skills, powers, known, pauses):
    ala = game_db.add_member("Ala")
    game_db.auto_answer(ala, wrong_on_round=99)
    assert await tower.tower_fight(game_db.scene(ala), 1, ala) is True       # a newcomer: the rules
    assert game_db.channel.count(RULE) == 1
    known[ala.id] = (10, 0)
    assert await tower.tower_fight(game_db.scene(ala), 1, ala) is True       # experienced now: none
    assert game_db.channel.count(RULE) == 1 and len(_CALLS) == 2


# -- the check: the database --------------------------------------------------------------------

async def test_the_check_reads_fights_and_scrolls_from_the_database(game_db, monkeypatch):
    monkeypatch.setattr(veterans, "_read", veterans._real_read)
    db, bot = game_db.bot.db, game_db.bot
    await db.execute("INSERT INTO PLAYER_FIGHTS (PLAYER_ID, FIGHTS) VALUES (1, 10), (2, 9), (5, 3)")
    await add_owner(db, 3, reroll_scroll=15)
    await add_owner(db, 4, reroll_scroll=14)
    await add_owner(db, 5, reroll_scroll=2)
    await add_owner(db, 5, pet_id=7, reroll_scroll=16)                       # (more rows: the game reads MAX)
    assert await veterans.experienced(bot, [1]) is True                       # 10 fights
    assert await veterans.experienced(bot, [2]) is False                      # 9 fights
    assert await veterans.experienced(bot, [3]) is True                       # 15 scrolls
    assert await veterans.experienced(bot, [4]) is False                      # 14 scrolls
    assert await veterans.experienced(bot, [5]) is True                       # 16 scrolls in one of his rows
    assert await veterans.experienced(bot, [6]) is False                      # nothing known: a newcomer
    assert await veterans.experienced(bot, [1, 3, 5]) is True
    assert await veterans.experienced(bot, [1, 2]) is False                   # a party: everybody
    assert await veterans.experienced(bot, []) is False


async def test_any_trouble_shows_the_rules(game_db, monkeypatch, skills, powers, pauses, caplog):
    async def broken(bot, ids):
        raise ConnectionRefusedError("test: no database")

    monkeypatch.setattr(veterans, "_read", broken)
    with caplog.at_level(logging.WARNING, logger="altermmo.features.veterans"):
        await run(game_db, "single", monkeypatch)
    assert game_db.channel.count(RULE) == 1 and pauses.before == [6]
    assert "the rules are shown" in caplog.text


async def test_a_slow_database_shows_the_rules_without_waiting_long(game, monkeypatch):
    async def slow(bot, ids):
        await asyncio.sleep(10)
        return {player_id: (99, 99) for player_id in ids}

    monkeypatch.setattr(veterans, "_read", slow)
    monkeypatch.setattr(veterans, "READ_TIMEOUT", 0.05)
    started = asyncio.get_running_loop().time()
    assert await veterans.experienced(game.bot, [1]) is False
    assert asyncio.get_running_loop().time() - started < 2


async def test_a_strange_answer_is_no_veteran(game, monkeypatch):
    async def strange(bot, ids):
        return {player_id: (1, 2, 3) for player_id in ids}                   # (cannot be unpacked)

    monkeypatch.setattr(veterans, "_read", strange)
    assert await veterans.experienced(game.bot, [1]) is False


async def test_the_opening_keeps_only_its_first_line_for_the_experienced():
    text = "Zaatakowałeś bossa <@1>! <:REEeee:1>\n- **Wpisuj słowa**\n\nPrzygotuj się!"
    assert veterans.opening(text, True) == "Zaatakowałeś bossa <@1>! <:REEeee:1>"
    assert veterans.opening(text, False) == text


async def test_lead_in(monkeypatch, pauses):
    await veterans.lead_in(False, 9)
    await veterans.lead_in(False, 9, noticed=True)
    await veterans.lead_in(True, 9)
    await veterans.lead_in(True, 9, noticed=True)
    assert pauses.all == [9, 9, veterans.NOTICE_PAUSE]


# -- the counter --------------------------------------------------------------------------------

@pytest.mark.parametrize("kind,players", [("single", 1), ("group", 2), ("duel", 2), ("hunt", 2), ("tower", 1)])
async def test_every_decided_fight_counts_once_per_fighter(counting, monkeypatch, skills, powers, kind, players):
    game = counting
    fighters = [game.add_member(name) for name in ("Ala", "Ola")[:players]]
    wrong = {"group": (3, 4), "duel": ()}.get(kind, (3,))
    await fight(game, kind, fighters, monkeypatch, rarity=1, wrong=wrong)
    await settled()
    for fighter in fighters:
        assert await fights_of(game.bot.db, fighter.id) == 1, fighter
    assert await game.bot.db.fetchval("SELECT COUNT(*) FROM PLAYER_FIGHTS") == players


async def test_the_journal_counts_won_lost_and_drawn_fights_but_not_interrupted_ones(counting):
    game = counting
    db, channel = game.bot.db, game.channel
    ala, ola = game.add_member("Ala"), game.add_member("Ola")

    fightlog.begin(channel, fightlog.KIND_BOSS, [ala])
    fightlog.won(channel)
    fightlog.won(channel)                                                     # (already decided: nothing)
    fightlog.begin(channel, fightlog.KIND_DUEL, [ala, ola])
    fightlog.won(channel, winner=ola, loser=ala)
    fightlog.begin(channel, fightlog.KIND_HUNT, [ala, ola])
    fightlog.lost(channel, timed_out=True)
    fightlog.begin(channel, fightlog.KIND_DUEL, [ala, ola])
    fightlog.draw(channel)
    fightlog.begin(channel, fightlog.KIND_DEITY, [ola], detail="kronikarz")
    fightlog.won(channel)
    await settled()
    assert await fights_of(db, ala.id) == 4 and await fights_of(db, ola.id) == 4

    fightlog.begin(channel, fightlog.KIND_TOWER, [ala])
    fightlog.interrupted(channel, "connection")                               # technical: nobody fought it out
    fightlog.begin(channel, fightlog.KIND_REAPER, [ala])
    fightlog.won(channel)                                                     # buttons, not a typed fight
    fightlog.begin(channel, fightlog.KIND_DEITY, [ala], detail="kronikarz" + deity.TEST_MARK)
    fightlog.won(channel)                                                     # the owner's rehearsal
    fightlog.begin(channel, fightlog.KIND_BOSS, [ola])                        # never decided (it raised)
    await settled()
    assert await fights_of(db, ala.id) == 4 and await fights_of(db, ola.id) == 4


async def test_an_interrupted_hunt_counts_nothing(counting, monkeypatch, skills, powers):
    game = counting
    ala = game.add_member("Ala")

    async def dead_line(bot, channel, prompt, **kwargs):
        return RoundResult(Outcome.DISRUPTED)

    monkeypatch.setattr(challenge, "ask", dead_line)
    assert await daily.hunt_mobs(game.scene(ala), 1, False, None, ala) is None
    await settled()
    assert await fights_of(game.bot.db, ala.id) is None


async def test_a_failed_count_is_only_logged(game, monkeypatch, caplog):
    async def broken(bot, ids):
        raise ConnectionRefusedError("test: no database")

    monkeypatch.setattr(veterans, "_write", broken)
    with caplog.at_level(logging.WARNING, logger="altermmo.features.veterans"):
        assert await veterans.count(game.bot, [1, 2]) is False
    assert "could not be counted" in caplog.text
    assert await veterans.count(game.bot, []) is False


async def test_a_broken_hook_never_reaches_the_fight(game, monkeypatch, caplog):
    def broken(decided):
        raise RuntimeError("test: broken hook")

    monkeypatch.setattr(fightlog, "decided_hook", broken)
    ala = game.add_member("Ala")
    fightlog.begin(game.channel, fightlog.KIND_BOSS, [ala])
    with caplog.at_level(logging.ERROR, logger="altermmo.core.fightlog"):
        decided = fightlog.won(game.channel)
    assert decided is not None and decided.end is fightlog.End.WON
    assert "hook of a decided fight failed" in caplog.text


async def test_the_counter_is_never_retried(game, monkeypatch):
    seen = {}

    async def execute(query, *args, timeout=None, idempotent=False):
        seen["idempotent"] = idempotent
        return "INSERT 0 1"

    monkeypatch.setattr(game.bot.db, "execute", execute)
    assert await veterans._real_write(game.bot, [1]) is True
    assert seen["idempotent"] is False                                        # a retry could count twice


# -- today's veterans: the archive --------------------------------------------------------------

SINCE = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)


def record(kind="boss", end="won", fighters=(1,), started=SINCE - timedelta(days=1), **extra):
    return {"v": 2, "kind": kind, "end": end, "started_at": started.isoformat(),
            "fighters": [{"id": player_id, "name": f"p{player_id}"} for player_id in fighters], **extra}


def write_archive(directory, days: dict[str, list]):
    directory.mkdir(parents=True, exist_ok=True)
    for day, lines in days.items():
        text = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
        (directory / f"fights-{day}.jsonl").write_text(text + "\n", encoding="utf-8")


def test_the_archive_counts_the_decided_typed_fights_before_the_counter_started(tmp_path):
    folder = tmp_path / "fights"
    write_archive(folder, {
        "2026-11-26": [record(started=datetime(2026, 11, 26, 20, tzinfo=timezone.utc)),
                       {**record(), "v": 1},                                     # an old line: counts too
                       record(kind="group", end="lost", fighters=(1, 2, 3, 4)),
                       record(kind="duel", end="draw", fighters=(2, 3)),
                       record(kind="hunt", end="interrupted", fighters=(1, 2)),  # not decided
                       record(kind="tower", end=None, fighters=(1,)),            # never ended
                       record(kind="reaper", end="won", fighters=(1,)),          # buttons
                       "{not json", "[1, 2]", "",
                       record(fighters=(5, 5)),                                  # (once per fight)
                       record(fighters=(True, "x", -3, 6)),                      # only the real ids
                       record(kind="deity", fighters=(1,), detail="kronikarz (test)")],  # a rehearsal
        "2026-12-01": [record(kind="deity", fighters=(2,), started=SINCE - timedelta(minutes=1)),
                       record(fighters=(2,), started=SINCE),                    # counted by the hook
                       record(fighters=(2,), started=SINCE + timedelta(hours=1))],
        "2026-12-02": [record(fighters=(7,), started=SINCE + timedelta(days=1))],  # (not even read)
    })
    (folder / "notes.txt").write_text("x", encoding="utf-8")
    (folder / "fights-zly.jsonl").write_text(json.dumps(record(fighters=(8,))), encoding="utf-8")
    assert veterans.count_archive(folder, SINCE) == {1: 3, 2: 3, 3: 2, 4: 1, 5: 1, 6: 1}
    assert veterans.count_archive(folder)[2] == 5                             # (no limit: everything)
    assert veterans.count_archive(tmp_path / "none", SINCE) == {}


@pytest.fixture
def archive(game, tmp_path, monkeypatch):
    folder = tmp_path / "fight-archive"
    folder.mkdir()
    fightlog.configure_archive(folder)
    game.bot.store.runtime_set(veterans.KEY_SINCE, SINCE.isoformat())
    yield folder
    fightlog.configure_archive(None)


async def test_seeding_adds_the_archive_once(game_db, archive, monkeypatch):
    monkeypatch.setattr(veterans, "_seed_table", veterans._real_seed_table)
    bot, db = game_db.bot, game_db.bot.db
    write_archive(archive, {"2026-11-27": [record(fighters=(1, 2))] * 3 + [record(fighters=(3,))]})
    await db.execute("INSERT INTO PLAYER_FIGHTS (PLAYER_ID, FIGHTS) VALUES (1, 2)")   # (counted since the start)
    assert await veterans._real_seed(bot) == 3
    assert {int(r["player_id"]): (r["fights"], r["seeded"]) for r in await db.fetch("SELECT * FROM PLAYER_FIGHTS")} \
        == {1: (5, 3), 2: (3, 3), 3: (1, 1)}
    assert bot.store.runtime_get(veterans.KEY_SEEDED)

    assert await veterans._real_seed(bot) == 0                                # the flag: not read again
    bot.store.runtime_set(veterans.KEY_SEEDED, None)                          # ... and without the flag
    assert await veterans._real_seed(bot) == 3
    assert await fights_of(db, 1) == 5 and await fights_of(db, 2) == 3 and await fights_of(db, 3) == 1


async def test_seeding_failure_is_tried_again_at_the_next_start(game, archive, monkeypatch, caplog):
    async def broken(bot, found):
        raise ConnectionRefusedError("test: no database")

    monkeypatch.setattr(veterans, "_seed_table", broken)
    write_archive(archive, {"2026-11-27": [record()]})
    with caplog.at_level(logging.WARNING, logger="altermmo.features.veterans"):
        assert await veterans._real_seed(game.bot) == 0
    assert not game.bot.store.runtime_get(veterans.KEY_SEEDED)
    assert "seeding the fight counters from the archive failed" in caplog.text


async def test_without_an_archive_the_counters_start_from_zero(game, monkeypatch):
    called = []

    async def seed_table(bot, found):
        called.append(found)

    monkeypatch.setattr(veterans, "_seed_table", seed_table)
    fightlog.configure_archive(None)
    game.bot.store.runtime_set(veterans.KEY_SINCE, SINCE.isoformat())
    assert await veterans._real_seed(game.bot) == 0 and not called
    assert not game.bot.store.runtime_get(veterans.KEY_SEEDED)


async def test_an_empty_archive_is_seeded_as_nothing(game, archive, monkeypatch):
    called = []

    async def seed_table(bot, found):
        called.append(found)

    monkeypatch.setattr(veterans, "_seed_table", seed_table)
    assert await veterans._real_seed(game.bot) == 0 and not called
    assert game.bot.store.runtime_get(veterans.KEY_SEEDED)


async def test_install_hooks_the_journal_and_keeps_the_first_start(game, monkeypatch):
    seeded = []

    async def seed(bot):
        seeded.append(bot)
        return 0

    monkeypatch.setattr(veterans, "seed", seed)
    bot = game.bot
    veterans.install(bot)
    first = bot.store.runtime_get(veterans.KEY_SINCE)
    assert first and fightlog.decided_hook is not None
    await settled()
    assert seeded == [bot]
    veterans.install(bot)                                                     # a restart: the moment stays
    await settled()
    assert bot.store.runtime_get(veterans.KEY_SINCE) == first and len(seeded) == 2

    counted = []

    async def write(bot, ids):
        counted.append(ids)
        return True

    monkeypatch.setattr(veterans, "_write", write)
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    fightlog.begin(game.channel, fightlog.KIND_GROUP, [ala, ola])
    fightlog.lost(game.channel)
    await settled()
    assert counted == [[ala.id, ola.id]]


async def test_the_bot_installs_the_counter_at_the_start(game, monkeypatch, tmp_path):
    from altermmo import bot as bot_module
    from altermmo.features import petcards

    monkeypatch.setattr(petcards, "pillow_available", lambda: True)

    async def refused(self):
        raise ConnectionRefusedError("test: no database here")

    async def load_extension(name):
        pass

    monkeypatch.setattr(type(game.bot.db), "connect", refused)
    monkeypatch.setattr(game.bot, "load_extension", load_extension)
    monkeypatch.setattr(bot_module, "PROJECT_ROOT", tmp_path)
    assert fightlog.decided_hook is None
    await game.bot.setup_hook()
    await settled()
    assert fightlog.decided_hook is not None
    assert game.bot.store.runtime_get(veterans.KEY_SINCE)
    fightlog.configure_archive(None)
