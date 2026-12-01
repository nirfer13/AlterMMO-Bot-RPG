"""features/missionspecials.py: the special missions of the board (owner, 2026-12-01, evening).

The Zasadzka (PvP), the Zwiady, the Rozbudowa stajni and the Zebranie informacji: their configs, the roll
that puts one on a board, the send (the outcome drawn and stored), the claim (paid in one transaction) and
what the player sees (the board, the result, the replay of the fight, the report by DM).
"""

from __future__ import annotations

import json
import random
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from altermmo.core import clock
from altermmo.core.state import BossPhase
from altermmo.features import missions, missionspecials as specials, pets, training

from test_missions import board, come_back, embed_of, labels, open_panel, player_with
from test_pets import add_owner, add_pet, owner_row, pet_row
from test_pets import plain_cards  # noqa: F401 - autouse: plain pictures

SHIPPED = json.loads(specials.CONFIG_FILE.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_questions():
    pets._awaiting_confirmation.clear()
    yield
    pets._awaiting_confirmation.clear()


@pytest.fixture(autouse=True)
def no_pictures(monkeypatch, tmp_path):
    folder = tmp_path / "mission-pictures"
    folder.mkdir()
    monkeypatch.setattr(missions, "PICTURES_DIR", folder)
    return folder


@pytest.fixture
def special(monkeypatch, tmp_path):
    """``special(kind, **changes)``: every new board gets the special mission ``kind`` (the only weight)."""
    path = tmp_path / "missionsSpecial.json"
    monkeypatch.setattr(specials, "CONFIG_FILE", path)
    monkeypatch.setattr(specials, "roll", lambda chance: True)

    def write(kind: str | None = None, **changes):
        raw = json.loads(json.dumps(SHIPPED))
        if kind is not None:
            for name, entry in raw["missions"].items():
                entry["weight"] = 1 if name == kind else 0
        raw.update(changes)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        try:
            return specials.load_config(path)
        except specials.SpecialConfigError:
            return None

    write()
    return write


@pytest.fixture
def tips(monkeypatch, tmp_path):
    path = tmp_path / "missionTips.json"
    monkeypatch.setattr(specials, "TIPS_FILE", path)

    def write(entries):
        path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        return path

    write([{"id": "pierwsza", "text": "Pierwsza ciekawostka."}, {"id": "druga", "text": "Druga ciekawostka."}])
    return write


# ============================================ the configs ===========================================

def test_the_shipped_config_has_the_owners_defaults():
    config = specials.load_config()
    assert config.chance == specials.Fraction(1, 5)
    assert {kind: (s.key, s.weight, s.tier, s.hours) for kind, s in config.missions.items()} == {
        "ambush": ("zasadzka", 3, 0, 3), "scout": ("zwiady", 3, 0, 1), "stable": ("stajnia", 2, 1, 6),
        "tips": ("informacje", 4, 0, 2)}
    assert config.missions["ambush"].needs == () and "DETECTION" in config.missions["scout"].needs
    assert config.ambush == specials.AmbushRules(7, 10, 20, 15, 10, 10) and config.stable_series == 5
    # A key of its own: no mission of the catalog is called like a special one.
    keys = {mission.key for mission in missions.load_config().missions}
    assert not keys & {s.key for s in config.missions.values()}


def _broken(change):
    raw = json.loads(json.dumps(SHIPPED))
    change(raw)
    return raw


@pytest.mark.parametrize("change, said", [
    (lambda raw: raw.pop("chance"), "missing chance"),
    (lambda raw: raw.update(extra=1), "unknown extra"),
    (lambda raw: raw.update(chance=1.5), "chance must be"),
    (lambda raw: raw["missions"]["ambush"].update(needs=["CRIT_PERC"]), "must be empty"),
    (lambda raw: raw["missions"]["scout"].update(needs=["CRIT_PERC"]), "must have DETECTION"),
    (lambda raw: raw["missions"]["tips"].update(needs=[]), "1-3 stats"),
    (lambda raw: raw["missions"]["tips"].update(needs=["LUCK"]), "different stats"),
    (lambda raw: raw["missions"]["stable"].update(key="zwiady"), "used twice"),
    (lambda raw: raw["missions"]["stable"].update(tier="boskie"), "tier must be"),
    (lambda raw: raw["missions"]["stable"].update(hours=0), "hours must be"),
    (lambda raw: raw["missions"]["tips"].update(flavour="Wielka wyprawa po wiedzę."), "wyprawa"),
    (lambda raw: raw["ambush"].update(scrolls_percent_min=30), "above scrolls_percent_max"),
    (lambda raw: raw["ambush"].pop("points_max"), "missing points_max"),
    (lambda raw: raw["stable"].update(series=0), "stable.series"),
])
def test_a_broken_config_is_refused(tmp_path, change, said):
    path = tmp_path / "missionsSpecial.json"
    path.write_text(json.dumps(_broken(change), ensure_ascii=False), encoding="utf-8")
    with pytest.raises(specials.SpecialConfigError, match=said):
        specials.load_config(path)


def test_the_shipped_tips_are_valid():
    found = specials.load_tips()
    assert found and len({tip.id for tip in found}) == len(found)


@pytest.mark.parametrize("entries, said", [
    ({"id": "a", "text": "b"}, "must be a list"),
    ([], "must be a list"),
    ([{"id": "a", "text": "b", "extra": 1}], "exactly id and text"),
    ([{"id": "Nie Kebab", "text": "b"}], "kebab-case"),
    ([{"id": "a", "text": "b"}, {"id": "a", "text": "c"}], "used twice"),
    ([{"id": "a", "text": "Zbierzcie lobby."}], "lobby"),
    ([{"id": "a", "text": "x" * 601}], "longer than"),
    ([{"id": "a", "text": "  "}], "must be a text"),
])
def test_a_broken_tips_file_is_refused(tmp_path, entries, said):
    path = tmp_path / "missionTips.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    with pytest.raises(specials.SpecialConfigError, match=said):
        specials.load_tips(path)


def test_a_tips_file_that_is_no_json_is_refused(tmp_path):
    path = tmp_path / "missionTips.json"
    path.write_text("[{", encoding="utf-8")
    with pytest.raises(specials.SpecialConfigError):
        specials.load_tips(path)
    with pytest.raises(specials.SpecialConfigError):
        specials.load_tips(tmp_path / "nothing.json")


# ============================================ the pure rules =========================================

def test_a_tip_not_seen_yet_comes_first_and_then_a_new_round(monkeypatch):
    monkeypatch.setattr(specials, "_rng", random.Random(1))
    found = (specials.Tip("a", "A"), specials.Tip("b", "B"), specials.Tip("c", "C"))
    assert {specials.pick_tip(found, {"a": 1, "b": 1}).id for _ in range(20)} == {"c"}
    assert {specials.pick_tip(found, {"a": 2, "b": 1, "c": 1}).id for _ in range(40)} == {"b", "c"}
    assert {specials.pick_tip(found, {}).id for _ in range(60)} == {"a", "b", "c"}


@pytest.mark.parametrize("have, percent, cap, share", [
    (100, 10, 15, 10), (100, 20, 15, 15), (7, 10, 15, 1), (4, 10, 15, 0), (5, 10, 15, 1), (0, 20, 15, 0),
    (-3, 20, 15, 0), (50, 0, 15, 0), (50, 10, 0, 0)])
def test_the_share_is_rounded_half_up_capped_and_never_negative(have, percent, cap, share):
    assert specials._share(have, percent, cap) == share


def _outcome(seed, first, second):
    return {"seed": seed, "attacker": {"stats": first}, "target": {"stats": second}}


def test_the_stored_fight_is_the_same_every_time_and_a_draw_is_decided_by_its_seed():
    strong = {"CRIT_PERC": 30.0, "SLOW_PERC": 20.0, "DEF_PERC": 10.0}
    weak = {"CRIT_PERC": 5.0}
    for seed in range(20):
        first, winner = specials.ambush_fight(_outcome(seed, strong, weak))
        again, winner_again = specials.ambush_fight(_outcome(seed, strong, weak))
        assert first == again and winner == winner_again
        assert first == training.simulate(strong, weak, random.Random(seed))
    walls = {"DEF_PERC": 100.0}                                       # nobody can hurt anybody: a draw
    sparring, winner = specials.ambush_fight(_outcome(3, walls, walls))
    assert sparring.winner is None and winner in (0, 1)
    rng = random.Random(3)
    training.simulate(walls, walls, rng)
    assert winner == rng.randrange(2)


def test_a_zasadzka_has_no_chance_and_names_the_strongest_fighter():
    offer = specials.special_offer(missions.load_config(), specials.load_config().missions["ambush"])
    assert offer["special"] == "ambush" and offer["needs"] == [] and offer["star"] is None
    strong = {"crit_perc": 40, "slow_perc": 30, "def_perc": 20, "pet_skills": 0, "detection": False}
    weak = {"crit_perc": 1, "pet_skills": 9, "detection": True}
    assert missions.chance_of(offer, strong) == missions.chance_of(offer, weak) == 0
    ranked = missions.ranked(offer, [pets.MissionPet("active:1", 0, weak), pets.MissionPet("1:2", 1, strong)])
    assert [pet.key for _chance, pet in ranked] == ["1:2", "active:1"]
    assert specials.fight_power(strong) > specials.fight_power(weak)


def test_only_a_pet_that_detects_bosses_may_go_on_the_zwiady():
    offer = specials.special_offer(missions.load_config(), specials.load_config().missions["scout"])
    seeing = {"detection": True, "pet_skills": 3}
    blind = {"detection": False, "pet_skills": 9}
    ranked = missions.ranked(offer, [pets.MissionPet("active:1", 0, blind), pets.MissionPet("1:2", 1, seeing)])
    assert [pet.key for _chance, pet in ranked] == ["1:2"]
    assert ranked[0][0] == 38 + 2 * 3 + 42                                   # zwykłe: base + talent + span * 1


@pytest.mark.parametrize("entry, text", [
    ({"kind": "ambush", "won": True, "scrolls": 3, "points": 2, "target": "Bob"},
     "⚔️ **Wygrana!** Zabiera mu 3 zwoje odrodzenia i 2 pkt rankingu."),
    ({"kind": "ambush", "won": False, "scrolls": 1, "points": 0, "target": "Bob"},
     "💔 **Przegrana.** Gracz **Bob** zabiera Ci 1 zwój odrodzenia."),
    ({"kind": "ambush", "won": True, "scrolls": 0, "points": 0}, specials.MSG_LINE_AMBUSH_NOTHING_WON),
    ({"kind": "ambush", "won": False, "scrolls": 0, "points": 0}, specials.MSG_LINE_AMBUSH_NOTHING_LOST),
    ({"kind": "scout", "dm": True}, specials.MSG_LINE_SCOUT),
    ({"kind": "scout", "dm": False}, specials.MSG_LINE_SCOUT_FAILED),
    ({"kind": "scout", "dm": None}, specials.MSG_LINE_SCOUT_FAILED),
    ({"kind": "stable", "progress": 2, "of": 5}, "🔨 Rozbudowa stajni: postęp **2/5**"),
    ({"kind": "stable", "progress": 2, "of": 5, "failed": True},
     "🔨 Rozbudowa stajni: postęp bez zmian - **2/5**"),
    ({"kind": "stable", "progress": 5, "of": 5, "places": 7},
     "🔨 Rozbudowa stajni: postęp **5/5**\n🐴 **Stajnia rozbudowana!** Masz teraz 7 miejsc."),
    ({"kind": "stable", "progress": 5, "of": 5, "comp": {"scrolls": 10}},
     "🔨 Rozbudowa stajni: postęp **5/5**\n🐴 Stajnia rozbudowana - ale masz już wszystkie miejsca, więc "
     "dostajesz 10 zwojów odrodzenia"),
    ({"kind": "tip", "text": "Coś ważnego."}, "📖 **Czego się dowiedział:**\nCoś ważnego."),
])
def test_every_special_line(entry, text):
    assert specials.result_line(entry) == text


def test_the_scout_report_in_words():
    moment = clock.utcnow().replace(microsecond=0) + timedelta(hours=2)
    text = specials.report_text({"at": moment.isoformat(), "rarity": 4})
    hour = moment.astimezone(clock.WARSAW).strftime("%H:%M")
    assert f"około **{hour}**" in text and "🟥 **mityczny**" in text and "jeśli nic się nie zmieni" in text
    assert f"<t:{int(moment.timestamp())}:t>" not in text and f"<t:{int(moment.timestamp())}:R>" in text  # (the hour once)
    assert specials.report_text({}) == specials.MSG_REPORT_NONE


def test_the_rules_of_the_board_are_short_bold_lines():
    config = specials.load_config()
    for kind in specials.KINDS:
        for line in specials.rules_text(kind, config).splitlines():
            assert line.startswith("- **") and line.endswith("**")
    assert specials.rules_text("stable", config, progress=2).endswith("Postęp: **2/5**")


# ============================================ the database ===========================================

async def two_players(game, *, ala_stats=None, bob_stats=None, ala_scrolls=0, bob_scrolls=0):
    """Ala (pet 5, at her side) and Bob (pet 8, at his side, active today)."""
    db = game.bot.db
    ala = game.add_member("Ala")
    bob = game.add_member("Bob")
    await add_owner(db, ala.id, 5, reroll_scroll=ala_scrolls)
    await add_owner(db, bob.id, 8, reroll_scroll=bob_scrolls)
    await add_pet(db, 5, pet_name="Burek", pet_lvl=2, pet_skills=3, **(ala_stats or {}))
    await add_pet(db, 8, pet_name="Azor", pet_lvl=2, pet_skills=3, type="Dog", **(bob_stats or {}))
    await db.execute("INSERT INTO PLAYER_ACTIVITY (PLAYER_ID, LAST_SEEN) VALUES ($1, now() - interval '2 days')",
                     bob.id)
    return ala, bob


STRONG = {"crit_perc": 100, "slow_perc": 100, "def_perc": 95}


async def send_special(game, member, kind, *, pet_key="active:5"):
    row = await missions.roll_board(game.bot, member.id)
    offer = json.loads(row["offers"])[0]
    assert offer["special"] == kind
    pet = await pet_row(game.bot.db, int(pet_key.split(":")[1]))
    sent = await missions.send(game.bot, member, row["mission_id"], 0, pet_key, missions.chance_of(offer, pet))
    return row, sent


async def points(db, player_id):
    value = await db.fetchval("SELECT POINTS FROM RANKING WHERE ID = $1", str(player_id))
    return None if value is None else int(value)


async def test_a_board_gets_one_special_mission_in_place_of_its_first_offer(game_db, special):
    special("tips")
    ala = await player_with(game_db)
    row = await missions.roll_board(game_db.bot, ala.id)
    offers = json.loads(row["offers"])
    assert offers[0]["special"] == "tips" and offers[0]["key"] == "informacje" and offers[0]["hours"] == 2
    assert all("special" not in offer for offer in offers[1:]) and len(offers) == 3


async def test_without_the_roll_or_with_a_broken_config_the_board_is_ordinary(game_db, special, monkeypatch):
    ala = await player_with(game_db)
    special("tips", chance="many")                                             # broken: no special missions
    row = await missions.roll_board(game_db.bot, ala.id)
    assert all("special" not in offer for offer in json.loads(row["offers"]))
    assert any("missionsSpecial.json" in text for text in game_db.bot.owner_log)


@pytest.mark.parametrize("kind", ["ambush", "scout", "stable"])
async def test_a_special_mission_the_player_cannot_take_is_never_offered(game_db, special, kind):
    special(kind)
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 5, stable_places=pets.STABLE_MAX_PLACES)          # every place: no Rozbudowa
    await add_pet(db, 5, pet_name="Burek", pet_lvl=2, detection=False)          # no detection: no Zwiady
    row = await missions.roll_board(game_db.bot, ala.id)                           # nobody to attack either
    assert all("special" not in offer for offer in json.loads(row["offers"]))


