"""Open tables: people are drawn into matches of four whenever a table is free.

Nothing about the draw is stored except the matches themselves: who is available, how often they
played and whom they met is derived from the seats.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from engine.tables import MAX_SEATS, SEATS, Person, draw_group, is_repeat, next_table_size

from ..models import Game, GameSeat, Stage, Tournament
from .common import ServiceError, apply_change, log, touch
from .resolution import downstream_entries, stage_complete
from .structure import renumber, set_finalists

OPEN = (Game.Status.SCHEDULED, Game.Status.IN_PROGRESS)


@dataclass
class Attendee:
    """Someone in an open tables stage, as the queue board shows them."""
    team: object
    person: Person
    state: str  # "waiting", "playing", "planned" or "away"
    since: object = None  # end of their last match


def open_stages(tournament):
    return list(Stage.objects.filter(category__tournament=tournament, kind=Stage.Kind.TABLES, closed_at__isnull=True)
                .select_related("category", "category__tournament"))


def target(stage):
    """Matches per person, or None for no limit."""
    return (stage.config or {}).get("matches") or None


def attendees(stage):
    tournament = stage.category.tournament
    games = list(stage.games.exclude(status=Game.Status.CANCELLED).prefetch_related("seats").order_by("index"))
    played, last, since, met, state = Counter(), {}, {}, defaultdict(Counter), {}
    for g in games:
        ids = [s.team_id for s in g.seats.all() if s.team_id]
        for a in ids:
            played[a] += 1
            for b in ids:
                if a != b:
                    met[a][b] += 1
            if g.status in OPEN:
                state[a] = "playing" if g.status == Game.Status.IN_PROGRESS else "planned"
            elif g.finished_at and (a not in since or g.finished_at >= since[a]):
                last[a], since[a] = g.id, g.finished_at
    # Someone may also be playing in another category.
    for team_id in GameSeat.objects.filter(game__stage__category__tournament=tournament,
                                           game__status=Game.Status.IN_PROGRESS).values_list("team_id", flat=True):
        state[team_id] = "playing"
    out = []
    for e in stage.pools.first().entries.filter(team__isnull=False).select_related("team"):
        t = e.team
        out.append(Attendee(
            team=t,
            person=Person(id=t.id, played=played[t.id], last_match=last.get(t.id), met=met[t.id],
                          waiting_since=since[t.id].timestamp() if t.id in since else 0.0),
            state=state.get(t.id) or ("waiting" if t.present else "away"),
            since=since.get(t.id)))
    return out


def _choose(stage, free, force):
    people = attendees(stage)
    waiting = [a.person for a in people if a.state == "waiting"]
    busy = any(a.state in ("playing", "planned") for a in people)
    goal = target(stage)
    if goal:
        todo = [p for p in waiting if p.played < goal]
        if not todo:
            return []
        if len(todo) < SEATS:
            if busy and not force:
                return []  # others may still become free
            # Complete the table with people who are done; the extra match doesn't count for them.
            # (A finished match is always worse for the draw than a missing one.)
            spare = sorted((p for p in waiting if p.played >= goal), key=lambda p: (p.played, p.waiting_since))
            people_left = todo + spare[:SEATS - len(todo)]
            return people_left if len(people_left) == SEATS else []
        waiting = todo
    size = next_table_size(len(waiting), free)
    if not size:
        return []
    group = draw_group(waiting, size)
    if busy and not force and is_repeat(group):
        return []  # wait until another table finishes, so people get new opponents
    return group


def _create(stage, team_ids):
    pool = stage.pools.first()
    index = (stage.games.aggregate(m=Max("index"))["m"] or 0) + 1
    game = Game.objects.create(stage=stage, pool=pool, round=1, index=index, code=f"M{index}",
                               label=f"Match {index}", duration=stage.duration)
    for i, team_id in enumerate(team_ids, start=1):
        GameSeat.objects.create(game=game, seat=i, team_id=team_id)
    renumber(stage.category.tournament)
    game.refresh_from_db()
    return game


def draw_any(tournament, free, force=False):
    """Draw a match from the first open stage that can fill a table."""
    if free < 1:
        return None
    for stage in open_stages(tournament):
        group = _choose(stage, free, force)
        if group:
            return _create(stage, [p.id for p in group])
    return None


@transaction.atomic
def make_match(stage, teams, user=None):
    """Organizer picks the players; the match waits in the queue for a free table."""
    if stage.kind != Stage.Kind.TABLES or stage.closed_at:
        raise ServiceError("The open tables are closed.")
    t = stage.category.tournament
    if t.status in (Tournament.Status.DRAFT, Tournament.Status.COMPLETED):
        raise ServiceError("The tournament isn't running.")
    if not 2 <= len(teams) <= MAX_SEATS:
        raise ServiceError(f"Pick 2 to {MAX_SEATS} players for a match.")
    free = {a.team.id for a in attendees(stage) if a.state == "waiting"}
    for team in teams:
        if team.id not in free:
            raise ServiceError(f"{team} isn't available.")
    game = _create(stage, [x.id for x in teams])
    touch(t)
    log(t, user, "match", f"#{game.number} made by hand: {game.matchup}")
    return game


def set_present(team, present):
    if team.present != present:
        team.present = present
        team.save(update_fields=["present"])
        touch(team.category.tournament)


# -- closing the phase -------------------------------------------------------------

def unfinished(stage):
    return stage.games.filter(status__in=OPEN).count()


def qualifier_pool(stage):
    """People who can go through: they played and are still here."""
    return [a.team for a in attendees(stage) if a.person.played and a.team.present]


def close(stage, finalists=None, user=None):
    """Stop drawing matches and size the knockout."""
    if stage.kind != Stage.Kind.TABLES or stage.closed_at:
        raise ServiceError("These tables are already closed.")
    n = unfinished(stage)
    if n:
        raise ServiceError(f"{n} match{'es' if n != 1 else ''} still open: enter the results or discard them first.")
    if not stage.games.exists():
        raise ServiceError("No match has been played yet.")
    everyone = attendees(stage)
    able = [a.team for a in everyone if a.person.played and a.team.present]
    feeds = downstream_entries(stage).exists()

    def change():
        if feeds and finalists is not None:
            if not SEATS <= finalists <= len(able):
                raise ServiceError(f"Choose between {SEATS} and {len(able)} finalists "
                                   "(people who played and are still here).")
            set_finalists(stage, finalists)
        able_ids = {t.id for t in able}
        stage.config = {**(stage.config or {}),
                        "excluded": [a.team.id for a in everyone if a.team.id not in able_ids]}
        stage.closed_at = timezone.now()
        stage.save(update_fields=["config", "closed_at"])

    return apply_change(stage.category, change, user=user, verb="close",
                        text=f"{stage.category.name}: {stage.name} closed")


def reopen(stage, user=None, confirm=False):
    def change():
        stage.config = {k: v for k, v in (stage.config or {}).items() if k != "excluded"}
        stage.closed_at = None
        stage.save(update_fields=["config", "closed_at"])

    return apply_change(stage.category, change, confirm=confirm, user=user, verb="reopen",
                        text=f"{stage.category.name}: {stage.name} reopened")


def board(stage):
    """Queue board summary of an open tables stage."""
    people = attendees(stage)
    goal = target(stage)
    waiting = sorted((a for a in people if a.state == "waiting"),
                     key=lambda a: (a.person.played, a.person.waiting_since, a.team.name))
    missing = sum(1 for a in people if a.state != "away" and goal and a.person.played < goal)
    able = [a for a in people if a.person.played and a.team.present]
    ko = stage.category.stages.filter(order__gt=stage.order, kind=Stage.Kind.TKO).first()
    size = ko.pools.first().entries.count() if ko and ko.pools.exists() else 0
    return {
        "stage": stage, "target": goal, "waiting": waiting,
        "busy": [a for a in people if a.state in ("playing", "planned")],
        "away": [a for a in people if a.state == "away"],
        "total": len(people), "missing": missing, "can_draw": len(waiting) >= SEATS or bool(goal and missing),
        "all_done": bool(goal) and bool(people) and not missing and not unfinished(stage),
        "unfinished": unfinished(stage), "able": len(able), "has_knockout": bool(size),
        "finalists": min(size, len(able)), "played": stage.games.filter(status=Game.Status.COMPLETED).count(),
        "complete": stage_complete(stage),
    }
