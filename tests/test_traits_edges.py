"""Charakter towarzysza - the traits at the edges of a fight (features/traits/edges.py, owner 2026-12-04).

Miksturoholik (drinks a potion or the wine by itself before a fight), Pamiętliwy (the result leaves a note for
the next fight), Leń (falls asleep for a day after a fight; "wypoczęty" after it), Gaduła (one cringe line a day).
"""

from __future__ import annotations

import random

import pytest

from altermmo.features import boss, items, potions, shrineperks, traits, wine
from altermmo.features.traits import core, edges

from test_pets import add_owner  # noqa: F401 - (with_pet uses it)
from test_pets import plain_cards  # noqa: F401 - autouse: no card is composed here
from test_traits_core import PET, with_pet


class Dice(random.Random):
    """The traits' die with fixed answers: ``random()`` returns ``rolls`` in turn (then the last one)."""

    def __init__(self, *rolls: float, pick: int = 0):
        super().__init__(0)
        self.rolls, self.pick = list(rolls) or [0.0], pick

    def random(self):
        return self.rolls.pop(0) if len(self.rolls) > 1 else self.rolls[0]

    def choice(self, seq):
        return list(seq)[min(self.pick, len(seq) - 1)]


@pytest.fixture
def dice(monkeypatch):
    def rig(*rolls: float, pick: int = 0) -> Dice:
        rigged = Dice(*rolls, pick=pick)
        monkeypatch.setattr(core, "RNG", rigged)
        return rigged

    return rig


async def start(game, player, pet=None, *, kind=traits.KIND_HUNT, poured=None, consume=True):
    """One player's fight start: ``(his stats, the fight)``."""
    return await traits.fight_start_one(game.scene(player), player, dict(pet or PET), kind=kind, poured=poured,
                                        consume=consume)


def test_the_edges_are_registered():
    befores = [func for _order, func in core._before]
    afters = [func for _order, func in core._after]
    assert edges._miksturoholik in befores and edges._rested in befores
    assert edges._pamietliwy in afters and edges._len in afters and edges._gadula in afters
    assert befores.index(edges._miksturoholik) < befores.index(core._apply_notes)   # (drinks before the notes)


# -- Miksturoholik ---------------------------------------------------------------------------------------

