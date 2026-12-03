"""The event pace follows how many players play (features/pace.py, owner 2026-12-01, variant "Hybryda")."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace

import discord
import pytest
from discord.ext import commands

import fakes
from altermmo import schema, settings
from altermmo.cogs import events as events_cog
from altermmo.core import clock
from altermmo.features import pace

NOW = datetime(2026, 12, 1, 20, 0, tzinfo=clock.UTC)
PRODUCTION = settings.Timings()


class Clock:
    """A clock the test moves: ``utcnow`` and ``monotonic`` advance together."""

    UTC = clock.UTC

    def __init__(self, start: datetime = NOW) -> None:
        self.now = start
        self.mono = 1000.0

    def utcnow(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


@pytest.fixture
def fake_clock(monkeypatch):
    moving = Clock()
    monkeypatch.setattr(pace, "clock", moving)
    return moving


@pytest.fixture
def writes(monkeypatch):
    """Every write of the table (instead of the database): ``(player_id, when)``."""
    done: list[tuple[int, datetime]] = []

    async def write(bot, player_id, when):
        done.append((player_id, when))
        return True

    monkeypatch.setattr(pace, "_write", write)
    return done


@pytest.fixture
def config_file(monkeypatch, tmp_path):
    """``config_file(data)`` writes the test's own eventPace.json (``data`` a dict or raw text)."""
    path = tmp_path / "eventPace.json"
    monkeypatch.setattr(pace, "CONFIG_FILE", path)
    monkeypatch.setattr(pace, "_reported", set())

    def write(data):
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    write(SHIPPED)
    return write


SHIPPED = json.loads((settings.CONFIG_DIR / "eventPace.json").read_text(encoding="utf-8"))


def bot_with(*moments: datetime, timings: settings.Timings = PRODUCTION):
    """A stand-in bot whose players were last active at ``moments`` (one player each)."""
    bot = SimpleNamespace(timings=timings, owner_log=[])

    async def log_to_owner(text, *, ping=False):
        bot.owner_log.append(text)

    bot.log_to_owner = log_to_owner
    tracker = pace.activity(bot)
    for number, moment in enumerate(moments, 1):
        tracker.note(number, moment)
    return bot


def ago(**delta) -> datetime:
    return NOW - timedelta(**delta)


# -- who counts as an active player ------------------------------------------------------------


def _ctx(game, author, *, channel=None, cog_name="Help", guild=True):
    command = None if cog_name is ... else SimpleNamespace(cog_name=cog_name)
    return SimpleNamespace(author=author, channel=channel or game.channel, command=command,
                           guild=game.guild if guild else None)


async def test_a_game_command_on_the_boss_channel_counts_and_nothing_else(game):
    ala = game.add_member("Ala")
    other = fakes.FakeChannel(fakes.next_id(), game.guild, game.bot.fake_user, name="ogolny")
    assert pace.counts_command(game.bot, _ctx(game, ala))
    assert pace.counts_command(game.bot, _ctx(game, ala, cog_name="Pets"))
    assert pace.counts_command(game.bot, _ctx(game, ala, cog_name=None))  # (a command outside the cogs)
    assert not pace.counts_command(game.bot, _ctx(game, game.bot.fake_user))  # a bot
    assert not pace.counts_command(game.bot, _ctx(game, ala, channel=other))  # another channel
    assert not pace.counts_command(game.bot, _ctx(game, ala, guild=False))  # a private message
    assert not pace.counts_command(game.bot, _ctx(game, ala, cog_name=...))  # no command
    for cog in pace.ADMIN_COGS:  # the administrators' tools are not playing
        assert not pace.counts_command(game.bot, _ctx(game, ala, cog_name=cog))
    # The test channel of the debug run is a boss channel too.
    test_channel = fakes.FakeChannel(settings._DEBUG_IDS.boss_channel, game.guild, game.bot.fake_user)
    assert pace.counts_command(game.bot, _ctx(game, ala, channel=test_channel))


async def test_the_admin_cogs_are_real_cog_names(game):
    """``ADMIN_COGS`` names cogs that exist - a renamed cog would silently start counting."""
    import importlib

    names = set()
    for extension in ("admin", "moderation", "backup", "patchnotes", "collector"):
        module = importlib.import_module(f"altermmo.cogs.{extension}")
        names |= {value.__cog_name__ for value in vars(module).values()
                  if isinstance(value, type) and issubclass(value, commands.Cog)
                  and value is not commands.Cog}
    assert pace.ADMIN_COGS <= names


