"""The "Echa rozmów" event (features/echoes.py, cogs/echoes.py; owner, 2026-12-01)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import time
from datetime import datetime, timedelta, timezone

import discord
import pytest

from altermmo.bot import Stores
from altermmo.cogs import echoes as echoes_cog
from altermmo.core import challenge, clock, io
from altermmo.core.state import BossPhase, EventType
from altermmo.features import boss_cycle, echoes, hub, items, pets, shortcuts

from fakes import FakeMessage, open_dm
from test_daily import make_ctx, run_checks
from test_items import stored
from test_pets import owner_row

#: The module's own roll (taken at import: the autouse fixture replaces ``echoes.roll`` in every test).
REAL_ROLL = echoes.roll

SCROLL = {"emoji": "📜", "reward": "scrolls", "count": 1, "weight": 30, "name": "Zwój odrodzenia"}
SHARDS = {"emoji": "🧩", "reward": "shards", "count": 3, "weight": 30, "name": "3 Fragmenty zwojów"}
BAIT = {"emoji": "🪤", "reward": "bait", "count": 1, "weight": 15}
DOVE = {"emoji": "🕊️", "reward": "revive_scroll", "count": 1, "weight": 10}

#: The numbers the tests rely on (their own: a retune of the shipped file must not turn them red).
BASE = {
    "enabled": True, "window_minutes": 30, "messages_more_than": 30, "min_authors": 4, "chance_percent": 30,
    "roll_every_minutes": 5, "duration_seconds": 60, "emojis_base": 5, "emojis_max": 8, "emojis_min": 4,
    "host_pool": 40, "host_min_age_seconds": 60, "progress_every_seconds": 0, "rewards": [SCROLL],
}


@pytest.fixture
def rules(monkeypatch, tmp_path):
    """``rules(**changes)`` writes the test's own ``echoesConfig.json`` (``BASE`` with ``changes``)."""
    path = tmp_path / "echoesConfig.json"
    monkeypatch.setattr(echoes, "CONFIG_FILE", path)

    def write(**changes):
        path.write_text(json.dumps({**BASE, **changes}, ensure_ascii=False), encoding="utf-8")
        echoes._cache = None
        config, problem = echoes.load_config()
        return config if problem is None else problem

    write()
    return write


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(echoes, "WATCH_EVERY", 0.01)
    monkeypatch.setattr(echoes, "FIGHT_POLL", 0.01)
    monkeypatch.setattr(echoes, "PICTURES_DIR", echoes.PICTURES_DIR / "nothing-here")


@pytest.fixture
def moment(monkeypatch):
    """The trigger's clock, moved by hand: ``moment[0] += 300``."""
    now = [1000.0]
    monkeypatch.setattr(echoes, "_now", lambda: now[0])
    return now


@pytest.fixture
async def cog(game):
    await game.bot.add_cog(echoes_cog.EchoesCog(game.bot))
    return game.bot.get_cog("Echoes")


@pytest.fixture
def started_calls(monkeypatch):
    """The trigger's starts, recorded instead of run (``[authors, ...]``)."""
    calls = []

    async def start_quietly(bot, authors):
        calls.append(authors)

    monkeypatch.setattr(echoes, "_start_quietly", start_quietly)
    return calls


@pytest.fixture
def rolls(monkeypatch):
    """Every roll (``[chance, ...]``); ``rolls.hit = True`` makes them hit."""
    made = []

    class Rolls(list):
        hit = False

    made = Rolls()

    def roll(chance_percent):
        made.append(chance_percent)
        return made.hit

    monkeypatch.setattr(echoes, "roll", roll)
    return made


def post(game, member, content="hej", *, age: float = 120.0, dispatch: bool = True) -> FakeMessage:
    """``member`` writes on the boss channel; the message is ``age`` seconds old (Discord's stamp)."""
    message = FakeMessage(game.channel, member, content)
    message.created_at = datetime.now(timezone.utc) - timedelta(seconds=age)
    message._state = None  # (discord.py's command lookup reads it)
    game.channel.messages.append(message)
    if dispatch:
        game.bot.dispatch("message", message)
    return message


async def chat(game, members, count: int, **kwargs) -> list[FakeMessage]:
    sent = [post(game, members[index % len(members)], f"wiadomość {index}", **kwargs) for index in range(count)]
    await game.settle()
    return sent


@contextlib.contextmanager
def typed_fight(game):
    """A typed fight is on the boss channel for the block (``challenge.fight_on``)."""
    challenge._rounds_running[game.channel.id] = challenge._rounds_running.get(game.channel.id, 0) + 1
    try:
        yield
    finally:
        challenge._rounds_running.pop(game.channel.id, None)
        challenge._fight_seen.pop(game.channel.id, None)


async def until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


def players(game, number: int):
    return [game.add_member(f"Gracz{index}") for index in range(number)]


def hosts(game) -> list[FakeMessage]:
    return [message for message in game.channel.messages if message.reactions]


def announcement(game) -> FakeMessage:
    return next(message for message in game.channel.sent if message.embeds and message.embeds[0].title == echoes.TITLE)


def with_panel(game) -> None:
    bot = game.bot
    bot.store.runtime_set(hub.panel_key(bot, bot.ids.boss_channel), {"channel": bot.ids.boss_channel, "message": 42})


async def started(game, *members, messages: int = 8, **kwargs) -> echoes.Event:
    """Put ``messages`` old player messages on the channel and start the event (forced); returns it."""
    members = members or tuple(players(game, 4))
    for index in range(messages):
        post(game, members[index % len(members)], f"stara wiadomość {index}", dispatch=False)
    reason = await echoes.start(game.bot, forced=True, **kwargs)
    assert reason is None, reason
    return echoes.current()


async def find_all(game, event, finders) -> None:
    for index, echo in enumerate(event.echoes):
        game.react(echo.message, finders[index % len(finders)], echo.reward.emoji)
        await game.settle()


# -- the config ----------------------------------------------------------------------------