async def test_miksturoholik_drinks_a_potion_he_holds(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik", pet_name="Bąbel")
    await items.grant(game_db.bot, ala.id, items.POTION_CRIT, 2)
    dice(0.1)                                                                 # (below 25 %)
    stats, fight = await start(game_db, ala)
    assert stats["CRIT_PERC"] == 10 and stats["SLOW_PERC"] == 20
    assert await items.count(game_db.bot, ala.id, items.POTION_CRIT) == 1     # (used up, as a drink)
    assert [kind.item for kind in fight.poured[ala.id]] == [items.POTION_CRIT]
    assert game_db.channel.contains("🍾 Miksturoholik **Bąbel** dobrał się do sakwy gracza **Ala** i sam wypił: "
                                    "**Mikstura krytyka** - działa w tej walce (+10%).")
    assert potions.waiting(game_db.bot, ala.id) == []                         # (drunk for THIS fight)


async def test_miksturoholik_drinks_the_wine_and_never_tells_what_it_does(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik", pet_name="Bąbel")
    await items.grant(game_db.bot, ala.id, items.WINE)
    dice(0.0)
    stats, _fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20 + wine.EXTRA_SLOW
    assert await items.count(game_db.bot, ala.id, items.WINE) == 0
    line = edges.MSG_DRANK_WINE.format(pet="Bąbel", who="Ala")
    assert game_db.channel.contains(line) and "%" not in line


async def test_miksturoholik_never_doubles_what_already_works(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik")
    await items.grant(game_db.bot, ala.id, items.POTION_SLOW)
    await items.grant(game_db.bot, ala.id, items.WINE)
    # His own slow potion and his own glass already work in this fight: nothing left to drink.
    game_db.bot.store.runtime_set(wine._KEY, {str(ala.id): 1.0})
    pet, _drank = wine.pour_one(game_db.bot, ala.id, dict(PET))
    assert wine.poured_now(ala.id)
    dice(0.0)
    stats, fight = await start(game_db, ala, pet, poured={ala.id: [potions.BY_ITEM[items.POTION_SLOW]]})
    assert stats["SLOW_PERC"] == 20 + wine.EXTRA_SLOW
    assert await items.count(game_db.bot, ala.id, items.POTION_SLOW) == 1
    assert await items.count(game_db.bot, ala.id, items.WINE) == 1
    assert not game_db.channel.contains("Miksturoholik")
    # The next fight's pour forgets this one's glass.
    wine.pour_one(game_db.bot, ala.id, dict(PET))
    assert not wine.poured_now(ala.id)


async def test_miksturoholik_picks_one_of_what_he_holds(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik")
    await items.grant(game_db.bot, ala.id, items.POTION_BLOCK)
    await items.grant(game_db.bot, ala.id, items.WINE)
    dice(0.0, pick=1)                                                         # (the second of [blok, wino])
    stats, _fight = await start(game_db, ala)
    assert stats["DEF_PERC"] == 0 and stats["SLOW_PERC"] == 20 + wine.EXTRA_SLOW
    assert await items.count(game_db.bot, ala.id, items.POTION_BLOCK) == 1    # (one thing a fight)


async def test_miksturoholik_misses_holds_nothing_or_is_in_a_test(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik")
    await items.grant(game_db.bot, ala.id, items.POTION_SLOW)
    dice(0.25)                                                                # (25 %: not below)
    stats, _fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20
    dice(0.0)
    stats, _fight = await start(game_db, ala, kind=traits.KIND_DEITY, consume=False)
    assert stats["SLOW_PERC"] == 20 and await items.count(game_db.bot, ala.id, items.POTION_SLOW) == 1
    await items.take(game_db.bot, ala.id, items.POTION_SLOW)
    stats, fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20 and not fight.felt


async def test_a_miksturoholik_s_potion_comes_back_with_a_given_back_attempt(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "miksturoholik")
    await items.grant(game_db.bot, ala.id, items.POTION_REPLACE)
    dice(0.0)
    with potions.tracking():
        stats, _fight = await start(game_db, ala)
        assert stats["REPLACE_PERC"] == 10
        assert potions.restore_tracked(game_db.bot) == [ala.id]
    assert [kind.item for kind in potions.waiting(game_db.bot, ala.id)] == [items.POTION_REPLACE]


async def test_miksturoholik_in_the_stable_drinks_nothing(game_db, dice):
    db = game_db.bot.db
    ala = game_db.add_member("Ala")
    await add_owner(db, ala.id, 0, pet_id_alt1=10)
    from test_pets import add_pet

    await add_pet(db, 10, pet_lvl=2, trait="miksturoholik")
    await items.grant(game_db.bot, ala.id, items.POTION_SLOW)
    dice(0.0)
    stats, _fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20 and await items.count(game_db.bot, ala.id, items.POTION_SLOW) == 1


# -- Pamiętliwy -----------------------------------------------------------------------------------------

async def test_pamietliwy_remembers_a_loss_and_a_win(game_db):
    bot, ala = game_db.bot, game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "pamietliwy", pet_name="Słoń")
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    assert fight.lines_for(ala) == ["🐘 **Słoń** zapamięta tę porażkę - w następnej walce +10% spowolnienia."]
    assert traits.notes_of(bot, ala.id)["pamietliwy"]["slow"] == 10
    # The next fight feels it - and its win overwrites the note.
    stats, fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 30
    assert game_db.channel.contains("🎭 **Ala**: +10% spowolnienia (Pamiętliwy pamięta porażkę)")
    await fight.finish(True)
    assert "spoczywa na laurach" in fight.closing_text() and "-5%" in fight.closing_text()
    assert traits.notes_of(bot, ala.id)["pamietliwy"]["slow"] == -5
    stats, fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 15
    await fight.finish(False)
    await fight.finish(True)                                                  # (once)
    assert traits.notes_of(bot, ala.id)["pamietliwy"]["slow"] == 10


async def test_pamietliwy_s_note_is_clamped_and_absent_without_the_trait(game_db):
    bot, ala, ola = game_db.bot, game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(bot.db, ala.id, 5, "pamietliwy")
    await with_pet(bot.db, ola.id, 6, "hojny")
    fight = await traits.fight_start(game_db.scene(ala), [ala, ola], {ala.id: dict(PET), ola.id: dict(PET)},
                                     kind=traits.KIND_HUNT)
    await fight.finish(True)
    assert list(traits.notes_of(bot, ala.id)) == ["pamietliwy"] and traits.notes_of(bot, ola.id) == {}
    stats, _fight = await start(game_db, ala, {**PET, "SLOW_PERC": -8})
    assert stats["SLOW_PERC"] == -10                                          # (-8 - 5: the clamp)


async def test_pamietliwy_in_a_test_fight_remembers_nothing(game_db):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "pamietliwy")
    _stats, fight = await start(game_db, ala, kind=traits.KIND_DEITY, consume=False)
    await fight.finish(False)
    assert traits.notes_of(game_db.bot, ala.id) == {} and fight.closing_text() == ""


async def test_pamietliwy_reads_its_numbers_from_the_config(game_db, pet_traits):
    pet_traits(pamietliwy={"lost_slow": 7, "won_slow": 0})
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "pamietliwy")
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    assert traits.notes_of(game_db.bot, ala.id)["pamietliwy"]["slow"] == 7
    _stats, fight = await start(game_db, ala)
    await fight.finish(True)                                                  # (0: no note, no line)
    assert traits.notes_of(game_db.bot, ala.id) == {} and fight.closing_text() == ""


# -- Leń ------------------------------------------------------------------------------------------------

async def test_len_falls_asleep_at_the_close_and_says_so(game_db, dice):
    bot, ala = game_db.bot, game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "len", level=2, pet_name="Drzemek")
    dice(0.1)                                                                 # (below 15 %)
    _stats, fight = await start(game_db, ala)
    await fight.finish(True)
    text = fight.closing_text()
    assert "💤 **Drzemek** ziewa przeciągle i zasypia - wraca do walki <t:" in text
    assert "Wyspany da +10% spowolnienia w pierwszej walce." in text
    assert not core.is_resting(bot, 5)                                        # (not before the fight's close)
    await fight.close()
    assert core.is_resting(bot, 5)
    assert await shrineperks.injured_until(bot, 5) is not None                 # (out of play like an injured pet)
    assert await traits.active_traits(bot, [ala]) == {}
    # While it sleeps: no trait, no stats of it in the next fight.
    _stats, sleeping = await start(game_db, ala)
    assert sleeping.traits == {} and sleeping.pet_ids == {}


async def test_len_mostly_stays_awake(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "len")
    dice(0.15)
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    await fight.close()
    assert fight.closing_text() == "" and not core.is_resting(game_db.bot, 5)


async def test_a_rested_len_gives_slow_in_the_first_fight_after(game_db):
    bot, ala = game_db.bot, game_db.add_member("Ala")
    await with_pet(bot.db, ala.id, 5, "len", pet_name="Drzemek")
    bot.store.runtime_set(core._REST_KEY, {"5": {"until": 1.0, "player": ala.id}})    # (ended)
    stats, fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 30 and fight.rest_ended == {ala.id: 5}
    assert game_db.channel.contains("💤 **Drzemek** (towarzysz gracza **Ala**) wstał wyspany - +10% spowolnienia w tej walce!")
    stats, _fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20                                           # (once)


async def test_len_rest_hours_from_the_config(game_db, dice, pet_traits):
    pet_traits(len={"rest_chance_percent": 100, "rest_hours": 2})
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "len")
    dice(0.99)
    _stats, fight = await start(game_db, ala)
    await fight.finish(True)
    await fight.close()
    marker = core.rest_marker(game_db.bot, 5)
    import time

    assert marker is not None and 1.9 * 3600 < marker["until"] - time.time() <= 2 * 3600


