"""Variants of the Mroczny las event (owner, 2026-12-03): a dungeon, a fortress ... - the same free hunt elsewhere."""

from __future__ import annotations

import asyncio
import json
import random
from types import SimpleNamespace

import pytest

from altermmo.cogs import events as events_cog
from altermmo.core import timing
from altermmo.core.state import EventType
from altermmo.features import events, expeditions, items

PNG = b"\x89PNG\r\n\x1a\n picture"


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(timing, "TIMEOUT_SCALE", 0.01)


@pytest.fixture
def pictures(monkeypatch, tmp_path):
    """The variants' picture folder in ``tmp_path``; ``add(id, *numbers)`` supplies pictures."""
    folder = tmp_path / "expeditions"
    monkeypatch.setattr(expeditions, "PICTURES_DIR", folder)

    def add(place_id: str, *numbers: int, suffix: str = ".png") -> None:
        (folder / place_id).mkdir(parents=True, exist_ok=True)
        for number in numbers:
            (folder / place_id / f"{number}{suffix}").write_bytes(PNG)

    return add


@pytest.fixture
def hunt(monkeypatch):
    """The hunt itself replaced: who went in and from which loot source."""
    calls: list = []

    async def send_mob_image(scene, rarity, *, note=""):
        return False, None

    async def hunt_mobs(scene, rarity, is_player_boss, player_boss, player=None):
        calls.append((player, items.current_source("world-default")))
        return True

    monkeypatch.setattr(events.daily, "send_mob_image", send_mob_image)
    monkeypatch.setattr(events.daily, "hunt_mobs", hunt_mobs)
    return calls


def write_config(tmp_path, monkeypatch, data) -> None:
    path = tmp_path / "expeditions.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(expeditions, "CONFIG_FILE", path)


def shipped() -> dict:
    return json.loads(expeditions.CONFIG_FILE.read_text(encoding="utf-8"))


# -- the file -----------------------------------------------------------------------------------


def test_the_shipped_file_has_five_valid_variants_and_the_forest_weighs_3():
    forest_weight, variants, problems = expeditions.load()
    assert problems == [] and forest_weight == 3
    assert [place.id for place in variants] == ["loch", "twierdza", "swiatynia", "grota", "bagna"]
    for place in variants:
        assert place.weight == 1 and not place.is_forest
        assert f"„{place.button}”" in place.description            # the hint names the button exactly
        assert place.description.endswith("jeśli chcesz wziąć udział.*")
        assert place.entered.startswith(place.emoji) and place.entered.count("{mention}") == 1
        assert place.nobody.startswith("*") and place.nobody.endswith("*")
        assert place.title.startswith("<:MonkaS:882181709100097587> ") and place.title.endswith(
            "! <a:PeepoRiot:1067317732942565416>")
        assert len(place.button) <= 25 and place.folder == expeditions.PICTURES_DIR / place.id
    # The owner's examples are there: a dungeon and a fortress.
    assert {"loch", "twierdza"} <= {place.id for place in variants}


def test_without_pictures_only_the_forest_is_played(pictures):
    places, problems = expeditions.places()
    assert [place.id for place in places] == [expeditions.FOREST_ID] and problems == []
    forest = places[0]
    assert (forest.title, forest.button, forest.emoji) == (events.HUNTING_TITLE, events.HUNTING_BUTTON, events.TREE)
    assert forest.picture(0).name == "0.png" and forest.picture(1).name == "1.png"
    assert expeditions.choose(places) is forest                   # (no draw needed with one place)


def test_the_entry_picture_switches_a_variant_on(pictures):
    pictures("loch", 1)                                          # only the "nobody" picture: not yet
    pictures("grota", 0)
    pictures("bagna", 0, suffix=".jpg")
    (expeditions.PICTURES_DIR / "twierdza").mkdir()
    (expeditions.PICTURES_DIR / "twierdza" / "0.png").write_bytes(b"")   # an empty file is no picture
    assert [place.id for place in expeditions.places()[0]] == ["las", "grota", "bagna"]


