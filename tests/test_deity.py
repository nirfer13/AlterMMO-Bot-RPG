"""The deities of the Cząstka Boga (owner, 2026-12-01): ``!czastka``, the boss cycle with a deity, the Kronikarz
Wszechświata's fight of whole sentences, the owner's ``!TestBoga``.

altermmo/features/deity.py, its hooks (features/boss_cycle.py, boss.post_deity, core/challenge.py's sentence
matching, core/fightlog.py, features/feedback.py, dova.window) and its commands (altermmo/cogs/items.py) - against
a real PostgreSQL and the fake Discord.  The roll for Pani martwych wód is off in every other test
(tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
import re
import time
from types import SimpleNamespace

import discord
import pytest
import pytest_asyncio

from altermmo.core import challenge, fightlog, guards, ui
from altermmo.core.state import BossInfo, BossPhase, EventType
from altermmo.features import (ash, boss, boss_cycle, deity, dova, feedback, fight_types, fightreport, hub, items,
                               petpowers, pets, shortcuts, wine)
from altermmo.features.pets import PetType

from fakes import FakeInteraction, FakeMessage
from test_boss import prompts
from test_boss_cycle import FAST, SLOW_RESPAWN, _eventually, cycle, note, restart, stub, wait_phase  # noqa: F401
from test_daily import make_ctx, run_checks
from test_items import run, stored
from test_pets import add_owner, add_pet, confirms, owner_row, pet_row

PARTICLE = "god_particle"
KRONIKARZ = "Kronikarz Wszechświata"
#: The real roll (tests/conftest.py replaces it before every test; this module is imported earlier).
REAL_ROLL_PET = deity.roll_pet
PANEL_URL_PART = "https://discord.com/channels/"


@pytest_asyncio.fixture
async def cog(game_db):
    await game_db.bot.load_extension("altermmo.cogs.items")
    for channel in game_db.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
    return game_db.bot.get_cog("Przedmioty")


@pytest.fixture
def loot(monkeypatch):
    """``boss.rand_loot`` records its calls (and posts a drop embed, as the real one)."""
    box = SimpleNamespace(calls=[])

    async def rand_loot(scene, rarity, hunter, boost_percent, **kwargs):
        box.calls.append((rarity, hunter.id, boost_percent, kwargs))
        await scene.send(embed=discord.Embed(title=f"Boss Drop - {hunter}", description="👉 coś\n"))
        return "👉 coś\n"

    monkeypatch.setattr(boss, "rand_loot", rand_loot)
    return box


def stats(monkeypatch, **values):
    """The fighter's pet stats (as ``boss._pet_skills`` gives them)."""
    async def pet_skills(bot, player_id):
        return {key: float(values.get(key, 0)) for key in boss._PET_SKILL_KEYS}

    monkeypatch.setattr(boss, "_pet_skills", pet_skills)


def panel(game) -> None:
    """A pinned "Panel gry" is known on the boss channel (its link goes under the end of a fight)."""
    bot = game.bot
    bot.store.runtime_set(hub.panel_key(bot, bot.ids.boss_channel), {"channel": bot.ids.boss_channel, "message": 42})


def has_panel(message) -> bool:
    return message.view is not None and any(getattr(item, "url", None) and PANEL_URL_PART in item.url
                                            for item in message.view.children)


def sentence_in(content: str) -> str | None:
    """The sentence a prompt asks for, as a player types it (the invisible marks are not typed)."""
    if content.startswith("~~"):
        return None
    match = re.match(r"^\d+\. \*„(.+?)”\*", content)
    return match.group(1).replace(deity.INVISIBLE, "") if match else None


def writes(game, member, *, channel=None, transform=lambda text: text, wrong_on=None, silent_on=None) -> None:
    """``member`` answers every sentence prompt (``transform`` changes the typed text)."""
    channel = channel or game.channel
    counter = iter(range(1, 1000))

    def hook(message):
        sentence = sentence_in(message.content)
        if sentence is None:
            return
        number = next(counter)
        if number == silent_on:
            return
        game.say_later(member, "zupełnie inne słowa" if number == wrong_on else transform(sentence), 0.0,
                       channel=channel)

    channel.send_hooks.append(hook)


def asked(channel) -> list[str]:
    return [message.content for message in channel.sent if sentence_in(message.content) is not None]


async def fighter(game, name="Ala"):
    member = game.add_member(name)
    await add_owner(game.bot.db, member.id)
    return member


# -- matching a sentence (core/challenge.py) -------------------------------------------------------

@pytest.mark.parametrize("typed", [
    "Myślę, więc jestem.", "myślę, więc jestem", "MYSLE WIEC JESTEM", "  mysle   wiec\tjestem ",
    "Myśle więc jestem!!!", "„Myślę - więc jestem”", "mysle,wiec,jestem",
])
def test_a_sentence_matches_whatever_the_case_the_letters_and_the_punctuation(typed):
    assert challenge.matches_sentence(typed, "Myślę, więc jestem.")


@pytest.mark.parametrize("typed", [
    "Myślę, więc jestę.", "Myślę więc", "Myślę, więc jestem, bo jestem.", "", "   ", "...",
    "Myślę, wię⁠c jestem.", "M​yślę, więc jestem.", "Myślę, więc jestem.‍",
])
def test_a_different_word_or_a_pasted_sentence_is_wrong(typed):
    assert not challenge.matches_sentence(typed, "Myślę, więc jestem.")


def test_the_key_of_a_sentence():
    assert challenge.sentence_key("Łódź, ŻÓŁĆ i źdźbło!") == "lodz zolc i zdzblo"
    assert challenge.sentence_key("Nie dlatego nie mamy odwagi; są trudne") == "nie dlatego nie mamy odwagi sa trudne"
    assert challenge.has_invisible("a⁠b") and not challenge.has_invisible("ąęłóśżźćń")


def test_a_round_result_judges_a_sentence_only_when_asked(game):
    ala = game.add_member("Ala")
    result = challenge.RoundResult(challenge.Outcome.ANSWERED, None, FakeMessage(game.channel, ala, "mysle wiec jestem"))
    assert result.is_correct("Myślę, więc jestem.", loose=True)
    assert not result.is_correct("Myślę, więc jestem.")                       # (a word fight stays strict)
    assert result.is_correct("Myślę, więc jestem.", by=ala, loose=True)
    assert not result.is_correct("Myślę, więc jestem.", by=12345, loose=True)
    assert not challenge.RoundResult(challenge.Outcome.TIMEOUT).is_correct("x", loose=True)


# -- the registry and the shown sentences ----------------------------------------------------------