# -- Gaduła ---------------------------------------------------------------------------------------------

def test_the_chatterbox_has_plenty_of_awful_lines():
    lines = edges.GADULA_ANY + edges.GADULA_WON + edges.GADULA_LOST
    assert len(lines) >= 30 and len(set(lines)) == len(lines)
    assert all(line.strip() and "„" not in line[:1] and len(line) < 300 for line in lines)


async def test_gadula_talks_once_a_game_day(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "gadula", pet_name="Papla")
    dice(0.0, pick=0)
    _stats, fight = await start(game_db, ala)
    await fight.finish(True)
    assert fight.lines_for(ala) == [f"🗣️ **Papla** nie może się powstrzymać: *„{edges.GADULA_ANY[0]}”*"]
    _stats, again = await start(game_db, ala)
    await again.finish(False)
    assert again.closing_text() == ""


async def test_gadula_s_lost_lines_follow_a_loss(game_db, dice):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "gadula", pet_name="Papla")
    dice(0.0, pick=10_000)                                                    # (the last of the pool)
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    assert edges.GADULA_LOST[-1] in fight.closing_text()


async def test_gadula_per_day_from_the_config(game_db, pet_traits):
    pet_traits(gadula={"per_day": 0})
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "gadula")
    _stats, fight = await start(game_db, ala)
    await fight.finish(True)
    assert fight.closing_text() == ""


# -- in a real fight: the lines are INSIDE the closing message --------------------------------------------

