"""The "Echa rozmów" event (``features/echoes.py``): what Discord tells it, and ``!SpawnEcho``.

* every message: :func:`echoes.heard` counts the players' chat on the boss
  channel and may set the event off (synchronous, never raises);
* every added reaction (the raw event: the hosts are old messages, usually not
  in discord.py's message cache): :func:`echoes.claim`;
* every deleted message (one, or a purge's bulk delete): :func:`echoes.deleted`
  - an emoji nobody had found is gone, the event fails;
* ``!SpawnEcho`` (administrators): the event now, ignoring the thresholds and
  the daily cap (still on a free channel, with enough eligible messages).

The bot needs the "Add Reactions" permission on the boss channel (and "Manage
Messages" only to take back its own reactions - it never removes the players').
"""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord.ext import commands

from ..core import challenge, guards, io
from ..features import echoes

log = logging.getLogger(__name__)


class EchoesCog(commands.Cog, name="Echoes"):
    def __init__(self, bot: Any) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        echoes.after_restart(self.bot)  # (an event the previous run left running is lost: a log line)

    async def cog_unload(self) -> None:
        await echoes.stop()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        echoes.heard(self.bot, message)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: Any) -> None:
        await echoes.claim(self.bot, payload)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: Any) -> None:
        echoes.deleted(self.bot, payload.channel_id, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: Any) -> None:
        echoes.deleted(self.bot, payload.channel_id, payload.message_ids)

    @commands.command(name="SpawnEcho", brief="Start the 'Echa rozmów' event now.")
    @guards.owner_or_admin()
    async def spawn_echo(self, ctx: commands.Context) -> None:
        """``!SpawnEcho``: the "Echa rozmów" on the boss channel now (for trying it out live; not in ``!pomoc``).

        The thresholds of the chat, ``enabled`` and the one-a-day cap do not
        matter; the channel must be free and the last messages must offer at
        least ``emojis_min`` hosts.  It counts as the day's event.
        """
        reason = await echoes.start(self.bot, forced=True)
        event = echoes.current()
        log.info("!SpawnEcho by %s: %s.", ctx.author, "started" if reason is None else reason)
        if challenge.fight_on(ctx.channel):
            return  # (owner's rule: nothing posts into a typed fight)
        text = (echoes.MSG_SPAWN_STARTED.format(count=event.total if event is not None else 0) if reason is None
                else echoes.MSG_SPAWN_REFUSED.format(reason=reason))
        await io.send(ctx.channel, text, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: Any) -> None:
    await bot.add_cog(EchoesCog(bot))
