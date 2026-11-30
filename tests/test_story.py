"""The story events (features/story.py) and the Obol ostatniego kursu (features/obol.py)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from altermmo.cogs import events as events_cog
from altermmo.core import timing, ui
from altermmo.core.state import EventType
from altermmo.features import boss, items, obol, patchnotes, pets, story

from test_merchant import make_owner, scrolls_of

SHIPPED = story.STORIES_DIR / "przeprawa.json"
ROOT = Path(__file__).resolve().parents[1]


class Luck:
    """Stands in for ``random`` inside the story: queued results (True: the test succeeds), success otherwise."""

    def __init__(self, *results: bool) -> None:
        self.results = list(results)
        self.calls: list[int] = []

    def randrange(self, stop: int) -> int:
        self.calls.append(stop)
        won = self.results.pop(0) if self.results else True
        return 0 if won else stop - 1

    def choices(self, population, weights=None, k=1):
        return [population[0]]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """No guard after a card is shown; every wait 20x shorter (35 s -> 1.75 s, the debug wait 15 s -> 0.75 s)."""
    monkeypatch.setattr(story, "CLICK_GUARD", 0.0)
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.05)


def luck(monkeypatch, *results: bool) -> Luck:
    stand_in = Luck(*results)
    monkeypatch.setattr(story, "random", stand_in)
    return stand_in


def xp_of(game, player) -> int:
    return int(game.bot.store.exp_summary.load().get(str(player.id), 0))


def page_of(game):
    """The story's message (the second one with an embed: the first is the announcement)."""
    pages = [message for message in game.channel.sent if message.embeds and "·" in (message.embeds[0].title or "")]
    return pages[-1]


async def play(game, member, *labels: str, wanted: str | None = None) -> bool:
    """``member`` boards and clicks ``labels`` in turn; the event's result."""
    task = asyncio.ensure_future(story.spawn_story(game.scene(), wanted))
    message = await game.wait_for_buttons("Wejdź na prom")
    await game.click(message, member, "Wejdź na prom")
    for label in labels:
        message = await game.wait_for_buttons(label)
        await game.click(message, member, label)
    return await asyncio.wait_for(task, 10)


def no_live_buttons(game) -> bool:
    return all(not ui.is_live(message.id) and (message.view is None or message.view.is_finished())
               for message in game.channel.sent)


# -- the story file ----------------------------------------------------------------------

def test_the_shipped_story_is_the_owners_package():
    ferry = story.load_story(SHIPPED)
    assert ferry.id == "przeprawa" and len(ferry.cards) == 36
    endings = [card.id for card in ferry.cards.values() if card.kind == story.ENDING]
    assert endings == ["10", "15", "16", "18", "19", "21", "22", "23", "24", "27", "28", "29", "30", "32", "33",
                       "34", "35", "36"]
    # Every ending but the empty crossing (36: "Wycofaj się" and the end of the time) pays.
    assert [card for card in endings if ferry.cards[card].reward is None] == ["36"] == [ferry.retreat]
    assert [card.id for card in ferry.cards.values() if card.kind == story.FIGHT] == ["11", "17", "26"]
    assert (ferry.decision_seconds, ferry.limit_seconds, ferry.cards["7"].seconds) == (35, 150, 20)
    # The longest way fits the limit (mechanika.md: three decisions of 35 s, the Poborca's 20 s, three fights).
    assert 3 * 35 + 20 + 3 * ferry.fight_seconds < ferry.limit_seconds


