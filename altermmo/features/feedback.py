"""The players' own words on the boss channel, kept for the owner's feedback (owner, 2026-11-30).

Every message on the boss channel that is not from a bot and not a command is
appended to ``logs/feedback/feedback-YYYY-MM.txt`` - one line per message:

    2026-11-30 21:30:05 | Nick (123456789012345678) | the text ⏎ second line | załączniki: <url> | odpowiedź na: <id>

* the answers of a typed fight are not kept: a one-word message written while a
  typed fight is on (:func:`altermmo.core.challenge.fight_on`) is most likely
  the word of a round.  Longer messages written during a fight are kept, with
  the mark ``[w trakcie walki]`` (a complaint about lag is just that);
* nothing here can break message handling: :func:`heard` is synchronous, never
  raises, and does nothing until :func:`configure` named the directory (the
  tests never write a file unless they ask for it).
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core import challenge
from ..settings import is_command_text

log = logging.getLogger(__name__)

#: Where the files go (``logs/feedback``); None: nothing is written.
_directory: Path | None = None

#: Marks of a line.
MARK_FIGHT = "[w trakcie walki]"
ATTACHMENTS = "załączniki: "
REPLY_TO = "odpowiedź na: "
#: A new line of a message, kept on one line of the file.
NEW_LINE = " ⏎ "
SEPARATOR = " | "


def configure(directory: Path | None) -> None:
    """Write the feedback into ``directory`` (created on the first message); None switches it off."""
    global _directory
    _directory = Path(directory) if directory is not None else None


def file_for(moment: datetime) -> Path | None:
    """The file of the month of ``moment`` (local time); None when switched off."""
    if _directory is None:
        return None
    return _directory / f"feedback-{moment:%Y-%m}.txt"


def wanted(bot: Any, message: Any) -> bool:
    """True when ``message`` is a player's own words on the boss channel (see the module docstring)."""
    author = getattr(message, "author", None)
    if author is None or getattr(author, "bot", False) or getattr(message, "guild", None) is None:
        return False
    channel = getattr(message, "channel", None)
    if getattr(channel, "id", None) != bot.ids.boss_channel:
        return False
    text = str(getattr(message, "content", "") or "").strip()
    attachments = list(getattr(message, "attachments", None) or [])
    if not text and not attachments:
        return False  # (a sticker, a system message)
    if is_command_text(text):
        return False
    if challenge.fight_on(channel) and len(text.split()) <= 1 and not attachments:
        return False  # most likely the word of a round
    return True


def line(message: Any) -> str:
    """The line of the file for ``message`` (no new-line character at its end)."""
    created = getattr(message, "created_at", None)
    moment = created.astimezone() if isinstance(created, datetime) else datetime.now()
    author = message.author
    name = str(getattr(author, "display_name", None) or getattr(author, "name", None) or "?")
    text = str(message.content or "").strip().replace("\r\n", "\n").replace("\r", "\n").replace("\n", NEW_LINE)
    parts = [f"{moment:%Y-%m-%d %H:%M:%S}", f"{name} ({author.id})", text]
    urls = [str(getattr(attachment, "url", "") or getattr(attachment, "filename", "") or "?")
            for attachment in (getattr(message, "attachments", None) or [])]
    if urls:
        parts.append(ATTACHMENTS + " ".join(urls))
    reference = getattr(message, "reference", None)
    replied = getattr(reference, "message_id", None) if reference is not None else None
    if replied:
        parts.append(f"{REPLY_TO}{replied}")
    if challenge.fight_on(message.channel):
        parts.append(MARK_FIGHT)
    return SEPARATOR.join(parts)


def heard(bot: Any, message: Any) -> bool:
    """Keep ``message`` when it is wanted; True when a line was written.  Never raises."""
    try:
        if _directory is None or not wanted(bot, message):
            return False
        text = line(message)
        path = file_for(datetime.now())
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(text + "\n")
        return True
    except Exception:  # noqa: BLE001 - feedback must never break message handling
        log.exception("Could not keep a message for the feedback.")
        return False