def test_the_registry_has_the_kronikarz_and_his_picture_may_come_later(monkeypatch, tmp_path):
    assert [entry.id for entry in deity.deities()] == ["kronikarz"]
    found = deity.find("KRONIKARZ")
    assert found.name == KRONIKARZ and found.fight == deity.FIGHT_SENTENCES and found.description
    assert deity.find("") is None and deity.find("zeus") is None and deity.name_of("zeus") == deity.UNKNOWN_NAME
    assert deity.draw_deity() == found
    monkeypatch.setattr(deity, "PICTURES_DIR", tmp_path)
    assert deity.picture_of("kronikarz") is None                            # no picture yet: no error
    (tmp_path / "kronikarz.webp").write_bytes(b"x")
    assert deity.picture_of("kronikarz") == tmp_path / "kronikarz.webp"
    (tmp_path / "kronikarz.gif").write_bytes(b"x")
    assert deity.picture_of("kronikarz") == tmp_path / "kronikarz.gif"
    assert deity.picture_of("../kronikarz") is None


def test_a_broken_registry_brings_no_deity(monkeypatch, tmp_path):
    broken = tmp_path / "deities.json"
    broken.write_text("{nonsense", encoding="utf-8")
    monkeypatch.setattr(deity, "CONFIG_FILE", broken)
    assert deity.deities() == () and deity.draw_deity() is None
    broken.write_text(json.dumps({"deities": [{"id": "a", "name": "A", "fight": "dance"}, {"name": "B"},
                                              {"id": "c", "name": "C"}]}), encoding="utf-8")
    assert [entry.id for entry in deity.deities()] == ["c"]                  # (only a fight that exists)


def test_the_quotes_are_many_short_and_known():
    quotes = deity.quotes()
    assert len(quotes) >= 20 and len(set(quotes)) == len(quotes)
    assert len({challenge.sentence_key(quote.text) for quote in quotes}) == len(quotes)
    for quote in quotes:
        assert 12 <= len(quote.text) <= 90 and quote.author, quote
        assert quote.text[0].isupper() and quote.text[-1] in ".!?", quote
    authors = {quote.author for quote in quotes}
    assert {"Sokrates", "Kartezjusz", "Heraklit", "Immanuel Kant", "Blaise Pascal", "Seneka"} <= authors


def test_a_broken_quotes_file_still_gives_sentences(monkeypatch, tmp_path):
    broken = tmp_path / "quotes.json"
    broken.write_text("[", encoding="utf-8")
    monkeypatch.setattr(deity, "QUOTES_FILE", broken)
    assert deity.quotes() == deity.FALLBACK_QUOTES


@pytest.mark.parametrize("shape", [None, 5, True, "kronikarz", {"id": "kronikarz"}, ["kronikarz", 7, None, []]])
def test_a_registry_of_a_wrong_shape_never_raises(monkeypatch, tmp_path, shape):
    """Review 2026-12-01: ``"deities": null`` made every reader raise - and the leaving deity with it."""
    broken = tmp_path / "deities.json"
    broken.write_text(json.dumps({"deities": shape}), encoding="utf-8")
    monkeypatch.setattr(deity, "CONFIG_FILE", broken)
    assert deity.deities() == () and deity.draw_deity() is None and deity.find("kronikarz") is None
    assert deity.name_of("kronikarz") == deity.UNKNOWN_NAME
    quotes = tmp_path / "quotes.json"
    quotes.write_text(json.dumps({"quotes": shape} if shape is not None else [shape, 5, "x"]), encoding="utf-8")
    monkeypatch.setattr(deity, "QUOTES_FILE", quotes)
    assert deity.quotes() == deity.FALLBACK_QUOTES


def test_a_registry_saved_with_a_bom_is_read(monkeypatch, tmp_path):
    registry, quotes = tmp_path / "deities.json", tmp_path / "quotes.json"
    registry.write_text(json.dumps({"deities": [{"id": "kronikarz", "name": KRONIKARZ}]}), encoding="utf-8-sig")
    quotes.write_text(json.dumps([{"text": "Panta rhei - wszystko płynie.", "author": "Heraklit"}]),
                      encoding="utf-8-sig")
    monkeypatch.setattr(deity, "CONFIG_FILE", registry)
    monkeypatch.setattr(deity, "QUOTES_FILE", quotes)
    assert [entry.id for entry in deity.deities()] == ["kronikarz"]
    assert deity.quotes() == (deity.Quote("Panta rhei - wszystko płynie.", "Heraklit"),)


def test_the_shown_sentence_cannot_be_copied():
    quote = deity.Quote("Wiem, że nic nie wiem.", "Sokrates")
    shown = deity.prompt_text(3, quote)
    assert shown.startswith("3. *„W⁠iem, ż⁠e n⁠ic n⁠ie w⁠iem.”* - Sokrates")
    words = deity.disguised(quote.text).split(" ")
    assert all(deity.INVISIBLE in word for word in words if len(word) > 1)
    assert deity.disguised("a w b") == "a w b"                               # (one letter: nothing inside)
    assert not challenge.matches_sentence(deity.disguised(quote.text), quote.text)   # a copy-paste
    assert challenge.matches_sentence(deity.disguised(quote.text).replace(deity.INVISIBLE, ""), quote.text)


def test_the_time_grows_with_the_sentence():
    assert deity.sentence_limit("x" * 10) == pytest.approx(7.0)               # 4 s + 0.3 s a character
    assert deity.sentence_limit("x" * 50) == pytest.approx(19.0)
    assert deity.sentence_limit("ab⁠cd") == deity.sentence_limit("abcd")
    assert deity.sentence_limit("x" * 10, 130) == pytest.approx(9.1)
    mods = {"time_reduced_perc": 20, "time_increased_perc": 5}
    assert deity.time_percent(mods, {"SLOW_PERC": 10}, 30) == 125


def test_the_egg_roll_has_its_own_generator(monkeypatch):
    state = random.getstate()
    assert deity.PET_CHANCE == 25
    monkeypatch.setattr(deity._rng, "random", lambda: 0.2499)
    assert REAL_ROLL_PET() is True
    monkeypatch.setattr(deity._rng, "random", lambda: 0.25)
    assert REAL_ROLL_PET() is False and REAL_ROLL_PET(0) is False
    monkeypatch.undo()
    for _ in range(20):
        REAL_ROLL_PET()
        deity.draw_quote(deity.quotes(), set())
        deity.draw_deity()
    assert random.getstate() == state


def test_no_sentence_comes_twice_in_a_fight():
    pool = deity.quotes()
    used: set = set()
    drawn = [deity.draw_quote(pool, used) for _ in range(len(pool))]
    assert len(set(drawn)) == len(pool)
    assert deity.draw_quote(pool, used) in pool and len(used) == 1          # (all used: they may come again)


# -- the fight -----------------------------------------------------------------------------------

