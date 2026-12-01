"""The companions' powers inside the typed fights (features/voiddim.py): the Wymiar Pustki and Martwe wody.

Owner's request (2026-12-01): the mythic Void opens the Wymiar Pustki in 25 % of the fights (other,
mysterious words, 35 % more time, the players are told before the fight); Pani martwych wód slows
the opponent by an extra 30 % at the start of every fight, 5 % less with every prompt, down to 0.
The fights: a boss alone (the mythic one too), the legendary party, a duel (and so the tournament),
every hunt, every floor of the tower.
"""

from __future__ import annotations

import pytest

from altermmo.core import challenge
from altermmo.features import boss, daily, petpowers, pets, tower, voiddim

from fakes import requested_word
from test_boss import duel_setup
from test_daily import ZERO, take_turns, team_answers
from test_mythic_pets import MYTHIC
from test_pet_away import send_away
from test_pets import add_owner, add_pet

VOID_WORDS = dict(voiddim.VOID_ACTIONS)
#: The real roll, before ``tests/conftest.py`` switches it off for every test.
REAL_ROLL = voiddim.roll
COUNTDOWN = "Uwaga!!! 3... 2... 1..."


# -- helpers ------------------------------------------------------------------------------------

@pytest.fixture
def powers(monkeypatch):
    """``powers[player.id] = "void" / "dead_waters"``: what each fighter's companion brings (no database)."""
    table: dict[int, str] = {}

    async def fight_ability(bot, player_id):
        return table.get(int(player_id), "")

    monkeypatch.setattr(pets, "fight_ability", fight_ability)
    return table


@pytest.fixture
def skills(monkeypatch):
    """Pet stats without a database: ``skills[player.id] = {"CRIT_PERC": 100}``; everybody else none."""
    table: dict[int, dict] = {}

    async def pet_skills(bot, player_id):
        return {**ZERO, **{key: float(value) for key, value in table.get(player_id, {}).items()}}

    monkeypatch.setattr(boss, "_pet_skills", pet_skills)
    monkeypatch.setattr(daily, "pet_skills", pet_skills)
    return table


@pytest.fixture
def rolls(monkeypatch):
    """The Wymiar Pustki's roll, answered by the test (``rolls.hit``) and counted (``rolls.asked``)."""
    class Rolls:
        hit = True
        asked = 0

    def roll():
        Rolls.asked += 1
        return Rolls.hit

    monkeypatch.setattr(voiddim, "roll", roll)
    return Rolls


@pytest.fixture
def asked(monkeypatch):
    """Every round asked: ``(prompt, word, limit)`` - the limit before the slow-send bonus."""
    real = challenge.ask
    rounds: list[tuple[str, str, float]] = []

    async def spy(bot, channel, prompt, **kwargs):
        rounds.append((prompt, kwargs.get("word"), kwargs["timeout"]))
        return await real(bot, channel, prompt, **kwargs)

    monkeypatch.setattr(challenge, "ask", spy)
    return rounds


def limits(rounds) -> list[float]:
    return [limit for _prompt, _word, limit in rounds]


def words(rounds) -> list[str]:
    return [word for _prompt, word, _limit in rounds]


def notice_of(player) -> str:
    return voiddim.MSG_NOTICE.format(player_id=player.id)


def index_of(channel, fragment: str) -> int:
    return next(index for index, message in enumerate(channel.sent) if fragment in message.text)


async def fight(game, kind: str, players, monkeypatch, *, rarity: int = 0, wrong=(3,)):
    """Run one fight of ``kind`` that ends after a few rounds (lost on the ``wrong`` prompts; a duel: a draw)."""
    scene = game.scene(players[0])
    take_turns(monkeypatch)
    if kind == "duel":
        monkeypatch.setattr(boss, "DUEL_MAX_TURNS", 3)
        duel_setup(game, players[0], players[1], starter=players[0])
        return await boss.duel_fight(scene, players, False)
    if kind == "single":                              # (its prompts name nobody: "1. Boss ...")
        game.auto_answer(players[0], wrong_on_round=wrong[0])
        return await boss.single_fight(scene, players[0], rarity, False, None)
    team_answers(game, players, wrong_rounds=set(wrong))
    if kind == "group":
        return await boss.group_fight(scene, players, False, None)
    if kind == "hunt":
        async def gathered(scene, first, panel=None):
            return list(players)

        monkeypatch.setattr(daily, "_gather_hunters", gathered)
        return await daily.hunt_mobs(scene, rarity, False, None, players[0])
    assert kind == "tower"
    return await tower.tower_fight(scene, rarity, players[0])