async def test_the_zasadzka_takes_scrolls_and_points_from_the_attacked_player(game_db, special, monkeypatch):
    special("ambush")
    db = game_db.bot.db
    ala, bob = await two_players(game_db, ala_stats=STRONG, bob_scrolls=40)
    await db.execute("INSERT INTO RANKING (ID, NICK, POINTS) VALUES ($1, 'Bob', 37)", str(bob.id))
    monkeypatch.setattr(specials._rng, "randint", lambda low, high: 20)            # 20 % of his scrolls
    row, sent = await send_special(game_db, ala, "ambush")
    assert sent.status == "ok" and sent.chance == 0
    outcome = json.loads(sent.row["outcome"])
    assert outcome["result"] == "success" and outcome["target"]["id"] == bob.id
    assert outcome["target"]["pet"] == "Azor" and outcome["attacker"]["pet"] == "Burek"
    assert outcome["scrolls_percent"] == 20 and outcome["rewards"] == []
    assert sent.row["ends_at"] - sent.row["sent_at"] == timedelta(hours=3)
    await come_back(db, row["mission_id"])
    claimed = await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True)
    assert claimed.granted.lines == [{"kind": "ambush", "won": True, "target_id": bob.id, "target": "Bob",
                                      "target_pet": "Azor", "scrolls": 8, "points": 4}]
    assert (await owner_row(db, ala.id))["reroll_scroll"] == 8 and (await owner_row(db, bob.id))["reroll_scroll"] == 32
    assert await points(db, ala.id) == 4 and await points(db, bob.id) == 33
    assert bob.dms and "**Ala**" in bob.dms[-1] and "Zabrał Ci 8 zwojów odrodzenia i 4 pkt rankingu." in bob.dms[-1]
    assert not ala.dms
    # A second claim pays nothing.
    assert await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True) is None
    assert await points(db, ala.id) == 4