def test_the_shipped_config_has_the_owners_numbers():
    echoes._cache = None
    config, problem = echoes.load_config()
    assert problem is None
    assert (config.enabled, config.window_minutes, config.messages_more_than, config.min_authors) == (True, 30, 30, 4)
    assert (config.chance_percent, config.roll_every_minutes, config.duration_seconds) == (30, 5, 60)
    assert (config.emojis_base, config.emojis_max, config.emojis_min) == (5, 8, 4)
    assert (config.host_pool, config.host_min_age_seconds) == (40, 60)
    table = [(reward.emoji, reward.reward, reward.count, reward.weight, reward.name) for reward in config.rewards]
    assert table == [("📜", "scrolls", 1, 30, "Zwój odrodzenia"), ("🧩", "shards", 3, 30, "3 Fragmenty zwojów"),
                     ("🪤", items.BAIT, 1, 15, "Przynęta"), ("🕊️", items.REVIVE_SCROLL, 1, 10, "Zwój wskrzeszenia"),
                     ("🪢", items.ROPE, 1, 8, "Lina sztygara"), ("🗝️", items.TOWER_KEY, 1, 5, "Klucz do wieży"),
                     ("✨", items.DUST, 1, 2, "Nieuchwytny pył")]


def test_emoji_count_follows_the_authors():
    config, _ = echoes.parse(BASE)
    assert [config.emoji_count(authors) for authors in (0, 4, 5, 6, 7, 8, 30)] == [5, 5, 6, 7, 8, 8, 8]


@pytest.mark.parametrize("changes, fragment", [
    ({"surprise": 1}, "`surprise`: nieznany klucz"),
    ({"chance_percent": 101}, "`chance_percent`"),
    ({"chance_percent": True}, "`chance_percent`"),
    ({"messages_more_than": 30.5}, "`messages_more_than`"),
    ({"enabled": "tak"}, "`enabled`"),
    ({"emojis_min": 6}, "emojis_min"),
    ({"rewards": []}, "`rewards`"),
    ({"rewards": [{**SCROLL, "reward": "gold"}]}, "`rewards[1].reward`"),
    ({"rewards": [{**SCROLL, "reward": items.SUMMON_SCROLL}]}, "`rewards[1].reward`"),
    ({"rewards": [{**SCROLL, "count": 0}]}, "`rewards[1].count`"),
    ({"rewards": [{**SCROLL, "weight": -1}]}, "`rewards[1].weight`"),
    ({"rewards": [{**SCROLL, "weight": 0}]}, "wagę większą od 0"),
    ({"rewards": [SCROLL, {**BAIT, "emoji": "📜"}]}, "inną emotkę"),
    ({"rewards": [{**SCROLL, "emoji": ""}]}, "`rewards[1].emoji`"),
    ({"rewards": [{**SCROLL, "extra": 1}]}, "`rewards[1].extra`"),
    ({"duration_seconds": 5}, "`duration_seconds`"),
    ({"duration_seconds": "60"}, "`duration_seconds`"),
    ({"duration_minutes": 1}, "`duration_minutes`: nieznany klucz"),     # (the old key: seconds now)
])
def test_a_wrong_config_is_refused(changes, fragment):
    config, problems = echoes.parse({**BASE, **changes})
    assert config is None and any(fragment in problem for problem in problems), problems


def test_a_missing_key_is_refused():
    raw = dict(BASE)
    del raw["window_minutes"]
    config, problems = echoes.parse(raw)
    assert config is None and problems == ["brak `window_minutes`"]


def test_names_default_to_the_items(rules):
    config = rules(rewards=[{"emoji": "🪤", "reward": "bait", "count": 2, "weight": 1},
                            {"emoji": "🧩", "reward": "shards", "count": 3, "weight": 1},
                            {"emoji": "📜", "reward": "scrolls", "count": 1, "weight": 1}])
    assert [reward.name for reward in config.rewards] == ["2× Przynęty", "3× Fragmenty zwojów", "Zwój odrodzenia"]


def test_the_file_is_read_again_when_it_changes(rules):
    assert echoes.load_config()[0].chance_percent == 30
    echoes.CONFIG_FILE.write_text(json.dumps({**BASE, "chance_percent": 55, "rewards": [SCROLL, BAIT]}),
                                  encoding="utf-8")
    config, problem = echoes.load_config()
    assert problem is None and config.chance_percent == 55 and len(config.rewards) == 2


def test_an_unreadable_or_missing_file_switches_the_event_off(rules, tmp_path):
    echoes.CONFIG_FILE.write_text("{nie json", encoding="utf-8")
    echoes._cache = None
    assert echoes.load_config() == (None, "nie da się go odczytać (JSONDecodeError)")
    assert echoes.load_config(tmp_path / "missing.json") == (None, "pliku nie ma")


async def test_a_broken_config_means_no_event_and_the_owner_is_told_once(game, cog, rules, moment, rolls,
                                                                        started_calls):
    rolls.hit = True
    rules(chance_percent=500)
    await chat(game, players(game, 5), 40)
    await asyncio.sleep(0.05)
    assert rolls == [] and started_calls == []
    told = [line for line in game.bot.owner_log if "echoesConfig.json" in line]
    assert len(told) == 1 and "chance_percent" in told[0]
    assert await echoes.start(game.bot, forced=True) == echoes.WHY_CONFIG


# -- the trigger ---------------------------------------------------------------------------

async def test_only_the_players_own_chat_on_the_boss_channel_counts(game, cog, rules, moment):
    ala = game.add_member("Ala")
    post(game, ala, "hej")
    post(game, ala, "!polowanie")                      # a command
    post(game, game.bot.fake_user, "bot mówi")         # the bot
    post(game, game.add_member("Bot2"), "")            # nothing written
    other = FakeMessage(game.log_channel, ala, "gdzie indziej")
    game.bot.dispatch("message", other)                # another channel
    private = open_dm(ala, game.bot)
    game.bot.dispatch("message", FakeMessage(private, ala, "prywatnie"))   # a DM: never
    await game.settle()
    assert echoes._chatter.stats(moment[0], 1800) == (1, 1)
    # While a typed fight is on, a message is most likely the word of a round: not counted, never a host.
    with typed_fight(game):
        answer = post(game, ala, "unik")
        await game.settle()
    assert echoes._chatter.stats(moment[0], 1800) == (1, 1)
    assert answer.id in echoes._chatter.fight_ids


async def test_more_than_thirty_messages_of_four_players_roll(game, cog, rules, moment, rolls, started_calls):
    four = players(game, 4)
    await chat(game, four, 30)
    assert rolls == []                                 # 30 is not "more than 30"
    await chat(game, four, 1)
    assert rolls == [30]
    assert started_calls == []                         # the roll missed


async def test_three_players_are_not_enough(game, cog, rules, moment, rolls):
    await chat(game, players(game, 3), 60)
    assert rolls == []


