"""Charakter towarzysza - Atencjusz (features/traits/attention.py).

Owner, 2026-12-04: at most once a game day the portrait of a present active Atencjusz pops up with its owner
mentioned and a "Pobaw się" button (only the owner may click); 15 minutes to click: played -> +10 slow in his
next fight, ignored -> -10; a portrait removed by something else -> no penalty.  Never during a typed fight or
an event.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from altermmo.core import challenge, clock, guards
from altermmo.core.state import EventType
from altermmo.features import pace, traits
from altermmo.features.traits import attention, core

from fakes import FakeInteraction
from test_achievements_cog import administrator
from test_items import run
from test_pets import add_owner, add_pet
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here

PET = {"CRIT_PERC": 0, "REPLACE_PERC": 0, "DEF_PERC": 0, "DROP_PERC": 5, "LOWHP_PERC": 0, "SLOW_PERC": 20}


@pytest.fixture
def ready(game_db, pet_traits):
    """The channel free after the start-up tidying; a portrait at every look (``mean_minutes`` 0)."""
    game_db.bot.boss_cycle._tidied = True
    pet_traits(atencjusz={"mean_minutes": 0})
    return game_db


async def atencjusz(game, name: str = "Ala", pet_id: int = 5, *, trait: str = "atencjusz", active: bool = True,
                    level: int = 1):
    """A player with a pet of ``trait`` at his side; ``active``: he played a moment ago."""
    member = game.add_member(name)
    await add_owner(game.bot.db, member.id, pet_id)
    await add_pet(game.bot.db, pet_id, pet_lvl=level, trait=trait, pet_name="Puszek")
    if active:
        pace.activity(game.bot).note(member.id, clock.utcnow())
    return member


def portrait(game):
    message = game.channel.messages[-1]
    assert message.view is not None and [item.item.label for item in message.view.children] == ["Pobaw się"]
    return message


async def click(game, message, member) -> tuple[str, FakeInteraction]:
    (button,) = message.view.children
    interaction = FakeInteraction(game.bot, member, message, data={"custom_id": button.custom_id,
                                                                   "component_type": 2})
    rebuilt = await attention.PlayButton.from_custom_id(
        interaction, None, attention.PlayButton.__discord_ui_compiled_template__.fullmatch(button.custom_id))
    return await attention.clicked(interaction, rebuilt.player_id), interaction


def run_out(game, member) -> None:
    """The portrait's 15 minutes are over."""
    pending = attention._pending(game.bot)
    pending[str(member.id)]["until"] = time.time() - attention.LATE_GRACE - 1
    attention._save(game.bot, pending)


# -- the numbers ------------------------------------------------------------------------------------

def test_the_owner_s_numbers_and_mine_are_in_the_config():
    numbers = attention._numbers(core.parse({}))
    assert numbers == {"per_day": 1, "click_minutes": 15, "played_slow": 10, "ignored_slow": -10,
                       "active_minutes": 30, "mean_minutes": 45}
    assert attention.chance_per_look(core.parse({})) == pytest.approx(30 / (45 * 60))
    assert attention.chance_per_look(core.parse({"atencjusz": {"mean_minutes": 0}})) == 1.0


def test_the_button_is_persistent_and_carries_its_player():
    view = attention.play_view(123456789012345678)
    (button,) = view.children
    assert isinstance(button, attention.PlayButton) and view.timeout is None and view.is_persistent()
    assert button.custom_id == "altermmo:trait:play:123456789012345678" and len(button.custom_id) <= 100
    assert button.item.label == "Pobaw się" and str(button.item.emoji) == "🎈"
    assert not button.custom_id.startswith("altermmo:flow:")


async def test_the_pets_cog_registers_the_button_and_starts_the_watcher(game):
    await game.bot.load_extension("altermmo.cogs.pets")
    assert attention.PlayButton in set(game.bot._connection._view_store._dynamic_items.values())
    assert attention.WATCH_NAME in game.bot.supervisor._entries
    await game.bot.unload_extension("altermmo.cogs.pets")
    assert attention.WATCH_NAME not in game.bot.supervisor._entries


# -- the portrait comes -----------------------------------------------------------------------------

