"""The players' own words on the boss channel, kept for the owner's feedback (owner, 2026-11-30).

Every message on the boss channel that is not from a bot and not a command is
appended to ``logs/feedback/feedback-YYYY-MM.txt`` - one line per message:

    2026-11-30 21:30:05 | Nick (123456789012345678) | the text ⏎ second line | załączniki: <url> | odpowiedź na: <id>

* the answers of a typed fight are not kept: a one-word message written while a
  typed fight is on (:func:`altermmo.core.challenge.fight_on`) is most likely
  the word of a round.  Longer messages written during a fight are kept, with
  the mark ``[w trakcie walki]`` (a complaint about lag is just that) - except
  in a deity's fight (``features/deity.py``): its answers are whole sentences,
  so nothing written while it is on is kept;
* nothing here can break message handling: :func:`heard` is synchronous, never
  raises, and does nothing until :func:`configure` named the directory (the
  tests never write a file unless they ask for it).

The owner reads them with ``!log`` on a private channel (:func:`show`): a menu of
the latest days, ``!log 3`` for the last three days or ``!log 30.11`` for one day.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import discord

from ..core import challenge, ui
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
    from . import deity  # (lazily: the deity's fight imports half of the game)

    if deity.answering(channel):
        return False  # the sentences of a deity's rounds are answers, not feedback
    if challenge.answers_heard(channel) and len(text.split()) <= 1 and not attachments:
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
    if challenge.answers_heard(message.channel):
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


# -- !log: the owner reads it on a private channel --------------------------------------------

#: Days of ``!log <n>`` at most / days offered by the menu of ``!log`` (Discord allows 25 options).
MAX_DAYS = 60
MENU_DAYS = 25
#: How far back the menu looks for days with messages.
MENU_LOOKBACK_DAYS = 366
#: How long the menu waits for the choice (seconds).
MENU_TIMEOUT = 120.0
#: Longer than this (characters) and the log goes as a text file instead of messages.
MAX_INLINE = 5600
#: One Discord message at most (characters, with a margin).
CHUNK = 1900

WEEKDAYS = ("poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela")
MSG_NOT_PRIVATE = "Komenda **!log** działa tylko na prywatnym kanale (np. na kanale z logami bota)."
MSG_USAGE = ("Użycie: **!log** (wybór dnia z listy), **!log 3** (ostatnie 3 dni) albo **!log 30.11** "
             "(jeden dzień).")
MSG_NOTHING = "Brak zapisanych wiadomości graczy z kanału gry {when}."
MSG_NOTHING_AT_ALL = "Nie ma jeszcze żadnych zapisanych wiadomości graczy z kanału gry."
MSG_PICK = "Z którego dnia pokazać wiadomości graczy z kanału gry?"
MSG_PICK_PLACEHOLDER = "Wybierz dzień..."
MSG_HEADER = "📝 **Wiadomości graczy z kanału gry - {when}** ({count})"
MSG_FILE = "📝 **Wiadomości graczy z kanału gry - {when}** ({count}) - w pliku, bo jest ich dużo."
MSG_TIMED_OUT = "Nie wybrano dnia - spróbuj ponownie: **!log**."


def is_private(bot: Any, channel: Any) -> bool:
    """True on the bot's log channel and on any channel that @everyone cannot see."""
    if getattr(channel, "id", None) == bot.ids.log_channel:
        return True
    guild = getattr(channel, "guild", None)
    everyone = getattr(guild, "default_role", None)
    if guild is None or everyone is None:
        return False
    try:
        return not channel.permissions_for(everyone).view_channel
    except Exception:  # noqa: BLE001 - a channel type without permissions: not private
        return False


def _files() -> list[Path]:
    if _directory is None or not _directory.is_dir():
        return []
    return sorted(_directory.glob("feedback-*.txt"))


def read_days(first: date | None = None, last: date | None = None) -> dict[date, list[str]]:
    """The kept lines by day (oldest first), only the days from ``first`` to ``last`` when given."""
    days: dict[date, list[str]] = {}
    for path in _files():
        try:
            month = datetime.strptime(path.stem, "feedback-%Y-%m").date()
        except ValueError:
            continue
        if first is not None and (month.year, month.month) < (first.year, first.month):
            continue
        if last is not None and (month.year, month.month) > (last.year, last.month):
            continue
        for row in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                day = date.fromisoformat(row[:10])
            except ValueError:
                continue
            if (first is None or day >= first) and (last is None or day <= last):
                days.setdefault(day, []).append(row)
    return dict(sorted(days.items()))


def day_name(day: date) -> str:
    return f"{day:%d.%m.%Y} ({WEEKDAYS[day.weekday()]})"