def test_the_draw_follows_the_weights(pictures, monkeypatch):
    pictures("loch", 0)
    pictures("twierdza", 0)
    seen = []
    monkeypatch.setattr(random, "choices", lambda population, weights: seen.append(
        [(place.id, weight) for place, weight in zip(population, weights)]) or [population[-1]])
    assert expeditions.choose(expeditions.places()[0]).id == "twierdza"
    assert seen == [[("las", 3.0), ("loch", 1.0), ("twierdza", 1.0)]]


def test_a_place_is_named_by_its_id(pictures):
    pictures("loch", 0)
    places = expeditions.places()[0]
    assert expeditions.choose(places, " LOCH ").id == "loch"
    assert expeditions.choose(places, "las").is_forest
    assert expeditions.choose(places, "grota") is None             # (no picture yet)
    assert expeditions.choose(places, "nie-ma") is None


def test_the_forest_keeps_about_its_old_share_of_the_slots():
    """Five variants of weight 1 against the forest's 3: the forest (and its Martwa Gałązka) about as often as before
    the owner's change of 2026-12-03 (the forest weighed 1 of 12 off-peak then; the hunting slot 3 of 14 now)."""
    forest_weight, variants, _ = expeditions.load()
    order = events_cog.EVENT_ORDER
    weights = dict(zip(order, events_cog.OFF_PEAK_WEIGHTS))
    share = weights[EventType.HUNTING] / sum(weights.values()) * forest_weight / (
        forest_weight + sum(place.weight for place in variants))
    assert share == pytest.approx(1 / 12, rel=0.35)


@pytest.mark.parametrize(("change", "reason"), [
    (lambda v: v.pop("button"), "brak pól button"),
    (lambda v: v.update(extra=1), "nieznane pola extra"),
    (lambda v: v.update(id="Loch"), "`id` to małe litery"),
    (lambda v: v.update(id="las"), "zajęte"),
    (lambda v: v.update(entered="Do lochu schodzi ktoś!"), "{mention}"),
    (lambda v: v.update(entered="{mention} i {name}"), "{mention}"),
    (lambda v: v.update(weight=-1), "`weight`"),
    (lambda v: v.update(weight=True), "`weight`"),
    (lambda v: v.update(color="czerwony"), "`color`"),
    (lambda v: v.update(color="0x1000000"), "`color`"),
    (lambda v: v.update(button=""), "`button`"),
    (lambda v: v.update(button="x" * 41), "`button`"),
    (lambda v: v.update(emoji="chains"), "`emoji`"),
    (lambda v: v.update(emoji=":chains:"), "`emoji`"),
    (lambda v: v.update(emoji="⛓️ x"), "`emoji`"),
    (lambda v: v.update(emoji="<:Loot:12>"), "`emoji`"),
])
def test_a_broken_variant_is_left_out_with_a_reason(tmp_path, monkeypatch, change, reason):
    data = shipped()
    change(data["variants"][0])
    write_config(tmp_path, monkeypatch, data)
    forest_weight, variants, problems = expeditions.load()
    assert [place.id for place in variants] == ["twierdza", "swiatynia", "grota", "bagna"]
    assert len(problems) == 1 and reason in problems[0]


@pytest.mark.parametrize("emoji", ["⛓️", "🏛️", "❄️", "🐸", "🏳️‍🌈", "<:Loot:912797849916436570>",
                                   "<a:PeepoRiot:1067317732942565416>"])
def test_real_emoji_pass(emoji):
    assert expeditions.is_emoji(emoji)


def test_a_file_with_a_bom_is_read(tmp_path, monkeypatch):
    path = tmp_path / "expeditions.json"
    path.write_text(json.dumps(shipped(), ensure_ascii=False), encoding="utf-8-sig")
    monkeypatch.setattr(expeditions, "CONFIG_FILE", path)
    assert len(expeditions.load()[1]) == 5


