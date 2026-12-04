"""The message of a lost typed fight: posted the moment the fight is lost, completed afterwards.

Owner, 2026-12-04: "very often someone sends a command, the right command, and
only then the message 'nie zdążyłeś' appears ... send that message with the
highest priority, and only then do everything else."  Until then a lost hunt,
boss fight, tower floor or deity fight first settled its bookkeeping (the dust,
the shared day of the bond, the companions' traits, the shrine's loss perks,
the bans) and only then posted the loss - with the traits' lines and the
"Wróć do Panelu gry" link under it - about a second after the verdict.

Now every such fight calls :func:`announce` right after its verdict
(``fightlog.lost`` / ``challenge.fight_over``): the plain loss text goes out
at once.  Then the bookkeeping runs, and :meth:`LossMessage.close` EDITS that
same message to carry what it always carried: the shrine's and the traits'
closing lines (``traits.core.fit``: within Discord's 2000 characters, whole
lines) and the closing view (``boss._closing``).

The old order's guarantees stay:

* nothing of the bot's comes after "Wróć do Panelu gry": when the bookkeeping
  posted a notice after the loss message (an Obol's, a player-monster's
  scrolls - seen through ``io.last_sent_id``), the link goes under a short
  message of its own after them (:data:`MSG_CLOSING`) instead of under the
  loss message;
* a bond's stage embed still carries the link instead (``boss._closing``
  gives no view then, ``bond.after_fight`` posts it later);
* the link is never lost: an edit that fails is logged and what it should have
  added is posted (the lines, the link); a loss message that could not be posted
  at all is posted whole at :meth:`~LossMessage.close` (the old single message).

Nothing here raises: a lost fight stays lost whatever Discord answers.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from ..core import io

if TYPE_CHECKING:
    from ..core.scene import Scene

log = logging.getLogger(__name__)

#: The text of the message that carries "Wróć do Panelu gry" when a notice came after the loss message.
MSG_CLOSING = "Koniec walki."


def _fit(text: str) -> str:
    from .traits import core  # (lazily: traits builds on pets, pets on the fights)

    return core.fit(text)


class LossMessage:
    """The loss message of one fight (:func:`announce`); :meth:`close` completes it."""

    def __init__(self, scene: "Scene", text: str, *, mentions: Any = None,
                 what: str = "Could not announce the lost fight.", logger: logging.Logger | None = None) -> None:
        self.scene = scene
        self.text = str(text)
        self.mentions = mentions
        #: The log line when a message of it cannot be sent - written to ``logger`` (the fight's module).
        self.what = what
        self.log = logger or log
        #: The message on Discord (None: it could not be posted).
        self.message: Any = None
        #: The text it shows now.
        self.shown = ""
        self.closed = False

    def _kwargs(self, view: Any = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if self.mentions is not None:
            kwargs["allowed_mentions"] = self.mentions
        if view is not None:
            kwargs["view"] = view
        return kwargs

    async def _send(self, text: str, view: Any = None) -> Any:
        """Post ``text`` (with ``view``) on the fight's channel; None when it cannot be sent (logged)."""
        try:
            return await self.scene.send(_fit(text), **self._kwargs(view))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the fight stays lost
            self.log.exception("%s", self.what)
            return None

    async def post(self, view: Any = None) -> "LossMessage":
        """Post the plain loss text now (``view``: the whole closing at once - nothing to add later)."""
        self.message = await self._send(self.text, view)
        if self.message is not None:
            self.shown = _fit(self.text)
            self.closed = view is not None
        return self

    async def close(self, extra: str = "", *, view: Any = None) -> None:
        """The bookkeeping is done: ``extra`` lines appended to the loss message, ``view`` under it.  Never raises.

        ``extra``: ``"\\n" + lines`` (``traits.TraitFight.closing_text``, the
        shrine's loss perks) or ''; ``view``: the closing view (``boss._closing``;
        None: no link - e.g. a bond's stage embed will carry it).  Once only.
        """
        if self.closed:
            return
        self.closed = True
        extra = str(extra or "")
        try:
            full = _fit(self.text + extra)
            if self.message is None:  # (the first post failed: the whole message now, as it always was)
                self.message = await self._send(self.text + extra, view)
                return
            newest = io.last_sent_id(self.scene.channel)
            later = newest is not None and newest > int(self.message.id)  # (a notice of the bookkeeping came after)
            changes: dict[str, Any] = {}
            if full != self.shown:
                changes["content"] = full
            if view is not None and not later:
                changes["view"] = view
            edited = True
            if changes:
                try:
                    await self.message.edit(**changes, **({"allowed_mentions": self.mentions}
                                                          if self.mentions is not None else {}))
                    if "content" in changes:
                        self.shown = full
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - what the edit should have added is posted instead
                    self.log.warning("Could not complete the loss message by an edit (%s); posting what is missing.",
                                sorted(changes), exc_info=True)
                    edited = False
            lines = "" if edited or "content" not in changes else extra.lstrip("\n")
            link = view if view is not None and (later or not edited) else None
            if lines or link is not None:
                await self._send(lines or MSG_CLOSING, link)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never in the way of the rest of the fight's end
            self.log.exception("Could not complete the loss message.")


async def announce(scene: "Scene", text: str, *, mentions: Any = None, view: Any = None,
                   what: str = "Could not announce the lost fight.",
                   logger: logging.Logger | None = None) -> LossMessage:
    """Post the loss text of a fight NOW (owner, 2026-12-04) - complete it later with :meth:`LossMessage.close`.

    ``view``: the closing view right away - the message is then complete.  ``what`` / ``logger``: the line
    logged (with the error) when a message cannot be sent, and where.  Never raises.
    """
    return await LossMessage(scene, text, mentions=mentions, what=what, logger=logger).post(view)