def test_the_shipped_chances_are_the_packages():
    """mechanika.md - with one change: "Wyrwij mu kwit" 65% instead of 55% (at 55% it never paid)."""
    ferry = story.load_story(SHIPPED)

    def chances(card_id):
        found = []
        for choice in ferry.cards[card_id].choices:
            outcome = choice.outcome
            found.append((choice.label, None if outcome.chance is None else outcome.chance * 100,
                          [value * 100 for _flag, value in outcome.chance_if]))
        return found

    assert chances("2") == [("Sięgnij po bilet w rękawie Marty", 70, []), ("Obejrzyj rygiel włazu", 60, [])]
    assert chances("3") == chances("4") == [("Wejdź do kantoru", 80, []), ("Podejdź do dzwonu na dziobie", 60, [])]
    assert chances("5") == chances("6") == [("Przejdź do ładowni", 55, []), ("Odszukaj kasetę zwrotów", 85, [])]
    assert chances("7") == [("Odepchnij Poborcę", 75, []), ("Wyrwij mu kwit", 65, [])]
    assert chances("14") == [("Owiń serce dzwonu szalikiem", 80, [90]), ("Uderz na alarm", None, [])]
    assert chances("20") == [("Wyskrob swoje imię", 75, [85]), ("Wpisz imię Marty", 55, [65])]
    assert chances("25") == [("Podnieś klapę", None, []), ("Spuść Hance linę", 70, [80])]
    assert chances("31") == [("Sięgnij na dno kasety", 6, [8]), ("Zwróć pieniądze rodzinom", 75, [85])]
    assert ferry.cards["17"].next.chance * 100 == 60 and ferry.cards["26"].next.chance * 100 == 65
    assert ferry.cards["11"].next.chance * 100 == 70
    assert ferry.cards["8"].next.then.chance * 100 == ferry.cards["9"].next.then.chance * 100 == 25


def test_the_shipped_rewards():
    """The balance of 2026-11-28 (see the module docstring and tools/story_odds.py)."""
    ferry = story.load_story(SHIPPED)
    rewards = {card.id: card.reward for card in ferry.cards.values() if card.reward is not None}
    assert rewards == {
        "10": story.Reward(xp=30, shards=3),
        "15": story.Reward(xp=120, scrolls=2, eggs=1), "16": story.Reward(xp=50, scrolls=1),
        "18": story.Reward(xp=200, scrolls=2, eggs=1, pet_level=1), "19": story.Reward(xp=60, scrolls=1, shards=5),
        "21": story.Reward(xp=100, scrolls=2), "22": story.Reward(xp=40, scrolls=1),
        "23": story.Reward(xp=150, scrolls=2, eggs=1), "24": story.Reward(xp=50, scrolls=1),
        "27": story.Reward(xp=200, scrolls=2, rare_eggs=1), "28": story.Reward(xp=60, scrolls=1, shards=5),
        "29": story.Reward(xp=150, scrolls=2, eggs=1), "30": story.Reward(xp=50, scrolls=1),
        "32": story.Reward(xp=250, scrolls=3, items=(("obol", 1),)), "33": story.Reward(xp=50, scrolls=1, shards=5),
        "34": story.Reward(xp=100, scrolls=2), "35": story.Reward(xp=40, scrolls=1)}
    assert ferry.compensation == {"egg": (0, 3), "rare_egg": (1, 0), "pet_level": (0, 3)}


def test_every_way_through_the_ferry_is_worth_about_two_scrolls():
    """Whatever the player chooses, the story pays 1.5-2.5 scrolls on average; every paying ending can happen."""
    import sys

    sys.path.insert(0, str(ROOT / "tools"))
    import story_odds

    ferry = story.load_story(SHIPPED)
    ways = story_odds.ways(ferry)
    values = [sum(float(chance) * story_odds.worth(ferry.cards[ending].reward) for ending, chance in odds.items())
              for _plan, odds in ways]
    assert 1.5 <= min(values) and max(values) <= 2.5
    reached = {ending for _plan, odds in ways for ending in odds}
    assert reached == {card.id for card in ferry.cards.values() if card.kind == story.ENDING} - {"36"}
    for _plan, odds in ways:
        assert sum(odds.values()) == 1
    # The obol: at best about one story in fifteen (the cash box), never more than one in twelve.
    best = max(odds.get("32", 0) for _plan, odds in ways)
    assert Fraction(1, 16) < best < Fraction(1, 12)