async def test_a_lost_zasadzka_gives_the_attacker_s_scrolls_and_points_to_the_other(game_db, special, monkeypatch):
    special("ambush")
    db = game_db.bot.db
    ala, bob = await two_players(game_db, bob_stats=STRONG, ala_scrolls=200)
    await db.execute("INSERT INTO RANKING (ID, NICK, POINTS) VALUES ($1, 'Ala', 300)", str(ala.id))
    monkeypatch.setattr(specials._rng, "randint", lambda low, high: 10)
    row, sent = await send_special(game_db, ala, "ambush")
    outcome = json.loads(sent.row["outcome"])
    assert outcome["result"] == "fail" and outcome["rewards"] == [{"kind": "shards", "n": 1}]
    await come_back(db, row["mission_id"])
    claimed = await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True)
    assert {"kind": "ambush", "won": False, "target_id": bob.id, "target": "Bob", "target_pet": "Azor",
            "scrolls": 15, "points": 10} in claimed.granted.lines                  # 20 / 30, cut to 15 / 10
    ala_row, bob_row = await owner_row(db, ala.id), await owner_row(db, bob.id)
    assert (ala_row["reroll_scroll"], ala_row["reroll_scroll_shard"]) == (185, 1) and bob_row["reroll_scroll"] == 15
    assert await points(db, ala.id) == 290 and await points(db, bob.id) == 10
    assert "odparł" in bob.dms[-1] and "W nagrodę dostajesz 15 zwojów odrodzenia i 10 pkt rankingu." in bob.dms[-1]
    shown = missions.result_embed(ala.id, await board(db, ala.id), missions.load_config())
    assert shown.embed.title == "❌ Burek przegrał walkę w zasadzce"
    text = shown.embed.description
    assert "na towarzysza **Azor** gracza **Bob**" in text and f"<@{bob.id}>" not in text
    assert "💔 **Przegrana.** Gracz **Bob** zabiera Ci 15 zwojów odrodzenia i 10 pkt rankingu." in text
    assert "Na pocieszenie przyniósł:\n👉 1 fragment zwoju" in text