def _every_command() -> dict[str, commands.Command]:
    """Every prefix command of every cog module, by name (groups walked)."""
    import importlib
    import pkgutil

    import altermmo.cogs

    found: dict[str, commands.Command] = {}
    for info in pkgutil.iter_modules(altermmo.cogs.__path__):
        module = importlib.import_module(f"altermmo.cogs.{info.name}")
        for value in vars(module).values():
            if isinstance(value, type) and issubclass(value, commands.Cog) and value is not commands.Cog:
                for command in value.__cog_commands__:
                    found[command.qualified_name] = command
                    if isinstance(command, commands.Group):
                        found.update({sub.qualified_name: sub for sub in command.walk_commands()})
    return found


def test_an_administrators_command_does_not_count_in_any_cog():
    """``guards.owner_or_admin`` commands live in the game's own cogs too (review 2026-12-01).

    ``!status`` (Boss), ``!walka`` (FightLog), ``!SpawnEvent`` (Events),
    ``!clear`` (General), ``!panel`` (Hub) ... are the administrators' tools:
    typed on the boss channel they must not make the owner an active player.
    """
    every = _every_command()
    for name in ("status", "ResetBoss", "walka", "SpawnEvent", "SpawnReaper", "clear", "panel", "checkTwitch"):
        assert pace.admin_tool(every[name]), name
    for name in ("zaatakuj", "modlitwa", "skrzynia", "ping"):
        assert not pace.admin_tool(every[name]), name
    # Every command guarded by the administrator's permission is a tool, whatever its cog.
    guarded = [command for command in every.values()
               if any("has_permissions" in check.__qualname__ for check in command.checks)]
    assert len(guarded) >= 40
    assert all(pace.admin_tool(command) for command in guarded)
    # ... and most of the game still counts.
    assert sum(not pace.admin_tool(command) for command in every.values()) >= 30


def test_a_group_inherits_the_administrators_check():
    @commands.group(name="grupa")
    @commands.has_permissions(administrator=True)
    async def group(ctx):  # pragma: no cover - never invoked
        pass

    @group.command(name="pod")
    async def sub(ctx):  # pragma: no cover - never invoked
        pass

    assert pace.admin_tool(group) and pace.admin_tool(sub)
    assert pace.admin_tool(SimpleNamespace(cog_name="Pets", checks=[group.checks[0]]))
    assert not pace.admin_tool(SimpleNamespace(cog_name="Pets", checks=[]))


async def test_an_administrators_command_typed_on_the_boss_channel_does_not_count(game, writes):
    ala, ewa, ola = game.add_member("Ala"), game.add_member("Ewa"), game.add_member("Ola")
    ewa.guild_permissions = discord.Permissions.all()
    game.channel.type = discord.ChannelType.text  # (the permission check asks; as test_achievements_cog)
    await game.bot.load_extension("altermmo.cogs.general")
    await _run(game, ala, "!ping")
    await _run(game, ewa, "!clear")  # (refused or not: a tool, not playing)
    await _run(game, ola, "!clear")
    await asyncio.sleep(0.05)
    assert set(pace.activity(game.bot).seen) == {ala.id}
    assert [player for player, _ in writes] == [ala.id]


async def _run(game, member, content: str, *, channel=None) -> None:
    """``member`` types a command; it goes through discord.py's real command machinery (as test_items)."""
    channel = channel or game.channel
    message = fakes.FakeMessage(channel, member, content)
    message.edited_at = None
    message._state = None
    channel.messages.append(message)
    await game.bot.invoke(await game.bot.get_context(message))
    await game.settle()


async def test_typed_commands_go_through_the_bots_listener(game, writes):
    ala, ola, ewa = game.add_member("Ala"), game.add_member("Ola"), game.add_member("Ewa")
    other = fakes.FakeChannel(fakes.next_id(), game.guild, game.bot.fake_user, name="ogolny")
    game.bot.fake_channels[other.id] = other
    await game.bot.load_extension("altermmo.cogs.help")
    await game.bot.load_extension("altermmo.cogs.admin")
    await _run(game, ala, "!pomoc")
    await _run(game, ola, "!pomoc", channel=other)  # not on the boss channel
    await _run(game, ewa, "!Exp")  # an administrator's command (and Ewa is none: refused)
    await _run(game, ewa, "!niemakomendy")  # no such command
    await asyncio.sleep(0.05)
    assert set(pace.activity(game.bot).seen) == {ala.id}
    assert [player for player, _ in writes] == [ala.id]