def _span(first: date, last: date) -> str:
    return day_name(first) if first == last else f"{first:%d.%m} - {last:%d.%m.%Y}"


def count_text(number: int) -> str:
    return "1 wiadomość" if number == 1 else f"{number} wiadomości"


def pretty(row: str) -> str:
    """``2026-11-30 23:04:02 | Nick (id) | text | ...`` -> ```23:04` **Nick**: text | ...``."""
    parts = row.split(SEPARATOR, 2)
    if len(parts) < 3 or len(parts[0]) < 16:
        return row
    name = parts[1].rsplit(" (", 1)[0]
    return f"`{parts[0][11:16]}` **{name}**: {parts[2]}"


def render(days: dict[date, list[str]]) -> str:
    """The days as text: a heading per day, then its lines."""
    blocks = []
    for day, rows in days.items():
        blocks.append("\n".join([f"__{day_name(day)}__", *(pretty(row) for row in rows)]))
    return "\n\n".join(blocks)


def chunks(text: str, size: int = CHUNK) -> list[str]:
    """``text`` cut into messages of at most ``size`` characters, at line ends where possible."""
    out: list[str] = []
    current = ""
    for row in text.split("\n"):
        while len(row) > size:
            if current:
                out.append(current)
                current = ""
            out.append(row[:size])
            row = row[size:]
        candidate = f"{current}\n{row}" if current else row
        if len(candidate) > size:
            out.append(current)
            current = row
        else:
            current = candidate
    out.append(current)
    return [part for part in out if part.strip()]


def parse_day(text: str, today: date) -> date | None:
    """``30.11``, ``30.11.2026`` or ``2026-11-30``; a day without a year is the latest one not after today."""
    text = text.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        pass
    try:
        day, month = (int(part) for part in text.split("."))
    except ValueError:
        return None
    for year in (today.year, today.year - 1):
        try:
            parsed = date(year, month, day)
        except ValueError:
            continue
        if parsed <= today:
            return parsed
    return None


async def _post(scene: Any, days: dict[date, list[str]], when: str) -> None:
    count = count_text(sum(len(rows) for rows in days.values()))
    text = render(days)
    quiet = discord.AllowedMentions.none()
    if len(text) > MAX_INLINE:
        path = _directory / f"wybrane-{datetime.now():%Y%m%d-%H%M%S}.txt"
        path.write_text("\n".join(row for rows in days.values() for row in rows) + "\n", encoding="utf-8")
        try:
            await scene.send(MSG_FILE.format(when=when, count=count), file_path=path, allowed_mentions=quiet)
        finally:
            path.unlink(missing_ok=True)
        return
    await scene.send(MSG_HEADER.format(when=when, count=count), allowed_mentions=quiet)
    for part in chunks(text):
        await scene.send(part, allowed_mentions=quiet)


async def show(scene: Any, argument: str | None) -> None:
    """``!log`` / ``!log <days>`` / ``!log <day>`` (see :data:`MSG_USAGE`)."""
    if not is_private(scene.bot, scene.channel):
        if not challenge.fight_on(scene.channel):  # (owner's rule: nothing may make a fight stutter)
            await scene.send(MSG_NOT_PRIVATE)
        return
    today = datetime.now().date()
    argument = (argument or "").strip()
    if argument.isdigit():
        number = max(1, min(MAX_DAYS, int(argument)))
        first = today - timedelta(days=number - 1)
        when = "dziś" if number == 1 else f"ostatnie {number} dni"
        days = read_days(first, today)
        if not days:
            await scene.send(MSG_NOTHING.format(when=f"({when})"))
            return
        await _post(scene, days, f"{when}, {_span(first, today)}")
        return
    if argument:
        day = parse_day(argument, today)
        if day is None:
            await scene.send(MSG_USAGE)
            return
        days = read_days(day, day)
        if not days:
            await scene.send(MSG_NOTHING.format(when=f"z dnia {day_name(day)}"))
            return
        await _post(scene, days, day_name(day))
        return

    # No argument: a menu of the latest days with messages.
    known = read_days(today - timedelta(days=MENU_LOOKBACK_DAYS))
    if not known:
        await scene.send(MSG_NOTHING_AT_ALL)
        return
    latest = list(reversed(list(known.items())))[:MENU_DAYS]
    options = [ui.Option(day.isoformat(), day_name(day), count_text(len(rows))) for day, rows in latest]
    chosen = await ui.pick(scene.channel, scene.author, MSG_PICK, options=options, timeout=MENU_TIMEOUT,
                           placeholder=MSG_PICK_PLACEHOLDER)
    if not chosen:
        if chosen.timed_out:
            await scene.send(MSG_TIMED_OUT)
        return
    day = date.fromisoformat(chosen.value)
    await _post(scene, {day: known[day]}, day_name(day))