def test_every_page_of_the_ferry_fits_discord():
    ferry = story.load_story(SHIPPED)
    run = story.Run(story=ferry, player=None, values={"dowod": True})
    longest_passages = sorted((card for card in ferry.cards.values() if card.kind == story.PASSAGE),
                              key=lambda card: -len(card.text))[:2]
    for card in ferry.cards.values():
        run.above = list(longest_passages)
        embed = story.page(ferry, card, run, choices=card.choices, retreat=True, seconds=35,
                           lines=["✅ jakaś nagroda"] * 10)
        assert len(embed.title) <= 256 and len(embed.description) <= 4096
        assert len(embed.title) + len(embed.description) <= 6000
        # Nothing was cut: the passages stay above the card.
        assert all(passage.text in embed.description for passage in longest_passages)


def test_the_pictures_are_converted_and_small():
    folder = story.PICTURES_DIR / "przeprawa"
    pictures = sorted(folder.rglob("*.*"))
    assert len(pictures) == 29 and not list(folder.rglob("*.png"))
    for path in pictures:
        with Image.open(path) as image:
            assert image.format == "JPEG" and image.size == (750, 500), path
        assert path.stat().st_size < 300_000, path
    ferry = story.load_story(SHIPPED)
    for card in ferry.cards.values():
        for name in (card.picture, card.thumbnail):
            if name:
                assert ferry.picture(name) is not None, (card.id, name)
    assert {card.id for card in ferry.cards.values() if card.picture is None} == {"8", "9", "12", "13"}


def minimal(**changes) -> dict:
    """A small story of the tests' own: entry -> a decision (a test) -> two endings, plus the retreat."""
    raw = {
        "id": "proba", "title": "Próba", "entry": "a", "retreat": {"card": "z"},
        "cards": {
            "a": {"title": "Ogłoszenie", "text": "Wejdź.", "choices": [{"label": "Wejdź", "go": "b"}]},
            "b": {"title": "Wybór", "text": "Co robisz?", "retreat": "Uciekasz.",
                  "choices": [{"label": "Spróbuj", "test": "50%", "success": {"go": "c"}, "failure": {"go": "d"}}]},
            "c": {"title": "Wygrana", "text": "Udało się.", "ending": True, "reward": {"scrolls": 1}},
            "d": {"title": "Przegrana", "text": "Nie udało się.", "ending": True, "reward": {"shards": 1}},
            "z": {"title": "Ucieczka", "text": "Uciekłeś.", "ending": True},
        }}
    for key, value in changes.items():
        if key.startswith("card_"):
            raw["cards"][key[5:]] = value
        else:
            raw[key] = value
    return raw


@pytest.mark.parametrize("changes, error", [
    ({"card_c": {"title": "x", "text": "y", "choices": [{"label": "z", "go": "nigdzie"}]}}, "nieistniejącej karty"),
    ({"card_e": {"title": "Sierota", "text": "Nikt tu nie trafi.", "ending": True}}, "nie da się dojść: e"),
    ({"card_b": {"title": "b", "text": "b", "choices": [{"label": "x", "test": "0%", "success": {"go": "c"},
                                                        "failure": {"go": "d"}}]}}, "szansa"),
    ({"card_b": {"title": "b", "text": "b", "retreat": "r", "choices": [{"label": str(n), "go": "c"}
                                                                       for n in range(5)]}}, "za dużo przycisków"),
    ({"card_c": {"title": "c", "text": "c", "ending": True, "reward": {"items": {"miecz": 1}}}}, "nieznany przedmiot"),
    ({"card_c": {"title": "c", "text": "c", "ending": True, "reward": {"scrolls": 999}}}, "scrolls"),
    ({"card_b": {"title": "b", "text": "b", "choices": [{"label": "x", "go": "$cel"}]}}, "nigdzie nie jest ustawiana"),
    ({"entry": "c"}, "'entry'"),
    ({"retreat": {"card": "b"}}, "'retreat.card'"),
    ({"id": "Zła nazwa"}, "złe 'id'"),
])
def test_a_broken_story_is_refused_with_a_reason(changes, error):
    with pytest.raises(story.ConfigError, match=error):
        story.parse_story(minimal(**changes), "proba.json")