async def test_a_won_fight(game_db, loot, monkeypatch):
    bot = game_db.bot
    panel(game_db)
    ala = await fighter(game_db)
    writes(game_db, ala, transform=lambda text: text.lower().replace(",", ""))
    info = BossInfo(rarity=4, origin="deity", deity="kronikarz")
    result = await deity.fight(game_db.scene(ala), ala, info)
    assert result == fight_types.FightResult(won=True)
    channel = game_db.channel
    shown = asked(channel)
    assert len(shown) == 6 and [line.split(".")[0] for line in shown] == ["1", "2", "3", "4", "5", "6"]
    assert len({sentence_in(line) for line in shown}) == 6                  # no sentence twice
    # The rules before the countdown, in an easy-to-read embed.
    rules = next(message for message in channel.sent if message.embeds and "otwiera księgę" in message.embeds[0].title)
    countdown = next(message for message in channel.sent if message.content.startswith("Uwaga!!! 3..."))
    assert channel.sent.index(rules) < channel.sent.index(countdown) < channel.sent.index(
        next(message for message in channel.sent if message.content == shown[0]))
    embed = rules.embeds[0]
    assert rules.content == f"<@{ala.id}>" and embed.title == f"📜 {KRONIKARZ} otwiera księgę"
    assert embed.footer.text == "Zdań do przepisania: 6"
    assert embed.description.startswith("*„Wszystko, co kiedykolwiek pomyślano, zapisałem. Udowodnij, że "
                                        "pamiętasz.”*\n\n- **Przepisz każde zdanie, które pokaże Kronikarz**\n")
    assert len(embed.description.splitlines()) == 10
    # (The owner's evening corrections, 2026-12-01: "- " bullets, the whole rule bold, no emoji in front.)
    assert "\n- **Wielkość liter nie ma znaczenia**\n" in embed.description
    assert "\n- **Przecinki, kropki i cudzysłowy możesz pominąć**\n" in embed.description
    assert embed.description.endswith("\n- **Im dłuższe zdanie, tym więcej czasu**")
    assert "❗" not in embed.description and "✏️" not in embed.description
    # The end: the words, the ranking of a mythic boss, the mythic loot; the panel under the last message.
    assert channel.contains(f"🌌 **{KRONIKARZ}** zamyka księgę. „Zapisano: <@{ala.id}> pamiętał.”")
    assert await bot.db.fetchval("SELECT POINTS FROM RANKING WHERE ID = $1", str(ala.id)) == 12
    assert loot.calls == [(4, ala.id, 0.0, {})]
    assert channel.sent[-1].embeds[0].title == "Boss Drop - Ala" and has_panel(channel.sent[-1])
    assert sum(1 for message in channel.sent if has_panel(message)) == 1
    assert f"Ala pokonał bóstwo {KRONIKARZ} i otrzymał: \n👉 coś\n" in bot.owner_log
    fight = fightlog.last_fight(ala.id)
    assert (fight.kind, fight.detail, fight.end) == (fightlog.KIND_DEITY, "kronikarz", fightlog.End.WON)
    assert all(entry.loose and entry.outcome is fightlog.Outcome.CORRECT for entry in fight.rounds)
    assert deity.INVISIBLE not in fight.rounds[0].prompt
    assert await stored(bot.db, ala.id, items.GOD_ETERNITY) is None         # (no Fragment Boga from a deity)
    assert bot.state.boss_phase is BossPhase.IDLE                            # (fights never touch the phase)


async def test_a_wrong_sentence_loses_and_shows_what_was_written(game_db, loot):
    bot = game_db.bot
    panel(game_db)
    ala = await fighter(game_db)
    writes(game_db, ala, wrong_on=2)
    result = await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    assert result == fight_types.FightResult(won=False, losers_to_ban=[ala])
    expected = sentence_in(asked(game_db.channel)[1])
    quote = next(quote for quote in deity.quotes() if quote.text == expected)
    last = game_db.channel.sent[-1]
    # (screenshots 2026-12-01: one person throughout - it mixed "Twoje imię" with "@X nie pamiętał")
    assert last.content == (f"📜 {KRONIKARZ} zapisuje imię <@{ala.id}> na marginesie... i odchodzi. „Nie "
                            f"pamiętał.”\nW księdze zapisano: *„{quote.text}”* - {quote.author}")
    assert has_panel(last) and loot.calls == []
    assert await bot.db.fetchval("SELECT COUNT(*) FROM RANKING") == 0
    assert bot.owner_log == [f"Ala przegrał z bóstwem {KRONIKARZ}."]
    fight = fightlog.last_fight(ala.id)
    assert fight.end is fightlog.End.LOST and fight.rounds[1].outcome is fightlog.Outcome.WRONG_WORD


async def test_a_pasted_sentence_loses(game_db, loot):
    ala = await fighter(game_db)
    writes(game_db, ala, transform=deity.disguised)                          # (copied with the marks)
    result = await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    assert not result.won and len(asked(game_db.channel)) == 1


async def test_a_missed_sentence_loses(game_db, loot, short_timeouts):
    ala = await fighter(game_db)
    writes(game_db, ala, silent_on=3)
    result = await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    assert not result.won and result.losers_to_ban == [ala]
    assert "\nCzas minął. W księdze zapisano: *„" in game_db.channel.sent[-1].content


async def test_the_time_of_each_sentence_and_the_martwe_wody(game_db, loot, monkeypatch):
    ala = await fighter(game_db)
    stats(monkeypatch, SLOW_PERC=10)
    writes(game_db, ala)
    await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    rounds = fightlog.last_fight(ala.id).rounds
    assert [entry.limit for entry in rounds] == pytest.approx(
        [deity.sentence_limit(entry.word, 110) for entry in rounds])

    async def abilities(bot, players):
        return {player.id: petpowers.DEAD_WATERS for player in players}

    monkeypatch.setattr(petpowers, "abilities", abilities)
    game_db.channel.send_hooks.clear()
    writes(game_db, ala)
    await deity.fight(game_db.scene(ala), ala, BossInfo(rarity=4, origin="deity", deity="kronikarz"))
    rounds = fightlog.last_fight(ala.id).rounds
    assert [entry.limit for entry in rounds] == pytest.approx(
        [deity.sentence_limit(entry.word, 110 + extra) for entry, extra in zip(rounds, (30, 25, 20, 15, 10, 5))])


@pytest.mark.parametrize("species, extras", [
    (PetType.NERETH.value, (30, 25, 20, 15, 10, 5)),                        # Martwe wody: her owner gets more time
    (PetType.VOID.value, (0, 0, 0, 0, 0, 0)),                               # the Wymiar Pustki never comes here
    (PetType.NERETH.value + "-egg", (0, 0, 0, 0, 0, 0)),                    # an egg brings no power
])
async def test_a_mythic_companion_at_the_side_in_the_fight(game_db, loot, species, extras):
    """The real companion read from the database (pets.fight_ability): only a hatched Pani martwych wód counts."""
    from test_mythic_pets import MYTHIC

    db = game_db.bot.db
    egg = species.endswith("-egg")
    ala = game_db.add_member("Ala")
    await add_pet(db, 7, pet_lvl=0 if egg else 1, type=species.removesuffix("-egg"), **MYTHIC)
    await add_owner(db, ala.id, 7)
    writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    rounds = fightlog.last_fight(ala.id).rounds
    assert len(rounds) == 6 and not game_db.channel.contains("Wymiar Pustki")
    assert [entry.limit for entry in rounds] == pytest.approx(
        [deity.sentence_limit(entry.word, 100 + extra) for entry, extra in zip(rounds, extras)])