async def test_a_portrait_for_a_present_atencjusz_once_a_day(ready):
    game = ready
    ala = await atencjusz(game)
    busy_while_sent = []
    game.channel.send_hooks.append(lambda message: busy_while_sent.append(game.bot.state.busy_owner))
    assert await attention.tick(game.bot) == ala.id
    message = portrait(game)
    assert busy_while_sent == [attention.BUSY_OWNER] and not game.bot.state.busy    # (nothing starts under it)
    assert message.content.startswith(f"🎈 <@{ala.id}>, **Puszek** domaga się uwagi!")
    # The end as an hour and a relative time - both about 15 minutes from now (review R7/R10: an epoch
    # passed as "seconds from now" showed a deadline decades away).
    found = re.search(r"Kliknij \*\*Pobaw się\*\* do <t:(\d+):t> \(<t:(\d+):R>\), zanim się obrazi\.$",
                      message.content)
    assert found is not None and found[1] == found[2]
    assert int(found[1]) == pytest.approx(time.time() + 15 * 60, abs=5)
    embed = message.embeds[0]
    assert embed.title == "🎈 Puszek chce się bawić!" and "Puszek" in embed.description
    assert embed.footer.text == ("Atencjusz • pobawisz się: +10% spowolnienia w następnej walce • "
                                 "zignorujesz: -10%")
    entry = attention.pending_of(game.bot, ala)
    assert entry["message"] == message.id and entry["pet"] == 5
    assert entry["until"] == pytest.approx(time.time() + 15 * 60, abs=5)
    assert core.daily_count(game.bot, attention.DAILY_NAME, ala) == 1
    # Not a second one: waiting for a click, and today's is used.
    assert await attention.tick(game.bot) == 0
    attention._claim(game.bot, ala.id)
    assert await attention.tick(game.bot) == 0 and len(game.channel.sent) == 1


async def test_only_a_present_active_atencjusz_of_somebody_who_plays_asks(ready):
    game = ready
    await atencjusz(game, "Ola", 6, trait="szperacz")
    await atencjusz(game, "Ela", 7, trait="neutralny")
    await atencjusz(game, "Iza", 8, active=False)                           # (not played for a while)
    await atencjusz(game, "Ula", 9, level=0)                                # (an egg)
    resting = await atencjusz(game, "Basia", 10)
    assert await traits.start_rest(game.bot, resting, 10, 24)               # (asleep / injured: not present)
    assert await attention.tick(game.bot) == 0 and not game.channel.sent
    old = await atencjusz(game, "Zosia", 11, active=False)
    pace.activity(game.bot).note(old.id, clock.utcnow() - timedelta(minutes=31))   # (played, but 31 min ago)
    assert await attention.tick(game.bot) == 0 and not game.channel.sent
    pace.activity(game.bot).note(old.id, clock.utcnow() - timedelta(minutes=29))
    assert await attention.tick(game.bot) == old.id


async def test_never_while_the_channel_is_not_free(ready):
    game = ready
    state = game.bot.state
    ala = await atencjusz(game)
    with state.hold_busy("hunt"):
        assert await attention.tick(game.bot) == 0
        assert await attention.summon(game.bot, ala, force=True) == attention.NOT_FREE
    state.open_event(EventType.CHEST)                                       # (even a passive event)
    assert await attention.tick(game.bot) == 0
    state.close_event()
    challenge._rounds_running[game.channel.id] = 1                          # (a typed fight)
    assert await attention.tick(game.bot) == 0
    challenge._rounds_running.clear()
    game.bot.boss_cycle._tidied = False                                     # (the start-up tidying first)
    assert await attention.tick(game.bot) == 0
    game.bot.boss_cycle._tidied = True
    assert not game.channel.sent
    assert await attention.tick(game.bot) == ala.id


async def test_the_random_moment_is_drawn_with_the_traits_own_dice(ready, pet_traits, monkeypatch):
    game = ready
    pet_traits(atencjusz={"mean_minutes": 45})
    ala = await atencjusz(game)
    monkeypatch.setattr(core.RNG, "random", lambda: 0.99)
    assert await attention.tick(game.bot) == 0
    monkeypatch.setattr(core.RNG, "random", lambda: 0.0)
    assert await attention.tick(game.bot) == ala.id


# -- the click ---------------------------------------------------------------------------------------

async def test_played_in_time_leaves_plus_ten_for_the_next_fight(ready):
    game = ready
    ala, ola = await atencjusz(game), game.add_member("Ola")
    await attention.tick(game.bot)
    message = portrait(game)
    status, interaction = await click(game, message, ola)                  # (not his)
    assert status == "not_yours" and interaction.answers == [f"Ten przycisk jest dla <@{ala.id}>."]
    assert attention.pending_of(game.bot, ala) is not None
    status, interaction = await click(game, message, ala)
    assert status == "played" and message.view is None
    assert message.content == (f"🥰 Zabawa udana! **Puszek** aż promienieje - <@{ala.id}> ma **+10% "
                               f"spowolnienia** w następnej walce.")
    assert core.notes_of(game.bot, ala)["atencjusz"]["slow"] == 10
    assert attention.pending_of(game.bot, ala) is None
    # A second click on the settled portrait only takes the button off (nothing more).
    message.view = attention.play_view(ala.id)
    status, _ = await click(game, message, ala)
    assert status == "over" and message.view is None and core.notes_of(game.bot, ala)["atencjusz"]["slow"] == 10
    # The note works in his next fight and is said before its countdown.
    pets = {ala.id: dict(PET)}
    fight = await traits.fight_start(game.scene(), [ala], pets, kind=traits.KIND_HUNT)
    assert pets[ala.id]["SLOW_PERC"] == 30 and fight.notes[ala.id]
    assert game.channel.messages[-1].content == "🎭 **Ala**: +10% spowolnienia (zabawa z towarzyszem)"