async def test_nobody_to_attack_sends_nothing(game_db, special):
    special("ambush")
    db = game_db.bot.db
    ala, bob = await two_players(game_db)
    row = await missions.roll_board(game_db.bot, ala.id)
    await db.execute("DELETE FROM PLAYER_ACTIVITY")                                 # Bob is not active any more
    sent = await missions.send(game_db.bot, ala, row["mission_id"], 0, "active:5", 0)
    assert sent.status == missions.NO_TARGET and (await board(db, ala.id))["status"] == "offered"


async def test_an_injured_away_or_egg_pet_is_never_attacked_and_activity_counts_seven_days(game_db, special):
    db = game_db.bot.db
    ala, bob = await two_players(game_db)
    config = specials.load_config()
    found = await specials.targets(db, game_db.bot, ala.id, 7)
    assert [member.id for _row, member in found] == [bob.id]
    await db.execute("UPDATE PLAYER_ACTIVITY SET LAST_SEEN = now() - interval '8 days'")
    assert await specials.targets(db, game_db.bot, ala.id, config.ambush.active_days) == []
    # ... his moment still in memory (not written yet) counts.
    from altermmo.features import pace

    pace.activity(game_db.bot).note(bob.id, clock.utcnow())
    assert len(await specials.targets(db, game_db.bot, ala.id, 7)) == 1
    await db.execute("UPDATE PETS SET PET_LVL = 0 WHERE PET_ID = 8")
    assert await specials.targets(db, game_db.bot, ala.id, 7) == []