async def test_the_fight_report_speaks_of_sentences(game_db, loot):
    """``!walka`` after a deity fight: the round lost was a sentence, not a word."""
    ala = await fighter(game_db)
    writes(game_db, ala, wrong_on=2)
    assert not (await deity.fight(game_db.scene(ala), ala, None)).won
    fight = fightlog.last_fight(ala.id)
    text = fightreport.explain(fight, ala.id)
    assert "walka z bóstwem" in text and "pomyłka w zdaniu" in text and "Zdanie „" in text
    assert "błędne zdanie" in text and "Słowo „" not in text and "błędne słowo" not in text
    assert "zupełnie inne słowa" in text                                    # (what he typed)


async def test_the_pet_protects_crits_and_recites(game_db, loot, monkeypatch):
    ala = await fighter(game_db)
    # 6 sentences lowered by 20 % -> 4; every hit is critical -> two sentences are enough.
    stats(monkeypatch, DEF_PERC=100, CRIT_PERC=100, LOWHP_PERC=20)
    writes(game_db, ala, wrong_on=1)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    assert game_db.channel.contains("Pomyliłeś się, ale Twój towarzysz Cię chroni!")
    assert [line.split(".")[0] for line in asked(game_db.channel)] == ["1", "2", "4"]

    game_db.channel.sent.clear()
    game_db.channel.send_hooks.clear()
    stats(monkeypatch, REPLACE_PERC=100)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    recited = prompts(game_db.channel)
    assert len(recited) == 6 and all(line.startswith("~~") for line in recited) and asked(game_db.channel) == []
    assert recited[0].endswith("~~. Twój towarzysz recytuje to zdanie za Ciebie!")
    assert deity.INVISIBLE not in recited[0]


async def test_never_fewer_than_three_sentences(game_db, loot, monkeypatch):
    ala = await fighter(game_db)
    stats(monkeypatch, LOWHP_PERC=90)
    writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    assert len(asked(game_db.channel)) == 3


async def test_the_dust_undoes_a_mistake_and_is_spent(game_db, loot):
    ala = await fighter(game_db)
    await items.grant(game_db.bot, ala.id, items.DUST, 2)
    writes(game_db, ala, wrong_on=2)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    assert len(asked(game_db.channel)) == 7                                   # (the undone one counts for nothing)
    assert await stored(game_db.bot.db, ala.id, items.DUST) == 1


