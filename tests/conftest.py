"""Shared pytest fixtures.

* ``game``  - a :class:`tests.fakes.Game`: the real bot class wired to fake
  Discord objects, with file state in a temp directory.
* ``db``    - a real PostgreSQL test database with the bot's schema, emptied
  before every test.  Skipped when no test server is reachable.  The server is
  taken from ``ALTERMMO_TEST_DATABASE_URL`` (default: local port 55432).
  NEVER point this at a production database: every table is dropped.
* ``game_db`` - ``game`` whose ``bot.db`` is the test database.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from altermmo import bot as _bot_module  # noqa: E402
from altermmo.core.db import Database  # noqa: E402

import fakes  # noqa: E402

# Like the real bot (``AlterBot.setup_hook``): every module is imported before anything
# runs.  Several modules import each other lazily, and some tests put a stand-in for a
# whole module into ``sys.modules`` - a module first imported in such a test would be
# built on the stand-in and fail (or, worse, pass) depending on which tests ran before.
_not_imported = _bot_module.import_all_modules()
assert not _not_imported, f"modules that cannot be imported: {_not_imported}"

#: Every pytest process gets its own database (``<name>_<pid>``), dropped when
#: the session ends: the ``db`` fixture recreates the whole schema before each
#: test, so two runs sharing one database would wipe each other's tables.
TEST_DATABASE_URL = os.environ.get(
    "ALTERMMO_TEST_DATABASE_URL", "postgresql://tester@127.0.0.1:55432/altermmo_test"
) + f"_{os.getpid()}"

#: Set ALTERMMO_REQUIRE_TEST_DB=1 to fail (instead of skip) the database tests
#: when the test server does not answer, so a green run cannot hide them.
REQUIRE_TEST_DB = os.environ.get("ALTERMMO_REQUIRE_TEST_DB", "") not in ("", "0")

_database_created = False


@pytest.fixture(autouse=True)
def _fast_rounds(monkeypatch):
    """Keep simulated gameplay fast.

    * no dramatic pauses (``timing.pause`` returns immediately),
    * a short post-timeout listening window in the raid's words (``MIN_GRACE``; the typed rounds of
      ``challenge.ask`` end at their limit + ``TOLERANCE`` since 2026-12-04, in tests as in production),
    * no "Nadchodzi towarzysz..." notice (core/waiting.py) while a card is drawn,
      however slow the machine: its delay is out of reach unless a test sets it.

    Waiting times (``timing.timeout``) stay real; a test that exercises a
    "nobody answered" path shrinks them with the ``short_timeouts`` fixture.
    """
    from altermmo.core import challenge, fightlog, guards, timing, ui, waiting

    monkeypatch.setattr(waiting, "NOTICE_DELAY", 24 * 3600.0)
    waiting._notices.clear()
    # Discord's clock of the fakes starts as the machine's (a test may have moved it).
    fakes.reset_discord_clock()
    # The fight journal starts empty: no fight, no late-answer watch of an earlier test.
    fightlog.reset()

    monkeypatch.setattr(challenge, "MIN_GRACE", 0.05)
    # Every click is answered in tests, unless a test switches these filters of ui.reply on
    # to test them:
    # * the "same notice moments ago" filter (NOTICE_GAP) is off;
    # * a fight counts as "on" only while one of its rounds is running (no lingering
    #   15 s after the last round, during which notices are swallowed);
    # * the busy notice limiter (one per 20 s per channel, shared with the typed
    #   commands) starts empty - a second busy notice within one test is still swallowed.
    monkeypatch.setattr(ui, "NOTICE_GAP", 0.0)
    ui._recent_notices.clear()
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 0.0)
    challenge._rounds_running.clear()
    challenge._fight_seen.clear()
    challenge._series_running.clear()
    challenge._fight_heard.clear()
    challenge._coached.clear()
    challenge._fanouts.clear()  # (no baseline of the prompts' fan-out from an earlier test)
    guards._last_notice.clear()
    monkeypatch.setattr(timing, "PAUSE_SCALE", 0.0)


@pytest.fixture(autouse=True)
def _ordinary_bosses(monkeypatch, tmp_path_factory):
    """No special boss variants unless a test asks for them (features/bossvariants.py).

    The shipped ``config/bossVariants.json`` makes a boss special now and then
    - by chance, which would change the picture and the embed of tests that
    know nothing about it.  Every test starts with a config whose chance is 0
    (nothing is rolled, exactly as before the variants existed); a test of the
    variants points ``bossvariants.CONFIG_DIR`` at its own file
    (``special_bosses`` below) - at the real one only to check the shape of
    that file, never its numbers: those are the owner's to tune.
    """
    from altermmo.features import bossvariants

    config_dir = tmp_path_factory.getbasetemp() / "no-special-bosses"
    if not config_dir.is_dir():
        config_dir.mkdir()
        (config_dir / bossvariants.CONFIG_FILE).write_text('{"chance_percent": 0}', encoding="utf-8")
    monkeypatch.setattr(bossvariants, "CONFIG_DIR", config_dir)


@pytest.fixture(autouse=True)
def _no_egg_effects(monkeypatch):
    """No egg gets a monster's effect - and no extra random draw is made - unless a test asks (features/pets.py).

    The owner's 10 % (``pets.EFFECT_CHANCE``) would draw ``random.random()`` inside the Żniwiarz's and the
    Kronikarz's loot and shift the draws their tests patch; ``tests/test_pet_effects.py`` sets its own chances.
    """
    from altermmo.features import pets

    for effect in list(pets.EFFECT_CHANCE):
        monkeypatch.setitem(pets.EFFECT_CHANCE, effect, 0.0)


@pytest.fixture(autouse=True)
def _no_pet_traits(monkeypatch, tmp_path_factory):
    """No pet hatches with a character trait - and no draw is made - unless a test asks (features/traits).

    The owner's 50 % (``config/petTraits.json``) would change the notes, the windows and the stats of every
    test that hatches an egg.  Every test starts with a config whose ``chance_percent`` is 0 (``roll_trait``
    casts no die at all); a test of the traits writes its own (``pet_traits`` below) or sets a trait with
    ``traits.set_trait``.  A bot without a database (the ``game`` fixture) reads no fighter's trait: against
    its database that read would sit out the database layer's retries.
    """
    from altermmo.features.traits import core

    config_dir = tmp_path_factory.getbasetemp() / "no-pet-traits"
    if not config_dir.is_dir():
        config_dir.mkdir()
        (config_dir / core.CONFIG_FILE).write_text('{"chance_percent": 0}', encoding="utf-8")
    monkeypatch.setattr(core, "CONFIG_DIR_PATH", config_dir)
    core.reset()
    real = core._read_present

    async def read_present(bot, player_ids):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return {}
        return await real(bot, player_ids)

    monkeypatch.setattr(core, "_read_present", read_present)


@pytest.fixture
def pet_traits(monkeypatch, tmp_path):
    """``pet_traits(chance_percent=..., **sections)`` writes a ``petTraits.json`` of the test's own; returns the config.

    Points ``traits.core.CONFIG_DIR_PATH`` at a folder of the test: the numbers a test relies on are its own
    (left out: the code's defaults), never the shipped file's.
    """
    import json

    from altermmo.features.traits import core

    folder = tmp_path / "pet-traits"
    folder.mkdir()
    (folder / core.CONFIG_FILE).write_text('{"chance_percent": 0}', encoding="utf-8")   # (until the test writes)
    monkeypatch.setattr(core, "CONFIG_DIR_PATH", folder)
    core.reset()

    def write(chance_percent=100, **changes):
        (folder / core.CONFIG_FILE).write_text(
            json.dumps({"chance_percent": chance_percent, **changes}, ensure_ascii=False), encoding="utf-8")
        core.reset()
        return core.config()

    return write


@pytest.fixture(autouse=True)
def _only_the_forest(monkeypatch, tmp_path_factory):
    """The Mroczny las event plays the forest unless a test asks for a variant (features/expeditions.py).

    A variant is drawn once its picture is in ``assets/events/expeditions`` - the owner's pictures would turn
    the forest tests into a draw (review 2026-12-03).  ``tests/test_expeditions.py`` points the folder at its own.
    """
    from altermmo.features import expeditions

    monkeypatch.setattr(expeditions, "PICTURES_DIR", tmp_path_factory.getbasetemp() / "no-expedition-pictures")


@pytest.fixture(autouse=True)
def _no_auras(monkeypatch, tmp_path_factory):
    """No pet hatches with an aura unless a test asks for one (features/auras.py).

    The shipped ``config/auraConfig.json`` gives an aura now and then (one
    hatching in a hundred) - by chance, which would change the notes,
    the stats and the random draws of every test that hatches an egg.  Every
    test starts with a config whose chance is 0 (no draw is made at all); a
    test of the auras writes its own (``aura_config`` below).
    """
    from altermmo.features import auras

    config_dir = tmp_path_factory.getbasetemp() / "no-auras"
    if not config_dir.is_dir():
        config_dir.mkdir()
        (config_dir / auras.CONFIG_FILE).write_text('{"chance_per_10000": 0}', encoding="utf-8")
    monkeypatch.setattr(auras, "CONFIG_DIR", config_dir)


@pytest.fixture
def aura_config(monkeypatch, tmp_path):
    """``aura_config(chance_per_10000=..., kinds=...)`` writes an ``auraConfig.json`` of the test's own.

    Points ``auras.CONFIG_DIR`` at a folder of the test (``kinds`` left out:
    the file has none, so the owner's weights apply) and returns the loaded
    config - the numbers a test relies on are its own, never the shipped file's.
    """
    import json

    from altermmo.features import auras

    folder = tmp_path / "auras"
    folder.mkdir()
    monkeypatch.setattr(auras, "CONFIG_DIR", folder)

    def write(chance_per_10000=10000, **changes):
        (folder / auras.CONFIG_FILE).write_text(
            json.dumps({"chance_per_10000": chance_per_10000, **changes}, ensure_ascii=False), encoding="utf-8")
        return auras.load()

    return write


@pytest.fixture(autouse=True)
def _no_reaper(monkeypatch):
    """No Żniwiarz comes after a sacrifice unless a test asks for him (features/reaper.py).

    His roll (``reaper.roll``) would hit now and then (1 % of the ordinary
    sacrifices, more for better pets) in the many tests that sacrifice a pet -
    a background visit, extra messages on the channel.  Every test starts with
    a roll that never hits and with no Reaper of an earlier test; a test of the
    Reaper replaces the roll (or calls ``reaper.start``).
    """
    from altermmo.features import reaper

    monkeypatch.setattr(reaper, "roll", lambda chance_percent: False)
    reaper.reset()


@pytest.fixture(autouse=True)
def _no_echoes(monkeypatch):
    """No "Echa rozmów" start from a busy chat unless a test asks (features/echoes.py).

    Its roll (``echoes.roll``, 30 % once the boss channel's chat is busy enough)
    would set the event off in a test that writes many messages - reactions and
    an announcement nobody expects.  Every test starts with a roll that never
    hits and with no window, event or config of an earlier test.
    """
    from altermmo.features import echoes

    monkeypatch.setattr(echoes, "roll", lambda chance_percent: False)
    echoes.reset()


@pytest.fixture(autouse=True)
def _no_god_fragments(monkeypatch):
    """No Fragment Boga drops unless a test asks for one (features/godshards.py).

    Its roll (``godshards.roll``, 10 % after a won legendary or mythic boss or
    Żniwiarz) would hit now and then in the many tests that win such a fight -
    an extra message and a database write.  Every test starts with a roll that
    never hits; a test of the fragments replaces it.
    """
    from altermmo.features import godshards

    monkeypatch.setattr(godshards, "roll", lambda *args, **kwargs: False)
    godshards._combining.clear()


@pytest.fixture(autouse=True)
def _no_rare_shrine_perks(monkeypatch):
    """The shrine draws none of its rarer perks and never several at once unless a test asks (features/modifiers.py).

    Both are own rolls (``modifiers.roll_rare``, ``modifiers.roll_count``,
    2026-12-01) before / around the prayer's legacy ``random.choice`` - which
    many tests rig to get one exact outcome.  Every test starts with rolls
    that never hit; a test of the new perks replaces them.
    """
    from altermmo.features import modifiers

    monkeypatch.setattr(modifiers, "roll_rare", lambda ordinary, rare: None)
    monkeypatch.setattr(modifiers, "roll_count", lambda: 1)


@pytest.fixture(autouse=True)
def _no_deity_pet(monkeypatch):
    """No Pani martwych wód comes after a won deity fight unless a test asks for her (features/deity.py).

    Her roll (``deity.roll_pet``, 25 %) would make every test that beats a
    deity a matter of luck - an extra egg, extra messages.  Every test starts
    with a roll that never hits (and with no deity fight remembered on a
    channel); a test of the gift replaces it.
    """
    from altermmo.features import deity

    monkeypatch.setattr(deity, "roll_pet", lambda *args, **kwargs: False)
    deity.reset()


@pytest.fixture(autouse=True)
def _no_dust_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture) carries no Nieuchwytny pył into a fight.

    Every typed fight reads its fighters' dust once before the countdown
    (``items.reserve_dust``, features/items.py).  Against the ``game``
    fixture's database, which has no address, that read would sit out the
    database layer's retries in every fight - and nobody can hold a dust there
    anyway, so the guard is empty at once.  With a real database (``game_db``)
    the dust is read for real.
    """
    from altermmo.features import items

    real = items.reserve_dust

    async def reserve_dust(bot, fighters):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return items.DustGuard()
        return await real(bot, fighters)

    monkeypatch.setattr(items, "reserve_dust", reserve_dust)


@pytest.fixture(autouse=True)
def _no_obol_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture) holds no Obol ostatniego kursu.

    Every death asks the obol first (``obol.spare``, from ``boss._set_dead``);
    against the ``game`` fixture's database that question would sit out the
    database layer's retries.  With a real database (``game_db``) it is asked for real.
    """
    from altermmo.features import obol

    real = obol.spare

    async def spare(bot, user_id):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return False
        return await real(bot, user_id)

    monkeypatch.setattr(obol, "spare", spare)


@pytest.fixture(autouse=True)
def _no_wine_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture): the party's winner gets no 100-letnie wino.

    The bottle's store would sit out the database layer's retries; with a real
    database (``game_db``) it is rolled and stored for real.
    """
    from altermmo.features import wine

    real = wine.party_prize

    async def party_prize(bot, winner):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return ""
        return await real(bot, winner)

    monkeypatch.setattr(wine, "party_prize", party_prize)


@pytest.fixture(autouse=True)
def _no_bond_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture): no bond grows after a fight, none is read.

    Every typed fight credits its fighters' bond once it is decided
    (``bond.after_fight``, features/bond.py) and every pet's fight stats and card
    ask for it (``bond.level_of``); against the ``game`` fixture's database that
    would sit out the database layer's retries.  With a real database
    (``game_db``) it is all done for real.
    """
    from altermmo.features import bond

    real_credit, real_level = bond.credit, bond.level_of

    def offline(bot):
        return not getattr(getattr(bot, "db", None), "_dsn", "")

    async def credit(bot, player_id, **kwargs):
        return None if offline(bot) else await real_credit(bot, player_id, **kwargs)

    async def level_of(bot, player_id, pet_id):
        return 0 if offline(bot) else await real_level(bot, player_id, pet_id)

    monkeypatch.setattr(bond, "credit", credit)
    monkeypatch.setattr(bond, "level_of", level_of)


@pytest.fixture(autouse=True)
def _no_level_cut(monkeypatch):
    """A level that came by chance is kept whatever the pet's class, unless a test asks for the cut.

    Since 2026-12-01 a (ultra) shiny or mythic pet keeps a loot level only with
    a part of the chance (``pets.level_roll`` with its own dice,
    ``pets.LEVEL_CHANCE_FACTOR``) - which would make every test that levels
    such a pet by a drop a matter of luck.  Every test starts with a roll that
    always keeps the level; a test of the cut puts the real one back.
    """
    from altermmo.features import pets

    monkeypatch.setattr(pets, "level_roll", lambda factor: True)


@pytest.fixture(autouse=True)
def _no_gem_slow_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture): no fighter's active gem adds slow.

    ``pets.get_pet_skills`` reads the active skill gem's slow once per fighter
    (``skills.active_gem_slow``); against the ``game`` fixture's database that
    read would sit out the database layer's retries.  With ``game_db`` it is real.
    """
    from altermmo.features import skills

    real = skills.active_gem_slow

    async def active_gem_slow(bot, player_id):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return 0
        return await real(bot, player_id)

    monkeypatch.setattr(skills, "active_gem_slow", active_gem_slow)


@pytest.fixture(autouse=True)
def _no_pet_powers_without_a_database(monkeypatch):
    """A bot without a database (the ``game`` fixture): no fighter brings a mythic companion's power.

    The fights read every fighter's power once before the countdown
    (``pets.fight_ability`` through ``petpowers.abilities``); against the
    ``game`` fixture's database that read would sit out the database layer's
    retries.  With a real database (``game_db``) it is read for real.
    """
    from altermmo.features import pets

    real = pets.fight_ability

    async def fight_ability(bot, player_id):
        if not getattr(getattr(bot, "db", None), "_dsn", ""):
            return ""
        return await real(bot, player_id)

    monkeypatch.setattr(pets, "fight_ability", fight_ability)


@pytest.fixture(autouse=True)
def _no_pace_database(monkeypatch):
    """The event pace (features/pace.py) neither writes nor reads its table unless a test asks.

    Every game command and click on the boss channel notes its player
    (``AlterBot.on_command`` / ``on_interaction``) and the event loop reads the
    table before its first pause; against the ``game`` fixture's database both
    would sit out the database layer's retries, and a write left running would
    outlive a ``game_db`` test.  The moments in memory are kept as in
    production (per bot); a test of the table puts the real functions back
    (``pace._real_write`` / ``pace._real_load``).
    """
    from altermmo.features import pace

    async def write(bot, player_id, when):
        return False

    async def load(bot, since):
        return []

    monkeypatch.setattr(pace, "_real_write", pace._write, raising=False)
    monkeypatch.setattr(pace, "_real_load", pace._load, raising=False)
    monkeypatch.setattr(pace, "_write", write)
    monkeypatch.setattr(pace, "_load", load)


@pytest.fixture(autouse=True)
def _no_veterans_database(monkeypatch):
    """The experienced players' counter (features/veterans.py) neither reads, counts nor seeds unless a test asks.

    Every boss fight, hunt and tower floor reads its fighters' fights and
    scrolls before the countdown, and every decided fight would be counted in
    the background: against the ``game`` fixture's database the read would sit
    out its timeout and a write left running would outlive a ``game_db`` test.
    So by default nobody is experienced (the rules are shown, as the existing
    tests expect), nothing is counted, the archive is not seeded and no bot's
    hook stays in the journal.  A test of the counter puts the real functions
    back (``veterans._real_read`` / ``_real_write`` / ``_real_seed_table`` /
    ``_real_seed``).
    """
    from altermmo.core import fightlog
    from altermmo.features import veterans

    async def read(bot, ids):
        return {}

    async def write(bot, ids):
        return False

    async def seed_table(bot, found):
        return None

    async def seed(bot):
        return 0

    for name, fake in (("_read", read), ("_write", write), ("_seed_table", seed_table), ("seed", seed)):
        monkeypatch.setattr(veterans, f"_real_{name.lstrip('_')}", getattr(veterans, name), raising=False)
        monkeypatch.setattr(veterans, name, fake)
    monkeypatch.setattr(fightlog, "decided_hook", None)


@pytest.fixture(autouse=True)
def _no_void_dimension(monkeypatch):
    """No fight happens in the Wymiar Pustki unless a test asks for it (features/voiddim.py).

    Its roll (``voiddim.roll``, 25 % of the fights with a mythic Void at
    somebody's side) would change the words and limits now and then in the
    tests that fight with such a pet.  Every test starts with a roll that
    never hits; a test of the dimension replaces it.
    """
    from altermmo.features import voiddim

    monkeypatch.setattr(voiddim, "roll", lambda: False)


@pytest.fixture(autouse=True)
def _no_special_missions(monkeypatch):
    """No special mission comes onto a board unless a test asks for one (features/missionspecials.py).

    Its roll (``missionspecials.roll``, 20 % of the new boards) would replace
    the first offer now and then in the many tests that know the board they
    rigged.  Every test starts with a roll that never hits and with no replay
    of an earlier test; a test of the special missions replaces it.
    """
    from altermmo.features import missionspecials

    monkeypatch.setattr(missionspecials, "roll", lambda chance: False)
    missionspecials._replaying.clear()


#: The ``bossVariants.json`` of ``special_bosses``: every boss is special, one variant ("mgla"),
#: the first picture of every rarity has it, repeats 1..5 for rarity 0..4.
SPECIAL_BOSSES = {
    "chance_percent": 100,
    "cosmetic_rerolls": {"0": 1, "1": 2, "2": 3, "3": 4, "4": 5},
    "variants": {"mgla": {"name": "Mgła", "line": "🌫️ Tego bossa spowija **Mgła**."}},
    "bosses": {"0": "mgla", "10": "mgla", "100": "mgla", "1000": "mgla", "10000": "mgla"},
}


@pytest.fixture
def special_bosses(monkeypatch, tmp_path):
    """``special_bosses(**changes)`` switches the special bosses on with a config of the test's own.

    Writes :data:`SPECIAL_BOSSES` (with ``changes`` replacing whole keys) into a
    folder of the test, points ``bossvariants.CONFIG_DIR`` there and returns
    the loaded config.  The numbers a test relies on are therefore its own: a
    retune of the shipped ``config/bossVariants.json`` (the chance set to 0,
    fewer repeats) must never turn a behaviour test red.
    """
    import json

    from altermmo.features import bossvariants

    folder = tmp_path / "special-bosses"
    folder.mkdir()
    monkeypatch.setattr(bossvariants, "CONFIG_DIR", folder)

    def write(**changes):
        (folder / bossvariants.CONFIG_FILE).write_text(
            json.dumps({**SPECIAL_BOSSES, **changes}, ensure_ascii=False), encoding="utf-8")
        return bossvariants.load()

    return write


@pytest.fixture
def short_timeouts(monkeypatch):
    """Scale every ``timing.timeout(...)`` down 1000x (600 s -> 0.6 s)."""
    from altermmo.core import timing

    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.001)


