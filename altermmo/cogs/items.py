"""The player items ("Przedmioty"): ``!przedmioty`` and the owner's ``!DajPrzedmiot``.

The items themselves live in :mod:`altermmo.features.items`.  ``!przedmioty``
(skróty ``!eq``, ``!ekw``, ``!plecak``, ``!ekwipunek``) shows what the player
carries - like the hub's "🎒 Przedmioty" button: a display command (any
channel of the server, the busy policy of the display commands), silent while
a typed fight is on the channel (``guards.not_during_fight``), also for a
player without a pet.

``!wskrzes @gracz`` (skróty ``!wskrzesz``, ``!wskrzeszenie``; owner,
2026-11-26) reads a Zwój wskrzeszenia over a fallen hunter: the dead-hunter
role goes (``items.revive``).  A gameplay command (the boss channel only).

``!kosc`` (skróty ``!kość``, ``!kostka``) and ``!karta`` (skrót ``!karty``;
owner, 2026-11-26): Dova's prizes - a new rarity, or new modifiers, for the
boss that is coming or the one on the channel (``features/dova.py``).
Gameplay commands as ``!wskrzes``.

``!proch`` (owner, 2026-11-30): the Proch poświęcenia - the Żniwiarz's prize -
gives the boss on the channel, or the next boss and the monsters until then,
five more perks (``features/ash.py``).  The gate of ``!karta``; not in
``!pomoc`` (only its holder learns about it, in ``!przedmioty``), like
``!galazka`` and ``!wino``.

``!zloz`` (skróty ``!złóż``, ``!polacz``, ``!połącz``; owner, 2026-12-01): the
three Fragmenty Boga - one from the legendary boss, one from the mythic boss,
one from the Żniwiarz - become a Cząstka Boga after a short minigame
(``features/godshards.py``).  The gate of ``!proch``; not in ``!pomoc`` either.

``!czastka`` (skrót ``!cząstka``; owner, 2026-12-01): the Cząstka Boga calls
one of the deities to the boss channel - the first is the Kronikarz
Wszechświata (``features/deity.py``).  The gate of ``!proch``; not in
``!pomoc``.  For the owner: ``!TestBoga [id]`` plays the deity's fight on a
private channel, without any side effect.

For the owner's support (not in the help): ``!DajPrzedmiot @gracz <klucz|nazwa>
[n]`` gives ``n`` items (1 when left out); a negative ``n`` takes them back,
never below 0.  Every use is logged and told to the owner's log channel.
"""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from ..core import guards, io
from ..core.scene import Scene
from ..features import ash, branch, deity, dova, godshards, items, potions, restkit, wine

log = logging.getLogger(__name__)

MSG_GIVEN = "Gracz <@{player_id}> ma teraz {emoji} **{label}**: {count}."
MSG_UNKNOWN = ("Nie znam przedmiotu **{given}**. Podaj klucz albo nazwę: {known}, np. "
               "**!DajPrzedmiot @gracz klucz do wieży 2** (minus zabiera, np. **-1**).")
MSG_NO_STORE = ("{emoji} **{label}**: chwilowo niedostępne - w bazie danych brakuje miejsca na nie ({where}). "
                "Uruchom bota ponownie: brakujące tabele i kolumny dodaje sam przy starcie.")
#: For the owner's log channel: who changed what.
MSG_LOGGED = ("🎒 !DajPrzedmiot: {admin} - **{name}** {delta:+d} dla gracza {player} (<@{player_id}>), "
              "ma teraz: {count}.")


def parse_request(text: str) -> tuple[str, int]:
    """``"klucz do wieży 2"`` -> ``("klucz do wieży", 2)``: the item and the number (1 when left out)."""
    words = str(text or "").split()
    if words:
        try:
            return " ".join(words[:-1]), int(words[-1])
        except ValueError:
            pass
    return " ".join(words), 1