async def test_pani_martwych_wod_chooses_the_winner(game_db, loot, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    panel(game_db)
    monkeypatch.setattr(deity, "roll_pet", lambda *args, **kwargs: True)
    ala = await fighter(game_db)
    writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    egg = await pet_row(db, (await owner_row(db, ala.id))["pet_id"])
    assert (egg["type"], egg["mythic"], egg["pet_lvl"]) == (PetType.NERETH.value, True, 0)
    sent = game_db.channel.sent
    reveal = next(index for index, message in enumerate(sent) if message.content == (
        f"🌊 Z kart księgi wypływa czarna woda... <@{ala.id}> - **Pani martwych wód** wybrała Ciebie."))
    won = next(index for index, message in enumerate(sent) if f"Łowca <@{ala.id}> zdobył mitycznego towarzysza!"
               in message.text)
    assert reveal < won                     # (screenshots 2026-12-01: the reveal first, then the egg's own news)
    assert has_panel(sent[-1]) and sum(1 for message in sent if has_panel(message)) == 1


async def test_without_room_the_owner_gives_her_by_hand(game_db, loot, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    monkeypatch.setattr(deity, "roll_pet", lambda *args, **kwargs: True)
    ala = game_db.add_member("Ala")
    for pet_id in range(1, 6):
        await add_pet(db, pet_id)
    await add_owner(db, ala.id, 1, pet_id_alt1=2, pet_id_alt2=3, pet_id_alt3=4, pet_id_alt4=5)
    before = await db.fetchval("SELECT COUNT(*) FROM PETS")
    writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    assert await db.fetchval("SELECT COUNT(*) FROM PETS") == before
    assert [message.content for message in game_db.channel.sent[-2:]] == [
        f"🌊 Z kart księgi wypływa czarna woda... <@{ala.id}> - **Pani martwych wód** wybrała Ciebie.",
        f"Nie ma jednak dla niej miejsca, <@{ala.id}>: ani przy Tobie, ani w sakwie, ani w stajni. Administracja "
        "już wie i odda Ci ją, gdy zrobisz miejsce."]
    assert deity.LOG_PET_NO_ROOM.format(player_id=ala.id) in bot.owner_log
    assert "`!DajMitycznegoTowarzysza @gracz Nereth`" in deity.LOG_PET_NO_ROOM


async def test_without_the_roll_no_egg(game_db, loot):
    ala = await fighter(game_db)
    writes(game_db, ala)
    assert (await deity.fight(game_db.scene(ala), ala, None)).won
    assert (await owner_row(game_db.bot.db, ala.id))["pet_id"] == 0
    assert not game_db.channel.contains("Pani martwych wód")


async def test_the_journal_judges_a_late_sentence_like_the_fight(game_db, loot, short_timeouts):
    """A sentence that came after the time: the journal and the report see it was the right one."""
    ala = await fighter(game_db)
    writes(game_db, ala, silent_on=1)
    assert not (await deity.fight(game_db.scene(ala), ala, None)).won
    fight = fightlog.last_fight(ala.id)
    entry = fight.rounds[0]
    long_typed = "x" * 250
    assert fightlog.clip(long_typed, fightlog.LOOSE_TEXT_LIMIT) == long_typed
    assert fightlog.answer_matches(entry, entry.word.upper() + "!!")
    assert not fightlog.answer_matches(entry, deity.disguised(entry.word))
    assert fightreport.label(fight) == "walka z bóstwem" and fightlog.kind_text(fight) == "deity kronikarz"


def test_the_lag_report_names_the_deity():
    from test_fight_archive import load_report

    module = load_report()
    assert module.kind_text({"kind": "deity", "detail": "kronikarz"}) == "bóstwo (kronikarz)"


def test_a_word_round_of_the_journal_stays_exact():
    fight = fightlog.Fight(kind=fightlog.KIND_BOSS, channel_id=1, fighters=[(1, "Ala")])
    entry = fightlog.Round(number=1, asked_id=1, asked_name="Ala", word="cios")
    assert fightlog.answer_matches(entry, " CIOS ") and not fightlog.answer_matches(entry, "cios!")
    assert fightlog.kind_text(fight) == "boss"


# -- feedback: a deity's answers are not the players' words ------------------------------------------

async def test_the_answers_of_a_deity_fight_are_not_kept_as_feedback(game, monkeypatch):
    monkeypatch.setattr(challenge, "FIGHT_LINGER", 15.0)                  # (tests/conftest.py makes it 0)
    ala = game.add_member("Ala")
    message = FakeMessage(game.channel, ala, "Myślę, więc jestem.")
    message.guild = game.guild
    assert feedback.wanted(game.bot, message)
    with deity._answering(game.channel):
        assert deity.answering(game.channel) and not feedback.wanted(game.bot, message)
    assert deity.answering(game.channel)                                   # (and a moment after it)
    monkeypatch.setattr(deity, "_ended", {game.channel.id: time.monotonic() - challenge.FIGHT_LINGER - 1})
    assert not deity.answering(game.channel) and feedback.wanted(game.bot, message)


# -- Dova and the Proch poświęcenia leave a deity alone -----------------------------------------------

@pytest.mark.parametrize("key", [items.DOVA_DIE, items.DOVA_CARD, items.ASH])
async def test_dova_and_the_ash_refuse_a_deity(game_db, key):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, key)
    bot.state.boss = BossInfo(rarity=4, origin="deity", deity="kronikarz")
    await bot.state.set_boss_phase(BossPhase.VISIBLE)
    assert dova.window(bot, card=True) == dova.window(bot, card=False) == dova.DEITY
    use = {items.DOVA_DIE: dova.throw_die, items.DOVA_CARD: dova.shuffle_card, items.ASH: ash.use_ash}[key]
    assert await use(game_db.scene(ala)) is False
    text = ash.MSG_DEITY if key == items.ASH else dova.MSG_DEITY
    assert game_db.channel.messages[-1].content == text.format(player_id=ala.id)
    assert await stored(bot.db, ala.id, key) == 1 and bot.state.boss.rarity == 4
    bot.state.boss = BossInfo(rarity=4)                                    # (an ordinary boss: as before)
    assert dova.window(bot, card=True) == dova.VISIBLE


# -- !czastka ----------------------------------------------------------------------------------------

@pytest.fixture
def summons(game_db, monkeypatch):
    box = SimpleNamespace(calls=[], result=True)

    async def summon(scene, rarity, **kwargs):
        box.calls.append((scene.author, rarity, kwargs))
        return box.result

    monkeypatch.setattr(game_db.bot.boss_cycle, "summon", summon)
    return box


async def holder(game, name="Ala", particles=1):
    member = await fighter(game, name)
    if particles:
        await items.grant(game.bot, member.id, PARTICLE, particles)
    return member


async def particles_of(game, member) -> int:
    return await items.count(game.bot, member.id, PARTICLE)


async def test_the_particle_calls_a_deity(game_db, summons):
    ala = await holder(game_db, particles=2)
    confirms(game_db, ala)
    assert await deity.use_particle(game_db.scene(ala, "!czastka")) is True
    assert summons.calls == [(ala, 4, {"origin": "deity", "deity": "kronikarz"})]
    assert await particles_of(game_db, ala) == 1
    assert game_db.channel.contains(deity.MSG_RELEASED.format(player_id=ala.id))
    assert game_db.channel.contains("Czy na pewno chcesz uwolnić moc **Cząstki Boga**")
    assert game_db.channel.contains("Przybędzie jedno z bóstw - a ono nie wybacza.")


async def test_a_crash_marker_is_kept_while_the_deity_comes(game_db, summons, monkeypatch):
    """Review 2026-12-01: between the taken Cząstka and the noted deity a marker is kept (as the scroll's)."""
    ala = await holder(game_db)
    confirms(game_db, ala)
    seen = []
    summon = game_db.bot.boss_cycle.summon

    async def watched(scene, rarity, **kwargs):
        seen.append(game_db.bot.store.runtime_get(deity.PARTICLE_MARKER))
        return await summon(scene, rarity, **kwargs)

    monkeypatch.setattr(game_db.bot.boss_cycle, "summon", watched)
    assert await deity.use_particle(game_db.scene(ala)) is True
    assert seen[0]["player"] == ala.id and seen[0]["deity"] == "kronikarz" and seen[0]["at"]
    assert game_db.bot.store.runtime_get(deity.PARTICLE_MARKER) is None


async def test_a_shutdown_after_the_deity_was_noted_gives_no_particle_back(game_db, monkeypatch):
    """Review 2026-12-01: cancelled after the deity's note (it comes back at the start) - no refund as well."""
    bot = game_db.bot
    ala = await holder(game_db)
    confirms(game_db, ala)

    async def noted_then_cancelled(scene, rarity, **kwargs):
        bot.store.runtime_set(boss_cycle._KEY_SUMMONED_INFO, {"origin": "deity", "deity": kwargs["deity"]})
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.boss_cycle, "summon", noted_then_cancelled)
    with pytest.raises(asyncio.CancelledError):
        await deity.use_particle(game_db.scene(ala))
    assert await particles_of(game_db, ala) == 0
    assert bot.store.runtime_get(deity.PARTICLE_MARKER) is None
    # Cancelled before any note: the Cząstka goes back as before.
    bot.store.runtime_set(boss_cycle._KEY_SUMMONED_INFO, None)
    await items.grant(bot, ala.id, PARTICLE)

    async def cancelled(scene, rarity, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(bot.boss_cycle, "summon", cancelled)
    confirms(game_db, ala)
    with pytest.raises(asyncio.CancelledError):
        await deity.use_particle(game_db.scene(ala))
    assert await particles_of(game_db, ala) == 1


async def test_a_marker_found_at_the_start_is_told_to_the_owner(game, monkeypatch):
    bot = game.bot
    assert deity.resolve_particle_marker(bot) is False
    bot.store.runtime_set(deity.PARTICLE_MARKER, {"player": 42, "at": "2026-12-01T20:00:00+00:00",
                                                  "deity": "kronikarz"})
    bot._ready.clear()                                                         # still starting: a start-up note
    bot._startup_notes = []
    assert deity.resolve_particle_marker(bot) is True
    assert len(bot._startup_notes) == 1 and "<@42>" in bot._startup_notes[0]
    assert "`!DajPrzedmiot @gracz god_particle 1`" in bot._startup_notes[0]
    assert bot.store.runtime_get(deity.PARTICLE_MARKER) is None
    # The deity was noted (it comes back - or the cycle owes its Cząstka back): nothing to tell.
    bot.store.runtime_set(boss_cycle._KEY_SUMMONED_INFO, {"origin": "deity", "deity": "kronikarz", "by": 43})
    bot.store.runtime_set(deity.PARTICLE_MARKER, {"player": 43, "at": "x", "deity": "kronikarz"})
    assert deity.resolve_particle_marker(bot) is True and len(bot._startup_notes) == 1
    bot.store.runtime_set(boss_cycle._KEY_SUMMONED_INFO, None)
    bot.store.runtime_set(boss_cycle.KEY_REFUND_DUE, {"by": 44, "origin": "deity", "why": "x"})
    bot.store.runtime_set(deity.PARTICLE_MARKER, {"player": 44, "at": "x", "deity": "kronikarz"})
    assert deity.resolve_particle_marker(bot) is True and len(bot._startup_notes) == 1
    bot._ready.set()                                                           # a reload on a running bot
    bot.store.runtime_set(deity.PARTICLE_MARKER, {"player": 45, "at": "nonsense"})
    assert deity.resolve_particle_marker(bot) is True
    for _ in range(20):
        await asyncio.sleep(0)
    assert game.log_channel.contains("<@45>") and len(bot._startup_notes) == 1


async def test_a_deity_that_does_not_come_gives_the_particle_back(game_db, summons):
    summons.result = False
    ala = await holder(game_db)
    confirms(game_db, ala)
    assert await deity.use_particle(game_db.scene(ala)) is False
    assert await particles_of(game_db, ala) == 1
    assert game_db.channel.contains(deity.MSG_GIVEN_BACK.format(player_id=ala.id))


async def test_without_a_particle_or_without_a_yes_nothing_happens(game_db, summons):
    ola = await holder(game_db, "Ola", particles=0)
    assert await deity.use_particle(game_db.scene(ola)) is False
    assert game_db.channel.contains(deity.MSG_NONE.format(player_id=ola.id))
    ala = await holder(game_db)
    confirms(game_db, ala, "!anuluj")
    assert await deity.use_particle(game_db.scene(ala)) is False
    assert summons.calls == [] and await particles_of(game_db, ala) == 1


@pytest.mark.parametrize("situation, text", [
    ("boss", deity.MSG_BOSS_THERE), ("busy", deity.MSG_BUSY), ("duel", deity.MSG_BUSY),
    ("merchant", deity.MSG_BUSY), ("off", deity.MSG_ASLEEP),
])
async def test_no_deity_comes_while_it_could_not(game_db, summons, situation, text):
    state = game_db.bot.state
    ala = await holder(game_db)
    confirms(game_db, ala)
    if situation == "boss":
        await state.set_boss_phase(BossPhase.VISIBLE)
    elif situation == "busy":
        state._busy_owner = "hunt"
    elif situation == "duel":
        state.open_event(EventType.DUEL)
    elif situation == "merchant":
        state.open_event(EventType.MERCHANT)
    else:
        game_db.bot.store.runtime_set("boss_spawning_enabled", False)
    assert await deity.use_particle(game_db.scene(ala)) is False
    assert summons.calls == [] and await particles_of(game_db, ala) == 1
    assert game_db.channel.contains(text.format(player_id=ala.id))
    assert not game_db.channel.contains("Czy na pewno chcesz uwolnić")
    state._busy_owner = None


async def test_the_particle_is_taken_once(game_db, summons):
    """Two holders' questions overlap? One at a time - the second hears the channel is busy, nothing is taken."""
    ala = await holder(game_db)
    ola = await holder(game_db, "Ola")
    confirms(game_db, ala)
    async with deity._releasing:
        assert await deity.use_particle(game_db.scene(ola)) is False
    assert game_db.channel.contains(deity.MSG_BUSY.format(player_id=ola.id))
    assert await deity.use_particle(game_db.scene(ala)) is True
    assert await deity.use_particle(game_db.scene(ala)) is False          # (spent)
    assert await particles_of(game_db, ala) == 0 and await particles_of(game_db, ola) == 1
    assert len(summons.calls) == 1


async def test_the_command_is_a_secret_gameplay_command(game_db, cog, summons):
    from altermmo.cogs import help as help_cog

    bot = game_db.bot
    command = bot.get_command("czastka")
    assert command.cog_name == "Przedmioty" and len(command.checks) == 1 and "cząstka" in command.aliases
    ala = await holder(game_db)
    with challenge.round_running(game_db.channel):
        before = len(game_db.channel.sent)
        with pytest.raises(guards.SilentCheckFailure):
            await run_checks(command, make_ctx(game_db, ala, "!czastka"))
        assert len(game_db.channel.sent) == before
    confirms(game_db, ala)
    await run(game_db, ala, "!cząstka")
    assert len(summons.calls) == 1 and await particles_of(game_db, ala) == 0
    assert "czastka" not in help_cog.HELP_TEXT and "Cząstk" not in help_cog.HELP_TEXT
    assert "TestBoga" not in help_cog.HELP_TEXT


# -- the deity in the boss cycle ------------------------------------------------------------------

async def test_a_deity_comes_and_is_noted_as_one(game_db, cycle, stub):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    assert stub.calls == [("deity", "kronikarz", ala.id)]
    assert bot.state.boss == BossInfo(rarity=4, origin="deity", deity="kronikarz")
    assert note(bot) == {"origin": "deity", "at": note(bot)["at"], "by": ala.id, "claimed": False,
                         "deity": "kronikarz"}
    notice = game_db.announce_channel.messages[-1]
    assert notice.content == (f"🌟 **Ala** uwolnił moc Cząstki Boga! Na kanale <#{bot.ids.boss_channel}> właśnie "
                              f"pojawiło się bóstwo: 🌌 **{KRONIKARZ}**. Zmierzyć się z nim może tylko ten, kto je "
                              "przywołał - a bóstwo nie będzie czekać wiecznie!")
    assert boss_cycle.is_spawn_notice(notice.content, bot.ids.boss_channel)
    assert not boss_cycle.is_spawn_notice(notice.content, 123)
    assert abs(boss_cycle.clock.seconds_until(cycle.summoned_leaves_at()) - bot.timings.scroll_boss_stay) < 5
    await cycle.disable()


async def test_an_unknown_deity_or_spawning_off_brings_none(game_db, cycle, stub):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    assert not await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="zeus")
    assert not await cycle.summon(game_db.scene(ala), 4, origin="deity")
    await cycle.disable()
    assert not await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    assert stub.calls == [] and note(bot) is None and bot.state.boss_phase is BossPhase.IDLE