#: kind -> (players, rarity / floor, the wrong prompts that end it, the usual words, limits without powers)
FIGHTS = {
    "single": (1, 0, (3,), dict(boss.BOSS_ACTIONS), [7, 5.0, 5.0]),
    "mythic": (1, 4, (3,), dict(boss.MYTHIC_ACTIONS), [7, 1.5, 1.5]),
    "group": (2, 0, (3, 4), dict(boss.BOSS_ACTIONS), [7, 4.0, 4.0, 4.0]),
    "duel": (2, 0, (), dict(boss.DUEL_ACTIONS), [5.0, 5.0, 5.0]),
    "hunt": (2, 1, (3,), dict(daily.MOB_ACTIONS), [15, 4.0, 4.0]),
    "tower": (1, 2, (3,), dict(daily.MOB_ACTIONS), [15, 4.0, 4.0]),
}


async def run(game, kind, monkeypatch):
    count, rarity, wrong, _usual, _limits = FIGHTS[kind]
    players = [game.add_member(name) for name in ("Ala", "Ola")[:count]]
    await fight(game, "single" if kind == "mythic" else kind, players, monkeypatch, rarity=rarity, wrong=wrong)
    return players


# -- the module ---------------------------------------------------------------------------------

def test_the_void_words_are_twelve_plain_words_spelt_in_their_prompts():
    assert len(voiddim.VOID_ACTIONS) == 12 and len(VOID_WORDS) == 12
    for word, prompt in voiddim.VOID_ACTIONS:
        assert word.isascii() and word.isalpha() and word == word.lower()
        assert requested_word(prompt.format(foe="Boss")) == word
    assert not set(VOID_WORDS) & (set(dict(boss.BOSS_ACTIONS)) | set(dict(daily.MOB_ACTIONS))
                                  | set(dict(boss.DUEL_ACTIONS)) | set(dict(boss.MYTHIC_ACTIONS)))
    filled = voiddim.void_actions("Przeciwnik")
    assert [word for word, _ in filled] == list(VOID_WORDS)
    assert all("{foe}" not in prompt for _, prompt in filled)
    assert dict(filled)["echo"] == "Przeciwnik powtarza Twoje myśli. Wpisz **E C H O**"
    assert (voiddim.CHANCE, voiddim.TIME_PERC, voiddim.TIME_FACTOR) == (25, 35, 1.35)


def test_the_notice_is_short_lines_with_the_numbers():
    text = notice_of(type("P", (), {"id": 7})())
    assert text.splitlines() == ["🌌 **Wymiar Pustki!** Towarzysz <@7> rozdarł zasłonę.",
                                 "🔀 Słowa w tej walce są **inne niż zwykle**.",
                                 "⏳ Na każde masz **o 35% więcej czasu**."]


def test_the_roll_has_its_own_dice(monkeypatch):
    class Dice:
        def __init__(self, value):
            self.value = value

        def random(self):
            return self.value

    monkeypatch.setattr(voiddim, "roll", REAL_ROLL)
    monkeypatch.setattr(voiddim, "_rng", Dice(0.2499))
    assert voiddim.roll() is True
    monkeypatch.setattr(voiddim, "_rng", Dice(0.25))
    assert voiddim.roll() is False


