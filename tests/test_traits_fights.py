"""Charakter towarzysza - the traits that act inside the fights (features/traits/fights.py).

Owner, 2026-12-04: Narwany (the rivals' window against his single boss 30 s instead of 60, but his first word
of a boss fight 5 s instead of 7), Prowodyr (×2) / Nieśmiały (×0.5) of the chance to be asked in a group
fight, Towarzyski (+5 % slow to every member of a party of two or more, once; -5 % alone).
"""

from __future__ import annotations

import random

import pytest

from altermmo.core import challenge, timing
from altermmo.features import boss, daily, traits
from altermmo.features.traits import core, fights

from test_pets import add_owner, add_pet
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here
from test_traits_core import PET, Stop, with_pet


def stats(slow: float = 20) -> dict:
    return {**PET, "SLOW_PERC": slow}


# -- Narwany ------------------------------------------------------------------------------------------

async def test_narwany_shortens_the_rivals_window(game_db):
    db = game_db.bot.db
    await with_pet(db, 1, 5, "narwany")
    await with_pet(db, 2, 6, "prowodyr")
    await add_owner(db, 3, 0, pet_id_alt1=7)
    await add_pet(db, 7, pet_lvl=2, trait="narwany")                          # (in the stable: nothing)
    assert await traits.contest_seconds(game_db.bot, 1, 60) == 30
    assert await traits.contest_seconds(game_db.bot, 1, 4) == 4               # (only ever shorter: debug lobby)
    assert await traits.contest_seconds(game_db.bot, 2, 60) == 60
    assert await traits.contest_seconds(game_db.bot, 3, 60) == 60


async def test_the_contest_window_is_read_from_the_config(game_db, pet_traits):
    await with_pet(game_db.bot.db, 1, 5, "narwany")
    pet_traits(narwany={"contest_seconds": 45})
    assert await traits.contest_seconds(game_db.bot, 1, 60) == 45
    pet_traits(narwany={"contest_seconds": 0})                                # (a nonsense number: no change)
    assert await traits.contest_seconds(game_db.bot, 1, 60) == 60


def test_the_contest_line():
    assert fights.contest_line(60, 30) == "\n💢 *Towarzysz atakującego jest **Narwany** - zgłoszenia tylko przez **30 s**!*"
    assert fights.contest_line(60, 60) == "" and fights.contest_line(4, 4) == ""


async def test_the_lobby_of_a_narwany_lasts_thirty_seconds_and_says_so(game_db, monkeypatch):
    game = game_db
    attacker = game.add_member("Ala")
    await with_pet(game.bot.db, attacker.id, 5, "narwany")
    shown = []
    monkeypatch.setattr(boss, "LOBBY_STEP_DEBUG", boss.LOBBY_STEP)            # the test bot runs in debug mode
    monkeypatch.setattr(boss.ui, "when", lambda seconds: shown.append(seconds) or "<t:0:R>")

    async def nobody(inbox, wanted, window):
        shown.append(("waited", window, game.channel.sent[-1].content))
        return None

    monkeypatch.setattr(boss, "_next_message", nobody)
    assert await boss.single_init(game.scene(attacker, "!zaatakuj"), 0) is attacker
    assert shown[0] == 30 and shown[1][:2] == ("waited", 30)
    assert shown[1][2] == (boss.MSG_SINGLE_LOBBY.format(user_id=attacker.id, deadline="<t:0:R>")
                           + fights.contest_line(60, 30))


async def test_an_ordinary_lobby_is_unchanged(game_db, monkeypatch):
    game = game_db
    attacker = game.add_member("Ala")
    await with_pet(game.bot.db, attacker.id, 5, "towarzyski")
    seen = []
    monkeypatch.setattr(boss, "LOBBY_STEP_DEBUG", boss.LOBBY_STEP)
    monkeypatch.setattr(boss.ui, "when", lambda seconds: "<t:0:R>")

    async def nobody(inbox, wanted, window):
        seen.append((window, game.channel.sent[-1].content))
        return None

    monkeypatch.setattr(boss, "_next_message", nobody)
    assert await boss.single_init(game.scene(attacker, "!zaatakuj"), 0) is attacker
    assert seen == [(60, boss.MSG_SINGLE_LOBBY.format(user_id=attacker.id, deadline="<t:0:R>"))]


@pytest.mark.parametrize(("kind", "seconds"), [(traits.KIND_BOSS, 5), (traits.KIND_GROUP, 5),
                                               (traits.KIND_HUNT, 7), (traits.KIND_TOWER, 7),
                                               (traits.KIND_DEITY, 7)])