async def test_only_the_summoner_may_face_the_deity(game_db, cycle, stub, monkeypatch):
    """Owner, 2026-12-01: "zaatakować może tylko ten, co przywołał Kronikarza" - no rivals, no lobby."""
    bot = game_db.bot
    seen = []

    async def fight(scene, hunter, info, *, test=False):
        seen.append((hunter.name, info.deity, bot.state.boss_phase, items.LOOT_SOURCE.get(), test))
        return fight_types.FightResult(won=True)

    monkeypatch.setattr(deity, "fight", fight)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    assert cycle.deity_summoner() == ala.id
    await cycle.attack(game_db.scene(ola))                                   # somebody else: refused
    refusal = boss_cycle.MSG_DEITY_NOT_YOURS.format(player_id=ala.id)
    assert game_db.channel.messages[-1].content == refusal
    assert refusal == f"🌌 To bóstwo przywołał <@{ala.id}> - tylko on może się z nim zmierzyć."
    assert seen == [] and bot.state.boss_phase is BossPhase.VISIBLE and bot.state.boss.deity == "kronikarz"
    click = FakeInteraction(bot, ola, channel=game_db.channel)
    await cycle.attack(ui.scene_of(click), interaction=click)                # the button: the same refusal
    assert click.answers == [refusal] and seen == []
    await cycle.attack(game_db.scene(ala))                                   # the summoner: fights at once
    assert seen == [("Ala", "kronikarz", BossPhase.FIGHTING, items.SOURCE_SUMMONED, False)]
    assert not any(call[0] in ("single_init", "single_fight") for call in stub.calls if isinstance(call, tuple))
    assert bot.state.boss == BossInfo() and note(bot) is None and await particles_of(game_db, ala) == 0