async def test_the_zasadzka_is_replayed_blow_by_blow_and_its_post_has_the_button(game_db, special, monkeypatch):
    special("ambush")
    db = game_db.bot.db
    ala, bob = await two_players(game_db, ala_stats=STRONG, bob_scrolls=10)
    row, sent = await send_special(game_db, ala, "ambush")
    await come_back(db, row["mission_id"])
    await missions.claim(game_db.bot.boss_scene(), ala.id, row["mission_id"], announce=True, shown=False)
    assert await missions._announce(game_db.bot, row["mission_id"]) is True
    post = game_db.channel.messages[-1]
    keys = [item.custom_id for item in post.view.children]
    assert keys[1] == specials.REPLAY_ID.format(mission_id=row["mission_id"])
    before = len(game_db.channel.messages)
    other = game_db.add_member("Ola")
    click = await game_db.click(post, other, keys[1])                          # not hers: refused
    assert "jest dla" in click.said and not any(message.embeds for message in game_db.channel.messages[before:])
    await game_db.click(post, bob, keys[1])                                    # the attacked one may watch it
    replay = next(message for message in game_db.channel.messages[before:] if message.embeds)
    assert replay.content == "🎬 Powtórka zasadzki: **Burek** kontra **Azor**"
    assert "<@" not in replay.content
    sparring, winner = specials.ambush_fight(json.loads(sent.row["outcome"]))
    assert winner == 0
    assert replay.embeds[0].to_dict() == training.fight_embed(
        (specials._side(json.loads(sent.row["outcome"])["attacker"]),
         specials._side(json.loads(sent.row["outcome"])["target"])), sparring, len(sparring.blows),
        winner=0).to_dict()
    assert not specials._replaying


async def test_a_replay_waits_for_no_fight_and_runs_once_per_channel(game_db, monkeypatch):
    outcome = {"seed": 1, "attacker": {"pet": "A", "owner": "Ala", "stats": {}},
               "target": {"pet": "B", "owner": "Bob", "stats": {}}}
    scene = game_db.bot.boss_scene()
    specials._replaying.add(game_db.channel.id)
    assert await specials.replay(scene, outcome) is False
    specials._replaying.clear()
    from altermmo.core import challenge

    monkeypatch.setattr(challenge, "fight_on", lambda channel: True)
    assert await specials.replay(scene, outcome) is False
    assert not any(message.embeds for message in game_db.channel.messages)


async def _scheduled(game, *, rarity=2, hours=2):
    cycle = game.bot.boss_cycle
    await game.bot.state.set_boss_phase(BossPhase.SCHEDULED)
    cycle.arrives_at = clock.utcnow().replace(microsecond=0) + timedelta(hours=hours)
    cycle.base_rarity = rarity
    return cycle.arrives_at


async def test_the_zwiady_report_goes_by_dm_only(game_db, special):
    special("scout")
    db = game_db.bot.db
    ala = await player_with(game_db)                                          # Burek detects bosses
    arrives = await _scheduled(game_db, rarity=2)
    row, sent = await send_special(game_db, ala, "scout")
    assert sent.status == "ok" and sent.row["ends_at"] - sent.row["sent_at"] == timedelta(hours=1)
    assert json.loads(sent.row["outcome"])["result"] in ("success", "fail")
    await db.execute("UPDATE PET_MISSIONS SET OUTCOME = $2 WHERE MISSION_ID = $1", row["mission_id"],
                     json.dumps({"special": "scout", "result": "success", "roll": 1, "line": "Wie.", "rewards": []}))
    await come_back(db, row["mission_id"])
    claimed = await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True)
    assert claimed.granted.lines == [{"kind": "scout", "report": {"at": arrives.isoformat(), "rarity": 2},
                                      "dm": True}]
    assert "🟪 **epicki**" in ala.dms[-1] and arrives.astimezone(clock.WARSAW).strftime("%H:%M") in ala.dms[-1]
    stored = json.loads(await db.fetchval("SELECT RESULT FROM PET_MISSIONS WHERE MISSION_ID = $1",
                                          row["mission_id"]))
    assert stored["lines"][0]["dm"] is True
    text = missions.result_embed(ala.id, await board(db, ala.id)).embed.description
    assert specials.MSG_LINE_SCOUT in text and "epicki" not in text and "<t:" not in text.split("Nowe")[0]