async def test_narwany_s_first_word_is_shorter_only_against_a_boss(game_db, kind, seconds):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "narwany")
    fight = await traits.fight_start(game_db.scene(ala), [ala], {ala.id: stats()}, kind=kind)
    assert fight.first_round_seconds(ala, boss.FIRST_ROUND_TIME) == seconds
    assert fight.first_round_seconds(ala, 3) == 3                             # (never longer)
    assert game_db.channel.contains("narwany towarzysz") is (kind in traits.BOSS_KINDS)


async def test_narwany_in_the_legendary_party(game_db):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "narwany")
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola], {ala.id: stats(), ola.id: stats()},
                                     kind=traits.KIND_GROUP)
    assert fight.first_round_seconds(ala, 7) == 5 and fight.first_round_seconds(ola, 7) == 7
    assert game_db.channel.contains("💢 **Ala**: narwany towarzysz rwie się do walki - jeśli pierwsze słowo "
                                    "trafi do niego, ma tylko **5 s**!")


async def test_the_single_boss_s_first_word_of_a_narwany(game_db, monkeypatch):
    game = game_db
    ala = game.add_member("Ala")
    await with_pet(game.bot.db, ala.id, 5, "narwany")
    limits = []

    async def skills(bot, player_id):
        return dict(PET)

    async def quiet(*args, **kwargs):
        return None

    async def first_round(bot, channel, prompt, *, limit, **kwargs):
        limits.append(limit)
        raise Stop

    monkeypatch.setattr(boss, "_pet_skills", skills)
    monkeypatch.setattr(challenge, "countdown", quiet)
    monkeypatch.setattr(boss, "_boss_round", first_round)
    monkeypatch.setattr(timing, "PAUSE_SCALE", 0)
    with pytest.raises(Stop):
        await boss.single_fight(game.scene(ala), ala, 0, False, None)
    assert limits == [pytest.approx(5)]
    assert game.channel.contains("💢 **Ala**: narwany towarzysz rwie się do walki - pierwsze słowo trzeba "
                                 "wpisać w **5 s**!")


# -- Prowodyr / Nieśmiały -------------------------------------------------------------------------------

async def test_the_weights_of_prowodyr_and_niesmialy(game_db):
    db = game_db.bot.db
    ala, ola, ela = game_db.add_member("Ala"), game_db.add_member("Ola"), game_db.add_member("Ela")
    await with_pet(db, ala.id, 5, "prowodyr")
    await with_pet(db, ola.id, 6, "niesmialy")
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola, ela], {}, kind=traits.KIND_HUNT)
    assert [fight.prompt_weight(player) for player in (ala, ola, ela)] == [2, 0.5, 1]


async def test_prowodyr_is_asked_more_often(game_db, monkeypatch):
    db = game_db.bot.db
    ala, ola, ela = game_db.add_member("Ala"), game_db.add_member("Ola"), game_db.add_member("Ela")
    await with_pet(db, ala.id, 5, "prowodyr")
    await with_pet(db, ola.id, 6, "niesmialy")
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola, ela], {}, kind=traits.KIND_GROUP)
    monkeypatch.setattr(core, "RNG", random.Random(7))
    picks = [fight.pick([ala, ola, ela]) for _ in range(7000)]
    # Weights 2 : 0.5 : 1 -> 4000 : 1000 : 2000.
    assert 3700 < picks.count(ala) < 4300 and 850 < picks.count(ola) < 1150 and 1800 < picks.count(ela) < 2200


async def test_alone_the_old_draw_stays(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "prowodyr")
    fight = await traits.fight_start(game_db.scene(ala), [ala], {ala.id: stats()}, kind=traits.KIND_HUNT)
    asked = []
    monkeypatch.setattr(random, "choice", lambda pool: asked.append(list(pool)) or pool[0])
    assert fight.prompt_weight(ala) == 1 and fight.pick([ala]) is ala and asked == [[ala]]


async def test_the_weights_are_read_from_the_config(game_db, pet_traits):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "prowodyr")
    await with_pet(game_db.bot.db, ola.id, 6, "niesmialy")
    pet_traits(prowodyr={"weight": 3}, niesmialy={"weight": -1})              # (a negative weight: ignored)
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola], {}, kind=traits.KIND_GROUP)
    assert fight.prompt_weight(ala) == 3 and fight.prompt_weight(ola) == 1


