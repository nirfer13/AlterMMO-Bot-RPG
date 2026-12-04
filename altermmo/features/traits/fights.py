"""The traits that act inside the fights (owner, 2026-12-04).

Done here: **Narwany** (the boss's contest window and its first word), **Prowodyr** / **Nieśmiały** (whom
the words of a group fight are aimed at), **Towarzyski** (the party's mood) - see their sections below.

Still to be filled: Pamiętliwy (``core.register_after`` + ``core.add_note``), Miksturoholik
(``core.register_before(core.ORDER_DRINKS)``: ``items.take`` + ``potions.strengthened`` / ``wine.EXTRA_SLOW``
applied to ``pets`` directly, a line in ``fight.lines``; respect ``fight.consume``), Leń
(``core.register_after`` + ``core.start_rest``; the "wypoczęty" bonus from ``fight.rest_ended`` in a
``core.register_before`` hook).

Import ``pets`` / ``items`` / ``potions`` / ``wine`` lazily, inside the functions (``pets`` imports this
package).  Draw with ``core.RNG``, never the module ``random``.
"""

from __future__ import annotations

import logging
from typing import Any, MutableMapping

from . import core

log = logging.getLogger(__name__)

NARWANY, PROWODYR, NIESMIALY, TOWARZYSKI = "narwany", "prowodyr", "niesmialy", "towarzyski"


# -- Narwany: the boss's contest window and its first word ------------------------------------------
#
# Owner, 2026-12-04: when a Narwany's owner attacks a single boss, the rivals have ``narwany.contest_seconds``
# (30) instead of the lobby's minute to object (``!zaatakuj`` / "Zaatakuj"); the drawback - his first word of
# a boss fight (``boss.FIRST_ROUND_TIME``, 7 s) must be typed in ``narwany.first_word_seconds`` (5).  Boss
# fights only (``core.BOSS_KINDS``: the single boss and the legendary party - in the party only when the first
# word is aimed at him).  Both only ever SHORTEN a time: a debug lobby of a few seconds stays as it is.

#: Under the single boss's lobby message when the window was shortened (``seconds``: "30").
MSG_RASH_CONTEST = "\n💢 *Towarzysz atakującego jest **Narwany** - zgłoszenia tylko przez **{seconds} s**!*"
#: Pre-countdown line of a single boss fight (``who``: the fighter, ``seconds``: "5").
MSG_RASH_FIRST_WORD = "💢 **{who}**: narwany towarzysz rwie się do walki - pierwsze słowo trzeba wpisać w **{seconds} s**!"
#: Pre-countdown line of the legendary party (the first word goes to a random member).
MSG_RASH_FIRST_WORD_GROUP = ("💢 **{who}**: narwany towarzysz rwie się do walki - jeśli pierwsze słowo trafi do "
                             "niego, ma tylko **{seconds} s**!")


def _shorter(seconds: float, wanted: float) -> float:
    """``wanted`` when it is a real (positive) time shorter than ``seconds``; else ``seconds``."""
    return min(float(seconds), float(wanted)) if wanted > 0 else float(seconds)


@core.register_contest
def _rash_contest(bot: Any, attacker_id: int, trait: str, seconds: float) -> float:
    """Narwany: the rivals' window against its owner's single boss - at most ``contest_seconds``."""
    if trait != NARWANY:
        return seconds
    shortened = _shorter(seconds, core.number(NARWANY, "contest_seconds"))
    if shortened < seconds:
        log.info("Traits: the Narwany of %s shortens the boss's contest window to %s s.", attacker_id, shortened)
    return shortened


def contest_line(full: float, seconds: float) -> str:
    """The note under the lobby message when the window (``seconds``) is shorter than the lobby's ``full``."""
    if float(seconds) >= float(full):
        return ""
    return MSG_RASH_CONTEST.format(seconds=core.polish_number(round(float(seconds))))