async def test_the_window_slides(game, cog, rules, moment, rolls):
    four = players(game, 4)
    await chat(game, four, 20)
    moment[0] += 31 * 60                               # those 20 fall out of the window
    await chat(game, four, 20)
    assert rolls == []
    assert echoes._chatter.stats(moment[0], 1800) == (20, 4)
    await chat(game, four, 11)
    assert rolls == [30]


async def test_a_hit_starts_the_event_with_the_windows_authors(game, cog, rules, moment, rolls, started_calls):
    rolls.hit = True
    await chat(game, players(game, 6), 31)
    await asyncio.sleep(0.01)
    assert rolls == [30] and started_calls == [6]


async def test_at_most_one_roll_per_five_minutes(game, cog, rules, moment, rolls, started_calls):
    four = players(game, 4)
    await chat(game, four, 31)
    await chat(game, four, 10)
    assert rolls == [30]
    moment[0] += 299
    await chat(game, four, 1)
    assert rolls == [30]
    moment[0] += 1
    await chat(game, four, 1)
    assert rolls == [30, 30]


async def test_no_roll_while_the_channel_is_not_free(game, cog, rules, moment, rolls, started_calls):
    four = players(game, 4)
    with game.bot.state.hold_busy("hunt"):
        await chat(game, four, 40)
    assert rolls == [] and echoes._chatter.last_roll is None   # (the five minutes did not start)
    await chat(game, four, 1)
    assert rolls == [30]


async def test_once_a_day_also_after_a_restart(game_db, cog, rules, moment, rolls, quick):
    game = game_db
    rolls.hit = True
    four = players(game, 4)
    for index in range(8):
        post(game, four[index % 4], f"stara {index}", dispatch=False)
    await chat(game, four, 31)
    await until(lambda: echoes.current() is not None and echoes.current().announcement is not None)
    today = clock.now().date().isoformat()
    assert game.bot.store.runtime_get(echoes.DAY_KEY) == today
    assert Stores(game.bot.store.data_dir).runtime_get(echoes.DAY_KEY) == today   # kept on the disk
    await echoes.stop()
    game.bot.state.close_event()
    echoes.reset()                                       # (the run after a restart: an empty window)
    rolls.clear()
    await chat(game, four, 40)
    assert rolls == []                                   # not today any more
    assert await echoes.start(game.bot) == echoes.WHY_TODAY
    game.bot.store.runtime_set(echoes.DAY_KEY, "2020-01-01")
    moment[0] += 600
    rolls.hit = False
    await chat(game, four, 1)
    assert rolls == [30]


async def test_switched_off_in_the_config(game, cog, rules, moment, rolls):
    rules(enabled=False)
    await chat(game, players(game, 5), 40)
    assert rolls == []
    assert await echoes.start(game.bot) == echoes.WHY_OFF


def test_the_roll_hits_by_its_chance(monkeypatch):
    monkeypatch.setattr(echoes, "_rng", random.Random(7))
    hits = sum(REAL_ROLL(30) for _ in range(10000))
    assert 2700 < hits < 3300
    assert not REAL_ROLL(0)


# -- when it may start ---------------------------------------------------------------------

async def test_why_not_free(game):
    bot, channel = game.bot, game.channel
    state = bot.state
    assert echoes.why_not_free(bot, channel) is None
    for phase in (BossPhase.PRE_SPAWN, BossPhase.ENGAGED, BossPhase.FIGHTING):
        await state.set_boss_phase(phase)
        assert echoes.why_not_free(bot, channel) == echoes.WHY_BOSS, phase
    for phase in (BossPhase.IDLE, BossPhase.SCHEDULED, BossPhase.WAITING, BossPhase.VISIBLE):
        await state.set_boss_phase(phase)
        assert echoes.why_not_free(bot, channel) is None, phase
    with state.hold_busy("tower"):
        assert echoes.why_not_free(bot, channel) == echoes.WHY_BUSY.format(owner="tower")
    state.open_event(EventType.MERCHANT)
    assert echoes.why_not_free(bot, channel) == echoes.WHY_EVENT
    state.close_event()
    with typed_fight(game):
        assert echoes.why_not_free(bot, channel) == echoes.WHY_FIGHT


@pytest.mark.parametrize("blocker", ["busy", "fight", "boss", "event"])
async def test_a_forced_start_still_needs_a_free_channel(game, rules, blocker):
    for index in range(8):
        post(game, game.add_member(f"G{index}"), "stara", dispatch=False)
    state = game.bot.state
    if blocker == "fight":
        challenge._rounds_running[game.channel.id] = 1
    elif blocker == "boss":
        await state.set_boss_phase(BossPhase.FIGHTING)
    elif blocker == "event":
        state.open_event(EventType.CHEST)
    if blocker == "busy":
        with state.hold_busy("hunt"):
            reason = await echoes.start(game.bot, forced=True)
    else:
        reason = await echoes.start(game.bot, forced=True)
    assert reason is not None
    assert hosts(game) == [] and echoes.current() is None
    assert not game.channel.ever_sent(echoes.TITLE)


# -- the start -----------------------------------------------------------------------------

async def test_emojis_go_under_different_eligible_messages_only(game_db, rules, quick):
    game = game_db
    four = players(game, 4)
    good = [post(game, four[index % 4], f"dobra {index}", dispatch=False) for index in range(5)]
    post(game, four[0], "!polowanie", dispatch=False)                 # a command
    post(game, game.bot.fake_user, "bot", dispatch=False)             # the bot
    young = post(game, four[1], "świeża", age=10, dispatch=False)     # younger than a minute
    pinned = post(game, four[2], "przypięta", dispatch=False)
    pinned.pinned = True
    answer = post(game, four[3], "unik", dispatch=False)
    echoes._chatter.fight_ids.append(answer.id)                       # written during a fight
    reason = await echoes.start(game.bot, forced=True)
    assert reason is None
    event = echoes.current()
    assert sorted(echo.message_id for echo in event.echoes) == sorted(message.id for message in good)
    assert all(message.reactions == [event.by_message(message.id).reward.emoji] for message in good)
    assert young.reactions == pinned.reactions == answer.reactions == []
    assert event.total == 5


async def test_the_number_of_emojis_follows_the_players(game_db, rules, quick):
    game = game_db
    event = await started(game, messages=20, authors=7)
    assert event.total == 8
    assert len({echo.message_id for echo in event.echoes}) == 8


async def test_fewer_messages_fewer_emojis(game_db, rules, quick):
    event = await started(game_db, messages=6, authors=8)
    assert event.total == 6


