"""The odds of a story event: every way a player may choose, the chance of each ending, the reward's worth.

    python tools/story_odds.py [config/stories/przeprawa.json]

For balancing a story file (``features/story.py``).  A "way" is one fixed
choice on every decision card; the worth of a reward is counted in reroll
scrolls (:data:`WORTH`: a shard is a tenth of a scroll, an egg half a scroll
- it may find no room -, a rare egg 1.2, a level half a scroll, the Obol about
four).  The other events give, for comparison, about 1.1-1.4 (the mine) to
2.5-3 (the party's and the training's winners) a time.
"""

from __future__ import annotations

import itertools
import sys
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from altermmo.features import story  # noqa: E402

WORTH = {"scrolls": 1.0, "shards": 0.1, "eggs": 0.5, "rare_eggs": 1.2, "pet_level": 0.5}
ITEM_WORTH = {"obol": 4.0}


def worth(reward: story.Reward | None) -> float:
    """What ``reward`` is worth in reroll scrolls (XP is not counted)."""
    if reward is None:
        return 0.0
    total = sum(getattr(reward, name) * value for name, value in WORTH.items())
    return total + sum(ITEM_WORTH.get(key, 2.0) * count for key, count in reward.items)


def ways(loaded: story.Story) -> list[tuple[dict[str, int], dict[str, Fraction]]]:
    """Every fixed way of choosing (``{card id: index of the choice among the ones shown}``) and its odds."""
    decisions = [card for card in loaded.cards.values()
                 if card.kind == story.DECISION and card.id != loaded.entry]
    found = []
    for indexes in itertools.product(*[range(len(card.choices)) for card in decisions]):
        plan = {card.id: index for card, index in zip(decisions, indexes)}

        def pick(card, choices, values, plan=plan):
            wanted = card.choices[plan[card.id]]
            return wanted if wanted in choices else choices[0]

        odds = story.ending_odds(loaded, pick)
        if all(found_odds != odds for _plan, found_odds in found):
            found.append((plan, odds))
    return found


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else story.STORIES_DIR / "przeprawa.json"
    loaded = story.load_story(path)
    print(f"{loaded.title} ({path.name})")
    rows = []
    for _plan, odds in ways(loaded):
        value = sum(float(chance) * worth(loaded.cards[ending].reward) for ending, chance in odds.items())
        shown = "  ".join(f"{ending}:{float(chance) * 100:.1f}%" for ending, chance in
                          sorted(odds.items(), key=lambda item: -item[1]))
        rows.append((value, shown))
    for value, shown in sorted(rows, reverse=True):
        print(f"{value:5.2f} zwoju  {shown}")
    print("\nZakończenia:")
    for card in loaded.cards.values():
        if card.kind == story.ENDING:
            print(f"  {card.id:>3} {card.title:<28} {worth(card.reward):5.2f}  "
                  f"{card.reward.text() if card.reward else 'bez nagrody'}")


if __name__ == "__main__":
    main()