@pytest_asyncio.fixture
async def game(tmp_path):
    bundle = await fakes.make_game(tmp_path)
    try:
        yield bundle
    finally:
        await bundle.cleanup()
        await bundle.bot.supervisor.stop_all()
        from altermmo.core import fightlog
        from altermmo.features import reaper

        await reaper.stop()  # (a Reaper still waiting or playing: his task belongs to this test's loop)
        from altermmo.features import echoes

        await echoes.stop()  # (an "Echa rozmów" still running: its task belongs to this test's loop)
        await fightlog.stop()  # (as AlterBot.close does: watches and pending answers to "lag")


async def _ensure_test_database() -> bool:
    """Create the throw-away database when the test server is up."""
    import asyncpg

    base, _, name = TEST_DATABASE_URL.rpartition("/")
    if "test" not in name:
        raise RuntimeError(f"Refusing to run tests against database {name!r} (name must contain 'test').")
    global _database_created
    if _database_created:
        return True
    admin = None
    for _attempt in range(3):  # a busy server may need a moment
        try:
            admin = await asyncpg.connect(f"{base}/postgres", timeout=10)
            break
        except Exception:  # noqa: BLE001
            admin = None
    if admin is None:
        return False
    try:
        exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    _database_created = True
    return True


def pytest_sessionfinish(session, exitstatus):
    """Drop this process's throw-away database."""
    if not _database_created:
        return
    import asyncio

    import asyncpg

    base, _, name = TEST_DATABASE_URL.rpartition("/")

    async def drop() -> None:
        admin = await asyncpg.connect(f"{base}/postgres", timeout=10)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()

    try:
        asyncio.run(drop())
    except Exception as exc:  # noqa: BLE001 - leaving a test database behind is harmless
        print(f"\n(could not drop test database {name}: {exc})")


@pytest_asyncio.fixture
async def db():
    if not await _ensure_test_database():
        if REQUIRE_TEST_DB:
            pytest.fail("PostgreSQL test server is not reachable (see tests/conftest.py).")
        pytest.skip("PostgreSQL test server is not reachable (see tests/conftest.py).")
    database = Database(TEST_DATABASE_URL, max_size=3)
    await database.connect()
    try:
        await database.execute("DROP SCHEMA public CASCADE", idempotent=True)
        await database.execute("CREATE SCHEMA public", idempotent=True)
        try:
            from altermmo import schema
        except ImportError:
            schema = None
        if schema is not None:
            await schema.create_all(database)
        yield database
    finally:
        await database.close()


@pytest_asyncio.fixture
async def game_db(game, db):
    game.bot.db = db
    return game