def _click(game, member, *, kind=discord.InteractionType.component, channel=None):
    return fakes.FakeInteraction(game.bot, member, channel=channel or game.channel, kind=kind,
                                 data={"custom_id": "x", "component_type": 2})


async def test_a_click_on_the_boss_channel_counts_and_nothing_else(game):
    ala = game.add_member("Ala")
    other = fakes.FakeChannel(fakes.next_id(), game.guild, game.bot.fake_user, name="ogolny")
    assert pace.counts_interaction(game.bot, _click(game, ala))
    assert not pace.counts_interaction(game.bot, _click(game, game.bot.fake_user))
    assert not pace.counts_interaction(game.bot, _click(game, ala, channel=other))
    assert not pace.counts_interaction(game.bot, _click(game, ala, kind=discord.InteractionType.application_command))
    assert not pace.counts_interaction(game.bot, _click(game, ala, kind=discord.InteractionType.modal_submit))
    private = _click(game, ala)
    private.guild = None
    assert not pace.counts_interaction(game.bot, private)
    # A real interaction carries the channel's id even when the channel is not cached.
    uncached = SimpleNamespace(type=discord.InteractionType.component, user=ala, guild=game.guild,
                               channel=None, channel_id=game.channel.id)
    assert pace.counts_interaction(game.bot, uncached)
    uncached.channel_id = other.id
    assert not pace.counts_interaction(game.bot, uncached)


async def test_clicks_go_through_the_bots_listener(game, writes):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    game.bot.dispatch("interaction", _click(game, ala))
    game.bot.dispatch("interaction", _click(game, ola, kind=discord.InteractionType.modal_submit))
    await game.settle()
    assert set(pace.activity(game.bot).seen) == {ala.id}
    assert [player for player, _ in writes] == [ala.id]