def test_a_file_nested_too_deep_leaves_the_forest(tmp_path, monkeypatch):
    write_config(tmp_path, monkeypatch, "[" * 100000 + "]" * 100000)
    places, problems = expeditions.places()
    assert [place.id for place in places] == ["las"] and len(problems) == 1


def test_the_forest_tests_never_see_the_owner_s_pictures():
    """conftest points the folder away: the owner's pictures in assets/ never turn a forest test into a draw."""
    assert expeditions.PICTURES_DIR.name == "no-expedition-pictures"
    assert [place.id for place in expeditions.places()[0]] == ["las"]


def test_two_variants_with_one_id(tmp_path, monkeypatch):
    data = shipped()
    data["variants"][1]["id"] = "loch"
    write_config(tmp_path, monkeypatch, data)
    _, variants, problems = expeditions.load()
    assert [place.id for place in variants] == ["loch", "swiatynia", "grota", "bagna"] and "zajęte" in problems[0]


@pytest.mark.parametrize("text", ["{zepsuty", "[]", '{"variants": 5}'])
def test_a_broken_file_leaves_the_forest(tmp_path, monkeypatch, pictures, text):
    pictures("loch", 0)
    write_config(tmp_path, monkeypatch, text)
    places, problems = expeditions.places()
    assert [place.id for place in places] == ["las"] and len(problems) == 1


def test_a_missing_file_is_only_the_forest(tmp_path, monkeypatch):
    monkeypatch.setattr(expeditions, "CONFIG_FILE", tmp_path / "brak.json")
    assert expeditions.places() == ([expeditions.forest()], [])


def test_a_bad_forest_weight_falls_back_to_3(tmp_path, monkeypatch):
    data = shipped()
    data["forest_weight"] = 0
    write_config(tmp_path, monkeypatch, data)
    forest_weight, variants, problems = expeditions.load()
    assert forest_weight == 3 and len(variants) == 5 and "forest_weight" in problems[0]


async def test_the_owner_is_told_once_per_problem(game, tmp_path, monkeypatch):
    data = shipped()
    data["variants"][0]["color"] = "zly"
    write_config(tmp_path, monkeypatch, data)
    problems = expeditions.places()[1]
    await expeditions.report_broken(game.bot, problems)
    await expeditions.report_broken(game.bot, problems)
    assert len(game.bot.owner_log) == 1 and "expeditions.json" in game.bot.owner_log[0]
    assert "`color`" in game.bot.owner_log[0]


# -- the event ----------------------------------------------------------------------------------


async def test_a_variant_is_the_forest_s_panel_with_its_own_texts(game, hunt, pictures):
    pictures("loch", 0, 1)
    place = expeditions.choose(expeditions.places()[0], "loch")
    ala, ola = game.add_member("Ala"), game.add_member("Ola")
    task = asyncio.ensure_future(events.spawn_hunting(game.scene(), "loch"))
    panel = await game.wait_for_buttons("join")
    embed = panel.embeds[0]
    assert panel.files == ["0.png"] and embed.image.url == "attachment://0.png"
    assert embed.title == place.title and embed.description.startswith(place.description)
    assert embed.color.value == place.color
    assert panel.button_labels == [place.button] and panel.button("join").emoji.name == place.emoji
    await game.click(panel, ala, "join")
    late = await game.click(panel, ola, "join")
    assert await task is True
    assert late.public == [f"<@{ola.id}> {events.MSG_TOO_LATE}"]
    assert place.entered.format(mention=ala.mention) in panel.text and "Mroczny las" not in panel.text
    # The Martwa Gałązka stays in the forest: a variant's monsters drop the world's loot.
    assert hunt == [(ala, "world-default")]