async def test_only_the_last_forty_messages_may_hold_one(game_db, rules, quick):
    game = game_db
    rules(host_pool=5)
    four = players(game, 4)
    old = [post(game, four[0], f"dawna {index}", dispatch=False) for index in range(10)]
    recent = [post(game, four[1], f"nowa {index}", dispatch=False) for index in range(5)]
    assert await echoes.start(game.bot, forced=True) is None
    assert {echo.message_id for echo in echoes.current().echoes} == {message.id for message in recent}
    assert all(not message.reactions for message in old)


async def test_below_four_messages_no_event(game_db, rules, quick):
    game = game_db
    four = players(game, 4)
    for index in range(3):
        post(game, four[index], "mało", dispatch=False)
    reason = await echoes.start(game.bot, forced=True)
    assert reason == echoes.WHY_FEW.format(have=3, need=4)
    assert hosts(game) == [] and echoes.current() is None
    assert not game.channel.ever_sent(echoes.TITLE)
    assert game.bot.store.runtime_get(echoes.DAY_KEY) is None
    assert not game.bot.state.event_alive and not game.bot.state.busy


async def test_a_message_deleted_before_its_emoji_is_skipped(game_db, rules, quick):
    game = game_db
    four = players(game, 4)
    messages = [post(game, four[index % 4], f"w {index}", dispatch=False) for index in range(6)]
    messages[0].deleted = True                        # gone, but still in the history Discord gave
    assert await echoes.start(game.bot, forced=True) is None
    event = echoes.current()
    assert event.total == 5 and messages[0].id not in {echo.message_id for echo in event.echoes}


async def test_the_announcement(game_db, rules, quick):
    game = game_db
    event = await started(game)
    message = announcement(game)
    embed = message.embeds[0]
    assert embed.title == "🔮 Echa rozmów"
    assert embed.description.startswith("*Wasze słowa odbiły się echem... i coś w nich utknęło.*\n\n")
    for line in ("👀 Pod **niektórymi** wcześniejszymi wiadomościami pojawiły się emotki.",
                 "👆 Kliknij emotkę jako **pierwszy**, żeby ją zgarnąć.",
                 "🤝 Nagrody dostaniecie, gdy znajdziecie **wszystkie**.",
                 "⏳ Macie na to **minutę** - koniec <t:"):
        assert line in embed.description
    assert embed.footer.text == "Znalezione: 0/5"
    assert message.files == [] and not embed.image.url
    assert message.view is None
    # Hosts first, then the announcement.
    assert all(host.id < message.id for host in hosts(game))
    assert event.announcement is message


async def test_the_announcement_shows_the_owners_picture(game_db, rules, quick, monkeypatch, tmp_path):
    folder = tmp_path / "echoes-pictures"
    folder.mkdir()
    (folder / "0.png").write_bytes(b"\x89PNG picture")
    monkeypatch.setattr(echoes, "PICTURES_DIR", folder)
    await started(game_db)
    message = announcement(game_db)
    assert message.files == ["0.png"] and message.embeds[0].image.url == "attachment://0.png"


async def test_the_minute_starts_once_every_emoji_is_placed(game_db, rules, quick, short_timeouts, monkeypatch):
    """Owner (2026-12-01, later): one minute, counted from the announcement on - reactions go first."""
    game = game_db
    rules(duration_seconds=200)                             # 0.2 s with the short timeouts
    original = FakeMessage.add_reaction
    busy_while_placing, ticks = [], []

    async def slow_reaction(message, emoji):
        busy_while_placing.append(game.bot.state.busy_owner)
        await asyncio.sleep(0.06)                           # Discord's rate limit
        await original(message, emoji)

    async def ticker():                                     # the rest of the bot goes on meanwhile
        while True:
            ticks.append(1)
            await asyncio.sleep(0.01)

    monkeypatch.setattr(FakeMessage, "add_reaction", slow_reaction)
    tick = asyncio.ensure_future(ticker())
    try:
        began = asyncio.get_running_loop().time()
        event = await started(game)
    finally:
        tick.cancel()
    placed = asyncio.get_running_loop().time()
    assert placed - began >= 5 * 0.05                       # (Windows' timer may wake a little early)
    assert len(ticks) >= 10                                 # never blocked the loop
    assert busy_while_placing == [echoes.BUSY_OWNER] * 5 and not game.bot.state.busy
    assert event.deadline >= placed + 0.2 - 0.02            # the whole time is still ahead
    assert echoes.current() is event and not event.over
    message = announcement(game)
    assert all(host.id < message.id for host in hosts(game))
    await until(lambda: echoes.current() is None)            # and then it is up
    assert asyncio.get_running_loop().time() >= placed + 0.18


async def test_a_hanging_reaction_is_given_up_and_taken_back(game_db, rules, quick, monkeypatch):
    game = game_db
    monkeypatch.setattr(echoes, "REACTION_TIMEOUT", 0.05)
    four = players(game, 4)
    for index in range(6):
        post(game, four[index % 4], f"w {index}", dispatch=False)
    tried = []
    original = FakeMessage.add_reaction

    async def maybe_hang(message, emoji):
        tried.append(message)
        if len(tried) == 1:
            await asyncio.sleep(30)                         # a reaction Discord never confirms
        await original(message, emoji)

    monkeypatch.setattr(FakeMessage, "add_reaction", maybe_hang)
    assert await echoes.start(game.bot, forced=True) is None
    event = echoes.current()
    stuck = tried[0]
    assert event.total == 5 and stuck.id not in {echo.message_id for echo in event.echoes}
    await until(lambda: stuck.removed_reactions)            # (in case it shows up after all)
    assert stuck.removed_reactions[0][1] == game.bot.fake_user.id


async def test_the_reactions_never_hold_the_channel_long(game_db, rules, quick, monkeypatch):
    game = game_db
    monkeypatch.setattr(echoes, "PLACEMENT_BUDGET", 0.15)
    original = FakeMessage.add_reaction

    async def slow_reaction(message, emoji):
        await asyncio.sleep(0.06)
        await original(message, emoji)

    monkeypatch.setattr(FakeMessage, "add_reaction", slow_reaction)
    four = players(game, 4)
    for index in range(8):
        post(game, four[index % 4], f"w {index}", dispatch=False)
    began = asyncio.get_running_loop().time()
    reason = await echoes.start(game.bot, forced=True)
    assert asyncio.get_running_loop().time() - began < 1.0
    assert reason is not None and reason.startswith("za mało wiadomości")
    assert not game.bot.state.busy and not game.bot.state.event_alive and echoes.current() is None
    assert not game.channel.ever_sent(echoes.TITLE)
    await until(lambda: hosts(game) == [])                  # the placed ones are taken back