async def test_a_report_that_could_not_be_sent_has_a_button_that_tries_again(game_db, special, monkeypatch):
    special("scout")
    db = game_db.bot.db
    ala = await player_with(game_db)
    await _scheduled(game_db, rarity=4)
    row, _sent = await send_special(game_db, ala, "scout")
    await db.execute("UPDATE PET_MISSIONS SET OUTCOME = $2 WHERE MISSION_ID = $1", row["mission_id"],
                     json.dumps({"special": "scout", "result": "success", "roll": 1, "line": "Wie.", "rewards": []}))
    await come_back(db, row["mission_id"])

    dms_closed = {"yes": True}
    real_send = ala.send

    async def maybe_closed(content=None, **kwargs):
        if dms_closed["yes"]:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Cannot send messages")
        return await real_send(content, **kwargs)

    monkeypatch.setattr(ala, "send", maybe_closed)
    message = await open_panel(game_db, ala)                                  # the claim, shown in the panel
    assert specials.MSG_LINE_SCOUT_FAILED in embed_of(message).description and not ala.dms
    assert specials.LABEL_REPORT in labels(message)
    click = await game_db.click(message, ala, "report")                       # still closed
    assert specials.MSG_REPORT_FAILED in click.said and specials.LABEL_REPORT in labels(message)
    dms_closed["yes"] = False
    click = await game_db.click(message, ala, "report")
    assert "🟥 **mityczny**" in ala.dms[-1] and specials.MSG_REPORT_SENT in click.said
    assert specials.MSG_LINE_SCOUT in embed_of(message).description and specials.LABEL_REPORT not in labels(message)


async def test_no_boss_known_is_reported_as_such(game_db):
    assert await specials.scout_report(game_db.bot) == {}
    assert specials.report_text(await specials.scout_report(game_db.bot)) == specials.MSG_REPORT_NONE


async def test_an_off_peak_legendary_boss_is_reported_mythic(game_db, monkeypatch):
    arrives = await _scheduled(game_db, rarity=3)
    from altermmo.features import boss_cycle

    seen = {}

    def final(base, boost, now, *, debug):
        seen.update(base=base, boost=boost, now=now)
        return 4

    monkeypatch.setattr(boss_cycle, "final_rarity", final)
    assert await specials.scout_report(game_db.bot) == {"at": arrives.isoformat(), "rarity": 4}
    assert seen["base"] == 3 and seen["now"] == arrives


async def test_the_zwiady_take_only_a_pet_that_detects_bosses(game_db, special):
    special("scout")
    db = game_db.bot.db
    ala = await player_with(game_db)
    row = await missions.roll_board(game_db.bot, ala.id)
    await db.execute("UPDATE PETS SET DETECTION = FALSE WHERE PET_ID = 5")
    sent = await missions.send(game_db.bot, ala, row["mission_id"], 0, "active:5",
                               missions.chance_of(json.loads(row["offers"])[0], await pet_row(db, 5)))
    assert sent.status == missions.CHANGED and (await board(db, ala.id))["status"] == "offered"


async def _stable_success(game, member, mission_number):
    db = game.bot.db
    period = missions.current_period() - timedelta(days=mission_number + 1)
    outcome = {"special": "stable", "result": "success", "roll": 1, "line": "Belki.", "rewards": []}
    mission_id = await db.fetchval(
        """INSERT INTO PET_MISSIONS (PLAYER_ID, PERIOD_START, OFFERS, STATUS, CHOSEN, PET_ID, PET_PLACE,
               PET_SNAPSHOT, CHANCE, ROLL, OUTCOME, SENT_AT, ENDS_AT)
           VALUES ($1, $2, $3, 'away', 0, 5, 0, $4, 60, 1, $5, now() - interval '7 hours',
                   now() - interval '1 second') RETURNING MISSION_ID""",
        member.id, period, json.dumps([specials.special_offer(missions.load_config(),
                                                              specials.load_config().missions["stable"])]),
        json.dumps({"name": "Burek", "type": "Cat"}), json.dumps(outcome), idempotent=False)
    return await missions.claim(game.scene(member), member.id, mission_id, announce=False, shown=True)


async def test_five_rozbudowy_stajni_add_a_place_once(game_db, special):
    special("stable")
    db = game_db.bot.db
    ala = await player_with(game_db, stable_places=4)
    for number in range(1, 5):
        claimed = await _stable_success(game_db, ala, number)
        assert claimed.granted.lines == [{"kind": "stable", "progress": number, "of": 5}]
    assert (await owner_row(db, ala.id))["stable_places"] == 4
    row = await missions.roll_board(game_db.bot, ala.id)                     # still in the series: offered
    assert json.loads(row["offers"])[0]["special"] == "stable"
    await db.execute("DELETE FROM PET_MISSIONS WHERE MISSION_ID = $1", row["mission_id"])
    claimed = await _stable_success(game_db, ala, 5)
    assert claimed.granted.lines == [{"kind": "stable", "progress": 5, "of": 5, "places": 5}]
    assert (await owner_row(db, ala.id))["stable_places"] == 5
    stored = await db.fetchrow("SELECT * FROM PET_MISSIONS WHERE MISSION_ID = $1", claimed.row["mission_id"])
    shown = missions.result_embed(ala.id, stored)
    text = shown.embed.description
    assert "🐴 **Stajnia rozbudowana!** Masz teraz 5 miejsc." in text
    row = await missions.roll_board(game_db.bot, ala.id)                     # the series is done: never again
    assert all("special" not in offer for offer in json.loads(row["offers"]))


async def test_a_failed_rozbudowa_does_not_count(game_db, special, monkeypatch):
    special("stable")
    db = game_db.bot.db
    ala = await player_with(game_db)
    row = await missions.roll_board(game_db.bot, ala.id)
    offer = json.loads(row["offers"])[0]
    chance = missions.chance_of(offer, await pet_row(db, 5))
    monkeypatch.setattr(missions.random, "randrange", lambda stop: 99 if stop == 100 else 0)
    sent = await missions.send(game_db.bot, ala, row["mission_id"], 0, "active:5", chance)
    assert json.loads(sent.row["outcome"])["result"] == "fail"
    await come_back(db, row["mission_id"])
    claimed = await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True)
    assert claimed.granted.lines == [{"kind": "shards", "n": 1},
                                     {"kind": "stable", "progress": 0, "of": 5, "failed": True}]
    assert await specials.stable_progress(db, ala.id) == 0