async def test_the_group_hunt_aims_its_words_through_the_weights(game_db, monkeypatch):
    """``daily.hunt_mobs`` asks ``TraitFight.pick``: the Prowodyr's weight reaches the real draw."""
    game = game_db
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await with_pet(game.bot.db, ala.id, 5, "prowodyr")
    weighed = []

    def pick(self, candidates):
        weighed.append([self.prompt_weight(player) for player in candidates])
        raise Stop

    async def gathered(scene, first, panel=None):
        return [ala, ola]

    async def skills(bot, player_id):
        return dict(PET)

    async def quiet(*args, **kwargs):
        return None

    monkeypatch.setattr(core.TraitFight, "pick", pick)
    monkeypatch.setattr(daily, "_gather_hunters", gathered)
    monkeypatch.setattr(daily, "pet_skills", skills)
    monkeypatch.setattr(challenge, "countdown", quiet)
    monkeypatch.setattr(timing, "PAUSE_SCALE", 0)
    with pytest.raises(Stop):
        await daily.hunt_mobs(game.scene(ala), 0, False, None, ala)
    assert weighed == [[2, 1]]


# -- Towarzyski -----------------------------------------------------------------------------------------

async def test_towarzyski_cheers_up_the_whole_party_once(game_db):
    db = game_db.bot.db
    ala, ola, ela = game_db.add_member("Ala"), game_db.add_member("Ola"), game_db.add_member("Ela")
    await with_pet(db, ala.id, 5, "towarzyski")
    await with_pet(db, ola.id, 6, "towarzyski")
    pets_ = {ala.id: stats(), ola.id: stats(), ela.id: stats(0)}
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola, ela], pets_, kind=traits.KIND_GROUP)
    assert [pets_[player.id]["SLOW_PERC"] for player in (ala, ola, ela)] == [25, 25, 5]   # (no stacking)
    assert fight.lines == ["🤝 **Ala, Ola**: towarzyski towarzysz rozkręca drużynę - +5% spowolnienia dla każdego!"]
    assert game_db.channel.contains("🤝 **Ala, Ola**") and fight.felt


async def test_towarzyski_alone_is_sad(game_db):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "towarzyski")
    one, fight = await traits.fight_start_one(game_db.scene(ala), ala, stats(), kind=traits.KIND_TOWER)
    assert one["SLOW_PERC"] == 15 and not fight.lines and not fight.felt      # (the drawback is not announced)
    low, _fight = await traits.fight_start_one(game_db.scene(ala), ala, stats(-8), kind=traits.KIND_HUNT)
    assert low["SLOW_PERC"] == -10                                            # (the clamp)


async def test_towarzyski_comes_before_podroznik_s_factor(game_db):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "towarzyski")
    await with_pet(game_db.bot.db, ola.id, 6, "podroznik")
    pets_ = {ala.id: stats(), ola.id: stats()}
    await traits.fight_start(game_db.scene(ala), [ala, ola], pets_, kind=traits.KIND_HUNT)
    assert pets_[ala.id]["SLOW_PERC"] == 25 and pets_[ola.id]["SLOW_PERC"] == pytest.approx(20)   # ((20+5)×0.8)


async def test_towarzyski_numbers_come_from_the_config(game_db, pet_traits):
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(game_db.bot.db, ala.id, 5, "towarzyski")
    pet_traits(towarzyski={"group_slow": 8, "solo_slow": 0})
    pets_ = {ala.id: stats(), ola.id: stats()}
    await traits.fight_start(game_db.scene(ala), [ala, ola], pets_, kind=traits.KIND_GROUP)
    assert pets_[ala.id]["SLOW_PERC"] == 28 and pets_[ola.id]["SLOW_PERC"] == 28
    one, _fight = await traits.fight_start_one(game_db.scene(ala), ala, stats(), kind=traits.KIND_HUNT)
    assert one["SLOW_PERC"] == 20


async def test_a_towarzyski_in_the_stable_cheers_nobody(game_db):
    db = game_db.bot.db
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await add_owner(db, ala.id, 0, pet_id_alt1=10)
    await add_pet(db, 10, pet_lvl=2, trait="towarzyski")
    pets_ = {ala.id: stats(), ola.id: stats()}
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola], pets_, kind=traits.KIND_GROUP)
    assert pets_[ala.id]["SLOW_PERC"] == 20 and not fight.lines


async def test_the_owner_s_test_fight_feels_it_too(game_db):
    """A deity's test (``consume`` False) changes nothing lasting - Towarzyski changes nothing lasting at all."""
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "towarzyski")
    one, _fight = await traits.fight_start_one(game_db.scene(ala), ala, stats(), kind=traits.KIND_DEITY,
                                               consume=False)
    assert one["SLOW_PERC"] == 15