@pytest.mark.parametrize("attack", ["typed fight", "boss attacked"])
async def test_a_fight_begun_while_the_emojis_were_placed_gets_no_announcement(game_db, rules, quick, monkeypatch,
                                                                               attack):
    """Review 2026-12-01: an unclaimed boss may be attacked during the (rate-limited) placing - the event
    must not post its announcement into the fight; the emojis go."""
    game = game_db
    state = game.bot.state
    await state.set_boss_phase(BossPhase.VISIBLE)                # (a boss stands unclaimed: the event may start)
    original = FakeMessage.add_reaction
    placed = []

    async def reaction(message, emoji):
        await original(message, emoji)
        placed.append(message)
        if len(placed) == 5:                                     # the last emoji: the summoner attacks now
            if attack == "typed fight":
                challenge._rounds_running[game.channel.id] = 1
            else:
                await state.set_boss_phase(BossPhase.ENGAGED)

    monkeypatch.setattr(FakeMessage, "add_reaction", reaction)
    four = players(game, 4)
    for index in range(8):
        post(game, four[index % 4], f"w {index}", dispatch=False)
    try:
        reason = await echoes.start(game.bot, forced=True)
        assert reason == (echoes.WHY_FIGHT if attack == "typed fight" else echoes.WHY_BOSS)
        assert not game.channel.ever_sent(echoes.TITLE) and echoes.current() is None
        assert not state.event_alive and state.busy_owner != echoes.BUSY_OWNER
        await until(lambda: hosts(game) == [])                   # the placed ones are taken back
    finally:
        challenge._rounds_running.pop(game.channel.id, None)
        challenge._fight_seen.pop(game.channel.id, None)


async def test_a_retried_last_line_waits_for_a_fight_begun_meanwhile(game_db, cog, rules, quick, monkeypatch):
    """Review 2026-12-01: the channel is given back before the last line - a retry after a Discord error
    must not land between the prompts of a fight that began meanwhile."""
    game = game_db
    event = await started(game)
    send = io.send
    tries = []

    async def flaky(destination, content=None, **kwargs):
        if destination is game.channel and "Echa ucichły" in str(content):
            tries.append(challenge.fight_on(game.channel))
            if len(tries) == 1:                                  # Discord fails once; a hunt starts meanwhile
                challenge._rounds_running[game.channel.id] = 1
                raise discord.DiscordServerError(FakeResponse(503), "test: Discord down")
        return await send(destination, content, **kwargs)

    class FakeResponse:
        def __init__(self, status):
            self.status, self.reason = status, "x"

    monkeypatch.setattr(io, "send", flaky)
    monkeypatch.setattr(echoes, "POST_PATIENCE", 30.0)
    game.channel.dispatch_deletes = True
    try:
        await io.clear_channel(game.channel)                     # the event fails: "🔮 Echa ucichły..."
        await until(lambda: len(tries) == 1)
        await asyncio.sleep(1.3)                                 # (the retry's first pause is a second)
        assert len(tries) == 1 and not game.channel.ever_sent("Echa ucichły")
    finally:
        challenge._rounds_running.pop(game.channel.id, None)
        challenge._fight_seen.pop(game.channel.id, None)
    await until(lambda: echoes.current() is None)
    assert tries == [False, False] and game.channel.sent[-1].content.startswith("🔮 Echa ucichły")
    assert not event.granted


async def test_a_slow_announcement_shows_its_end_again(game_db, rules, quick, monkeypatch):
    game = game_db
    monkeypatch.setattr(echoes, "RESTAMP_AFTER", 0.03)
    send = io.send

    async def slow_send(*args, **kwargs):
        await asyncio.sleep(0.06)
        return await send(*args, **kwargs)

    monkeypatch.setattr(io, "send", slow_send)
    before = datetime.now(timezone.utc)
    event = await started(game)
    posted = asyncio.get_running_loop().time()
    assert event.restamp and event.ends_at >= before + timedelta(seconds=60.05)
    assert event.deadline >= posted + 60 - 0.05
    await until(lambda: announcement(game).edits)
    assert "Macie na to **minutę** - koniec <t:" in announcement(game).embeds[0].description


def test_the_time_in_polish():
    # (Owner, 2026-12-01 later: one minute - "Macie na to **minutę**".)
    assert echoes.duration_text(60) == "minutę"
    assert [echoes.duration_text(60 * n) for n in (2, 4, 5, 12, 15, 22, 25)] == [
        "2 minuty", "4 minuty", "5 minut", "12 minut", "15 minut", "22 minuty", "25 minut"]
    assert [echoes.duration_text(n) for n in (1, 30, 32, 45, 90, 112)] == [
        "1 sekundę", "30 sekund", "32 sekundy", "45 sekund", "90 sekund", "112 sekund"]


async def test_while_it_runs_it_is_an_open_event(game_db, rules, quick):
    game = game_db
    await started(game)
    state, cycle = game.bot.state, game.bot.boss_cycle
    assert state.event_alive and state.event_type is EventType.ECHOES
    assert not state.busy                                   # (hunts, the tower, the stable work)
    assert not state.free_for_activity                      # the event loop skips its slot, the tournament waits
    assert cycle.open_event_in_the_way() == boss_cycle.OPEN_EVENT   # a summoned boss waits
    assert not cycle.activity_in_the_way()
    assert echoes.why_not_free(game.bot, game.channel) == echoes.WHY_RUNNING
    assert game.bot.store.runtime_get(echoes.RUNNING_KEY)["messages"]


async def test_the_events_loop_does_not_close_it(game_db, rules, quick):
    from altermmo.cogs import events as events_cog

    game = game_db
    await started(game)
    cog = events_cog.EventsCog(game.bot)
    assert await cog.run_one_event() is None
    assert game.bot.state.event_type is EventType.ECHOES and game.bot.state.event_alive


async def test_the_rewards_are_drawn_by_weight(game_db, rules, quick, monkeypatch):
    rules(rewards=[SCROLL, SHARDS, BAIT, DOVE])
    seen = []

    class Rigged(random.Random):
        def choices(self, population, weights=None, *, k=1):
            seen.append(([reward.reward for reward in population], list(weights), k))
            return [population[2]] * k

    monkeypatch.setattr(echoes, "_rng", Rigged(3))
    event = await started(game_db)
    assert seen == [(["scrolls", "shards", items.BAIT, items.REVIVE_SCROLL], [30, 30, 15, 10], 5)]
    assert {echo.reward.reward for echo in event.echoes} == {items.BAIT}