async def test_the_listeners_never_raise(game, monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(pace, "counts_command", broken)
    monkeypatch.setattr(pace, "counts_interaction", broken)
    ala = game.add_member("Ala")
    with caplog.at_level(logging.ERROR, logger=pace.__name__):
        await pace.heard_command(game.bot, _ctx(game, ala))
        await pace.heard_interaction(game.bot, _click(game, ala))
    assert pace.activity(game.bot).seen == {}
    assert len([r for r in caplog.records if r.name == pace.__name__]) == 2


async def test_every_bot_keeps_its_own_players(game):
    """Per bot (the tests' bots never see one another's players)."""
    other = SimpleNamespace()
    pace.activity(game.bot).note(1, NOW)
    assert pace.activity(other).seen == {}
    assert pace.activity(game.bot) is pace.activity(game.bot)


# -- the throttle and the table ------------------------------------------------------------------


async def test_a_player_is_written_at_most_once_in_five_minutes(fake_clock, writes):
    bot = SimpleNamespace()
    assert await pace.record(bot, 7) is True
    fake_clock.advance(10)
    assert await pace.record(bot, 7) is False  # noted in memory, not written
    assert pace.activity(bot).seen[7] == NOW + timedelta(seconds=10)
    assert await pace.record(bot, 8) is True  # another player has his own throttle
    fake_clock.advance(pace.WRITE_EVERY - 10.5)
    assert await pace.record(bot, 7) is False
    fake_clock.advance(1)
    assert await pace.record(bot, 7) is True
    assert writes == [(7, NOW), (8, NOW + timedelta(seconds=10)),
                      (7, NOW + timedelta(seconds=pace.WRITE_EVERY + 0.5))]
    assert pace.WRITE_EVERY == 300.0


async def test_two_clicks_at_once_write_once(fake_clock, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow_write(bot, player_id, when):
        calls.append(player_id)
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(pace, "_write", slow_write)
    bot = SimpleNamespace()
    first = asyncio.ensure_future(pace.record(bot, 7))
    await started.wait()
    assert await pace.record(bot, 7) is False
    release.set()
    assert await first is True
    assert calls == [7]


async def test_a_failed_write_is_only_logged_and_waits_for_the_throttle(fake_clock, monkeypatch, caplog):
    attempts = []

    async def failing_execute(*args, **kwargs):
        attempts.append(args)
        raise OSError("database is down")

    monkeypatch.setattr(pace, "_write", pace._real_write)
    bot = SimpleNamespace(db=SimpleNamespace(execute=failing_execute))
    with caplog.at_level(logging.WARNING, logger=pace.__name__):
        assert await pace.record(bot, 7) is False
        assert await pace.record(bot, 7) is False  # (the next click does not try again)
    assert len(attempts) == 1
    assert "Could not write the activity of player 7" in caplog.text
    assert pace.activity(bot).seen[7] == NOW  # it still counts
    fake_clock.advance(pace.WRITE_EVERY)
    assert await pace.record(bot, 7) is False
    assert len(attempts) == 2


async def test_record_never_raises(fake_clock, monkeypatch):
    async def broken(bot, player_id, when):
        raise RuntimeError("boom")

    monkeypatch.setattr(pace, "_write", broken)
    assert await pace.record(SimpleNamespace(), 7) is False
    assert await pace.record(SimpleNamespace(), "not a number") is False


async def test_the_table_keeps_the_latest_moment_and_a_restart_reads_it(game_db, monkeypatch, fake_clock):
    monkeypatch.setattr(pace, "_write", pace._real_write)
    monkeypatch.setattr(pace, "_load", pace._real_load)
    bot = game_db.bot
    db = bot.db
    ala, ola = 111111111111111111, 222222222222222222
    assert await pace.record(bot, ala) is True
    fake_clock.advance(60)
    assert await pace.record(bot, ola) is True
    assert await pace.record(bot, ala) is False  # throttled
    rows = {int(r["player_id"]): r["last_seen"] for r in await db.fetch("SELECT * FROM PLAYER_ACTIVITY")}
    assert rows == {ala: NOW, ola: NOW + timedelta(seconds=60)}
    # A write of an older moment never moves it back.
    assert await pace._real_write(bot, ola, NOW - timedelta(hours=1)) is True
    assert await db.fetchval("SELECT LAST_SEEN FROM PLAYER_ACTIVITY WHERE PLAYER_ID = $1", ola) \
        == NOW + timedelta(seconds=60)
    # A moment from long ago is not read.
    await db.execute("INSERT INTO PLAYER_ACTIVITY (PLAYER_ID, LAST_SEEN) VALUES (3, $1)",
                     NOW - timedelta(days=pace.LOAD_DAYS + 1))
    # The next start: a new bot reads the table before the first pause.
    restarted = SimpleNamespace(db=db)
    assert await pace.ensure_loaded(restarted) is True
    assert pace.activity(restarted).seen == {ala: NOW, ola: NOW + timedelta(seconds=60)}
    # ... once.
    await db.execute("DELETE FROM PLAYER_ACTIVITY")
    assert await pace.ensure_loaded(restarted) is True
    assert len(pace.activity(restarted).seen) == 2


async def test_a_moment_in_memory_is_not_replaced_by_an_older_one_from_the_table(fake_clock, monkeypatch):
    async def load(bot, since):
        return [(7, NOW - timedelta(hours=5)), (8, (NOW - timedelta(hours=1)).replace(tzinfo=None))]

    monkeypatch.setattr(pace, "_load", load)
    bot = SimpleNamespace()
    pace.activity(bot).note(7, NOW)
    assert await pace.ensure_loaded(bot)
    assert pace.activity(bot).seen == {7: NOW, 8: NOW - timedelta(hours=1)}


async def test_a_failed_read_counts_the_players_since_the_start_and_tries_again_later(fake_clock, monkeypatch,
                                                                                      caplog):
    calls = []

    async def load(bot, since):
        calls.append(since)
        if len(calls) == 1:
            raise asyncio.TimeoutError()
        return [(9, NOW)]

    monkeypatch.setattr(pace, "_load", load)
    bot = SimpleNamespace()
    with caplog.at_level(logging.WARNING, logger=pace.__name__):
        assert await pace.ensure_loaded(bot) is False
    assert "Could not read PLAYER_ACTIVITY" in caplog.text
    fake_clock.advance(pace.LOAD_RETRY - 1)
    assert await pace.ensure_loaded(bot) is False
    assert len(calls) == 1
    fake_clock.advance(1)
    assert await pace.ensure_loaded(bot) is True
    assert calls[1] == fake_clock.now - timedelta(days=pace.LOAD_DAYS)
    assert pace.activity(bot).seen == {9: NOW}


async def test_the_table_is_made_at_every_start(db):
    assert "altermmo.features.pace" in schema.SCHEMA_MODULES
    assert pace.NEW_TABLES == pace.SCHEMA
    await db.execute("DROP TABLE PLAYER_ACTIVITY", idempotent=True)
    await schema.create_new_tables(db)
    assert await db.fetchval("SELECT COUNT(*) FROM PLAYER_ACTIVITY") == 0
    assert await schema.verify(db) == []


# -- the factor ---------------------------------------------------------------------------------


def factor_for(*moments: datetime, config: pace.Config | None = pace.DEFAULTS) -> pace.Pace:
    return pace.pace_of(pace.activity(bot_with(*moments)), config, NOW)


@pytest.mark.parametrize(("players", "minutes"), [
    (1, 35), (2, 35), (3, 33), (4, 33), (5, 33), (6, 30), (7, 30), (9, 30), (10, 28), (11, 28), (40, 28),
])
def test_every_level_by_the_players_of_the_last_72_hours(players, minutes):
    # One played 2 hours ago (no silence, no live bonus), the rest at any moment of the 3 days.
    moments = [ago(hours=2)] + [ago(hours=71, minutes=59)] * (players - 1)
    result = factor_for(*moments)
    assert result.players == players and result.live == 0
    assert result.factor == pytest.approx(minutes / 35)


def test_today_is_the_lowest_level():
    assert factor_for(ago(hours=1, minutes=1), ago(hours=50)).factor == 1.0


def test_only_the_last_72_hours_count():
    recent = [ago(hours=2)] * 2
    assert factor_for(*recent, ago(hours=72, seconds=1)).players == 2  # (3 days and a second ago)
    assert factor_for(*recent, ago(hours=71, minutes=59)).players == 3
    assert factor_for(*recent, ago(hours=71, minutes=59)).factor == pytest.approx(33 / 35)


def test_the_live_bonus_needs_two_players_in_the_last_hour():
    assert factor_for(ago(minutes=59)).factor == 1.0  # one is not enough
    result = factor_for(ago(minutes=59), ago(minutes=1))
    assert (result.live, result.factor) == (2, pytest.approx(0.8))
    assert factor_for(ago(minutes=59), ago(minutes=61)).factor == 1.0  # (61 minutes ago is not live)
    # On top of the level: 10 players in 3 days, 2 of them now -> 28/35 x 0.8.
    result = factor_for(ago(minutes=5), ago(minutes=30), *[ago(days=2)] * 8)
    assert (result.players, result.live) == (10, 2)
    assert result.factor == pytest.approx(28 / 35 * 0.8)
    assert "live" in result.reason


def test_silence_brings_back_todays_pace():
    """Nobody for 3 hours: x1.0, however many played in the 3 days."""
    result = factor_for(*[ago(hours=3, seconds=1)] * 12)
    assert (result.players, result.factor, result.reason) == (12, 1.0, "silence")
    # One player 2 h 59 min ago ends the silence.
    assert factor_for(ago(hours=2, minutes=59), *[ago(hours=4)] * 11).factor == pytest.approx(28 / 35)
    # Nobody at all: silence too.
    assert factor_for().factor == 1.0


def test_switched_off_or_without_a_config_it_is_todays_pace():
    moments = [ago(minutes=1)] * 12
    assert factor_for(*moments, config=dataclasses.replace(pace.DEFAULTS, enabled=False)).factor == 1.0
    assert factor_for(*moments, config=None).factor == 1.0
    # silence_hours 0: the silence rule is off.
    quiet = dataclasses.replace(pace.DEFAULTS, silence_hours=0.0)
    assert factor_for(*[ago(hours=5)] * 3, config=quiet).factor == pytest.approx(33 / 35)


# -- the pause ---------------------------------------------------------------------------------


async def test_the_floor_is_20_minutes_and_never_lengthens_the_draw(fake_clock, config_file):
    busy = [ago(minutes=1), ago(minutes=2)] + [ago(days=1)] * 10  # 28/35 x 0.8 = x0.64
    bot = bot_with(*busy)
    assert pace.floor_of(pace.DEFAULTS, PRODUCTION.event_gap_min) == 1200.0
    assert await pace.paced_gap(bot, 1667.0) == 1200.0  # 1067 s would be under the floor
    assert await pace.paced_gap(bot, 2500.0) == pytest.approx(2500 * 28 / 35 * 0.8)
    assert await pace.paced_gap(bot, 600.0) == 600.0  # (a draw under the floor stays as it was)
    quiet = bot_with()
    assert await pace.paced_gap(quiet, 1667.0) == 1667.0
    assert await pace.paced_gap(quiet, 0.0) == 0.0


async def test_the_floor_scales_with_shorter_pauses(fake_clock, config_file):
    """The debug run (15..20 s) and the tests (hundredths) keep their pace, the floor shrinks with them."""
    debug = settings._DEBUG_TIMINGS
    assert pace.floor_of(pace.DEFAULTS, debug.event_gap_min) == pytest.approx(1200 * 15 / 1667)
    assert pace.floor_of(pace.DEFAULTS, 4000.0) == 1200.0  # (longer pauses: the floor stays 20 minutes)
    assert pace.floor_of(None, 4000.0) == 0.0
    busy = [ago(minutes=1), ago(minutes=2)] + [ago(days=1)] * 10
    gap = await pace.paced_gap(bot_with(*busy, timings=debug), 15.0)
    assert gap == pytest.approx(1200 * 15 / 1667)
    assert await pace.paced_gap(bot_with(*busy, timings=debug), 20.0) == pytest.approx(20 * 28 / 35 * 0.8)
    tests = settings.Timings(event_gap_min=0.01, event_gap_max=0.02)
    assert 0 < await pace.paced_gap(bot_with(*busy, timings=tests), 0.02) < 0.02


async def test_each_pause_is_logged_for_the_owner(fake_clock, config_file, caplog):
    bot = bot_with(ago(minutes=1), ago(minutes=2), ago(days=1))
    with caplog.at_level(logging.INFO, logger=pace.__name__):
        gap = await pace.paced_gap(bot, 2100.0)
    assert gap == pytest.approx(2100 * 33 / 35 * 0.8)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Event pace: 3 players")]
    assert len(lines) == 1
    assert "3 players in 72 h, 2 in 60 min, x0.754" in lines[0]
    assert "pause 1584 s (drawn 2100 s, floor 1200 s)" in lines[0]


async def test_a_change_of_the_file_applies_at_the_next_pause(fake_clock, config_file):
    bot = bot_with(*[ago(minutes=30)] * 3)  # 3 players, 3 of them live
    assert await pace.paced_gap(bot, 2000.0) == pytest.approx(2000 * 33 / 35 * 0.8)
    changed = copy.deepcopy(SHIPPED)
    changed["live"]["factor"] = 1.0
    changed["levels"][1]["minutes"] = 17.5
    changed["floor_seconds"] = 0
    config_file(changed)
    assert await pace.paced_gap(bot, 2000.0) == pytest.approx(1000.0)
    changed["enabled"] = False
    config_file(changed)
    assert await pace.paced_gap(bot, 2000.0) == 2000.0
    assert bot.owner_log == []


async def test_the_pause_never_raises(fake_clock, config_file, monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("boom")

    # A bot without timings or a database: still today's pause.
    with caplog.at_level(logging.ERROR, logger=pace.__name__):
        assert await pace.paced_gap(SimpleNamespace(), 1800.0) == 1800.0
        monkeypatch.setattr(pace, "pace_of", broken)
        assert await pace.paced_gap(bot_with(ago(minutes=1)), 1800.0) == 1800.0
    assert caplog.text.count("today's pause applies") == 2


async def test_the_pause_lets_a_cancellation_through(fake_clock, config_file, monkeypatch):
    async def cancelled(bot):
        raise asyncio.CancelledError

    monkeypatch.setattr(pace, "ensure_loaded", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await pace.paced_gap(bot_with(), 1800.0)


# -- the config ---------------------------------------------------------------------------------


def test_the_shipped_file_is_the_owners_numbers():
    config, problem = pace.load_config(settings.CONFIG_DIR / "eventPace.json")
    assert problem is None
    assert config == pace.DEFAULTS
    assert [(level.players, level.minutes) for level in config.levels] == [(0, 35), (3, 33), (6, 30), (10, 28)]
    assert (config.window_hours, config.live_minutes, config.live_players, config.live_factor) == (72, 60, 2, 0.8)
    assert (config.silence_hours, config.floor_seconds, config.base_minutes) == (3, 1200, 35)
    # Today's pace is the lowest level: ~35 minutes is the mean of today's draw (1667..2500 s).
    assert (PRODUCTION.event_gap_min + PRODUCTION.event_gap_max) / 2 / 60 == pytest.approx(35, abs=0.5)
    assert pace.BASE_GAP_MIN == PRODUCTION.event_gap_min


def _broken(**changes):
    data = copy.deepcopy(SHIPPED)
    for key, value in changes.items():
        if value is ...:
            data.pop(key)
        else:
            data[key] = value
    return data


def _with_live(**changes):
    return _broken(live={**SHIPPED["live"], **changes})


def _with_level(index, **changes):
    levels = copy.deepcopy(SHIPPED["levels"])
    levels[index].update(changes)
    return _broken(levels=levels)


@pytest.mark.parametrize(("data", "expected"), [
    ([], "obiekt JSON"),
    (_broken(enabled=...), "brak `enabled`"),
    (_broken(enabled="tak"), "`enabled`"),
    (_broken(window_hours=...), "brak `window_hours`"),
    (_broken(window_hours=0), "`window_hours`"),
    (_broken(window_hours=True), "`window_hours`"),
    (_broken(window_hours="72"), "`window_hours`"),
    (_broken(base_minutes=0), "`base_minutes`"),
    (_broken(silence_hours=-1), "`silence_hours`"),
    (_broken(floor_seconds=99999), "`floor_seconds`"),
    (_broken(floor_seconds=float("nan")), "`floor_seconds`"),
    (_broken(speed=2), "`speed`: nieznany klucz"),
    (_broken(levels=...), "brak `levels`"),
    (_broken(levels=[]), "`levels`: lista"),
    (_broken(levels={"players": 0}), "`levels`: lista"),
    (_broken(levels=[{"players": 0, "minutes": 35}] * 21), "`levels`: lista"),
    (_broken(levels=[{"players": 0, "minutes": 35}, 5]), "`levels[2]` musi być obiektem"),
    (_with_level(0, players=1), "`levels[1].players` musi być 0"),
    (_with_level(2, players=3), "muszą rosnąć"),
    (_with_level(1, players=2.5), "`levels[2].players`"),
    (_with_level(1, minutes=0), "`levels[2].minutes`"),
    (_with_level(1, minutes=None), "`levels[2].minutes`"),
    (_with_level(1, extra=1), "`levels[2].extra`: nieznany klucz"),
    (_broken(levels=[{"minutes": 35}]), "brak `levels[1].players`"),
    (_broken(live=...), "brak `live`"),
    (_broken(live=0.8), "`live` musi być obiektem"),
    (_with_live(factor=0), "`live.factor`"),
    (_with_live(factor=3), "`live.factor`"),
    (_with_live(players=0), "`live.players`"),
    (_with_live(players=1.5), "`live.players`"),
    (_with_live(minutes=0), "`live.minutes`"),
    (_broken(live={"minutes": 60, "players": 2}), "brak `live.factor`"),
    (_with_live(bonus=1), "`live.bonus`: nieznany klucz"),
])
def test_anything_wrong_sets_the_whole_file_aside(data, expected):
    config, problems = pace.parse(data)
    assert config is None
    assert any(expected in problem for problem in problems), problems


@pytest.mark.parametrize("data, missing", [
    (_broken(base_minutes=...), "base_minutes"),
    (_broken(levels=[{"minutes": 35}]), "levels[1].players"),
    (_broken(live={"minutes": 60, "players": 2}), "live.factor"),
])
def test_a_missing_key_is_reported_once(data, missing):
    """Screenshots 2026-12-01: "brak `base_minutes`; `base_minutes`: None (dozwolone 1-600)" said it twice."""
    _config, problems = pace.parse(data)
    assert problems == [f"brak `{missing}`"]
    _config, problems = pace.parse({**data, "base_minutes": None})          # (a null that is there: its value)
    assert "`base_minutes`: None (dozwolone 1-600)" in problems


def test_comments_are_allowed_anywhere():
    data = _broken(_note="x", live={**SHIPPED["live"], "_why": "y"})
    data["levels"][0]["_note"] = "z"
    config, problems = pace.parse(data)
    assert problems == [] and config == pace.DEFAULTS


def test_reading_the_file_never_raises(tmp_path, monkeypatch):
    path = tmp_path / "eventPace.json"
    assert pace.load_config(path) == (None, "pliku nie ma")
    path.write_text("{ not json", encoding="utf-8")
    config, problem = pace.load_config(path)
    assert config is None and "nie da się go odczytać" in problem
    path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    assert pace.load_config(path)[0] is None
    path.write_text(json.dumps(_broken(window_hours=0, base_minutes=0)), encoding="utf-8")
    config, problem = pace.load_config(path)
    assert config is None and "`window_hours`" in problem and "`base_minutes`" in problem

    def broken(raw):
        raise RuntimeError("boom")

    path.write_text(json.dumps(SHIPPED), encoding="utf-8")
    real = pace.parse
    monkeypatch.setattr(pace, "parse", broken)
    config, problem = pace.load_config(path)
    assert config is None and "nie da się go zrozumieć" in problem
    # (with a BOM, as Notepad saves it)
    monkeypatch.setattr(pace, "parse", real)
    path.write_text(json.dumps(SHIPPED), encoding="utf-8-sig")
    assert pace.load_config(path) == (pace.DEFAULTS, None)


async def test_a_broken_file_means_todays_pace_and_the_owner_is_told_once(fake_clock, config_file, caplog):
    config_file(_broken(window_hours=0))
    busy = bot_with(*[ago(minutes=1)] * 12)
    with caplog.at_level(logging.WARNING, logger=pace.__name__):
        assert await pace.paced_gap(busy, 1800.0) == 1800.0
        assert await pace.paced_gap(busy, 2000.0) == 2000.0
    assert len(busy.owner_log) == 1
    assert "config/eventPace.json" in busy.owner_log[0] and "`window_hours`" in busy.owner_log[0]
    assert "zwykłym tempie" in busy.owner_log[0]
    assert len([r for r in caplog.records if "today's event pace applies" in r.getMessage()]) == 2
    # Fixed: the pace is back, nothing more is told.
    config_file(SHIPPED)
    assert await pace.paced_gap(busy, 2000.0) == pytest.approx(2000 * 28 / 35 * 0.8)
    assert len(busy.owner_log) == 1
    # A missing file: today's pace as well.
    config_file(SHIPPED).unlink()
    assert await pace.paced_gap(busy, 2000.0) == 2000.0
    assert "pliku nie ma" in busy.owner_log[-1]


# -- the event loop uses it ---------------------------------------------------------------------


async def _first_pause(game, monkeypatch, drawn: float) -> float:
    """The event loop's first pause (seconds) when ``uniform`` draws ``drawn``."""
    cog = events_cog.EventsCog(game.bot)
    asked: list[tuple[float, float]] = []

    def uniform(low, high):
        asked.append((low, high))
        return drawn

    async def told():
        raise asyncio.CancelledError  # (stop before the sleep)

    monkeypatch.setattr(events_cog, "random", SimpleNamespace(uniform=uniform))
    monkeypatch.setattr(cog, "tell_closing_time", told)
    before = clock.utcnow()
    with pytest.raises(asyncio.CancelledError):
        await cog.event_loop()
    assert asked == [(game.bot.timings.event_gap_min, game.bot.timings.event_gap_max)]
    return (cog.next_event_at - before).total_seconds()


async def test_the_event_loop_draws_its_pause_at_the_players_pace(game, monkeypatch, config_file):
    game.bot.timings = PRODUCTION
    assert await _first_pause(game, monkeypatch, 2000.0) == pytest.approx(2000.0, abs=1)  # nobody played
    tracker = pace.activity(game.bot)
    now = clock.utcnow()
    for number in range(10):
        tracker.note(number + 1, now - timedelta(days=1))
    tracker.note(11, now - timedelta(minutes=5))
    tracker.note(12, now - timedelta(minutes=1))
    assert await _first_pause(game, monkeypatch, 2000.0) == pytest.approx(2000 * 28 / 35 * 0.8, abs=1)
    assert await _first_pause(game, monkeypatch, 1667.0) == pytest.approx(1200.0, abs=1)


async def test_the_event_loop_reads_the_table_before_its_first_pause(game, monkeypatch, config_file):
    async def load(bot, since):
        moment = clock.utcnow() - timedelta(minutes=10)
        return [(1, moment), (2, moment), (3, moment)]

    monkeypatch.setattr(pace, "_load", load)
    game.bot.timings = PRODUCTION
    assert await _first_pause(game, monkeypatch, 2100.0) == pytest.approx(2100 * 33 / 35 * 0.8, abs=1)


async def test_the_test_timings_keep_working(game, monkeypatch):
    """The tests' hundredths of a second: with players active the slots still come, a bit sooner."""
    for number in range(12):
        pace.activity(game.bot).note(number + 1, clock.utcnow())
    cog = events_cog.EventsCog(game.bot)
    slots = []

    async def slot(forced=None):
        slots.append(clock.monotonic())
        if len(slots) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(cog, "run_one_event", slot)
    started = clock.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await cog.event_loop()
    assert len(slots) == 3 and slots[-1] - started < 2
