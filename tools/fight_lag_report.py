"""The report of the fight archive: does the players' lag explain their lost rounds?

Owner, 2026-11-26: "Zrób 2 i zapisuj dane z 1 testowo ... po tygodniu
przeanalizujemy te wyniki".  The bot writes every fight to
``logs/fights/fights-YYYY-MM-DD.jsonl`` (:mod:`altermmo.core.fightlog`); for
every answer it keeps the time the player's app put into the message's nonce
(the device's clock at Enter), Discord's timestamp and the moment the bot got
it.

Nonce -> Discord ("send") holds the offset of the device's clock, which is
constant over hours: only the excess over the same player's usual value is a
delay on the way up.  The baseline is a low percentile of the player's sends
of the same day (the offset may change from day to day, e.g. a clock sync).

The Żniwiarz's fights (archive version 2, kind ``reaper``) are fought with
buttons: they have no nonce, so they are left out of the numbers above (the
fights, the results, the rounds without an answer) and get their own lines at
the end - their fights and results, the reaction and the time from a click to
the next layout, both by Discord's clock (the owner asked on 2026-11-30 how
fast a click comes back).

A round whose timeout was retracted ("Jednak zdążyłeś", owner 2026-12-06: the
word was typed in time but stuck on its way - the round's ``"retracted"``) is
not a lost round: it gets its own lines, and its answer counts once (the late
one), whatever an older record put into its ``"arrival"`` as well.

Usage (from the bot's folder)::

    .venv\\Scripts\\python.exe tools\\fight_lag_report.py            # every archived day
    .venv\\Scripts\\python.exe tools\\fight_lag_report.py --days 7   # the last 7 days
    .venv\\Scripts\\python.exe tools\\fight_lag_report.py --player eglerio_

Reads the files only; stdlib only.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent.parent
#: The bot accepts an answer created at most this much after the limit (core/challenge.py).
TOLERANCE = 0.25
#: An excess of the send time from this many seconds on is called a lag.
LAG = 0.30
#: The baseline of a player's day: this percentile of its sends (the minimum with few samples).
BASELINE_PERCENTILE = 5
BASELINE_MIN_SAMPLES = 20
#: Fewer answers of a player's day give no baseline at all.
BASELINE_LEAST = 3


@dataclass
class Sample:
    """One answer of a player (in time or late) with its times."""

    day: str
    player_id: int
    player: str
    fight: dict[str, Any]
    entry: dict[str, Any]
    late: bool
    upload: float | None
    delivery: float | None
    nonce: str | None
    excess: float | None = None


def read_fights(directory: Path, days: int | None) -> list[dict[str, Any]]:
    files = sorted(directory.glob("fights-*.jsonl"))
    if days is not None:
        first = (date.today() - timedelta(days=days - 1)).isoformat()
        files = [path for path in files if path.stem[len("fights-"):] >= first]
    fights = []
    for path in files:
        with open(path, encoding="utf-8") as file:
            for number, line in enumerate(file, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    fights.append(json.loads(line))
                except json.JSONDecodeError:
                    print(f"(pominięto uszkodzony wiersz {path.name}:{number})", file=sys.stderr)
    return fights


def names(fight: dict[str, Any]) -> dict[int, str]:
    return {fighter["id"]: fighter["name"] for fighter in fight.get("fighters", [])}


def samples_of(fights: Iterable[dict[str, Any]]) -> list[Sample]:
    found = []
    for fight in fights:
        day = str(fight.get("started_at") or "")[:10]
        who = names(fight)
        for entry in fight.get("rounds", []):
            late = entry.get("late") or {}
            pairs = [(entry.get("arrival"), entry.get("typed_by_id"), False)]
            if entry.get("retracted"):
                pairs = []  # (its answer is the late one - once: an older record has it in "arrival" too)
            pairs.append((late.get("arrival"), entry.get("asked_id"), True))
            seen: set[Any] = set()
            for arrival, player_id, is_late in pairs:
                if not arrival or player_id is None:
                    continue
                message_id = arrival.get("message_id")
                if message_id is not None and message_id in seen:
                    continue  # (one message, one sample)
                seen.add(message_id)
                found.append(Sample(day, player_id, who.get(player_id, str(player_id)), fight, entry, is_late,
                                    arrival.get("upload"), arrival.get("delivery"), arrival.get("nonce")))
    return found


def percentile(values: list[float], percent: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    position = (len(ordered) - 1) * percent / 100
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def set_excess(samples: list[Sample]) -> None:
    """Each sample's send time over its player's baseline of that day."""
    by_day: dict[tuple[int, str], list[Sample]] = defaultdict(list)
    for sample in samples:
        if sample.upload is not None:
            by_day[(sample.player_id, sample.day)].append(sample)
    for group in by_day.values():
        uploads = [sample.upload for sample in group]
        if len(uploads) < BASELINE_LEAST:
            continue  # (no norm from one or two answers: their excess stays unknown)
        base = (percentile(uploads, BASELINE_PERCENTILE) if len(uploads) >= BASELINE_MIN_SAMPLES
                else min(uploads))
        for sample in group:
            sample.excess = sample.upload - base  # type: ignore[operator]


def kind_text(fight: dict[str, Any]) -> str:
    kind, detail = fight.get("kind"), fight.get("detail")
    if kind == "boss":
        return {4: "boss mityczny"}.get(detail, f"boss (rzadkość {detail})")
    if kind == "tower":
        return f"wieża, piętro {detail}"
    if kind == "deity":
        return f"bóstwo ({detail})"
    return {"group": "boss grupowy", "duel": "pojedynek", "hunt": f"polowanie ({detail})",
            "reaper": "Żniwiarz"}.get(kind, str(kind))


def click_rounds(fights: Iterable[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """``(fight, round)`` of every button round (the Żniwiarz, archive v2: a round's ``"click"``)."""
    return [(fight, entry) for fight in fights for entry in fight.get("rounds", []) if entry.get("click")]


def is_clicks(fight: dict[str, Any]) -> bool:
    """A fight of buttons (the Żniwiarz): kept out of the typed numbers."""
    return fight.get("kind") == "reaper"


def clicks_report(fights: list[dict[str, Any]]) -> list[str]:
    """The Żniwiarz's fights and rounds: the reaction and the time from a click to the next layout (Discord's
    clock)."""
    fights = [fight for fight in fights if is_clicks(fight)]
    if not fights:
        return []
    rounds = click_rounds(fights)
    ends: dict[str, int] = defaultdict(int)
    for fight in fights:
        ends[fight.get("end") or "bez końca"] += 1
    out = ["", f"Żniwiarz (przyciski): walk {len(fights)}, rund {len(rounds)}",
           "  Wyniki walk: " + ", ".join(f"{key} {value}" for key, value in sorted(ends.items()))]
    if not rounds:
        return out
    reactions = [entry["elapsed"] for _, entry in rounds
                 if entry.get("outcome") == "correct" and entry.get("elapsed") is not None]
    out.append("  Czas reakcji (dobre kliknięcia): " + stats(reactions))
    turnarounds = [entry["click"]["next_after"] for _, entry in rounds
                   if entry["click"].get("next_after") is not None]
    out.append("  Kliknięcie -> następna plansza (zegar Discorda): " + stats(turnarounds))
    shown_by: dict[str, int] = defaultdict(int)
    for _, entry in rounds:
        shown_by[entry["click"].get("shown_by") or "?"] += 1
    out.append("  Skąd znacznik planszy: " + ", ".join(f"{key} {value}" for key, value in sorted(shown_by.items())))
    outcomes: dict[str, int] = defaultdict(int)
    for _, entry in rounds:
        outcomes[entry.get("outcome") or "?"] += 1
    out.append("  Wyniki rund: " + ", ".join(f"{key} {value}" for key, value in sorted(outcomes.items())))
    delivered = sum(1 for _, entry in rounds if entry["click"].get("delivered_late"))
    if delivered:
        out.append(f"  Kliknięcia na czas, które dotarły do bota po końcu rundy: {delivered}")
    return out


def stats(values: list[float]) -> str:
    if not values:
        return "brak danych"
    text = f"n={len(values)}, mediana {statistics.median(values):.2f} s"
    if len(values) >= 5:
        text += f", 90% ≤ {percentile(values, 90):.2f} s, 99% ≤ {percentile(values, 99):.2f} s"
    return text + f", maks. {max(values):.2f} s"


def verdict(over: float, excess: float | None) -> str:
    if excess is None:
        return "brak czasu wysłania"
    if excess >= over - TOLERANCE:
        return "LAG WYSYŁANIA to tłumaczy"
    if excess >= LAG:
        return "lag był, ale za mały"
    return "nie lag wysyłania"


def report(fights: list[dict[str, Any]], player: str | None) -> str:
    samples = samples_of(fights)
    set_excess(samples)
    if player:
        wanted = player.casefold().lstrip("@")
        samples = [s for s in samples if s.player.casefold() == wanted or str(s.player_id) == wanted]
        fights = [f for f in fights if any(n.casefold() == wanted or str(i) == wanted
                                           for i, n in names(f).items())]
    # The Żniwiarz's fights of buttons get their own lines at the end; every number before them is
    # of the typed fights only (a round of his with no click is no "answer missing for 20 s").
    clicks = [f for f in fights if is_clicks(f)]
    fights = [f for f in fights if not is_clicks(f)]
    out: list[str] = []
    days = sorted({str(f.get("started_at") or "")[:10] for f in fights})
    out.append(f"Walki: {len(fights)} ({days[0]} - {days[-1]})" if days else "Walki: 0")
    if not fights:
        out.extend(clicks_report(clicks))
        return "\n".join(out)
    ends = defaultdict(int)
    for fight in fights:
        ends[fight.get("end") or "bez końca"] += 1
    out.append("Wyniki: " + ", ".join(f"{key} {value}" for key, value in sorted(ends.items())))

    with_nonce = [s for s in samples if s.nonce is not None]
    with_time = [s for s in samples if s.upload is not None]
    out.append(f"Odpowiedzi: {len(samples)}, z nonce {len(with_nonce)}, z czasem wysłania {len(with_time)}"
               + (f" ({100 * len(with_time) / len(samples):.0f}%)" if samples else ""))
    odd = sorted({s.nonce for s in with_nonce if s.upload is None})[:5]
    if odd:
        out.append("  nonce, które nie są czasem (przykłady): " + ", ".join(odd))

    out.append("")
    out.append("Droga Discord -> bot (wszyscy): " + stats([s.delivery for s in samples if s.delivery is not None]))

    out.append("")
    out.append("Opóźnienie wysyłania ponad normę gracza (czas z nonce, norma = jego dzień):")
    by_player: dict[int, list[Sample]] = defaultdict(list)
    for sample in samples:
        by_player[sample.player_id].append(sample)
    for player_id, group in sorted(by_player.items(), key=lambda item: -len(item[1])):
        excess = [s.excess for s in group if s.excess is not None]
        lags = sum(1 for value in excess if value >= LAG)
        out.append(f"  {group[0].player}: {stats(excess)}; ≥{LAG:.1f} s: {lags} z {len(excess)}"
                   + (f"; bez czasu wysłania: {len(group) - len(excess)}" if len(group) > len(excess) else ""))

    out.append("")
    out.append("Rundy przegrane czasem (z odpowiedzią po czasie):")
    lost = [s for s in samples if s.late and (s.entry.get("late") or {}).get("over") is not None
            and not s.entry.get("retracted")]  # (retracted: not lost - below)
    if not lost:
        out.append("  brak")
    for sample in sorted(lost, key=lambda s: s.fight.get("started_at") or ""):
        entry, late = sample.entry, sample.entry["late"]
        over = late["over"]
        excess = "?" if sample.excess is None else f"{sample.excess:+.2f} s"
        saved = " (uratowana)" if entry.get("saved") else ""
        decisive = " [przegrała walkę]" if sample.fight.get("decisive_round") == entry.get("number") else ""
        out.append(f"  {str(sample.fight.get('started_at'))[:16].replace('T', ' ')} UTC {sample.player}, "
                   f"{kind_text(sample.fight)}, runda {entry.get('number')} '{entry.get('word')}': "
                   f"limit {entry.get('limit'):.2f} s, odpowiedź po {late['after']:.2f} s "
                   f"(+{over:.2f} s), wysyłanie ponad normę {excess} -> {verdict(over, sample.excess)}"
                   f"{saved}{decisive}")
    silent = [(f, e) for f in fights for e in f.get("rounds", [])
              if e.get("outcome") == "timeout" and not e.get("late")
              and not e.get("coach_extra")]  # (a newcomer told to type without spaces did answer)
    if silent:
        out.append(f"  + rundy bez żadnej odpowiedzi w {20} s: {len(silent)}")

    out.append("")
    out.append("Przegrane cofnięte („Jednak zdążyłeś” - słowo wpisane na czas, utknęło po drodze):")
    retracted = [(f, e) for f in fights for e in f.get("rounds", []) if e.get("retracted")]
    if not retracted:
        out.append("  brak")
    for fight, entry in sorted(retracted, key=lambda pair: pair[0].get("started_at") or ""):
        numbers = entry["retracted"]
        who = names(fight).get(entry.get("asked_id"), str(entry.get("asked_id")))
        out.append(f"  {str(fight.get('started_at'))[:16].replace('T', ' ')} UTC {who}, {kind_text(fight)}, "
                   f"runda {entry.get('number')} '{entry.get('word')}': Enter po {numbers.get('press', 0):.2f} s "
                   f"przy limicie {numbers.get('limit', 0):.2f} s, wysyłanie {numbers.get('excess', 0):+.2f} s "
                   f"ponad najlepsze z {numbers.get('samples')}")

    out.append("")
    out.append(f"Odpowiedzi w czasie mimo lagu wysyłania ≥{LAG:.1f} s:")
    spared = [s for s in samples if not s.late and s.excess is not None and s.excess >= LAG]
    out.append(f"  {len(spared)}" + (": " + ", ".join(
        f"{s.player} {s.excess:+.2f} s ({kind_text(s.fight)}, r. {s.entry.get('number')})"
        for s in sorted(spared, key=lambda s: -(s.excess or 0))[:10]) if spared else ""))
    out.extend(clicks_report(clicks))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dir", type=Path, default=ROOT / "logs" / "fights", help="folder archiwum walk")
    parser.add_argument("--days", type=int, default=None, help="tylko ostatnie N dni")
    parser.add_argument("--player", default=None, help="nick albo id gracza")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass
    print(report(read_fights(args.dir, args.days), args.player))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
