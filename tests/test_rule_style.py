"""The rules before a fight or an event read alike (owner's corrections, the evening of 2026-12-01).

Owner: "Przy tłumaczeniu zasad zaznacz pogrubieniem również wielkość liter, a nie tylko nie ma znaczenia";
"w zasadach możesz usunąć te emotikony"; "dawaj tylko [myślniki] na początku każdego zdania".  So every
rule is a "- " bullet (Discord's list), the WHOLE rule phrase bold, no emoji in front; a flavour line or
the head of the message may stay above the list.
"""

from __future__ import annotations

import re
import unicodedata

import pytest

from altermmo.features import boss, daily, deity, dungeon, echoes, events, godshards, reaper, tower, voiddim

#: Every rule list made or reformatted on 2026-12-01, filled in as the game shows it.
RULE_TEXTS = {
    "boss alone": boss.MSG_SINGLE_START.format(user_id=1),
    "boss party": boss.MSG_GROUP_START.format(mentions=" <@1> <@2>"),
    "hunt alone": daily.MSG_SOLO_START.format(mentions="<@1> "),
    "hunt party": daily.MSG_GROUP_START.format(mentions="<@1> <@2> "),
    "tower": tower.MSG_FIGHT_START.format(user_id=1),
    "kronikarz": deity.RULES,
    "void": voiddim.MSG_NOTICE.format(player_id=1),
    "reaper": reaper.MSG_CHALLENGE,
    "party": events.MSG_PARTY_START,
    "zloz": godshards.MSG_ORDER.format(player_id=1, order="✋ ➜ 🦶 ➜ 🕯️", seconds="8"),
    "mine page": dungeon.WARNING.format(latest=dungeon.LATEST.format(when="<t:1:R>")),
}
#: The lists of a single rule (owner, 2026-12-01: !zloz no longer says "Na każde kliknięcie masz 8 s").
SINGLE_RULE = {"zloz"}
BULLET = re.compile(r"^- \*\*(?:(?!\*\*).)+\*\*$")


def _starts_with_a_symbol(line: str) -> bool:
    """True when the line begins with an emoji (or another symbol) - not with a letter, a digit, "*", "-", "<"."""
    first = line[:1]
    return bool(first) and not first.isascii() and not unicodedata.category(first).startswith("L")


@pytest.mark.parametrize("name", list(RULE_TEXTS))
def test_every_rule_is_a_bullet_with_the_whole_rule_bold_and_no_emoji(name):
    text = RULE_TEXTS[name]
    lines = text.split("\n")
    bullets = [line for line in lines if line.startswith("- ")]
    assert len(bullets) >= (1 if name in SINGLE_RULE else 2), text
    for line in bullets:
        assert BULLET.match(line), line                                  # the whole phrase bold, once
        assert not line.endswith(".**"), line                            # (no full stop inside the bold)
    # The bullets form ONE list: nothing between them; whatever follows is set apart by a blank line
    # (Discord would draw a line right under a bullet inside it).
    first, last = lines.index(bullets[0]), lines.index(bullets[-1])
    assert lines[first:last + 1] == bullets
    assert last == len(lines) - 1 or lines[last + 1] == ""
    # No rule line begins with an emoji; only the head of the message may (the Void's "🌌 Wymiar Pustki!").
    assert not any(_starts_with_a_symbol(line) for line in lines[1:]), text


def test_the_echoes_announcement_is_one_plain_line():
    assert echoes.RULES == "Pod niektórymi wcześniejszymi wiadomościami pojawiły się emotki."
    assert "👀" not in echoes.RULES


def test_case_and_spaces_are_bold_as_a_whole():
    """The owner's example: "Wielkość liter" bold too, not only "nie ma znaczenia"."""
    for name in ("boss alone", "boss party", "hunt alone", "hunt party", "tower", "kronikarz", "party"):
        assert "- **Wielkość liter nie ma znaczenia**" in RULE_TEXTS[name], name
    for name in ("boss alone", "hunt alone", "tower"):
        assert "- **Słowa wpisuj bez spacji**" in RULE_TEXTS[name], name
        assert "- **Wpisuj pojawiające się słowa jak najszybciej**" in RULE_TEXTS[name], name