async def test_a_deity_whose_caller_is_forgotten_may_be_claimed_by_anybody(game_db, cycle, stub, monkeypatch):
    bot = game_db.bot
    seen = []

    async def fight(scene, hunter, info, *, test=False):
        seen.append(hunter.name)
        return fight_types.FightResult(won=True)

    monkeypatch.setattr(deity, "fight", fight)
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    info = dict(note(bot))
    info.pop("by")
    bot.store.runtime_set(boss_cycle._KEY_SUMMONED_INFO, info)
    assert cycle.deity_summoner() is None
    await cycle.attack(game_db.scene(ola))
    assert seen == ["Ola"]


async def test_no_summoner_rule_for_an_ordinary_boss(game_db, cycle, stub):
    ala = game_db.add_member("Ala")
    assert await cycle.summon(game_db.scene(ala), 4, origin="scroll")
    assert cycle.deity_summoner() is None
    await cycle.disable()


async def test_a_deity_comes_back_as_itself_after_a_restart(game_db, cycle, stub):
    bot = game_db.bot
    bot.timings = SLOW_RESPAWN
    ala = game_db.add_member("Ala")
    cycle.start()
    await wait_phase(bot, BossPhase.WAITING)
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    await restart(bot)
    await wait_phase(bot, BossPhase.VISIBLE)
    await _eventually(lambda: stub.calls.count(("deity", "kronikarz", ala.id)) == 2)
    assert bot.state.boss.deity == "kronikarz" and bot.state.boss.origin == "deity"
    assert note(bot)["deity"] == "kronikarz" and note(bot)["by"] == ala.id
    assert game_db.announce_channel.messages[-1].content.startswith("🌟 **Ala** uwolnił moc Cząstki Boga!")
    assert await particles_of(game_db, ala) == 0
    await bot.boss_cycle.disable()


async def test_an_unattacked_deity_leaves_with_its_own_words_and_the_particle_is_lost(game_db, cycle, stub):
    bot = game_db.bot
    bot.timings = dataclasses.replace(SLOW_RESPAWN, scroll_boss_stay=0.3)
    ala = game_db.add_member("Ala")
    cycle.start()
    await wait_phase(bot, BossPhase.WAITING)
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    left = boss_cycle.MSG_DEITY_LEFT.format(name=KRONIKARZ)
    await _eventually(lambda: game_db.channel.ever_sent(left))
    await wait_phase(bot, BossPhase.WAITING)
    assert left.startswith("Nikt nie odważył się stanąć przed bóstwem... **Kronikarz Wszechświata** odwraca wzrok")
    assert left.endswith("Cząstka Boga zgasła na zawsze <:RIP:912797982917816341>")
    assert not game_db.channel.ever_sent(boss_cycle.MSG_SCROLL_BOSS_LEFT)
    assert bot.state.boss.deity == "" and note(bot) is None
    assert await particles_of(game_db, ala) == 0 and stub.refunds == []
    await cycle.disable()
    assert await particles_of(game_db, ala) == 0


@pytest.mark.parametrize("broken", ["null registry", "name lookup raises"])
async def test_a_deity_leaves_even_when_the_registry_broke_meanwhile(game_db, cycle, stub, monkeypatch, tmp_path,
                                                                     broken):
    """Review 2026-12-01: a registry edited to ``"deities": null`` made the leave raise before its ``try`` -
    the phase stayed ENGAGED for hours.  It leaves (under an unknown name at worst) and the phase moves on."""
    bot = game_db.bot
    bot.timings = dataclasses.replace(SLOW_RESPAWN, scroll_boss_stay=0.3)
    ala = game_db.add_member("Ala")
    cycle.start()
    await wait_phase(bot, BossPhase.WAITING)
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    if broken == "null registry":
        registry = tmp_path / "deities.json"
        registry.write_text(json.dumps({"deities": None}), encoding="utf-8")
        monkeypatch.setattr(deity, "CONFIG_FILE", registry)
    else:
        def name_of(deity_id):
            raise TypeError("test: a broken registry")

        monkeypatch.setattr(deity, "name_of", name_of)
    left = boss_cycle.MSG_DEITY_LEFT.format(name=deity.UNKNOWN_NAME)
    await _eventually(lambda: game_db.channel.ever_sent(left))
    await wait_phase(bot, BossPhase.WAITING)
    assert bot.state.boss.deity == "" and note(bot) is None
    await cycle.disable()


@pytest.mark.parametrize("claimed", [False, True])
async def test_a_deity_that_cannot_come_back_gives_its_particle_back(game_db, cycle, stub, claimed):
    bot = game_db.bot
    bot.timings = SLOW_RESPAWN
    ala = game_db.add_member("Ala")
    cycle.start()
    await wait_phase(bot, BossPhase.WAITING)
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    if claimed:
        bot.boss_cycle._amend_summoned(claimed=True)
    stub.image_errors = 1
    await restart(bot)
    await _eventually(lambda: note(bot) is None)
    await asyncio.sleep(0.05)
    assert await particles_of(game_db, ala) == (0 if claimed else 1) and stub.refunds == []
    if not claimed:
        assert boss_cycle.LOG_PARTICLE_REFUNDED.format(player_id=ala.id, why=boss_cycle.WHY_NOT_BACK) in bot.owner_log
        assert game_db.channel.ever_sent(boss_cycle.MSG_PARTICLE_REFUNDED.format(player_id=ala.id))
    await bot.boss_cycle.disable()
    assert await particles_of(game_db, ala) == (0 if claimed else 1)


async def test_a_reset_gives_an_unclaimed_deitys_particle_back_once(game_db, cycle, stub):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    assert await cycle.summon(game_db.scene(ala), 4, origin="deity", deity="kronikarz")
    await cycle.reset()
    await cycle.reset()
    assert await particles_of(game_db, ala) == 1 and stub.refunds == []
    assert boss_cycle.LOG_PARTICLE_REFUNDED.format(player_id=ala.id, why=boss_cycle.WHY_RESET) in bot.owner_log
    await cycle.disable()


async def test_a_particle_owed_since_the_start_is_paid(game_db, cycle, stub):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    bot.store.runtime_set(boss_cycle.KEY_REFUND_DUE, {"by": ala.id, "origin": "deity", "why": boss_cycle.WHY_STALE})
    cycle.start()
    await _eventually(lambda: bot.store.runtime_get(boss_cycle.KEY_REFUND_DUE) is None)
    await _eventually(lambda: any("Cząstka Boga" in line for line in bot.owner_log))
    assert await particles_of(game_db, ala) == 1 and stub.refunds == []
    await cycle.disable()