async def test_without_the_item_store_only_scrolls_and_fragments(game_db, rules, quick, monkeypatch):
    rules(rewards=[SCROLL, BAIT, DOVE])

    async def no_store(bot):
        return False

    monkeypatch.setattr(echoes, "_items_ready", no_store)
    event = await started(game_db)
    assert {echo.reward.reward for echo in event.echoes} == {"scrolls"}


# -- claims --------------------------------------------------------------------------------

async def test_the_first_click_wins(game_db, cog, rules, quick):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    event = await started(game)
    echo = event.echoes[0]
    game.react(echo.message, ala, echo.reward.emoji)
    await game.settle()
    game.react(echo.message, ola, echo.reward.emoji)
    await game.settle()
    assert echo.claimer is ala and event.found == 1
    await until(lambda: announcement(game).embeds[0].footer.text == "Znalezione: 1/5")
    assert echo.message.reactions == [echo.reward.emoji]     # the bot's own reaction stays


async def test_two_clicks_at_the_same_moment(game_db, rules, quick):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    event = await started(game)
    echo = event.echoes[0]

    def payload(member):
        return type("P", (), dict(message_id=echo.message_id, user_id=member.id, member=member,
                                  emoji=discord.PartialEmoji(name=echo.reward.emoji)))()

    results = await asyncio.gather(echoes.claim(game.bot, payload(ala)), echoes.claim(game.bot, payload(ola)))
    assert sorted(results) == [False, True]
    assert echo.claimer in (ala, ola) and event.found == 1


async def test_the_bots_own_reaction_and_other_bots_take_nothing(game_db, cog, rules, quick):
    game = game_db
    event = await started(game)
    echo = event.echoes[0]
    game.react(echo.message, game.bot.fake_user, echo.reward.emoji)
    other_bot = game.add_member("InnyBot")
    other_bot.bot = True
    game.react(echo.message, other_bot, echo.reward.emoji)
    await game.settle()
    assert echo.claimer is None and event.found == 0