def test_the_minimal_story_parses():
    parsed = story.parse_story(minimal(), "proba.json")
    assert story.ending_odds(parsed, lambda card, choices, values: choices[0]) == {"c": Fraction(1, 2),
                                                                                  "d": Fraction(1, 2)}
    assert story.ending_odds(parsed, lambda card, choices, values: None) == {"z": 1}


def test_broken_and_switched_off_files_are_left_out(tmp_path):
    (tmp_path / "dobra.json").write_text(json.dumps(minimal()), encoding="utf-8")
    (tmp_path / "zla.json").write_text("{ to nie json", encoding="utf-8")
    (tmp_path / "wylaczona.json").write_text(json.dumps(minimal(id="inna", enabled=False)), encoding="utf-8")
    stories, broken = story.load_all(tmp_path)
    assert [loaded.id for loaded in stories] == ["proba"]
    assert [name for name, _error in broken] == ["zla.json"]


# -- the event -------------------------------------------------------------------------

def test_the_stories_are_one_event_with_the_mines_weight():
    order = events_cog.EVENT_ORDER
    here, mine = order.index(EventType.STORY), order.index(EventType.DUNGEON)
    assert order[-1] is EventType.RITUAL and EventType.STORY.value == 14
    assert events_cog.PEAK_WEIGHTS[here] == events_cog.PEAK_WEIGHTS[mine] == 1
    assert events_cog.OFF_PEAK_WEIGHTS[here] == events_cog.OFF_PEAK_WEIGHTS[mine] == 1
    assert events_cog.DEBUG_WEIGHTS[here] == 0
    assert EventType.STORY not in events_cog.CLOSED_BY_NEXT  # (an active event: the boss waits for it)


def test_without_a_story_file_the_event_is_not_drawn(game, monkeypatch, tmp_path):
    cog = events_cog.EventsCog(game.bot)
    assert EventType.STORY not in cog.not_drawable()
    monkeypatch.setattr(story, "STORIES_DIR", tmp_path)
    assert EventType.STORY in cog.not_drawable()


async def test_the_first_player_boards_and_is_paid_once(game_db, monkeypatch):
    game = game_db
    chance = luck(monkeypatch)  # (every test succeeds)
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    await make_owner(game.bot.db, ala.id)
    task = asyncio.ensure_future(story.spawn_story(game.scene()))
    announcement = await game.wait_for_buttons("Wejdź na prom")
    assert "Z mgły wypływa prom" in announcement.text and announcement.files == ["01-prom.jpg"]
    await game.click(announcement, ala, "Wejdź na prom")
    late = await game.click(announcement, ola, "Wejdź na prom")
    assert late.answers == [] or all("szybszy" in answer or "nie działa" in answer for answer in late.answers)
    first = await game.wait_for_buttons("Sięgnij po bilet w rękawie Marty")
    assert [item.label for item in first.view.children] == ["Sięgnij po bilet w rękawie Marty",
                                                             "Obejrzyj rygiel włazu", "Wycofaj się"]
    # Only Ala plays.
    refused = await game.click(first, ola, "Obejrzyj rygiel włazu")
    assert any("Ten przycisk jest dla" in answer for answer in refused.answers)
    await game.click(first, ala, "Sięgnij po bilet w rękawie Marty")
    second = await game.wait_for_buttons("Wejdź do kantoru")
    assert second is first  # (one message, edited card by card)
    assert "Drugi bilet" in second.text and "Masz dowód" in second.text and second.files == ["02-marta.jpg"]
    await game.click(second, ala, "Wejdź do kantoru")
    third = await game.wait_for_buttons("Wyskrob swoje imię")
    await game.click(third, ala, "Wyskrob swoje imię")
    assert await asyncio.wait_for(task, 10) is True
    page = page_of(game)
    assert "Wolne miejsce" in page.text and "✅ 2 zwoje odrodzenia" in page.text and "✅ 100 XP" in page.text
    assert page.files == ["01-wolne-miejsce.jpg"]
    assert await scrolls_of(game.bot.db, ala.id) == 2 and xp_of(game, ala) == 100
    # 70%, 80%, then 85% (with the proof): one draw each, exact.
    assert chance.calls == [10, 5, 20]
    assert no_live_buttons(game)
    assert game.bot.store.story.load()["records"][-1]["state"] == story.PAID


