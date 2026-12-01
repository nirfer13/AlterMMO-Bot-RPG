"""Item buttons under ``!przedmioty`` (features/itembuttons.py, design §13).

Owner, 2026-12-01: "Gdy ktoś sprawdza przedmioty, to pod okienkiem zrób przyciski, które aktywują wszystkie z
tych przedmiotów, żeby ktoś nie musiał wpisywać. Jeśli jakiegoś przedmiotu nie ma, to przycisku też."
"""

from __future__ import annotations

import asyncio

import discord
import pytest

from altermmo.core import challenge, ui
from altermmo.features import (ash, branch, daily, deity, dova, godshards, hub, itembuttons, items, missions, pets,
                               tower, wine)

from test_items import stored
from test_pets import add_owner
from test_revive import dead, is_dead, nobody_is_being_revived  # noqa: F401 - autouse fixture

#: Every item that has a button, and enough of each.
ALL_ITEMS = (items.TOWER_KEY, items.FEATHER, items.BAIT, items.REVIVE_SCROLL, items.DOVA_DIE, items.DOVA_CARD,
             items.BRANCH, items.WINE, items.ASH, items.GOD_DEATH, items.GOD_PARTICLE)
ALL_LABELS = ["Odrodzenie", "Mocne odrodzenie", "Oświecenie", "Transformacja", "Zwój przywołania",
              "Klucz do wieży", "Pióro Żar-ptaka", "Przynęta", "Zwój wskrzeszenia", "Kość Dovy", "Karta Dovy",
              "Martwa Gałązka", "100-letnie wino", "Proch poświęcenia", "Złącz fragmenty", "Cząstka Boga"]
ALL_EMOJIS = ["📜", "📜", "💎", "🪞", "📯", "🗝️", "🪶", "🪤", "🕊️", "🎲", "🃏", "🪵", "🍷", "⚱️", "🔥", "✴️"]


def key(action: str, member) -> str:
    return itembuttons.BUTTON_ID.format(action=action, player_id=member.id)


async def give_everything(bot, member) -> None:
    await add_owner(bot.db, member.id, 0, reroll_scroll=3, rebirth_stones=2, mirrors=1, summon_scrolls=1)
    for item in ALL_ITEMS:
        await items.grant(bot, member.id, item, 2)


async def window(game, member, *, channel=None):
    """``member``'s items window (``!przedmioty``) on ``channel`` (default: the boss channel)."""
    from altermmo.core.scene import Scene

    channel = channel or game.channel
    assert await items.show_items(Scene(bot=game.bot, channel=channel, author=member)) is True
    return channel.messages[-1]


@pytest.fixture
def spies(monkeypatch):
    """Every command's flow replaced by a spy: ``calls`` gets ``(name, scene, args, kwargs, busy)``."""
    calls: list[tuple] = []

    def spy(module, name):
        async def flow(scene, *args, **kwargs):
            calls.append((name, scene, args, kwargs, scene.bot.state.busy))
            return True

        monkeypatch.setattr(module, name, flow)

    for module, name in ((pets, "reroll_pet"), (pets, "adv_reroll_pet"), (pets, "enlight_pet"),
                         (pets, "transform_pet"), (missions, "use_summon_scroll"), (tower, "start_tower"),
                         (daily, "start_hunt"), (dova, "throw_die"), (dova, "shuffle_card"),
                         (branch, "use_branch"), (wine, "drink"), (ash, "use_ash"), (godshards, "combine"),
                         (deity, "use_particle"), (items, "revive")):
        spy(module, name)
    return calls


# -- which buttons ----------------------------------------------------------------------------------------