async def test_other_emojis_and_other_messages_take_nothing(game_db, cog, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    echo = event.echoes[0]
    game.react(echo.message, ala, "😀")                          # another emoji under a host
    stranger = next(message for message in game.channel.messages
                    if message.author is not game.bot.fake_user and not message.reactions)
    game.react(stranger, ala, echo.reward.emoji)               # the emoji under another message
    game.react(announcement(game), ala, echo.reward.emoji)     # ... under the announcement
    await game.settle()
    assert event.found == 0


async def test_the_variation_selector_does_not_matter(game_db, cog, rules, quick):
    game = game_db
    rules(rewards=[DOVE])
    ala = game.add_member("Ala")
    event = await started(game)
    echo = event.echoes[0]
    game.react(echo.message, ala, "🕊")                          # Discord may drop U+FE0F
    await game.settle()
    assert echo.claimer is ala


async def test_a_fallen_hunter_takes_nothing(game_db, cog, rules, quick):
    game = game_db
    fallen = game.add_member("Upadły", roles=[game.bot.ids.dead_hunter_role])
    game.channel.silenced_roles.add(game.bot.ids.dead_hunter_role)
    event = await started(game)
    echo = event.echoes[0]
    game.react(echo.message, fallen, echo.reward.emoji)
    await game.settle()
    assert echo.claimer is None


async def test_one_player_may_take_them_all(game_db, cog, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    await find_all(game, event, [ala])
    await until(lambda: echoes.current() is None)
    assert all(echo.claimer is ala for echo in event.echoes)
    lines = game.channel.sent[-1].embeds[0].description.split("\n")
    assert f"<@{ala.id}> - 📜 Zwój odrodzenia ×5" in lines
    assert lines[-1] == items.DROP_HINT                                     # (one player: "Twoje przedmioty")
    assert (await owner_row(game.bot.db, ala.id))["reroll_scroll"] == 5


# -- success -------------------------------------------------------------------------------

async def test_all_found_grants_everything_once_and_says_so(game_db, cog, rules, quick, monkeypatch):
    game = game_db
    with_panel(game)
    rules(rewards=[SCROLL, SHARDS, BAIT])
    rewards = [SCROLL, SHARDS, BAIT, SCROLL, BAIT]

    class Rigged(random.Random):
        def choices(self, population, weights=None, *, k=1):
            by_kind = {reward.reward: reward for reward in population}
            return [by_kind[entry["reward"]] for entry in rewards[:k]]

    monkeypatch.setattr(echoes, "_rng", Rigged(1))
    transactions = []
    real = game.bot.db.transaction

    def counted(*args, **kwargs):
        transactions.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(game.bot.db, "transaction", counted)
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    event = await started(game)
    finders = {0: ala, 1: ala, 2: ola, 3: ola, 4: ala}
    for index, echo in enumerate(event.echoes):
        game.react(echo.message, finders[index], echo.reward.emoji)
        await game.settle()
    await until(lambda: echoes.current() is None)
    by_reward = {}
    for index, echo in enumerate(event.echoes):
        by_reward.setdefault(finders[index].id, []).append(echo.reward.reward)
    expected = {}
    for player in (ala, ola):
        got = by_reward.get(player.id, [])
        expected[player.id] = (got.count("scrolls"), 3 * got.count("shards"), got.count(items.BAIT))
    assert len(transactions) == 1
    for player in (ala, ola):
        row = await owner_row(game.bot.db, player.id) or {"reroll_scroll": 0, "reroll_scroll_shard": 0}
        baits = await stored(game.bot.db, player.id, items.BAIT) or 0
        assert (row["reroll_scroll"], row["reroll_scroll_shard"], baits) == expected[player.id]
    # The summary: one line per player, the item hint (several players: the plural), "Wróć do Panelu gry".
    summary = game.channel.sent[-1]
    embed = summary.embeds[0]
    assert embed.title == "🔮 Echa rozmów ucichły"
    assert embed.description.startswith("*Wszystkie echa odnalezione. Słowa wracają do tych, którzy ich słuchali.*")
    for player in (ala, ola):
        assert f"<@{player.id}> - " in embed.description
    assert embed.description.rstrip().endswith("\n\nSwoje przedmioty zobaczycie w **!przedmioty**.")
    assert [button.label for button in summary.view.children] == [shortcuts.PANEL_LABEL]
    # The announcement shows the end; the event is closed and forgotten.
    final = announcement(game).embeds[0]
    assert final.footer.text == "Znalezione: 5/5" and echoes.DONE_LINE in final.description
    assert not game.bot.state.event_alive and game.bot.state.event_type is EventType.NONE
    assert game.bot.store.runtime_get(echoes.RUNNING_KEY) is None
    # A second grant of the same event gives nothing more.
    assert await echoes._grant(event) is True
    assert len(transactions) == 1


async def test_the_summary_lines(game_db, rules, quick):
    config, _ = echoes.parse({**BASE, "rewards": [SCROLL, BAIT]})
    scroll, bait = config.rewards
    assert echoes.rewards_text([scroll, bait, bait]) == "📜 Zwój odrodzenia, 🪤 Przynęta ×2"


async def test_the_summary_waits_for_a_typed_fight(game_db, cog, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    for echo in event.echoes[:-1]:
        game.react(echo.message, ala, echo.reward.emoji)
        await game.settle()
    challenge._rounds_running[game.channel.id] = 1            # a typed fight starts on the channel
    try:
        last = event.echoes[-1]
        game.react(last.message, ala, last.reward.emoji)
        await game.settle()
        await until(lambda: event.over)
        await until(lambda: event.granted)
        await asyncio.sleep(0.05)
        assert not game.channel.ever_sent(echoes.SUMMARY_TITLE)
        row = await owner_row(game.bot.db, ala.id)
        assert row["reroll_scroll"] == 5                     # granted already
        # Decided: the open event is over already (the events and a summoned boss need not wait).
        assert not game.bot.state.event_alive and game.bot.state.event_type is EventType.NONE
        assert echoes.current() is event                     # (but no second echoes meanwhile)
    finally:
        del challenge._rounds_running[game.channel.id]
    challenge._fight_seen.pop(game.channel.id, None)
    await until(lambda: game.channel.ever_sent(echoes.SUMMARY_TITLE))
    await until(lambda: echoes.current() is None)


async def test_progress_edits_wait_for_a_typed_fight(game_db, cog, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    message = announcement(game)
    challenge._rounds_running[game.channel.id] = 1
    try:
        game.react(event.echoes[0].message, ala, event.echoes[0].reward.emoji)
        await game.settle()
        await asyncio.sleep(0.05)
        assert message.edits == []
    finally:
        del challenge._rounds_running[game.channel.id]
    challenge._fight_seen.pop(game.channel.id, None)
    await until(lambda: message.embeds[0].footer.text == "Znalezione: 1/5")


async def test_progress_edits_are_throttled(game_db, cog, rules, quick):
    game = game_db
    rules(progress_every_seconds=0.3)
    ala = game.add_member("Ala")
    event = await started(game)
    message = announcement(game)
    for echo in event.echoes[:3]:
        game.react(echo.message, ala, echo.reward.emoji)
        await game.settle()
    await asyncio.sleep(0.1)
    assert message.edits == []                          # (the last edit - the post - was a moment ago)
    await until(lambda: message.embeds[0].footer.text == "Znalezione: 3/5")
    assert len(message.edits) == 1


async def test_a_failed_grant_is_never_repeated_and_the_owner_is_told(game_db, cog, rules, quick, monkeypatch):
    game = game_db
    calls = []

    async def broken(con, player_id, **numbers):
        calls.append(player_id)
        raise RuntimeError("baza")

    monkeypatch.setattr(pets, "add_items_in", broken)
    ala = game.add_member("Ala")
    event = await started(game)
    await find_all(game, event, [ala])
    await until(lambda: echoes.current() is None)
    assert calls == [ala.id]
    assert echoes.MSG_GRANT_FAILED in game.channel.sent[-1].embeds[0].description
    assert any("Echa rozmów: błąd przy wydawaniu nagród" in line and f"<@{ala.id}>" in line
               for line in game.bot.owner_log)


# -- failure -------------------------------------------------------------------------------

async def test_time_up_nothing_granted_and_the_reactions_go(game_db, cog, rules, quick, short_timeouts):
    game = game_db
    with_panel(game)
    rules(duration_seconds=300)                             # 0.3 s with the short timeouts
    ala = game.add_member("Ala")
    event = await started(game)
    taken = event.echoes[0]
    game.react(taken.message, ala, taken.reward.emoji)
    await game.settle()
    await until(lambda: echoes.current() is None)
    assert await owner_row(game.bot.db, ala.id) is None
    last = game.channel.sent[-1]
    assert last.content == ("🔮 Echa ucichły, zanim wszystkie zostały odnalezione (znalezione: 1/5). "
                            "Tym razem nikt nic nie dostaje.")
    assert [button.label for button in last.view.children] == [shortcuts.PANEL_LABEL]
    assert taken.message.reactions == [taken.reward.emoji]          # (found: stays)
    # (Taken back in the background: removing reactions is rate-limited as well.)
    await until(lambda: all(echo.message.removed_reactions for echo in event.echoes[1:]))
    for echo in event.echoes[1:]:
        assert echo.message.reactions == []
        assert echo.message.removed_reactions == [(echo.reward.emoji, game.bot.fake_user.id)]
    final = announcement(game).embeds[0]
    assert final.footer.text == "Znalezione: 1/5" and echoes.OVER_LINE in final.description
    assert not game.bot.state.event_alive
    # A click after the end takes nothing.
    late = event.echoes[1]
    game.react(late.message, ala, late.reward.emoji)
    await game.settle()
    assert late.claimer is None


async def test_the_boss_closing_the_event_ends_it(game_db, cog, rules, quick):
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    game.react(event.echoes[0].message, ala, event.echoes[0].reward.emoji)
    await game.settle()
    game.bot.state.close_event()                             # what the boss's spawn does
    await until(lambda: echoes.current() is None)
    assert game.channel.sent[-1].content.startswith("🔮 Echa ucichły, zanim wszystkie zostały odnalezione")
    assert await owner_row(game.bot.db, ala.id) is None


async def test_a_boss_appearing_ends_it(game_db, cog, rules, quick):
    game = game_db
    await game.bot.state.set_boss_phase(BossPhase.WAITING)
    event = await started(game)
    await game.bot.state.set_boss_phase(BossPhase.VISIBLE)
    await until(lambda: echoes.current() is None)
    assert event.over and not event.granted


async def test_a_boss_that_was_there_already_does_not_end_it(game_db, cog, rules, quick):
    game = game_db
    await game.bot.state.set_boss_phase(BossPhase.VISIBLE)
    event = await started(game)
    await game.bot.state.set_boss_phase(BossPhase.ENGAGED)
    await asyncio.sleep(0.05)
    assert echoes.current() is event and not event.over


async def test_a_deleted_host_ends_it(game_db, cog, rules, quick):
    game = game_db
    game.channel.dispatch_deletes = True
    ala = game.add_member("Ala")
    event = await started(game)
    found, lost = event.echoes[0], event.echoes[1]
    game.react(found.message, ala, found.reward.emoji)
    await game.settle()
    await found.message.delete()                             # found already: the event goes on
    await game.settle()
    await asyncio.sleep(0.03)
    assert echoes.current() is event and not event.over
    await lost.message.delete()
    await until(lambda: echoes.current() is None)
    assert not event.granted
    assert await owner_row(game.bot.db, ala.id) is None
    assert game.channel.sent[-1].content.startswith("🔮 Echa ucichły")


async def test_clearing_the_channel_ends_it(game_db, cog, rules, quick):
    game = game_db
    game.channel.dispatch_deletes = True
    event = await started(game)
    await io.clear_channel(game.channel)
    await until(lambda: echoes.current() is None)
    assert not event.granted
    assert game.channel.sent[-1].content.startswith("🔮 Echa ucichły")


async def test_the_last_line_waits_for_the_bosss_picture(game_db, cog, rules, quick):
    """The scheduled boss closes the event while it clears the channel: the line comes after its picture."""
    game = game_db
    event = await started(game)
    state = game.bot.state
    with state.hold_busy("boss-spawn"):
        state.close_event()                                  # what the boss's spawn does
        await until(lambda: event.over)
        await asyncio.sleep(0.05)
        assert not game.channel.ever_sent("Echa ucichły")
        boss_picture = await game.channel.send("boss")
    await until(lambda: echoes.current() is None)
    last = game.channel.sent[-1]
    assert last.content.startswith("🔮 Echa ucichły") and last.id > boss_picture.id


async def test_a_click_after_the_time_takes_nothing(game_db, rules, quick):
    """The time is up but the watch has not looked yet: the click is too late."""
    game = game_db
    ala = game.add_member("Ala")
    event = await started(game)
    echo = event.echoes[0]
    event.deadline = time.monotonic() - 0.001
    payload = type("P", (), dict(message_id=echo.message_id, user_id=ala.id, member=ala,
                                 emoji=discord.PartialEmoji(name=echo.reward.emoji)))()
    assert await echoes.claim(game.bot, payload) is False
    assert echo.claimer is None


async def test_a_restart_takes_back_the_reactions_left_behind(game_db, cog, rules, quick):
    game = game_db
    event = await started(game)
    note = game.bot.store.runtime_get(echoes.RUNNING_KEY)
    assert note["messages"] == [echo.message_id for echo in event.echoes]
    assert note["emojis"] == [echo.reward.emoji for echo in event.echoes]
    await echoes.stop()                                      # the process dies: nothing more of it runs
    game.bot.state.close_event()
    gone = event.echoes[0].message
    await gone.delete()                                      # (deleted meanwhile: simply skipped)
    assert echoes.after_restart(game.bot)
    await until(lambda: all(echo.message.removed_reactions for echo in event.echoes[1:]))
    for echo in event.echoes[1:]:
        assert echo.message.reactions == []
        assert echo.message.removed_reactions == [(echo.reward.emoji, game.bot.fake_user.id)]
    assert game.bot.store.runtime_get(echoes.RUNNING_KEY) is None


async def test_a_restart_loses_the_event_with_a_log_line(game, caplog):
    game.bot.store.runtime_set(echoes.RUNNING_KEY, {"started": "2026-12-01T20:00:00+00:00", "messages": [1, 2]})
    game.bot.store.runtime_set(echoes.DAY_KEY, clock.now().date().isoformat())
    with caplog.at_level("INFO", logger="altermmo.features.echoes"):
        await game.bot.add_cog(echoes_cog.EchoesCog(game.bot))
    assert "lost to a restart" in caplog.text
    assert game.bot.store.runtime_get(echoes.RUNNING_KEY) is None
    assert echoes.done_today(game.bot)                       # it counts as the day's event
    assert not echoes.after_restart(game.bot)


# -- !SpawnEcho ----------------------------------------------------------------------------

async def test_spawn_echo_is_for_administrators_and_starts_it(game_db, cog, rules, quick):
    game = game_db
    admin, ala = game.add_member("Admin"), game.add_member("Ala")
    game.bot.store.runtime_set(echoes.DAY_KEY, clock.now().date().isoformat())   # the daily cap is ignored
    for index in range(6):
        post(game, ala, f"stara {index}", dispatch=False)
    ctx = make_ctx(game, admin, "!SpawnEcho", channel=game.log_channel, admin=True)
    await run_checks(cog.spawn_echo, ctx)
    with pytest.raises(Exception):
        await run_checks(cog.spawn_echo, make_ctx(game, ala, "!SpawnEcho"))
    await cog.spawn_echo.callback(cog, ctx)
    assert echoes.current() is not None and echoes.current().total == 5
    assert game.log_channel.messages[-1].content == "🔮 Echa rozmów ruszyły na kanale gry (emotek: 5)."
    assert game.channel.ever_sent(echoes.TITLE)


async def test_spawn_echo_says_why_not(game_db, cog, rules, quick):
    game = game_db
    admin = game.add_member("Admin")
    ctx = make_ctx(game, admin, "!SpawnEcho", channel=game.log_channel, admin=True)
    await cog.spawn_echo.callback(cog, ctx)
    assert game.log_channel.messages[-1].content == echoes.MSG_SPAWN_REFUSED.format(
        reason=echoes.WHY_FEW.format(have=0, need=4))
    with game.bot.state.hold_busy("hunt"):
        await cog.spawn_echo.callback(cog, ctx)
    assert game.log_channel.messages[-1].content == echoes.MSG_SPAWN_REFUSED.format(
        reason=echoes.WHY_BUSY.format(owner="hunt"))


async def test_spawn_echo_is_registered_with_the_bot(game, monkeypatch):
    from altermmo import bot as bot_module

    assert "altermmo.cogs.echoes" in bot_module.EXTENSIONS
    monkeypatch.setattr(game.bot.supervisor, "start", lambda *args, **kwargs: None)
    await game.bot.load_extension("altermmo.cogs.echoes")
    command = game.bot.get_command("SpawnEcho")
    assert command is not None and command.cog is game.bot.get_cog("Echoes")
    assert any("has_permissions" in getattr(check, "__qualname__", "") for check in command.checks)