def test_which_deity_owes_its_particle():
    assert boss_cycle.scroll_refund_owed({"origin": "deity", "by": 7, "claimed": False, "deity": "kronikarz"}) == {
        "by": 7, "origin": "deity"}
    assert boss_cycle.scroll_refund_owed({"origin": "deity", "by": 7, "claimed": True}) is None
    assert boss_cycle.scroll_refund_owed({"origin": "scroll", "by": 7, "claimed": False}) == {"by": 7}


async def test_the_deity_is_shown_with_its_own_embed(game_db, monkeypatch, tmp_path):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    monkeypatch.setattr(deity, "PICTURES_DIR", tmp_path)
    shown = await boss.post_deity(game_db.scene(ala), "kronikarz", summoner=ala)
    assert tuple(shown) == (False, None, "")
    [message] = game_db.channel.messages[-1:]
    embed = message.embeds[0]
    assert embed.title == f"🌌 {KRONIKARZ} 🌌" and embed.colour.value == deity.COLOUR
    assert embed.description.startswith(f"🌟 <@{ala.id}> uwolnił moc Cząstki Boga - i coś po drugiej stronie "
                                        "odpowiedziało.\n\nIstota starsza niż gwiazdy")
    assert "Kliknij **Zaatakuj** albo wpisz **!zaatakuj**" in embed.description
    assert embed.description.endswith(f"*Zmierzyć się z nim może tylko <@{ala.id}>, a bóstwo nie będzie czekać "
                                      "wiecznie.*") and "{" not in embed.description
    assert message.button(boss_cycle.ATTACK_BUTTON_ID) is not None and message in bot.boss_cycle._attack_buttons
    assert message.files == []                                               # (no picture yet: no error)
    (tmp_path / "kronikarz.png").write_bytes(b"\x89PNG")
    await boss.post_deity(game_db.scene(), "kronikarz")
    assert game_db.channel.messages[-2].files == ["kronikarz.png"]
    assert game_db.channel.messages[-1].embeds[0].description.startswith("🌟 Ktoś uwolnił moc Cząstki Boga")
    assert game_db.channel.messages[-1].embeds[0].description.endswith(boss.DEITY_WAITS_SOMEBODY)


# -- !TestBoga --------------------------------------------------------------------------------------

async def test_the_test_is_for_administrators_on_a_private_channel_only(game_db, cog):
    bot = game_db.bot
    command = bot.get_command("TestBoga")
    admin = game_db.add_member("Admin")
    ala = game_db.add_member("Ala")
    await run_checks(command, make_ctx(game_db, admin, "!TestBoga", admin=True))
    with pytest.raises(Exception):
        await run_checks(command, make_ctx(game_db, ala, "!TestBoga"))
    assert await deity.test_fight(game_db.scene(admin)) is False             # (the boss channel is public)
    assert game_db.channel.messages[-1].content == deity.MSG_TEST_NOT_PRIVATE
    assert not any(message.embeds for message in game_db.channel.sent)


async def test_the_test_fight_has_no_side_effects(game_db, cog, loot, monkeypatch):
    bot, db = game_db.bot, game_db.bot.db
    private = game_db.log_channel
    admin = await fighter(game_db, "Admin")
    admin.guild_permissions = discord.Permissions(administrator=True)
    await items.grant(bot, admin.id, items.DUST, 1)
    bot.store.runtime_set(wine._KEY, {str(admin.id): time.time()})
    monkeypatch.setattr(deity, "roll_pet", lambda *args, **kwargs: True)
    decided = []
    monkeypatch.setattr(boss, "_decided", lambda bot, result: decided.append(result))
    monkeypatch.setattr(boss, "_decided_with", lambda bot, result, announcing: decided.append(result))  # (a loss)
    writes(game_db, admin, channel=private, wrong_on=2)                      # (the dust saves it - and stays)
    state_before = (bot.state.boss_phase, bot.state.boss, bot.store.runtime_get("summoned_boss_info"))
    await run(game_db, admin, "!TestBoga kronikarz", channel=private)
    await _eventually(lambda: any("Test - bez nagród" in message.content for message in private.sent))
    deity_embed = next(message for message in private.sent if message.embeds)
    assert deity_embed.embeds[0].title == f"🌌 {KRONIKARZ} 🌌" and deity_embed.view is None
    assert deity_embed.embeds[0].footer.text == boss.DEITY_TEST_FOOTER
    assert "Zaatakuj" not in deity_embed.embeds[0].description
    assert private.sent[-1].content.startswith(f"🌌 **{KRONIKARZ}** zamyka księgę.")
    assert len(asked(private)) == 7 and asked(game_db.channel) == []
    # Nothing happened anywhere: no rank, no loot, no egg, the dust and the wine still there, no pings.
    assert await db.fetchval("SELECT COUNT(*) FROM RANKING") == 0 and loot.calls == [] and decided == []
    assert (await owner_row(db, admin.id))["pet_id"] == 0
    assert await stored(db, admin.id, items.DUST) == 1 and wine.waiting(bot, admin.id)
    assert bot.owner_log == [] and game_db.channel.sent == []
    assert (bot.state.boss_phase, bot.state.boss, bot.store.runtime_get("summoned_boss_info")) == state_before
    fight = fightlog.last_fight(admin.id)
    assert fight.kind == fightlog.KIND_DEITY and fight.detail == "kronikarz (test)"


async def test_the_test_says_which_permissions_the_bot_lacks(game_db, cog, monkeypatch):
    """Owner's report 2026-12-04: "Forbidden 403 Missing Permissions" on his private channel - now said plainly."""
    private = game_db.log_channel
    admin = game_db.add_member("Admin")
    admin.guild_permissions = discord.Permissions(administrator=True)
    monkeypatch.setattr(private.guild, "me", game_db.bot.fake_user, raising=False)
    lacking = discord.Permissions.all()
    lacking.update(embed_links=False, attach_files=False)
    monkeypatch.setattr(private, "permissions_for", lambda member: lacking)
    await run(game_db, admin, "!TestBoga kronikarz", channel=private)
    assert private.sent[-1].content == deity.MSG_TEST_PERMISSIONS.format(
        missing="**Osadzanie linków**, **Załączanie plików**")
    assert not any(message.embeds or message.attachments for message in private.sent)
    assert not challenge.fight_on(private)


async def test_the_test_refuses_an_unknown_deity_and_a_running_fight(game_db, cog):
    private = game_db.log_channel
    admin = game_db.add_member("Admin")
    scene = game_db.scene(admin).__class__(bot=game_db.bot, channel=private, author=admin)
    assert await deity.test_fight(scene, "zeus") is False
    assert private.messages[-1].content == ("Nie znam bóstwa **zeus**. Znane bóstwa: **kronikarz** "
                                            f"({KRONIKARZ}).")
    sent = len(private.sent)
    with challenge.round_running(private):
        assert await deity.test_fight(scene) is False
    with deity._answering(private):
        assert await deity.test_fight(scene) is False
    assert len(private.sent) == sent