async def test_no_button_for_what_he_does_not_hold_or_cannot_use(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await add_owner(bot.db, ala.id, 0, reroll_scroll_shard=3)                # shards: they turn into scrolls
    for passive in (items.ROPE, items.DUST, items.OBOL):
        await items.grant(bot, ala.id, passive)
    await items.grant(bot, ala.id, items.WINE, 0)                            # a used-up row is nothing
    message = await window(game_db, ala)
    assert message.view is None and not message.embeds[0].footer.text
    assert await itembuttons.actions_for(bot, ala.id) == []


async def test_a_button_for_every_held_usable_item_in_the_windows_order(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give_everything(bot, ala)
    message = await window(game_db, ala)
    buttons = list(message.view.children)
    assert [button.item.label for button in buttons] == ALL_LABELS
    assert [str(button.item.emoji) for button in buttons] == ALL_EMOJIS
    assert all(isinstance(button, itembuttons.ItemButton) and button.player_id == ala.id for button in buttons)
    assert [button.item.row for button in buttons] == [index // 5 for index in range(len(buttons))]
    assert all(button.item.style is discord.ButtonStyle.secondary for button in buttons)
    assert message.view.timeout is None and message.view.is_persistent()
    assert len({button.custom_id for button in buttons}) == len(buttons)
    assert message.embeds[0].footer.text == "Kliknij przycisk, żeby użyć przedmiotu."
    # The window itself is unchanged (the lines of everything held).
    assert "🪢" not in message.embeds[0].description and "🍷 **100-letnie wina**: 2" in message.embeds[0].description


async def test_one_fragment_is_enough_for_the_combine_button(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, items.GOD_ETERNITY)
    (button,) = (await window(game_db, ala)).view.children
    assert button.item.label == "Złącz fragmenty" and button.action == "combine"
    assert itembuttons.held_actions({items.GOD_WRATH: 0, items.GOD_DEATH: 1})[0].key == "combine"
    # Secret items: a button only for the one who holds them.
    bob = game_db.add_member("Bob")
    await items.grant(bot, bob.id, items.BAIT)
    assert [button.item.label for button in (await window(game_db, bob)).view.children] == ["Przynęta"]


def test_at_most_25_buttons_five_in_a_row():
    many = [itembuttons.Action(f"a{index}", f"A{index}", "🎲", ("x",), None) for index in range(30)]
    view = itembuttons.items_view(42, many)
    assert len(view.children) == 25 and max(child.item.row for child in view.children) == 4
    assert itembuttons.items_view(42, []) is None
    assert len(itembuttons.ACTIONS) <= itembuttons.MAX_BUTTONS


# -- the button itself ------------------------------------------------------------------------------------

async def test_a_button_is_rebuilt_from_its_custom_id_and_registered_at_start_up(game):
    cls = itembuttons.ItemButton
    custom_id = "altermmo:item:adv-reroll:123456789012345678"
    rebuilt = await cls.from_custom_id(None, None, cls.__discord_ui_compiled_template__.fullmatch(custom_id))
    assert (rebuilt.action, rebuilt.player_id, rebuilt.custom_id) == ("adv-reroll", 123456789012345678, custom_id)
    assert rebuilt.item.label == "Mocne odrodzenie" and len(custom_id) <= 100
    assert not custom_id.startswith(ui.FLOW_PREFIX)                          # not a flow: no stale handling
    for other in ("altermmo:show:pet:1", "altermmo:tower:key:1", "altermmo:item:wine"):
        assert cls.__discord_ui_compiled_template__.fullmatch(other) is None
    await game.bot.load_extension("altermmo.cogs.hub")
    assert cls in set(game.bot._connection._view_store._dynamic_items.values())


def test_registering_never_raises():
    class Broken:
        def add_dynamic_items(self, *items):
            raise RuntimeError("test: no")

    assert itembuttons.register(Broken()) is False


async def test_only_the_viewer_may_click(game_db, spies):
    ala, bob = game_db.add_member("Ala"), game_db.add_member("Bob")
    await give_everything(game_db.bot, ala)
    message = await window(game_db, ala)
    click = await game_db.click(message, bob, key("die", ala))
    assert click.answers == [ui.MSG_NOT_YOURS_NAMED.format(player_id=ala.id)] and spies == []


async def test_a_button_of_a_window_from_before_a_restart_works(game_db, spies):
    """Rebuilt from its custom_id by discord.py - the same click."""
    ala = game_db.add_member("Ala")
    await give_everything(game_db.bot, ala)
    message = await window(game_db, ala)
    cls = itembuttons.ItemButton
    rebuilt = await cls.from_custom_id(None, None, cls.__discord_ui_compiled_template__.fullmatch(key("card", ala)))
    message.view.clear_items()
    message.view.add_item(rebuilt)
    click = await game_db.click(message, ala, key("card", ala))
    assert click.response.deferred and [call[0] for call in spies] == ["shuffle_card"]


# -- a click is the command ------------------------------------------------------------------------------

FLOWS = [("reroll", "reroll_pet"), ("adv-reroll", "adv_reroll_pet"), ("enlight", "enlight_pet"),
         ("transform", "transform_pet"), ("summon", "use_summon_scroll"), ("key", "start_tower"),
         ("feather", "enlight_pet"), ("bait", "start_hunt"), ("die", "throw_die"), ("card", "shuffle_card"),
         ("branch", "use_branch"), ("wine", "drink"), ("ash", "use_ash"), ("combine", "combine"),
         ("particle", "use_particle")]


@pytest.mark.parametrize("action, flow", FLOWS)
async def test_each_button_runs_its_commands_flow_for_the_clicker(game_db, spies, action, flow):
    ala = game_db.add_member("Ala")
    await give_everything(game_db.bot, ala)
    message = await window(game_db, ala)
    click = await game_db.click(message, ala, key(action, ala))
    assert click.response.deferred and click.replies == []                   # acknowledged; the flow answers
    ((name, scene, args, kwargs, busy),) = spies
    assert name == flow and scene.author is ala and scene.channel is game_db.channel
    if flow in ("reroll_pet", "enlight_pet", "transform_pet"):
        assert args == (ala,)                                                # as !odrodzenie / !oswiecenie ...
    if flow == "start_tower":
        assert kwargs["use_key"] is True                                     # !klucz
    if flow == "start_hunt":
        assert kwargs["bait"] is True and kwargs["refuse"] is not None       # !przyneta
    # !mocneodrodzenie holds the channel for its menu; nothing else holds it at the click.
    assert busy == (action == "adv-reroll") and not game_db.bot.state.busy


@pytest.mark.parametrize("action", ["reroll", "summon", "die", "ash", "combine", "particle", "branch", "revive"])
async def test_gameplay_buttons_are_refused_where_and_when_the_command_is(game_db, spies, action):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give_everything(bot, ala)
    dead(game_db, game_db.add_member("Ola"))
    # Another channel: only the boss channel.
    elsewhere = await window(game_db, ala, channel=game_db.announce_channel)
    click = await game_db.click(elsewhere, ala, key(action, ala))
    assert click.answers == [ui.MSG_WRONG_CHANNEL.format(channel_id=bot.ids.boss_channel)]
    message = await window(game_db, ala)
    # The channel is busy: the busy notice.
    with bot.state.hold_busy("test"):
        click = await game_db.click(message, ala, key(action, ala))
    assert click.answers == [ui.MSG_BUSY]
    # A typed fight: not a word between its prompts.
    before = len(game_db.channel.messages)
    with challenge.round_running(game_db.channel):
        click = await game_db.click(message, ala, key(action, ala))
    assert click.response.deferred and click.replies == [] and len(game_db.channel.messages) == before
    # A fallen hunter cannot make the bot play for him.
    dead(game_db, ala)
    click = await game_db.click(message, ala, key(action, ala))
    assert click.answers == [ui.MSG_CANNOT_PLAY]
    assert spies == []


async def test_the_wine_works_while_the_channel_is_busy_but_never_in_a_fight(game_db, spies):
    """As ``!wino``: no busy guard (the glass waits for the next fight), silent during a typed fight."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, items.WINE)
    message = await window(game_db, ala)
    with challenge.round_running(game_db.channel):
        click = await game_db.click(message, ala, key("wine", ala))
    assert click.replies == [] and spies == []
    with bot.state.hold_busy("test"):
        await game_db.click(message, ala, key("wine", ala))
    assert [call[0] for call in spies] == ["drink"]


async def test_the_bait_leaves_the_busy_flag_and_the_gathering_hunt_to_the_hunt(game_db, spies):
    """As ``!przyneta``: ``daily.start_hunt`` says why the bait waits while a hunt gathers hunters."""
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, items.BAIT)
    message = await window(game_db, ala)
    with challenge.round_running(game_db.channel):
        click = await game_db.click(message, ala, key("bait", ala))
    assert click.replies == [] and spies == []
    with bot.state.hold_busy("hunt"):
        await game_db.click(message, ala, key("bait", ala))
    assert [call[0] for call in spies] == ["start_hunt"]


async def test_the_key_is_the_towers_own_click(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await items.grant(game_db.bot, ala.id, items.TOWER_KEY)
    seen = []

    async def tower_clicked(interaction, *, use_key=False):
        seen.append((interaction.user, use_key))
        return True

    monkeypatch.setattr(hub, "tower_clicked", tower_clicked)
    message = await window(game_db, ala)
    await game_db.click(message, ala, key("key", ala))
    assert seen == [(ala, True)]


async def test_a_failing_flow_is_answered_and_reported(game_db, monkeypatch):
    ala = game_db.add_member("Ala")
    await items.grant(game_db.bot, ala.id, items.DOVA_DIE)

    async def broken(scene):
        raise RuntimeError("test: boom")

    monkeypatch.setattr(dova, "throw_die", broken)
    message = await window(game_db, ala)
    click = await game_db.click(message, ala, key("die", ala))
    assert ui.MSG_FAILED in click.said
    assert any("die" in str(entry) and "boom" in str(entry) for entry in game_db.bot.owner_log)


# -- for real: the item gone, the wine, the revive menu -------------------------------------------------

async def test_an_item_used_up_since_the_window_was_shown_gets_the_commands_refusal(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, items.WINE)
    await items.grant(bot, ala.id, items.BRANCH)
    message = await window(game_db, ala)
    await items.take(bot, ala.id, items.WINE)
    await items.take(bot, ala.id, items.BRANCH)
    await game_db.click(message, ala, key("wine", ala))
    assert game_db.channel.messages[-1].content == wine.MSG_NONE.format(player_id=ala.id)
    await game_db.click(message, ala, key("branch", ala))
    assert game_db.channel.messages[-1].content == branch.MSG_NONE.format(player_id=ala.id)
    assert not wine.waiting(bot, ala.id)


async def test_the_wine_button_drinks_as_the_command(game_db):
    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await items.grant(bot, ala.id, items.WINE, 2)
    message = await window(game_db, ala)
    await game_db.click(message, ala, key("wine", ala))
    assert game_db.channel.messages[-1].content == wine.MSG_DRUNK.format(player_id=ala.id)
    assert wine.waiting(bot, ala.id) and await stored(bot.db, ala.id, items.WINE) == 1


async def test_the_revive_button_explains_when_nobody_has_fallen(game_db):
    ala = game_db.add_member("Ala")
    await items.grant(game_db.bot, ala.id, items.REVIVE_SCROLL)
    message = await window(game_db, ala)
    click = await game_db.click(message, ala, key("revive", ala))
    assert click.public == [itembuttons.MSG_NOBODY_DEAD.format(player_id=ala.id)]
    assert await stored(game_db.bot.db, ala.id, items.REVIVE_SCROLL) == 1


async def test_the_revive_button_offers_the_fallen_and_revives_the_chosen_one(game_db):
    bot = game_db.bot
    ala, ola, ewa = game_db.add_member("Ala"), game_db.add_member("Ola"), game_db.add_member("Ewa")
    game_db.add_member("Zenek")                                              # alive: not offered
    await items.grant(bot, ala.id, items.REVIVE_SCROLL)
    dead(game_db, ola)
    dead(game_db, ewa)
    message = await window(game_db, ala)
    clicking = asyncio.ensure_future(game_db.click(message, ala, key("revive", ala)))
    menu = await game_db.wait_for_buttons(f"{ui.FLOW_PREFIX}pick")
    assert menu.content == itembuttons.MSG_REVIVE_PICK.format(player_id=ala.id)
    select = next(item for item in menu.view.children if isinstance(item, discord.ui.Select))
    assert [option.label for option in select.options] == ["Ewa", "Ola"]     # by name
    # Only the clicker chooses.
    other = await game_db.click(menu, ewa, f"{ui.FLOW_PREFIX}pick", values=[str(ola.id)])
    assert other.answers == [ui.MSG_NOT_YOURS_NAMED.format(player_id=ala.id)]
    await game_db.click(menu, ala, f"{ui.FLOW_PREFIX}pick", values=[str(ola.id)])
    await asyncio.wait_for(clicking, 3)
    assert not is_dead(game_db, ola) and is_dead(game_db, ewa)
    assert await stored(bot.db, ala.id, items.REVIVE_SCROLL) == 0
    assert game_db.channel.messages[-1].content.startswith(f"🕊️ <@{ala.id}> odczytuje nad <@{ola.id}>")
    assert menu not in game_db.channel.messages                               # the menu is taken away
    # The scroll is gone now: the next click gets the command's own refusal (no menu).
    dead(game_db, ola)
    await asyncio.wait_for(game_db.click(message, ala, key("revive", ala)), 3)
    assert game_db.channel.messages[-1].content == items.MSG_NO_REVIVE_SCROLL.format(reviver=ala.id)
    assert is_dead(game_db, ewa) and is_dead(game_db, ola)


async def test_a_revive_menu_answered_after_the_scroll_went_gets_the_commands_refusal(game_db):
    """The scroll went while the menu was open (e.g. typed !wskrzes): items.revive's own refusal, nobody revived."""
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await items.grant(bot, ala.id, items.REVIVE_SCROLL)
    dead(game_db, ola)
    message = await window(game_db, ala)
    clicking = asyncio.ensure_future(game_db.click(message, ala, key("revive", ala)))
    menu = await game_db.wait_for_buttons(f"{ui.FLOW_PREFIX}pick")
    await items.take(bot, ala.id, items.REVIVE_SCROLL)
    await game_db.click(menu, ala, f"{ui.FLOW_PREFIX}pick", values=[str(ola.id)])
    await asyncio.wait_for(clicking, 3)
    assert game_db.channel.messages[-1].content == items.MSG_NO_REVIVE_SCROLL.format(reviver=ala.id)
    assert is_dead(game_db, ola)


async def test_the_revive_choice_waits_for_a_free_channel(game_db):
    """The menu was answered while an event took the channel: the busy notice, nobody revived."""
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await items.grant(bot, ala.id, items.REVIVE_SCROLL)
    dead(game_db, ola)
    message = await window(game_db, ala)
    clicking = asyncio.ensure_future(game_db.click(message, ala, key("revive", ala)))
    menu = await game_db.wait_for_buttons(f"{ui.FLOW_PREFIX}pick")
    with bot.state.hold_busy("test"):
        chosen = await game_db.click(menu, ala, f"{ui.FLOW_PREFIX}pick", values=[str(ola.id)])
        await asyncio.wait_for(clicking, 3)
    assert ui.MSG_BUSY in chosen.said and is_dead(game_db, ola)
    assert await stored(bot.db, ala.id, items.REVIVE_SCROLL) == 1


async def test_the_panels_items_button_shows_the_buttons_too(game_db):
    from test_ui_hub import panel_on

    await game_db.bot.load_extension("altermmo.cogs.hub")
    ala = game_db.add_member("Ala")
    await items.grant(game_db.bot, ala.id, items.DOVA_CARD)
    panel = await panel_on(game_db)
    await game_db.click(panel, ala, "Przedmioty")
    (button,) = game_db.channel.messages[-1].view.children
    assert button.custom_id == key("card", ala) and button.item.label == "Karta Dovy"


async def test_the_reroll_button_is_the_pet_panels_flow_with_its_refusal(game_db):
    """Zwoje odrodzenia used up since the window was shown: ``!odrodzenie``'s own answer, nothing changed."""
    from test_pets import add_pet, owner_row

    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await add_pet(bot.db, 7, pet_lvl=1, pet_skills=3)
    await add_owner(bot.db, ala.id, 7, reroll_scroll=1)
    message = await window(game_db, ala)
    assert [button.item.label for button in message.view.children] == ["Odrodzenie", "Mocne odrodzenie"]
    await bot.db.execute("UPDATE PETOWNER SET REROLL_SCROLL = 0 WHERE PLAYER_ID = $1", ala.id)
    click = await game_db.click(message, ala, key("reroll", ala))
    assert click.response.deferred
    assert game_db.channel.messages[-1].content.startswith(f"Nie masz wystarczająco zwojów odrodzenia <@{ala.id}>")
    assert (await owner_row(bot.db, ala.id))["reroll_scroll"] == 0


async def test_the_key_waits_for_the_end_of_a_typed_fight(game_db, monkeypatch):
    """As ``!klucz`` (``guards.not_during_fight``): during a typed fight the tower is not even asked."""
    ala = game_db.add_member("Ala")
    await items.grant(game_db.bot, ala.id, items.TOWER_KEY)
    seen = []

    async def tower_clicked(interaction, *, use_key=False):
        seen.append(use_key)
        return True

    monkeypatch.setattr(hub, "tower_clicked", tower_clicked)
    message = await window(game_db, ala)
    before = len(game_db.channel.messages)
    with challenge.round_running(game_db.channel):
        click = await game_db.click(message, ala, key("key", ala))
    assert click.replies == [] and seen == [] and len(game_db.channel.messages) == before


async def test_the_revive_button_without_a_scroll_says_so_without_a_menu(game_db):
    """The scroll used up since the window was shown: the command's own refusal at once, no menu to pick from."""
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await items.grant(bot, ala.id, items.REVIVE_SCROLL)
    dead(game_db, ola)
    message = await window(game_db, ala)
    await items.take(bot, ala.id, items.REVIVE_SCROLL)
    click = await asyncio.wait_for(game_db.click(message, ala, key("revive", ala)), 3)
    assert click.public == [items.MSG_NO_REVIVE_SCROLL.format(reviver=ala.id)]
    assert not any(message.view is not None and any(getattr(item, "custom_id", None) == f"{ui.FLOW_PREFIX}pick"
                                                    for item in message.view.children)
                   for message in game_db.channel.messages)
    assert is_dead(game_db, ola)


@pytest.mark.parametrize("action", ["summon", "die", "card", "ash", "combine", "particle", "branch"])
async def test_an_item_gone_is_answered_exactly_as_the_typed_command(game_db, action):
    """The real flows: the window showed the item, it is gone now - the click posts what the command posts."""
    from altermmo.core.scene import Scene

    bot = game_db.bot
    ala = game_db.add_member("Ala")
    await give_everything(bot, ala)
    message = await window(game_db, ala)
    await bot.db.execute(f"DELETE FROM {items.TABLE} WHERE PLAYER_ID = $1", ala.id)
    await bot.db.execute("UPDATE PETOWNER SET SUMMON_SCROLLS = 0 WHERE PLAYER_ID = $1", ala.id)
    before = len(game_db.channel.messages)
    click = await asyncio.wait_for(game_db.click(message, ala, key(action, ala)), 5)
    clicked = [(m.content, [e.description for e in m.embeds]) for m in game_db.channel.messages[before:]]
    assert click.response.deferred and clicked                               # answered on the channel
    flow = itembuttons.BY_KEY[action]
    typed = {"summon": missions.use_summon_scroll, "die": dova.throw_die, "card": dova.shuffle_card,
             "ash": ash.use_ash, "combine": godshards.combine, "particle": deity.use_particle,
             "branch": branch.use_branch}[action]
    assert flow.key == action
    before = len(game_db.channel.messages)
    await asyncio.wait_for(typed(Scene(bot=bot, channel=game_db.channel, author=ala)), 5)
    assert [(m.content, [e.description for e in m.embeds]) for m in game_db.channel.messages[before:]] == clicked
