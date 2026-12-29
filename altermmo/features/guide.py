"""The "Przewodnik" of the Panel gry: everything the short panel no longer says, in chapters.

Owner's request of 2026-12-02: "Chciałbym skrócić panel gry, tak żeby nowy
gracz wiedział, jak zacząć [...] A wszystkie dodatkowe rzeczy czy bonusy dla
wspierających chciałbym, żeby były po prostu pod przyciskami [...] jeden
przycisk, który ewentualnie później się rozgałęzia [...] ale nie zdradzaj dużo
więcej niż teraz to, co jest w panelu gry."

* The panel (:data:`hub.PANEL_TEXT`) only says how to start: the hunt, the
  tower, the egg of a companion in their loot, the missions, the boss and the
  typed fights - and that the rest is under **Przewodnik**.
* The panel's "Przewodnik" button posts :func:`start_embed` - the table of
  contents - with one button per chapter (:data:`CHAPTERS`) under it.  The
  chapters hold the words the panel had before, nothing more: every button
  of the panel (:data:`BUTTONS_TEXT`), the boss and the fights
  (:data:`FIGHTS_TEXT`), the supporters' benefits and links
  (:data:`hub.PANEL_SUPPORT_TEXT`).
* A chapter button EDITS the guide's own message (``ui.update``: one call that
  also answers the click): no new message on the channel, so it is never a
  post into a running fight and one player cannot fill the channel with it.
  The chapter shown is the blue button; **Spis treści** goes back.
* The buttons are permanent (fixed ``custom_id``\\ s ``altermmo:guide:...``,
  no state, one :class:`GuideView` registered at start-up), so a guide posted
  before a restart keeps working.
* Posting the guide is a display click (``hub.display_gate``: the busy policy,
  nothing during a typed fight, not for a dead hunter) with a cooldown of
  :data:`COOLDOWN` seconds per player, like "Pomoc".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord

from ..core import ui
from . import hub

if TYPE_CHECKING:  # pragma: no cover
    from ..bot import AlterBot

log = logging.getLogger(__name__)

PREFIX = ui.PREFIX + "guide:"
#: Fixed ``custom_id`` of the table of contents (it must never change: old guides use it).
CONTENTS_ID = PREFIX + "contents"

TITLE = "📜 Przewodnik po Wordianie"
COLOUR = hub.PANEL_COLOUR

#: Chapter "Przyciski panelu": one line per button of the panel, in the order of the buttons
#: (the words the panel had until 2026-12-02).
BUTTONS_TEXT = (
    "⚔️ **Polowanie** - zapoluj na zwykłe stwory (raz dziennie, modlitwa w kapliczce może to odnowić). "
    "Inni łowcy dołączą przyciskiem pod potworem.\n"
    "🏰 **Wieża** - wyrusz na eksplorację Wieży Śmierci (raz w tygodniu - **Klucz do wieży** otworzy ją "
    "ponownie). Im wyżej, tym trudniej!\n"
    "🧭 **Zlecenia** - raz dziennie wyślij towarzysza na zlecenie z tablicy: szansę powodzenia poznasz przed "
    "wysłaniem, a im trudniejsze i dłuższe zlecenie, tym lepszy łup.\n"
    "🐾 **Towarzysz**, 🐴 **Stajnia**, 💎 **Klejnoty** - podejrzyj swojego towarzysza, stajnię "
    "i klejnoty umiejętności.\n"
    "🎒 **Przedmioty** - wszystko, co nosisz w sakwie, w jednym miejscu (także zanim zdobędziesz "
    "towarzysza).\n"
    "🏆 **Rankingi** - sezonowy ranking łowców, Wieża Śmierci, najbardziej utalentowani towarzysze "
    "i ranking kolekcji albumów.\n"
    "💠 **Najrzadszy towarzysz** - najcenniejszy pupil w całym Wordianie (punkty jak za kartę w albumie) "
    "i jego właściciel.\n"
    "🏅 **Osiągnięcia** - Twoje kolekcjonerskie osiągnięcia (dla wspierających).\n"
    "📖 **Album** - kolekcja Twoich poświęconych towarzyszy (dla wspierających).\n"
    "❓ **Pomoc** - wszystkie komendy gry.\n"
    "🔔 **Powiadomienia** - kliknij, żeby dostać rolę **Łowca Potworów** i wiedzieć o bossach, "
    "wydarzeniach i nowościach w grze; kolejne kliknięcie ją zdejmuje.\n"
    "📜 **Przewodnik** - ten przewodnik."
)
#: Chapter "Boss i walki" (the panel's words until 2026-12-02, with its footer).
FIGHTS_TEXT = (
    "👹 **Boss** pojawia się na tym kanale co kilkanaście minut do kilkunastu godzin - kliknij "
    "**Zaatakuj** pod jego obrazkiem albo wpisz **!zaatakuj**.\n"
    "⌨️ **Walki** toczą się na klawiaturze: wpisz podane słowo, zanim minie czas! "
    "<:AlterAtak:1587134807391871087>\n\n"
    f"📌 {hub.PANEL_FOOTER}\n\n"
    "⌨️ Zamiast klikać, możesz też wpisywać komendy - ich listę znajdziesz pod przyciskiem **Pomoc**."
)


@dataclass(frozen=True)
class Chapter:
    key: str
    label: str
    emoji: str
    summary: str  # its line in the table of contents
    text: str

    @property
    def custom_id(self) -> str:
        return PREFIX + self.key


CHAPTERS: tuple[Chapter, ...] = (
    Chapter("buttons", "Przyciski panelu", "🧩", "co robi każdy przycisk Panelu gry.", BUTTONS_TEXT),
    Chapter("fights", "Boss i walki", "👹", "kiedy pojawia się boss i jak się walczy.", FIGHTS_TEXT),
    Chapter("support", "Dla wspierających", "💜", "dodatkowe benefity i jak wesprzeć grę.",
            hub.PANEL_SUPPORT_TEXT),
)
CHAPTER_BY_ID: dict[str, Chapter] = {chapter.custom_id: chapter for chapter in CHAPTERS}

CONTENTS_TEXT = (
    "Wybierz rozdział przyciskiem poniżej:\n\n"
    + "\n".join(f"{chapter.emoji} **{chapter.label}** - {chapter.summary}" for chapter in CHAPTERS)
)

#: One guide per player per this many seconds (it is a message everybody sees, like "Pomoc").
COOLDOWN = 300.0
#: Player id -> when he may post the guide again (``time.monotonic``).
_next_allowed: dict[int, float] = {}


def start_embed() -> discord.Embed:
    """The table of contents (what the panel's button posts)."""
    return discord.Embed(title=TITLE, description=CONTENTS_TEXT, color=COLOUR)


def chapter_embed(chapter: Chapter) -> discord.Embed:
    return discord.Embed(title=f"{TITLE} - {chapter.emoji} {chapter.label}", description=chapter.text,
                         color=COLOUR)


class GuideView(ui.GameView):
    """The chapter buttons: permanent and stateless; ``current`` (a chapter's key) is the blue one."""

    def __init__(self, current: str | None = None) -> None:
        super().__init__(timeout=None)
        for chapter in CHAPTERS:
            button = discord.ui.Button(
                label=chapter.label, emoji=chapter.emoji, custom_id=chapter.custom_id, row=0,
                style=discord.ButtonStyle.primary if chapter.key == current else discord.ButtonStyle.secondary)
            button.callback = self._open
            self.add_item(button)
        contents = discord.ui.Button(label="Spis treści", emoji="📜", custom_id=CONTENTS_ID, row=0,
                                     style=discord.ButtonStyle.secondary, disabled=current is None)
        contents.callback = self._open
        self.add_item(contents)

    async def _open(self, interaction: discord.Interaction) -> None:
        await chapter_clicked(interaction)


async def chapter_clicked(interaction: Any) -> bool:
    """A chapter (or the contents) button: the guide's message shows it.  True when shown."""
    custom_id = str((getattr(interaction, "data", None) or {}).get("custom_id", ""))
    chapter = CHAPTER_BY_ID.get(custom_id)
    if chapter is None and custom_id != CONTENTS_ID:
        return await ui.ack(interaction) and False
    view = GuideView(chapter.key if chapter else None)
    try:
        return await ui.update(interaction, embed=chapter_embed(chapter) if chapter else start_embed(), view=view)
    finally:
        view.stop()  # clicks are answered by the view registered at start-up


async def guide_clicked(interaction: Any) -> bool:
    """The panel's "Przewodnik": post the table of contents on the channel.  True when posted."""
    from ..bot import cooldown_text

    if not await hub.display_gate(interaction):
        return False
    player_id = int(interaction.user.id)
    now = time.monotonic()
    wait = _next_allowed.get(player_id, 0.0) - now
    if wait > 0:
        await ui.reply(interaction, cooldown_text(wait))
        return False
    # Charged before the first await: a double click must not post the guide twice (review, 2026-12-02).
    _next_allowed[player_id] = now + COOLDOWN
    if not await ui.ack(interaction):
        _next_allowed.pop(player_id, None)
        return False
    view = GuideView()
    try:
        await ui.scene_of(interaction).send(embed=start_embed(), view=view)
    except BaseException:
        _next_allowed.pop(player_id, None)  # (nothing was posted: no cooldown for it)
        raise
    finally:
        view.stop()
    log.info("Hub: guide posted for %s.", player_id)
    return True


def register(bot: "AlterBot") -> bool:
    """Make the buttons of guides posted before a restart work (call once, from ``cog_load``)."""
    return ui.register(bot, GuideView())
