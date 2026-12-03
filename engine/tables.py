"""Multi-player tables: who plays whom, points by finishing position, table knockouts.

Tables seat four people; a fifth joins when that seats everybody.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations
from typing import Hashable, Sequence

TeamId = Hashable

SEATS = 4
MAX_SEATS = 5
ADVANCE = 2  # per table in a knockout
DEFAULT_POINTS = [4, 3, 2, 1, 1]  # a table of five: the last two both get 1

TABLE_TIEBREAKERS = {
    "points": "Points",
    "average": "Average points per match",
    "pig_score": "Average game score",
    "wins": "Matches won",
    "seconds": "Second places",
    "seed": "Seed",
}
DEFAULT_TABLE_TIEBREAKERS = ["points", "pig_score", "wins", "seconds"]


# -- drawing matches ---------------------------------------------------------------

@dataclass
class Person:
    id: TeamId
    played: int = 0  # matches finished or planned
    last_match: Hashable | None = None
    waiting_since: float = 0.0
    met: Counter = field(default_factory=Counter)  # opponent id -> times met


def next_table_size(available: int, free_tables: int) -> int:
    """Seats for the next match: 5 only when that lets everyone available play, 0 if too few."""
    k = min(free_tables, available // SEATS)
    if k < 1:
        return 0
    return MAX_SEATS if SEATS * k < available <= MAX_SEATS * k else SEATS


def draw_group(people: Sequence[Person], size: int, rng: random.Random | None = None, pool: int = 16):
    """Pick ``size`` people. Whoever played least (then waited longest) is always in; the rest are
    chosen to even out match counts and avoid people meeting again."""
    order = list(people)
    if len(order) < size:
        return []
    (rng or random).shuffle(order)
    order.sort(key=lambda p: (p.played, p.waiting_since))
    first, rest = order[0], order[1:pool]

    def cost(group):
        total = 3 * sum(p.played - first.played for p in group)
        for a, b in combinations(group, 2):
            total += a.met[b.id]
            total += a.last_match is not None and a.last_match == b.last_match
        return total

    return list(min(((first, *c) for c in combinations(rest, size - 1)), key=cost))


def is_repeat(group: Sequence[Person]) -> bool:
    """Three or more of the group just came from the same match."""
    counts = Counter(p.last_match for p in group if p.last_match is not None)
    return max(counts.values(), default=0) >= 3


def shared_places(order: dict) -> dict:
    """Finishing places from ``order`` (key -> lower is better). Equal values share the worst place
    of their group: two players level at the bottom of a table of four are both 4th."""
    out, done = {}, 0
    for value in sorted(set(order.values())):
        group = [k for k, v in order.items() if v == value]
        done += len(group)
        out.update({k: done for k in group})
    return out


# -- standings ---------------------------------------------------------------------

@dataclass
class TableStanding:
    team: TeamId
    gp: int = 0  # every match
    counted: int = 0  # matches that count for the ranking
    w: int = 0
    seconds: int = 0
    pts: int = 0
    score_sum: int = 0
    scored: int = 0
    rank: int = 0
    tie_unresolved: bool = False

    @property
    def average(self) -> float:
        return self.pts / self.counted if self.counted else 0.0

    @property
    def pig_score(self) -> float:
        return self.score_sum / self.scored if self.scored else 0.0


def table_standings(teams, matches, points=None, tiebreakers=None, limit=None, seeds=None, names=None):
    """``matches``: in play order, each a list of (team, position, score or None).

    With ``limit`` only a person's first ``limit`` matches count, so someone who filled a seat
    in an extra match gains nothing from it."""
    points = points or DEFAULT_POINTS
    seeds, names = seeds or {}, names or {}
    rows = {t: TableStanding(t) for t in teams}
    for match in matches:
        for team, position, score in match:
            row = rows.get(team)
            if row is None or not position:
                continue
            row.gp += 1
            if limit and row.counted >= limit:
                continue
            row.counted += 1
            row.w += position == 1
            row.seconds += position == 2
            row.pts += points[position - 1] if position <= len(points) else 0
            if score is not None:
                row.score_sum += score
                row.scored += 1
    getters = {
        "points": lambda r: r.pts, "average": lambda r: r.average, "pig_score": lambda r: r.pig_score,
        "wins": lambda r: r.w, "seconds": lambda r: r.seconds,
        "seed": lambda r: -(seeds.get(r.team) or 10**6),
    }
    criteria = [c for c in (tiebreakers or DEFAULT_TABLE_TIEBREAKERS) if c in getters]

    def key(r):
        return tuple(-getters[c](r) for c in criteria)

    ranked = sorted(rows.values(), key=lambda r: (r.gp == 0, key(r), seeds.get(r.team) or 10**6,
                                                  str(names.get(r.team, r.team))))
    same = Counter(key(r) for r in ranked if r.gp)
    for i, r in enumerate(ranked, start=1):
        r.rank = i
        r.tie_unresolved = r.gp > 0 and same[key(r)] > 1
    return ranked


# -- knockout ----------------------------------------------------------------------

def table_sizes(n: int) -> list[int]:
    """Split ``n`` people over as few tables as possible: 4 each, some 5 (or 3 when 5 won't do)."""
    if n <= MAX_SEATS:
        return [n]
    k = n // SEATS
    if n > MAX_SEATS * k:
        k += 1
    base, extra = divmod(n, k)
    return [base + 1] * extra + [base] * (k - extra)


@dataclass
class KnockoutTable:
    key: str
    round: int
    index: int
    label: str
    seats: list  # ("seed", n) or ("from", table key, position)


def _seat(entrants: list, sizes: list[int]) -> list[list]:
    """Snake the entrants over the tables."""
    k = len(sizes)
    seats: list[list] = [[] for _ in sizes]
    for i, src in enumerate(entrants):
        r, j = divmod(i, k)
        snake = j if r % 2 == 0 else k - 1 - j
        room = [x for x in [snake, *range(k)] if len(seats[x]) < sizes[x]]
        if src[0] == "from" and src[2] > 1:
            # Keep people who just played each other apart.
            room.sort(key=lambda x: (any(s[1] == src[1] for s in seats[x]), len(seats[x])))
        seats[room[0]].append(src)
    return seats


def _rematches(seats: list[list]) -> int:
    return sum(len(s) - len({src[1] for src in s}) for s in seats)


def table_knockout(n: int) -> list[KnockoutTable]:
    """Tables in round order; the best two of each advance until one final table is left."""
    if n < 2:
        return []
    out: list[KnockoutTable] = []
    entrants = [("seed", i) for i in range(1, n + 1)]
    rnd = 1
    while True:
        sizes = table_sizes(len(entrants))
        k = len(sizes)
        if rnd == 1:
            seats = _seat(entrants, sizes)
        else:
            half = len(entrants) // ADVANCE
            winners, seconds = entrants[:half], entrants[half:]
            seats = min((_seat(winners + seconds[i:] + seconds[:i], sizes) for i in range(half)), key=_rematches)
        name = {1: "Final", 2: "Semifinal", 4: "Quarterfinal"}.get(k)
        tables = []
        for i, s in enumerate(seats, start=1):
            key = "F" if k == 1 else f"R{rnd}-{i}"
            label = name if k == 1 else (f"{name} {i}" if name else f"Round {rnd} #{i}")
            tables.append(KnockoutTable(key, rnd, i, label, s))
        out += tables
        if k == 1:
            return out
        entrants = [("from", t.key, p) for p in range(1, ADVANCE + 1) for t in tables]
        rnd += 1