class ItemsCog(commands.Cog, name="Przedmioty"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        deity.resolve_particle_marker(self.bot)  # never raises (a crash between a Cząstka and its deity)

    @commands.command(name="przedmioty", aliases=["ekwipunek", "eq", "plecak", "ekw"],
                      brief="Show the player's items.")
    @guards.not_during_fight()
    @guards.unless_busy(read_only=True)
    async def przedmioty(self, ctx: commands.Context) -> None:
        await items.show_items(Scene.from_ctx(ctx))

    @commands.command(name="wskrzes", aliases=["wskrzesz", "wskrzeszenie"],
                      brief="Revive a fallen hunter with a Zwój wskrzeszenia.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def wskrzes(self, ctx: commands.Context, gracz: discord.Member | None = None) -> None:
        """``!wskrzes @gracz``: the dead-hunter role goes, for one Zwój wskrzeszenia (``items.revive``).

        A gameplay command: the boss channel only, silent during a typed fight,
        the busy notice while the channel is busy - one ordered check
        (``guards.in_order``).  Without a (known) player the command says how to use it.
        """
        await items.revive(Scene.from_ctx(ctx), gracz)

    @commands.command(name="kosc", aliases=["kość", "kostka"],
                      brief="Throw a Kość Dovy: a new rarity for the next boss or the boss on the channel.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def kosc(self, ctx: commands.Context) -> None:
        """``!kosc``: one Kość Dovy re-rolls the rarity of the coming boss or of the boss on the channel.

        A gameplay command with one ordered check (``guards.in_order``): the boss
        channel only, silent during a typed fight, the busy notice while the
        channel is busy.  When it works and what it does: ``features/dova.py``.
        """
        await dova.throw_die(Scene.from_ctx(ctx))

    @commands.command(name="karta", aliases=["karty"],
                      brief="Shuffle a Karta Dovy: new modifiers for the next boss or the boss on the channel.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def karta(self, ctx: commands.Context) -> None:
        """``!karta``: one Karta Dovy draws the modifiers of the coming boss (or the boss on the channel) anew.

        The same gate as ``!kosc``; ``features/dova.py`` does the rest.
        """
        await dova.shuffle_card(Scene.from_ctx(ctx))

    @commands.command(name="proch", brief="Scatter a Proch poświęcenia: five more perks for the boss.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def proch(self, ctx: commands.Context) -> None:
        """``!proch``: one Proch poświęcenia adds five perks to the boss on the channel (or the next boss).

        The same gate as ``!karta``.  Not in ``!pomoc`` on purpose (owner,
        2026-11-29: what a secret item does is told only to its holder, in
        ``!przedmioty``).  ``features/ash.py`` does the rest.
        """
        await ash.use_ash(Scene.from_ctx(ctx))

    @commands.command(name="zloz", aliases=["złóż", "zlóż", "złoż", "polacz", "połącz"],
                      brief="Join the three Fragmenty Boga into a Cząstka Boga.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def zloz(self, ctx: commands.Context) -> None:
        """``!zloz``: the three Fragmenty Boga become one Cząstka Boga - after a short minigame.

        The same gate as ``!proch``.  Not in ``!pomoc`` on purpose (owner,
        2026-11-29: what a secret item does is told only to its holder, in
        ``!przedmioty``).  ``features/godshards.py`` does the rest.
        """
        await godshards.combine(Scene.from_ctx(ctx))

    @commands.command(name="czastka", aliases=["cząstka", "czastke", "cząstkę"],
                      brief="Use a Cząstka Boga: one of the deities comes.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def czastka(self, ctx: commands.Context) -> None:
        """``!czastka``: one Cząstka Boga calls a deity to the boss channel (the Kronikarz Wszechświata).

        The same gate as ``!proch``.  Not in ``!pomoc`` on purpose (owner,
        2026-11-29: what a secret item does is told only to its holder, in
        ``!przedmioty``).  ``features/deity.py`` does the rest.
        """
        await deity.use_particle(Scene.from_ctx(ctx))

    @commands.command(name="TestBoga", brief="Test a deity's fight on a private channel (no side effects).")
    @guards.owner_or_admin()
    async def test_deity(self, ctx: commands.Context, deity_id: str = "") -> None:
        """``!TestBoga [id]``: the author fights the deity (default: the first one) on this private channel.

        Nothing is given, taken, banned or written (``deity.test_fight``).
        """
        await deity.test_fight(Scene.from_ctx(ctx), deity_id)

    @commands.command(name="galazka", aliases=["gałązka", "galązka", "gałazka"],
                      brief="Break a Martwa Gałązka: a random monster or boss comes.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight(), guards.unless_busy())
    async def galazka(self, ctx: commands.Context) -> None:
        """``!galazka``: one Martwa Gałązka calls a random monster (a hunt) or, rarely, a boss.

        Not in ``!pomoc`` on purpose (owner, 2026-11-29): only its holder learns
        about it, in ``!przedmioty``.  ``features/branch.py`` does the rest.
        """
        await branch.use_branch(Scene.from_ctx(ctx))

    @commands.command(name="wino", aliases=["wypij"], brief="Drink a 100-letnie wino: the next opponent is slower.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight())
    async def wino(self, ctx: commands.Context) -> None:
        """``!wino``: a glass of the 100-letnie wino for the drinker's next opponent (``features/wine.py``).

        Not in ``!pomoc`` on purpose (owner, 2026-11-29): only its holder learns
        about it, in ``!przedmioty``.  It works while the channel is busy too: the
        glass waits for the next fight.
        """
        await wine.drink(Scene.from_ctx(ctx))

    @commands.command(name="mikstury", aliases=["mikstura", "eliksiry", "wypijmiksture"],
                      brief="Show the player's potions, or drink one: !mikstura krytyk.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight())
    async def mikstury(self, ctx: commands.Context, *, which: str = "") -> None:
        """``!mikstury``: only the potions, with their buttons - quick access before a fight (owner, 2026-12-02).
        ``!mikstura <spowolnienie|krytyk|blok|zastąpienie>``: drinks one for the next fight (``features/potions.py``);
        like ``!wino`` it works while the channel is busy - it waits for the next fight."""
        if not which.strip():
            await potions.show_potions(Scene.from_ctx(ctx))
            return
        await potions.drink(Scene.from_ctx(ctx), which)

    @commands.command(name="odpoczynek", aliases=["odpocznij", "zestaw"], brief="Use a rest kit: hunt once more today.")
    @guards.in_order(guards.boss_channel_only(), guards.not_during_fight())
    async def odpoczynek(self, ctx: commands.Context) -> None:
        """``!odpoczynek``: a Zestaw do odpoczynku lets its holder hunt once more today (``features/restkit.py``)."""
        await restkit.use_rest_kit(Scene.from_ctx(ctx))

    @commands.command(name="DajPrzedmiot", brief="Give (or take back) a player's item (support).")
    @guards.owner_or_admin()
    async def give_item(self, ctx: commands.Context, member: discord.Member, *, what: str = "") -> None:
        name, number = parse_request(what)
        item = items.find(name)
        quiet = discord.AllowedMentions.none()
        if item is None:
            known = ", ".join(f"**{entry.key}** ({entry.name})" for entry in items.ITEMS)
            await io.send(ctx.channel, MSG_UNKNOWN.format(given=discord.utils.escape_markdown(name) or "?",
                                                          known=known), allowed_mentions=quiet)
            return
        if not await items.store_ready(self.bot, item):
            where = "kolumna SUMMON_SCROLLS tabeli PETOWNER" if item.in_petowner else f"tabela {items.TABLE}"
            await io.send(ctx.channel, MSG_NO_STORE.format(emoji=item.emoji, label=item.label, where=where),
                          allowed_mentions=quiet)
            return
        count = await items.adjust(self.bot, member, item, number)
        log.info("!DajPrzedmiot by %s (%s): %s %+d for %s (%s), now %s.", ctx.author,
                 getattr(ctx.author, "id", "?"), item.key, number, member, member.id, count)
        await io.send(ctx.channel, MSG_GIVEN.format(player_id=member.id, emoji=item.emoji, label=item.label,
                                                    count=count), allowed_mentions=quiet)
        await self.bot.log_to_owner(MSG_LOGGED.format(admin=ctx.author, name=item.name, delta=number,
                                                      player=member, player_id=member.id, count=count))


async def setup(bot) -> None:
    await bot.add_cog(ItemsCog(bot))