async def test_the_zebranie_informacji_brings_a_tip_not_seen_yet(game_db, special, tips, monkeypatch):
    special("tips")
    db = game_db.bot.db
    ala = await player_with(game_db)
    monkeypatch.setattr(missions.random, "randrange", lambda stop: 0)
    got = []
    for day in range(3):
        if day:
            await db.execute("UPDATE PET_MISSIONS SET PERIOD_START = PERIOD_START - interval '1 day' * $1",
                             day)
        row, sent = await send_special(game_db, ala, "tips")
        tip = json.loads(sent.row["outcome"])["tip"]
        await come_back(db, row["mission_id"])
        claimed = await missions.claim(game_db.scene(ala), ala.id, row["mission_id"], announce=False, shown=True)
        assert claimed.granted.lines == [{"kind": "tip", "id": tip["id"], "text": tip["text"]}]
        got.append(tip["id"])
    assert set(got[:2]) == {"pierwsza", "druga"} and got[2] in ("pierwsza", "druga")
    text = missions.result_embed(ala.id, await board(db, ala.id)).embed.description
    assert "📖 **Czego się dowiedział:**\n" in text and "Otrzymujesz" not in text


async def test_a_broken_tips_file_brings_the_generic_line(game_db, special, tips, monkeypatch):
    special("tips")
    tips([])
    ala = await player_with(game_db)
    monkeypatch.setattr(missions.random, "randrange", lambda stop: 0)
    _row, sent = await send_special(game_db, ala, "tips")
    assert json.loads(sent.row["outcome"])["tip"] == {"id": "", "text": specials.TIP_FALLBACK}
    assert any("missionTips.json" in text for text in game_db.bot.owner_log)


async def test_the_board_marks_a_special_mission_and_tells_its_rules(game_db, special):
    special("stable")
    ala = await player_with(game_db)
    message = await open_panel(game_db, ala)
    text = embed_of(message).description
    assert "✦ **1. 🔨 Rozbudowa stajni** · zlecenie specjalne · ⏳ 6 h" in text
    assert "- **Po 5 udanych dostaniesz nowe miejsce w stajni**\nPostęp: **0/5**" in text
    first_block = text.split("\n\n")[1]
    assert first_block.startswith("✦ **1.") and "Łup:" not in first_block
    assert "🐾 Najlepiej pasuje: **Burek** (przy Tobie) - **" in first_block
    first = message.view.children[0]
    assert first.label == "1. Rozbudowa stajni" and first.style == discord.ButtonStyle.success
    await game_db.click(message, ala, "offer:0")
    embed = embed_of(message)
    assert embed.title == "✦ 🔨 Rozbudowa stajni - kogo wysyłasz?" and "zlecenie specjalne · ⏳ 6 h" in embed.description
    assert "🎯 **Szansa powodzenia:" in embed.description


async def test_the_pick_of_a_zasadzka_shows_the_fight_not_a_chance(game_db, special):
    special("ambush")
    ala, _bob = await two_players(game_db, ala_stats=STRONG)
    message = await open_panel(game_db, ala)
    text = embed_of(message).description
    assert "✦ **1. 🗡️ Zasadzka** · zlecenie specjalne · ⏳ 3 h" in text
    assert "Liczy się: siła w walce\n🐾 Najsilniejszy: **Burek** (przy Tobie)" in text
    await game_db.click(message, ala, "offer:0")
    embed = embed_of(message)
    assert specials.MSG_AMBUSH_PICK in embed.description and "Szansa powodzenia" not in embed.description
    assert "💥 Szansa na krytyczne uderzenie: 100%" in embed.description
    await game_db.click(message, ala, "send")
    embed = embed_of(message)
    assert embed.title == missions.PROGRESS_TITLE and specials.MSG_AMBUSH_PROGRESS in embed.description
    assert "szansa powodzenia" not in embed.description


async def test_the_claim_locks_the_attacked_player_too(game_db, special):
    special("ambush")
    db = game_db.bot.db
    ala, bob = await two_players(game_db, ala_stats=STRONG)
    row, _sent = await send_special(game_db, ala, "ambush")
    async with db.transaction() as con:
        assert await specials.locks_of(con, row["mission_id"], ala.id) == (bob.id,)
        assert await specials.locks_of(con, row["mission_id"], bob.id) == ()


def test_the_mission_name_of_a_special_key():
    assert missions.mission_name("zasadzka") == "Zasadzka"
    assert missions.mission_name("nie-ma") == "nie-ma"


# ============================================ the review (2026-12-01) ===================================

def _sentences(text):
    """How many sentences a tip has ("ok.", "np.", "m.in." and "1. poziom" end none)."""
    import re

    text = re.sub(r"\b(?:np|ok|m\.in|tj|itd|itp)\.", "X", text)
    return len([part for part in re.split(r"(?<=[^\d][.!?…])\s+", text.strip()) if part])