async def test_the_forest_still_drops_from_its_own_source(game, hunt, pictures):
    pictures("loch", 0)
    ala = game.add_member("Ala")
    task = asyncio.ensure_future(events.spawn_hunting(game.scene(), "las"))
    panel = await game.wait_for_buttons("join")
    assert panel.embeds[0].title == events.HUNTING_TITLE
    await game.click(panel, ala, "join")
    assert await task is True
    assert hunt == [(ala, items.SOURCE_FOREST)]


async def test_nobody_goes_in_with_and_without_the_calm_picture(game, hunt, pictures, quick, monkeypatch):
    closing = []
    real = events._closing

    def marked(scene):
        closing.append(True)
        return real(scene)

    monkeypatch.setattr(events, "_closing", marked)
    pictures("loch", 0, 1)
    pictures("grota", 0)
    loch = expeditions.choose(expeditions.places()[0], "loch")
    grota = expeditions.choose(expeditions.places()[0], "grota")
    assert await events.spawn_hunting(game.scene(), "loch") is False
    assert game.channel.contains(loch.nobody) and game.channel.sent[-1].files == ["1.png"]
    assert await events.spawn_hunting(game.scene(), "grota") is False
    assert game.channel.sent[-1].text == grota.nobody          # (no picture: the line closes the event)
    assert closing == [True, True] and hunt == []


async def test_a_drawn_variant_is_played(game, hunt, pictures, quick, monkeypatch):
    pictures("bagna", 0)
    monkeypatch.setattr(expeditions.random, "choices", lambda population, weights: [population[-1]])
    assert await events.spawn_hunting(game.scene()) is False
    assert any("Przeklęte bagna!" in message.text for message in game.channel.sent)


async def test_an_unknown_wanted_place_falls_back_to_the_forest(game, hunt, pictures, quick):
    assert await events.spawn_hunting(game.scene(), "grota") is False      # (no picture)
    assert any("Mroczny las!" in message.text for message in game.channel.sent)


async def test_a_broken_variant_does_not_stop_the_event(game, hunt, pictures, quick, tmp_path, monkeypatch):
    data = shipped()
    data["variants"][0]["entered"] = "bez wzmianki"
    write_config(tmp_path, monkeypatch, data)
    pictures("loch", 0)
    assert await events.spawn_hunting(game.scene(), "loch") is False
    assert any("Mroczny las!" in message.text for message in game.channel.sent)
    assert len(game.bot.owner_log) == 1 and "`loch`" in game.bot.owner_log[0]


# -- !SpawnEvent hunting <id> -----------------------------------------------------------------


async def test_spawn_event_hunting_names_a_place(game, pictures, monkeypatch):
    pictures("twierdza", 0)
    cog = events_cog.EventsCog(game.bot)
    ctx = SimpleNamespace(bot=game.bot, channel=game.channel, author=game.add_member("Admin"))
    asked = []

    async def run_one_event(forced=None):
        asked.append((forced, cog._hunt_wanted, cog._story_wanted))
        return forced

    monkeypatch.setattr(cog, "run_one_event", run_one_event)
    await cog._forced(ctx, EventType.HUNTING, "loch")
    assert game.channel.contains("Nie znam miejsca `loch`") and game.channel.contains("Dostępne: `las`, `twierdza`")
    assert asked == []
    await cog._forced(ctx, EventType.HUNTING, "twierdza")
    await cog._forced(ctx, EventType.HUNTING)
    await cog._forced(ctx, EventType.STORY)
    assert asked == [(EventType.HUNTING, "twierdza", None), (EventType.HUNTING, None, None),
                     (EventType.STORY, None, None)]
    assert cog._hunt_wanted is None


async def test_the_cog_passes_the_wanted_place_to_the_event(game, monkeypatch):
    cog = events_cog.EventsCog(game.bot)
    seen = []

    async def spawn_hunting(scene, wanted=None):
        seen.append(wanted)
        return False

    monkeypatch.setattr(events, "spawn_hunting", spawn_hunting)
    cog._hunt_wanted = "loch"
    await cog._run(EventType.HUNTING)
    assert seen == ["loch"]