def test_scale_and_the_limits_of_powers():
    assert voiddim.scale(7, False) == 7 and voiddim.scale(7, True) == pytest.approx(9.45)
    plain = voiddim.Powers()
    assert [plain.limit(1, 7), plain.limit(1, 5, 110), plain.scaled(5)] == [7, 5.5, 5]
    assert plain.prompts == 2
    void = voiddim.Powers(void=True)
    assert [void.limit(1, 7), void.limit(1, 4, 110), void.scaled(5)] == pytest.approx([9.45, 5.94, 6.75])
    waters = voiddim.Powers(waters=frozenset({1}))
    got = [waters.limit(1, 10) for _ in range(8)]
    assert got == pytest.approx([13.0, 12.5, 12.0, 11.5, 11.0, 10.5, 10.0, 10.0])
    # Only the prompts asked of the Lady's owner get more; every asked prompt is a step.
    waters = voiddim.Powers(waters=frozenset({1}))
    got = [waters.limit(asked, 10) for asked in (1, 2, 1, 2, 1)]
    assert got == pytest.approx([13.0, 10.0, 12.0, 10.0, 11.0])
    both = voiddim.Powers(void=True, waters=frozenset({1}))
    assert both.limit(1, 10, 110) == pytest.approx(10 * 1.40 * 1.35)            # (110 + 30) %, then x 1.35


# -- prepare: who brings what, one roll, the notice ---------------------------------------------

async def test_no_void_at_anybodys_side_no_roll_and_no_word(game, powers, rolls):
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    powers[ola.id] = petpowers.DEAD_WATERS
    result = await voiddim.prepare(game.scene(ala), [ala, ola])
    assert (result.void, result.waters, rolls.asked) == (False, frozenset({ola.id}), 0)
    assert not game.channel.sent


async def test_two_voids_one_roll_one_notice(game, monkeypatch, caplog, powers, rolls):
    caplog.set_level("INFO", logger=voiddim.__name__)
    ala, ola, ela = game.add_member("Ala"), game.add_member("Ola"), game.add_member("Ela")
    powers[ola.id] = powers[ela.id] = petpowers.VOID
    sent_with = []
    real_send = game.channel.send

    async def send(content=None, **kwargs):
        sent_with.append(kwargs.get("allowed_mentions"))
        return await real_send(content, **kwargs)

    monkeypatch.setattr(game.channel, "send", send)
    result = await voiddim.prepare(game.scene(ala), [ala, ola, ela])
    assert (result.void, result.opener, rolls.asked) == (True, ola.id, 1)
    assert [m.text for m in game.channel.sent] == [notice_of(ola)]
    [mentions] = sent_with                                             # (a mention that pings nobody)
    assert mentions is not None and not mentions.users and not mentions.everyone
    # The dimension goes to the log (the fight journal keeps its shape): who opened it, where.
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Void dimension: opened")]
    assert str(ola.id) in line and str(game.channel.id) in line


async def test_a_missed_roll_says_nothing(game, powers, rolls):
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.VOID
    rolls.hit = False
    result = await voiddim.prepare(game.scene(ala), [ala])
    assert (result.void, rolls.asked) == (False, 1) and not game.channel.sent


async def test_the_default_roll_of_the_tests_never_hits(game, powers):
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.VOID
    for _ in range(20):
        assert not (await voiddim.prepare(game.scene(ala), [ala])).void
    assert not game.channel.sent


async def test_prepare_never_fails_the_fight(game, monkeypatch, rolls):
    ala = game.add_member("Ala")

    async def broken(bot, players):
        raise RuntimeError("boom")

    monkeypatch.setattr(petpowers, "abilities", broken)
    result = await voiddim.prepare(game.scene(ala), [ala])
    assert result == voiddim.Powers() and rolls.asked == 0


@pytest.mark.parametrize("columns", [
    dict(type="Void", pet_lvl=0, **MYTHIC),                     # an egg: nothing yet
    dict(type="Void", pet_lvl=3),                               # a Void that is not mythic
    dict(type="Void", pet_lvl=3, shiny=True, ultra_shiny=True),
    dict(type="Nereth", pet_lvl=2, **MYTHIC),                   # the Lady: no Void
])
async def test_only_a_hatched_mythic_void_at_the_side_opens_it(game_db, rolls, columns):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, **columns)
    result = await voiddim.prepare(game.scene(ala), [ala])
    assert not result.void and rolls.asked == 0 and not game.channel.sent