@core.register_first_round
def _rash_first_word(fight: core.TraitFight, player_id: int, trait: str, seconds: float) -> float:
    """Narwany: his first word of a boss fight - at most ``first_word_seconds``."""
    if trait != NARWANY or fight.kind not in core.BOSS_KINDS:
        return seconds
    return _shorter(seconds, fight.number(NARWANY, "first_word_seconds"))


@core.register_before(core.ORDER_FLAT)
def _rash_warning(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Narwany: tell the fighters before the countdown that his first word of this boss fight is shorter."""
    if fight.kind not in core.BOSS_KINDS:
        return
    from .. import boss  # (lazily)

    seconds = _shorter(boss.FIRST_ROUND_TIME, fight.number(NARWANY, "first_word_seconds"))
    if seconds >= boss.FIRST_ROUND_TIME:
        return
    line = MSG_RASH_FIRST_WORD_GROUP if fight.party_size > 1 else MSG_RASH_FIRST_WORD
    for player in fight.holders(NARWANY):
        fight.lines.append(line.format(who=core._display(player), seconds=core.polish_number(seconds)))


# -- Prowodyr / Nieśmiały: whom the words of a group fight are aimed at -------------------------------
#
# Owner, 2026-12-04: in the group fights where every word is aimed at one player (the legendary party, the
# hunt of two or three - ``TraitFight.pick``), a Prowodyr's owner weighs ``prowodyr.weight`` (×2) in the draw,
# a Nieśmiały's ``niesmialy.weight`` (×0.5).  Alone there is nobody to share the words with: weight 1 (so a
# solo hunt keeps the very same ``random.choice`` as before the traits).

@core.register_prompt_weight
def _weight(fight: core.TraitFight, player_id: int, trait: str) -> float:
    """Prowodyr ×2 / Nieśmiały ×0.5 of the player's chance to be asked, in a party of two or more."""
    if trait not in (PROWODYR, NIESMIALY) or fight.party_size < 2:
        return 1.0
    weight = fight.number(trait, "weight")
    return weight if weight >= 0 else 1.0


# -- Towarzyski: the party's mood -------------------------------------------------------------------
#
# Owner, 2026-12-04: in a fight of two or more players EVERY member gets ``towarzyski.group_slow`` (+5) of
# slow - one bonus per party however many Towarzyski there are (no stacking); alone, his own slow
# ``towarzyski.solo_slow`` (-5).  Flat numbers (never multiplied by the bond), through the clamp; added
# before Podróżnik's factor (``core.ORDER_FACTOR``).  The solo drawback, like Szperacz's, is not announced
# in every fight (the pet's window tells it); the party's bonus is - the others' slow changes too.

#: Pre-countdown line of a party with a Towarzyski (``who``: its owners, ``delta``: "+5%").
MSG_SOCIAL_GROUP = "🤝 **{who}**: towarzyski towarzysz rozkręca drużynę - {delta} spowolnienia dla każdego!"


@core.register_before(core.ORDER_FLAT)
def _social(fight: core.TraitFight, pets: MutableMapping[int, dict[str, Any]]) -> None:
    """Towarzyski: +5 to every member of a party (once), -5 to himself alone."""
    holders = fight.holders(TOWARZYSKI)
    if not holders:
        return
    if fight.party_size >= 2:
        delta = fight.number(TOWARZYSKI, "group_slow")
        if not delta:
            return
        for player in fight.players:
            stats = pets.get(core._pid(player))
            if stats is not None:
                core.add_slow(stats, delta, fight.config)
        fight.lines.append(MSG_SOCIAL_GROUP.format(who=", ".join(core._display(player) for player in holders),
                                                   delta=core._signed(delta)))
        log.info("Traits: a Towarzyski (%s) gives the %s party %s slow.", [core._pid(p) for p in holders],
                 fight.kind, delta)
        return
    delta = fight.number(TOWARZYSKI, "solo_slow")
    for player in holders:
        stats = pets.get(core._pid(player))
        if stats is not None and delta:
            core.add_slow(stats, delta, fight.config)