async def test_a_lost_boss_fight_carries_the_lines_in_its_loss_message(game_db, dice, monkeypatch):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "pamietliwy", level=2, pet_name="Słoń")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 5)
    game_db.auto_answer(ala, wrong_on_round=2)
    assert not (await boss.single_fight(game_db.scene(ala), ala, 1, False, None)).won
    last = game_db.channel.messages[-1].content
    assert last.startswith("Pomyliłeś się!") and last.endswith(
        "🐘 **Słoń** zapamięta tę porażkę - w następnej walce +10% spowolnienia.")


async def test_a_won_boss_fight_carries_the_lines_in_its_drop_and_the_len_sleeps(game_db, dice, monkeypatch):
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "len", level=2, pet_name="Drzemek")
    monkeypatch.setattr(boss, "random_boss_hp", lambda rarity: 3)
    dice(0.0)
    game_db.auto_answer(ala)
    assert (await boss.single_fight(game_db.scene(ala), ala, 1, False, None)).won
    drop = [message for message in game_db.channel.messages if message.embeds
            and "Boss Drop" in str(message.embeds[0].title or "")][-1]
    assert "💤 **Drzemek** ziewa przeciągle i zasypia" in drop.embeds[0].description
    assert core.is_resting(game_db.bot, 5)


# -- review fixes (2026-12-04) -------------------------------------------------------------------------

async def test_pamietliwy_s_note_is_bound_to_its_pet(game_db):
    """The owner's rule "the trait works only for the companion at the player's side": the note waits for Słoń."""
    bot, db, ala = game_db.bot, game_db.bot.db, game_db.add_member("Ala")
    await with_pet(db, ala.id, 5, "pamietliwy", pet_name="Słoń")
    from test_pets import add_pet

    await add_pet(db, 6, pet_lvl=2, trait="")
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    assert core.note_pet(traits.notes_of(bot, ala.id)["pamietliwy"]) == 5
    await db.execute("UPDATE PETOWNER SET PET_ID = 6, PET_ID_ALT1 = 5 WHERE PLAYER_ID = $1", ala.id)
    stats, fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 20 and fight.notes == {}                     # (another pet: it waits)
    await fight.finish(True)                                                  # (that pet is no Pamiętliwy)
    assert traits.notes_of(bot, ala.id)["pamietliwy"]["slow"] == 10
    await db.execute("UPDATE PETOWNER SET PET_ID = 5, PET_ID_ALT1 = 6 WHERE PLAYER_ID = $1", ala.id)
    stats, _fight = await start(game_db, ala)
    assert stats["SLOW_PERC"] == 30


async def test_a_pet_s_name_in_an_after_fight_line_is_cut_and_escaped(game_db, dice):
    """Review R11: the loss message allows the mentions of the players it names - a name must not ping."""
    ala = game_db.add_member("Ala")
    await with_pet(game_db.bot.db, ala.id, 5, "gadula", pet_name="@everyone **" + "x" * 100)
    dice(0.0, pick=0)
    _stats, fight = await start(game_db, ala)
    await fight.finish(False)
    import discord

    (line,) = fight.lines_for(ala)
    name = edges._escaped("@everyone **" + "x" * 100)
    assert "@everyone" not in line and "@\u200beveryone" in line and name in line
    assert name == discord.utils.escape_mentions(discord.utils.escape_markdown("@everyone **" + "x" * 48))
    assert edges._escaped("") == edges.PET_FALLBACK and edges._escaped("<@&123456789012345678>") == "<@\u200b&123456789012345678>"


async def test_a_len_injured_in_the_same_lost_fight_stays_injured(game_db, dice):
    """Review R15: a Leń falling asleep in the fight that injured it took the injury over ("Śpi", a free +10)."""
    bot = game_db.bot
    ala, ola = game_db.add_member("Ala"), game_db.add_member("Ola")
    await with_pet(bot.db, ala.id, 5, "len", level=2, pet_name="Drzemek")
    await with_pet(bot.db, ola.id, 6, "len", level=2, pet_name="Śpioch")
    dice(0.0)
    # The shrine's perk injures it before the closing message (shrineperks.after_loss): no line, no sleep.
    _stats, fight = await start(game_db, ala)
    assert await shrineperks.injure(bot, ala.id) is not None
    await fight.finish(False)
    assert "zasypia" not in fight.closing_text()
    await fight.close()
    assert core.rest_marker(bot, 5) is None
    # Injured between the line and the close: start_rest refuses it inside its transaction.
    _stats, fight = await start(game_db, ola)
    await fight.finish(False)
    assert "Śpioch** ziewa przeciągle" in fight.closing_text()
    _name, until = await shrineperks.injure(bot, ola.id)
    await fight.close()
    assert core.rest_marker(bot, 6) is None and traits.shown_injury(bot, 6, until) == ""
    assert await traits.start_rest(bot, ola, 6, 24) is None