async def test_a_void_on_a_mission_opens_nothing(game_db, rolls):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, type="Void", pet_lvl=2, **MYTHIC)
    assert (await voiddim.prepare(game.scene(ala), [ala])).void        # (at her side: it does)
    assert rolls.asked == 1
    await send_away(db, ala.id, 5)
    game.channel.sent.clear()
    assert not (await voiddim.prepare(game.scene(ala), [ala])).void
    assert rolls.asked == 1 and not game.channel.sent


async def test_a_lady_on_a_mission_brings_no_dead_waters(game_db):
    game, db = game_db, game_db.bot.db
    ala = game.add_member("Ala")
    await add_owner(db, ala.id, 5)
    await add_pet(db, 5, type="Nereth", pet_lvl=2, **MYTHIC)
    assert (await voiddim.prepare(game.scene(ala), [ala])).waters == frozenset({ala.id})
    await send_away(db, ala.id, 5)
    assert (await voiddim.prepare(game.scene(ala), [ala])).waters == frozenset()


# -- the fights ---------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", list(FIGHTS))
async def test_every_fight_in_the_void(game_db, monkeypatch, powers, skills, rolls, asked, kind):
    game = game_db
    _count, _rarity, _wrong, _usual, usual_limits = FIGHTS[kind]
    # The Void stands at the first fighter's side.
    original_add = game.add_member

    def add_member(name):
        member = original_add(name)
        if name == "Ala":
            powers[member.id] = petpowers.VOID
        return member

    monkeypatch.setattr(game, "add_member", add_member)
    players = await run(game, kind, monkeypatch)
    channel = game.channel
    assert rolls.asked == 1
    assert channel.count(notice_of(players[0])) == 1
    assert index_of(channel, notice_of(players[0])) < index_of(channel, COUNTDOWN)       # before the countdown
    assert words(asked) and all(word in VOID_WORDS for word in words(asked))
    assert limits(asked) == pytest.approx([limit * 1.35 for limit in usual_limits])     # the first round too
    foe = {"duel": "Przeciwnik", "hunt": "Potwór", "tower": "Potwór"}.get(kind, "Boss")
    for prompt, word, _limit in asked:                             # (the prompt as voiddim fills it in)
        assert prompt.endswith(VOID_WORDS[word].format(foe=foe))


@pytest.mark.parametrize("kind", list(FIGHTS))
async def test_every_fight_outside_the_void(game_db, monkeypatch, powers, skills, rolls, asked, kind):
    game = game_db
    _count, _rarity, _wrong, usual, usual_limits = FIGHTS[kind]
    rolls.hit = False
    original_add = game.add_member

    def add_member(name):
        member = original_add(name)
        if name == "Ala":
            powers[member.id] = petpowers.VOID
        return member

    monkeypatch.setattr(game, "add_member", add_member)
    players = await run(game, kind, monkeypatch)
    assert rolls.asked == 1                                       # (rolled - and missed)
    assert not game.channel.contains("Wymiar Pustki") and not game.channel.contains(str(players[0].id) + "> rozdarł")
    assert all(word in usual for word in words(asked))
    assert limits(asked) == pytest.approx(usual_limits)


@pytest.mark.parametrize("kind", ["group", "hunt", "duel"])
async def test_two_voids_in_one_fight_roll_once(game_db, monkeypatch, powers, skills, rolls, asked, kind):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    powers[ala.id] = powers[ola.id] = petpowers.VOID
    await fight(game, kind, [ala, ola], monkeypatch, rarity=1, wrong=FIGHTS[kind][2])
    assert rolls.asked == 1
    assert game.channel.count(notice_of(ala)) == 1 and not game.channel.contains(f"<@{ola.id}> rozdarł")
    assert words(asked) and all(word in VOID_WORDS for word in words(asked))
    assert limits(asked)[0] == pytest.approx(FIGHTS[kind][4][0] * 1.35)


async def test_the_tower_rolls_on_every_floor(game_db, monkeypatch, powers, skills, rolls, asked):
    game = game_db
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.VOID
    team_answers(game, [ala], wrong_rounds={2, 4})
    assert await tower.tower_fight(game.scene(ala), 1, ala) is False
    rolls.hit = False
    assert await tower.tower_fight(game.scene(ala), 1, ala) is False
    assert rolls.asked == 2 and game.channel.count(notice_of(ala)) == 1
    assert all(word in VOID_WORDS for word in words(asked[:2]))
    assert all(word in dict(daily.MOB_ACTIONS) for word in words(asked[2:]))
    assert limits(asked) == pytest.approx([15 * 1.35, 8 * 1.35, 15, 8])