def test_the_shipped_tips_are_many_short_and_keep_the_owner_s_secrets():
    """The researcher's pool: >= 100 different tips of 1-3 short sentences.  Never told: that a mythic or a
    shiny pet levels up less often (owner: secret, not even in the patch notes), the bond's numbers, the names
    of the God fragments (they were renamed: a tip says "fragment Boga").  The numbers of the Martwe wody,
    taken out of the pet window (section 15.8), are there."""
    import re

    found = specials.load_tips()
    assert len(found) >= 100 and len({tip.id for tip in found}) == len(found)
    assert len({tip.text for tip in found}) == len(found)
    for tip in found:
        assert len(tip.text) <= 300, tip.id
        assert 1 <= _sentences(tip.text) <= 3, tip.id
        lowered = tip.text.lower()
        about_class = re.search(r"mityczn|shiny|ultra", lowered)
        about_level = re.search(r"awans|poziom|level", lowered)
        rarer = re.search(r"rzadziej|wolniej|mniejsz|trudniej|-\s?\d+\s?%|o \d+\s?% mniej", lowered)
        assert not (about_class and about_level and rarer), tip.id
        assert "fragment boga:" not in lowered and "gniew" not in lowered and "wieczno" not in lowered, tip.id
        assert not ("więź" in lowered and re.search(r"\d+\s?%", lowered)), tip.id
    dead_waters = next(tip for tip in found if "Martwe wody" in tip.text)
    assert "30%" in dead_waters.text and "5 punktów" in dead_waters.text


async def _special_row(game, member, kind, *, status, days, result="success", **extra):
    """A special mission of ``kind`` in the history (``status`` "away" or "paid"), ``days`` periods ago."""
    db = game.bot.db
    outcome = {"special": kind, "result": result, "roll": 1, "line": "Linia.", "rewards": [], **extra}
    return await db.fetchval(
        """INSERT INTO PET_MISSIONS (PLAYER_ID, PERIOD_START, OFFERS, STATUS, CHOSEN, PET_ID, PET_PLACE,
               PET_SNAPSHOT, CHANCE, ROLL, OUTCOME, SENT_AT, ENDS_AT)
           VALUES ($1, $2, $3, $6, 0, 5, 0, $4, 60, 1, $5, now() - interval '7 hours',
                   now() + interval '1 hour') RETURNING MISSION_ID""",
        member.id, missions.current_period() - timedelta(days=days),
        json.dumps([specials.special_offer(missions.load_config(), specials.load_config().missions[kind])]),
        json.dumps({"name": "Burek", "type": "Cat"}), json.dumps(outcome), status, idempotent=False)


async def test_no_board_is_drawn_while_the_series_last_success_is_on_its_way(game_db, special):
    """The history counts only the paid missions: that is enough because no new board is drawn while a pet
    of the player is away (missions._SQL_ROLL) - the 5th success is paid before a 6th could be offered."""
    special("stable")
    db = game_db.bot.db
    ala = await player_with(game_db, stable_places=4)
    for number in range(1, 5):
        await _stable_success(game_db, ala, number)
    await _special_row(game_db, ala, "stable", status="away", days=1)            # the 5th, on its way
    assert await specials.stable_progress(db, ala.id) == 4
    assert await missions.roll_board(game_db.bot, ala.id) is None


async def test_a_replay_stops_when_a_fight_begins_on_the_channel(game_db, monkeypatch):
    """Review: a replay holds no busy flag; a boss fight that begins while it runs gets no edit of it."""
    from altermmo.core import challenge

    outcome = {"seed": 3, "attacker": {"pet": "A", "owner": "Ala", "stats": {"CRIT_PERC": 10.0}},
               "target": {"pet": "B", "owner": "Bob", "stats": {"DEF_PERC": 10.0}}}
    calls = []
    monkeypatch.setattr(challenge, "fight_on", lambda channel: bool(calls.append(1)) or len(calls) > 1)
    edits = []
    real_edit = training._edit

    async def counted(message, embed):
        edits.append(embed)
        return await real_edit(message, embed)

    monkeypatch.setattr(training, "_edit", counted)
    assert await specials.replay(game_db.bot.boss_scene(), outcome) is True
    posted = [message for message in game_db.channel.messages if message.embeds]
    assert len(posted) == 1 and not edits                                        # the first frame, then nothing
    assert not specials._replaying


async def test_a_lost_zasadzka_has_its_own_line(game_db, special):
    special("ambush")
    ala, _bob = await two_players(game_db, bob_stats=STRONG)
    _row, sent = await send_special(game_db, ala, "ambush")
    outcome = json.loads(sent.row["outcome"])
    assert outcome["result"] == "fail" and outcome["line"] == specials.MSG_AMBUSH_LOST_LINE


def test_a_fight_that_would_replay_with_another_winner_is_not_replayable():
    """Review: the replay plays the fight again from its seed - if the training's fight changed since, a
    replay that contradicts the paid result is no replay at all."""
    outcome = {**_outcome(1, {"CRIT_PERC": 100.0, "SLOW_PERC": 100.0, "DEF_PERC": 95.0}, {}),
               "special": "ambush"}
    _sparring, winner = specials.ambush_fight(outcome)
    assert winner == 0
    row = {"status": "paid", "outcome": json.dumps({**outcome, "result": "success"})}
    assert specials.replayable(row) is True
    assert specials.replayable({**row, "outcome": json.dumps({**outcome, "result": "fail"})}) is False
    assert specials.replayable({**row, "status": "away"}) is False
    assert specials.replayable({**row, "outcome": "{not json"}) is False