async def test_a_click_after_the_time_counts_as_ignored(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    message = portrait(game)
    run_out(game, ala)
    status, _ = await click(game, message, ala)
    assert status == "late" and message.view is None
    assert core.notes_of(game.bot, ala)["atencjusz"]["slow"] == -10 and "Obrażony towarzysz" in message.content


async def test_a_pet_no_longer_at_his_side_loses_the_play_both_ways(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    message = portrait(game)
    await game.bot.db.execute("UPDATE PETOWNER SET PET_ID = 0 WHERE PLAYER_ID = $1", ala.id)
    status, _ = await click(game, message, ala)
    assert status == "gone" and message.view is None and not core.notes_of(game.bot, ala)
    assert message.content == f"🎈 **Puszek** nie ma już przy <@{ala.id}> - zabawa przepadła, tym razem bez kary."


# -- the time is up ----------------------------------------------------------------------------------

async def test_ignored_with_the_portrait_still_there_leaves_minus_ten(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    message = portrait(game)
    assert await attention.settle_due(game.bot) == {}                       # (not yet)
    run_out(game, ala)
    assert await attention.settle_due(game.bot) == {ala.id: "ignored"}
    assert message.view is None and message.content == (
        f"😤 Nikt się nie pobawił z towarzyszem **Puszek**... Obrażony towarzysz gracza <@{ala.id}> da **-10% spowolnienia** w "
        f"następnej walce.")
    assert core.notes_of(game.bot, ala)["atencjusz"] == {**core.notes_of(game.bot, ala)["atencjusz"],
                                                          "slow": -10.0, "label": "obrażony towarzysz"}
    assert attention.pending_of(game.bot, ala) is None and len(game.channel.sent) == 1   # (edited, nothing new)


async def test_a_portrait_removed_by_something_else_costs_nothing(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    await game.channel.purge(limit=None)                                    # (an event cleared the channel)
    run_out(game, ala)
    assert await attention.settle_due(game.bot) == {ala.id: "removed"}
    assert not core.notes_of(game.bot, ala) and attention.pending_of(game.bot, ala) is None


async def test_the_time_that_ran_out_while_the_bot_was_down_costs_nothing(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    message = portrait(game)
    run_out(game, ala)
    game.bot._attention_started = time.time()                              # (the bot came back after that)
    assert await attention.settle_due(game.bot) == {ala.id: "slept"}
    assert not core.notes_of(game.bot, ala) and message.view is None and "bez kary" in message.content


async def test_the_portrait_is_settled_after_a_typed_fight_not_during_it(ready):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    run_out(game, ala)
    challenge._rounds_running[game.channel.id] = 1
    assert await attention.settle_due(game.bot) == {} and portrait(game).edits == []
    challenge._rounds_running.clear()
    assert await attention.settle_due(game.bot) == {ala.id: "ignored"}


async def test_a_portrait_discord_cannot_show_is_tried_again_then_dropped(ready, monkeypatch):
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)

    async def down(message_id):
        raise discord.HTTPException(type("R", (), {"status": 503, "reason": "x"})(), "down")

    monkeypatch.setattr(game.channel, "fetch_message", down)
    run_out(game, ala)
    assert await attention.settle_due(game.bot) == {ala.id: "retry"}
    assert await attention.settle_due(game.bot) == {ala.id: "retry"}
    assert await attention.settle_due(game.bot) == {ala.id: "lost"}
    assert not core.notes_of(game.bot, ala) and attention.pending_of(game.bot, ala) is None


# -- the administrators' command ---------------------------------------------------------------------

async def test_spawn_atencja_posts_the_portrait_at_once(ready):
    game = ready
    await game.bot.load_extension("altermmo.cogs.pets")
    game.bot.supervisor.stop(attention.WATCH_NAME)
    for channel in game.bot.fake_channels.values():
        channel.type = discord.ChannelType.text
        channel.permissions_for = lambda member: member.guild_permissions
    guards._last_notice.clear()
    alter = administrator(game)
    ala = await atencjusz(game, active=False)
    ola = await atencjusz(game, "Ola", 6, trait="kleptoman")
    await run(game, alter, f"!SpawnAtencja <@{ola.id}>")
    assert "nie ma przy sobie Atencjusza" in game.channel.messages[-1].content
    await run(game, alter, "!SpawnAtencja kto")
    assert game.channel.messages[-1].content == "Podaj gracza: **!SpawnAtencja @gracz** (albo jego ID)."
    await run(game, alter, f"!SpawnAtencja {ala.id}")
    message = portrait(game)
    assert f"<@{ala.id}>" in message.content
    assert core.daily_count(game.bot, attention.DAILY_NAME, ala) == 0       # (not counted as the day's)
    await run(game, alter, f"!SpawnAtencja <@{ala.id}>")
    assert "czeka na kliknięcie" in game.channel.messages[-1].content


# -- review fixes (2026-12-04) -------------------------------------------------------------------------

async def test_the_notes_of_the_portrait_are_bound_to_its_pet(ready):
    """The owner's rule "the trait works only for the companion at the player's side": the +10 waits for Puszek."""
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    await click(game, portrait(game), ala)
    assert core.note_pet(core.notes_of(game.bot, ala)["atencjusz"]) == 5
    await add_pet(game.bot.db, 6, pet_lvl=1, trait="")
    await game.bot.db.execute("UPDATE PETOWNER SET PET_ID = 6, PET_ID_ALT1 = 5 WHERE PLAYER_ID = $1", ala.id)
    pets = {ala.id: dict(PET)}
    fight = await traits.fight_start(game.scene(), [ala], pets, kind=traits.KIND_HUNT)
    assert pets[ala.id]["SLOW_PERC"] == 20 and fight.notes == {}              # (another pet: it waits)
    assert list(core.notes_of(game.bot, ala)) == ["atencjusz"]
    await game.bot.db.execute("UPDATE PETOWNER SET PET_ID = 5, PET_ID_ALT1 = 6 WHERE PLAYER_ID = $1", ala.id)
    pets = {ala.id: dict(PET)}
    await traits.fight_start(game.scene(), [ala], pets, kind=traits.KIND_HUNT)
    assert pets[ala.id]["SLOW_PERC"] == 30 and core.notes_of(game.bot, ala) == {}


def _next_clearing_in(game, minutes: float) -> None:
    """The events cog says the channel is cleared (its next slot) in ``minutes``."""
    cog = SimpleNamespace(closing_slot=lambda: clock.utcnow() + timedelta(minutes=minutes))
    game.bot.get_cog = lambda name: cog if name == "Events" else None


async def test_no_portrait_when_the_next_event_would_wipe_it(ready):
    """Review R12: a portrait cleared by the next event within its 15 minutes only used up the day's."""
    game = ready
    ala = await atencjusz(game)
    _next_clearing_in(game, 15)                                               # (15 min + the grace needed)
    assert not attention.may_post(game.bot)
    assert await attention.tick(game.bot) == 0
    assert await attention.summon(game.bot, ala, force=True) == attention.NOT_FREE
    assert not game.channel.sent and core.daily_count(game.bot, attention.DAILY_NAME, ala) == 0
    _next_clearing_in(game, 17)
    assert attention.may_post(game.bot) and await attention.tick(game.bot) == ala.id


async def test_a_removed_portrait_gives_the_day_s_portrait_back(ready):
    """Review R12: the portrait wiped before its time costs nothing - not even the day's portrait."""
    game = ready
    ala = await atencjusz(game)
    assert await attention.tick(game.bot) == ala.id
    assert core.daily_count(game.bot, attention.DAILY_NAME, ala) == 1
    await game.channel.purge(limit=None)
    run_out(game, ala)
    assert await attention.settle_due(game.bot) == {ala.id: "removed"}
    assert core.daily_count(game.bot, attention.DAILY_NAME, ala) == 0
    assert await attention.tick(game.bot) == ala.id                          # (it may come again today)
    # A forced portrait (!SpawnAtencja) was never counted: nothing is given back for it.
    attention._claim(game.bot, ala.id)
    assert await attention.summon(game.bot, ala, force=True) == attention.POSTED
    await game.channel.purge(limit=None)
    run_out(game, ala)
    assert await attention.settle_due(game.bot) == {ala.id: "removed"}
    assert core.daily_count(game.bot, attention.DAILY_NAME, ala) == 1
    assert not core.unuse_daily(game.bot, "nic", ala)


async def test_a_click_after_a_restart_on_a_portrait_that_ran_out_meanwhile_costs_nothing(ready):
    """Review R13: the time ran out while the bot was down - the click gets the watcher's "slept", not -10."""
    game = ready
    ala = await atencjusz(game)
    await attention.tick(game.bot)
    message = portrait(game)
    run_out(game, ala)
    game.bot._attention_started = time.time()                              # (the bot came back after that)
    status, _ = await click(game, message, ala)
    assert status == "slept" and message.view is None and "bez kary" in message.content
    assert not core.notes_of(game.bot, ala) and attention.pending_of(game.bot, ala) is None