async def test_the_void_comes_over_the_changed_commands(game_db, monkeypatch, powers, skills, rolls, asked):
    from altermmo.features import modifiers

    game = game_db
    real = modifiers.load_modifiers

    async def changed(bot):
        return {**await real(bot), modifiers.COMMANDS_CHANGED: 1}

    monkeypatch.setattr(modifiers, "load_modifiers", changed)
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.VOID
    await fight(game, "hunt", [ala], monkeypatch, rarity=0)
    assert words(asked) and all(word in VOID_WORDS for word in words(asked))


# -- Martwe wody in the fights ------------------------------------------------------------------

async def test_the_dead_waters_of_a_boss_alone_fall_per_prompt_and_a_crit_skips_no_step(
        game_db, monkeypatch, powers, skills, asked):
    game = game_db
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.DEAD_WATERS
    skills[ala.id] = {"CRIT_PERC": 100}                           # every right word is a crit: turns 1, 3, 5 ...
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 100)
    await fight(game, "single", [ala], monkeypatch, rarity=0, wrong=(9,))
    prompts = [prompt for prompt, _word, _limit in asked]
    assert [prompt.split(".")[0] for prompt in prompts] == ["1", "3", "5", "7", "9", "11", "13", "15", "17"]
    # 7 s x 130 %, then 5 s x (100 + 25, 20, 15, 10, 5, 0, 0, 0) %.
    assert limits(asked) == pytest.approx([9.1, 6.25, 6.0, 5.75, 5.5, 5.25, 5.0, 5.0, 5.0])
    assert not game.channel.contains("Wymiar Pustki")


@pytest.mark.parametrize("kind", ["hunt", "group"])
async def test_the_dead_waters_help_only_the_prompts_of_the_ladys_owner(
        game_db, monkeypatch, powers, skills, asked, kind):
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    powers[ala.id] = petpowers.DEAD_WATERS
    if kind == "hunt":
        await fight(game, "hunt", [ala, ola], monkeypatch, rarity=1, wrong=(5,))
    else:
        await fight(game, "group", [ala, ola], monkeypatch, wrong=(5, 6))
    asked_of = [prompt.split("**")[1] for prompt, _word, _limit in asked]
    assert asked_of[:5] == ["Ala", "Ola", "Ala", "Ola", "Ala"]
    first = 15 if kind == "hunt" else 7
    # Every asked prompt is a step (Ola's too); only Ala's get the extra: 30, -, 20, -, 10.
    assert limits(asked)[:5] == pytest.approx([first * 1.3, 4.0, 4.0 * 1.2, 4.0, 4.0 * 1.1])


async def test_the_dead_waters_in_the_tower_and_with_the_void_in_a_duel(game_db, monkeypatch, powers, skills,
                                                                       rolls, asked):
    game = game_db
    ala = game.add_member("Ala")
    powers[ala.id] = petpowers.DEAD_WATERS
    rolls.hit = False
    await fight(game, "tower", [ala], monkeypatch, rarity=2, wrong=(3,))
    assert limits(asked) == pytest.approx([15 * 1.3, 4.0 * 1.25, 4.0 * 1.2])
    assert rolls.asked == 0                                      # (nobody brings the Void)
    asked.clear()
    ola, ela = game.add_member("Ola"), game.add_member("Ela")
    powers[ola.id], powers[ela.id] = petpowers.VOID, petpowers.DEAD_WATERS
    rolls.hit = True
    game.channel.send_hooks.clear()
    await fight(game, "duel", [ola, ela], monkeypatch)
    # Ola (the Void) starts; Ela's rounds get Martwe wody's 25 % (the second prompt), all x 1.35.
    assert limits(asked) == pytest.approx([5 * 1.35, 5 * 1.25 * 1.35, 5 * 1.35])
    assert all(word in VOID_WORDS for word in words(asked))