async def test_wycofaj_sie_and_the_end_of_the_time_give_nothing(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    assert await play(game, ala, "Wycofaj się") is True
    assert "Pusty kurs" in page_of(game).text and "Nagroda" not in page_of(game).text
    assert xp_of(game, ala) == 0 and await game.bot.db.fetchval("SELECT COUNT(*) FROM PETOWNER") == 0
    # Nobody clicks after boarding: after 35 s (here 1.75 s) the ferry leaves him on the shore.
    task = asyncio.ensure_future(story.spawn_story(game.scene()))
    await game.click(await game.wait_for_buttons("Wejdź na prom"), ala, "Wejdź na prom")
    assert await asyncio.wait_for(task, 10) is True
    assert "Pusty kurs" in page_of(game).text
    assert no_live_buttons(game)


async def test_nobody_boards(game, monkeypatch):
    luck(monkeypatch)
    assert await story.spawn_story(game.scene()) is False
    assert game.channel.contains("odpływa bez pasażera")


async def test_the_toll_collector_the_rope_and_the_egg(game_db, monkeypatch):
    """The hold: the Poborca (no "Wyrwij mu kwit" with a proof), the Żywa Cuma takes the proof, the rope saves six."""
    game = game_db
    # rygiel ok (proof), the quiet way fails, the push works, the rope meets us, the fight is lost, the rope holds.
    chance = luck(monkeypatch, True, False, True, True, False, True)
    ala = game.add_member("Ala")
    await make_owner(game.bot.db, ala.id)
    task = asyncio.ensure_future(story.spawn_story(game.scene()))
    await game.click(await game.wait_for_buttons("Wejdź na prom"), ala, "Wejdź na prom")
    await game.click(await game.wait_for_buttons("Obejrzyj rygiel włazu"), ala, "Obejrzyj rygiel włazu")
    await game.click(await game.wait_for_buttons("Przejdź do ładowni"), ala, "Przejdź do ładowni")
    toll = await game.wait_for_buttons("Odepchnij Poborcę")
    assert [item.label for item in toll.view.children] == ["Odepchnij Poborcę", "Wycofaj się"]
    await game.click(toll, ala, "Odepchnij Poborcę")
    hold = await game.wait_for_buttons("Spuść Hance linę")
    # A passage is shown above the next card: the push above the fight, the lost fight's end above the hold.
    fight = next(edit["embed"] for edit in hold.edits if "Żywa Cuma" in (edit.get("embed").title or ""))
    assert "**Odepchnij Poborcę**" in fight.description and "Masz dowód" in fight.description
    assert fight.image.url == "attachment://10-zywa-cuma.jpg"
    assert "**Kwit za burtą**" in hold.text and "Odepchnij Poborcę**" not in hold.text and "Masz dowód" not in hold.text
    await game.click(hold, ala, "Spuść Hance linę")
    assert await asyncio.wait_for(task, 10) is True
    page = page_of(game)
    assert "Sześć dłoni" in page.text and "✅ Jajo - jest teraz przy Tobie" in page.text
    assert int(await game.bot.db.fetchval("SELECT PET_ID FROM PETOWNER WHERE PLAYER_ID = $1", ala.id)) > 0
    # 60%, 55%, 75%, 25%, the Cuma 70%, the rope 70% without the proof.
    assert chance.calls == [5, 20, 4, 4, 10, 10]


async def test_wyrwij_mu_kwit_gives_the_proof(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch, False, False, True, True)  # (Marta's sleeve fails, the quiet way fails, the grab works)
    ala = game.add_member("Ala")
    await make_owner(game.bot.db, ala.id)
    assert await play(game, ala, "Sięgnij po bilet w rękawie Marty", "Wejdź do kantoru", "Wyrwij mu kwit",
                      "Wyskrob swoje imię") is True
    assert "Wolne miejsce" in page_of(game).text


async def test_the_obol_turns_death_away_once(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    await make_owner(game.bot.db, ala.id)
    assert await play(game, ala, "Obejrzyj rygiel włazu", "Odszukaj kasetę zwrotów", "Sięgnij na dno kasety") is True
    page = page_of(game)
    assert "Obol ostatniego kursu" in page.text and "✅ 🪙 Obol ostatniego kursu" in page.text
    assert items.DROP_HINT in page.text
    assert page.files == ["13-obol-ostatniego-kursu.jpg", "obol-ostatniego-kursu.jpg"]
    assert page.embeds[0].thumbnail.url == "attachment://obol-ostatniego-kursu.jpg"
    assert await items.count(game.bot, ala.id, items.OBOL) == 1
    role = game.bot.role(game.bot.ids.dead_hunter_role)
    # The first death: the obol goes, the role does not come.
    assert await boss.set_dead_hunters(game.bot, ala) is False
    assert role not in ala.roles and await items.count(game.bot, ala.id, items.OBOL) == 0
    assert game.channel.contains("dostrzega **Obol ostatniego kursu**")
    assert obol.spared_recently(game.bot, ala.id)
    # The second: as ever.
    assert await boss.set_dead_hunters(game.bot, ala) is True
    assert role in ala.roles


async def test_no_room_for_the_egg_and_no_pet_to_grow_are_compensated(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    await make_owner(game.bot.db, ala.id)

    async def no_room(scene, player, egg, where, **kwargs):
        return pets.EggPlaced(pets.EGG_NO_ROOM)

    async def no_pet(scene, player_id, **kwargs):
        return False

    monkeypatch.setattr(pets, "place_egg", no_room)
    monkeypatch.setattr(pets, "level_up_pet", no_pet)
    assert await play(game, ala, "Sięgnij po bilet w rękawie Marty", "Podejdź do dzwonu na dziobie",
                      "Uderz na alarm") is True
    page = page_of(game)
    assert "Przy świadkach" in page.text
    assert "➖ Jajo: nie masz na nie miejsca" in page.text and "w zamian 3 fragmenty zwoju" in page.text
    assert "➖ awans:" in page.text and "✅ 6 fragmentów zwoju" in page.text
    shards = await game.bot.db.fetchval("SELECT REROLL_SCROLL_SHARD FROM PETOWNER WHERE PLAYER_ID = $1", ala.id)
    assert int(shards) == 6 and await scrolls_of(game.bot.db, ala.id) == 2


async def test_a_part_that_fails_is_reported_and_the_rest_is_paid(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    await make_owner(game.bot.db, ala.id)

    async def broken(scene, number, player_id):
        raise RuntimeError("baza nie odpowiada")

    monkeypatch.setattr(pets, "assign_scroll", broken)
    assert await play(game, ala, "Sięgnij po bilet w rękawie Marty", "Wejdź do kantoru", "Wyskrob swoje imię")
    page = page_of(game)
    assert "⚠️ Nie udało się przyznać: 2 zwoje odrodzenia" in page.text and "✅ 100 XP" in page.text
    assert any("nie udało się przyznać: 2 zwoje odrodzenia" in line for line in game.bot.owner_log)


async def test_a_payment_cut_by_a_restart_is_reported_at_the_next_start(game):
    game.bot.store.story.save({"records": [
        {"id": "x", "story": "przeprawa", "player": 5, "ending": "27", "state": story.PAYING, "reward": "coś"},
        {"id": "y", "story": "przeprawa", "player": 6, "ending": "21", "state": story.PAID, "reward": "coś"}]})
    await story.after_restart(game.bot)
    assert len(game.bot.owner_log) == 1 and "<@5>" in game.bot.owner_log[0]
    assert [record["state"] for record in game.bot.store.story.load()["records"]] == [story.INTERRUPTED, story.PAID]
    await story.after_restart(game.bot)
    assert len(game.bot.owner_log) == 1


async def test_spawn_event_story_names_a_story(game, monkeypatch, tmp_path):
    cog = events_cog.EventsCog(game.bot)
    ctx = SimpleNamespace(bot=game.bot, channel=game.channel, author=game.add_member("Admin"))
    await cog._forced(ctx, EventType.STORY, "nie-ma-takiej")
    assert game.channel.contains("Nie znam historii `nie-ma-takiej`. Dostępne: `przeprawa`")
    monkeypatch.setattr(story, "STORIES_DIR", tmp_path)
    await cog._forced(ctx, EventType.STORY)
    assert game.channel.contains(events_cog.MSG_NO_STORY)


def test_the_patch_note_tells_no_secrets():
    notes = patchnotes.load_notes()
    # (Found by its title: later updates add entries after it.)
    [entry] = [note for note in notes if note.title == "Przeprawa za jedno imię"]
    assert entry.id == 21 and entry.date == "2026-11-28" and patchnotes.spoiler_in(entry) is None
    text = " ".join(entry.changes)
    assert not any(char.isdigit() for char in text) and "Obol" not in text and "%" not in text


# -- after the review of 2026-11-28 ------------------------------------------------------

async def test_a_double_click_never_chooses_on_the_next_card(game_db, monkeypatch):
    """The second click of a double click (or a click on a screen not redrawn yet) is meant for the card before."""
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    task = asyncio.ensure_future(story.spawn_story(game.scene()))
    await game.click(await game.wait_for_buttons("Wejdź na prom"), ala, "Wejdź na prom")
    first = await game.wait_for_buttons("Sięgnij po bilet w rękawie Marty")
    old_view = first.view
    old_second = next(item for item in old_view.children if item.label == "Obejrzyj rygiel włazu")
    await game.click(first, ala, "Sięgnij po bilet w rękawie Marty")
    await game.wait_for_buttons("Wejdź do kantoru")
    # The old second button's callback still reaches the flow (as discord.py may deliver it): it is ignored.
    interaction = __import__("fakes").FakeInteraction(game.bot, ala, first,
                                                     data={"custom_id": old_second.custom_id, "component_type": 2})
    await old_second.callback(interaction)
    await asyncio.sleep(0.05)
    assert "Drugi bilet" in first.text and "Podejdź do dzwonu na dziobie" in first.text  # (still card 3)
    keys = [item.custom_id for item in first.view.children]
    assert old_second.custom_id not in keys and all(":2:" in key or ":back" in key for key in keys)
    await game.click(first, ala, "Wycofaj się")
    assert await asyncio.wait_for(task, 10) is True


async def test_an_ending_without_a_reward_shows_its_own_picture(game_db, monkeypatch):
    game = game_db
    luck(monkeypatch)
    ala = game.add_member("Ala")
    assert await play(game, ala, "Wycofaj się") is True
    page = page_of(game)
    assert page.files == ["18-pusty-kurs.jpg"] and page.embeds[0].image.url == "attachment://18-pusty-kurs.jpg"


async def test_a_broken_story_file_is_told_to_the_owner_once(game, monkeypatch, tmp_path):
    (tmp_path / "zla.json").write_text(json.dumps(minimal(card_b={"title": "b", "text": "b", "choices": [
        {"label": "x", "style": ["zly"], "go": "c"}]})), encoding="utf-8")
    monkeypatch.setattr(story, "STORIES_DIR", tmp_path)
    cog = events_cog.EventsCog(game.bot)
    assert EventType.STORY in cog.not_drawable()
    await story.report_broken(game.bot)
    await story.report_broken(game.bot)
    assert len(game.bot.owner_log) == 1 and "zla.json" in game.bot.owner_log[0] and "zły styl" in game.bot.owner_log[0]


async def test_without_an_obol_a_death_takes_nothing(game_db, monkeypatch):
    game = game_db
    ala = game.add_member("Ala")
    taken = []
    real_take = items.take

    async def take(*args, **kwargs):
        taken.append(args)
        return await real_take(*args, **kwargs)

    monkeypatch.setattr(items, "take", take)
    assert await boss.set_dead_hunters(game.bot, ala) is True
    assert taken == [] and not game.bot.owner_log
