"""Results and game options (SPEC §10)."""
from django.utils import timezone

from engine.tables import ADVANCE, shared_places

from ..models import Game, GameSeat, Stage, Team, Tournament
from .common import ServiceError, apply_change, touch


def _check_live(game):
    t = game.stage.category.tournament
    if t.status == Tournament.Status.DRAFT:
        raise ServiceError("Publish the tournament to start entering results.")
    if t.status == Tournament.Status.COMPLETED:
        raise ServiceError("The tournament is finished. Reopen it from the Standings page to change results.")
    if not game.teams_known:
        raise ServiceError("Everyone in the match must be known before a result can be entered.")
    if game.is_bye:
        raise ServiceError("Byes don't need a result.")
    if game.if_necessary and game.status == Game.Status.CANCELLED:
        raise ServiceError("This game is not necessary.")


def _elimination(game):
    return game.stage.is_bracket


def _two_sided(game):
    if game.is_multi:
        raise ServiceError("This match has more than two players: enter everyone's position instead.")


def _after(game, was_space):
    from .scheduling import fill_free, start_next

    t = game.stage.category.tournament
    if t.schedule_mode == Tournament.ScheduleMode.QUEUE and t.auto_queue and was_space is not None:
        if game.stage.kind == Stage.Kind.TABLES:
            fill_free(t)  # a table that was waiting for new opponents may be able to start too
        else:
            start_next(t, was_space)


def submit_positions(game, outcome, *, user=None, confirm=False):
    """Result of a multi-player match. ``outcome``: seat id -> (position or None, score or None).

    Without positions they follow from the scores, when everyone has one. Players can share a place:
    give them the same number (or the same score) and they both get the worst place of their group,
    e.g. 1, 2, 3, 3 at a table of four becomes 1, 2, 4, 4."""
    _check_live(game)
    if not game.is_multi:
        raise ServiceError("This game has two sides: enter a score.")
    seats = list(game.seats.select_related("team"))
    n = len(seats)
    given = {s.id: outcome.get(s.id, (None, None)) for s in seats}
    positions = {k: v[0] for k, v in given.items()}
    scores = {k: v[1] for k, v in given.items()}
    if any(x is not None and x < 0 for x in scores.values()):
        raise ServiceError("Game scores can't be negative.")
    if not any(positions.values()) and all(x is not None for x in scores.values()):
        positions = shared_places({k: -v for k, v in scores.items()})
    elif any(not p or p > n for p in positions.values()):
        raise ServiceError(f"Give every player a place from 1 to {n} (the same number for a tie), "
                           "or enter everyone's game score.")
    else:
        positions = shared_places(positions)
    if game.stage.is_bracket and sorted(positions.values())[:ADVANCE] != list(range(1, ADVANCE + 1)):
        raise ServiceError(f"In the knockout the top {ADVANCE} places can't be shared: decide the tie first.")
    queue_space = game.space if game.status == Game.Status.IN_PROGRESS else None
    text = ", ".join(f"{positions[s.id]}. {s.team}" for s in sorted(seats, key=lambda s: positions[s.id]))

    def change():
        for s in seats:
            s.position, s.score = positions[s.id], scores[s.id]
            s.save(update_fields=["position", "score"])
        game.status = Game.Status.COMPLETED
        game.finished_at = game.finished_at or timezone.now()
        game.save()

    affected = apply_change(game.stage.category, change, confirm=confirm, user=user, verb="result",
                            text=f"#{game.number} {text}")
    if not affected:
        _after(game, queue_space)
    return affected


def submit_games(game, games, winner_side=None, *, user=None, confirm=False):
    """Result from one or more game scores. One game: its points are the score. Several (best-of):
    the score is games won and the individual game scores are kept in ``game.sets``."""
    games = [(h, a) for h, a in games if h is not None or a is not None]
    if not games:
        raise ServiceError("Enter both scores (0 or more).")
    for i, (h, a) in enumerate(games, 1):
        if h is None or a is None or h < 0 or a < 0:
            raise ServiceError(f"Enter both scores of game {i} (0 or more).")
    if len(games) == 1:
        return submit_result(game, *games[0], winner_side, user=user, confirm=confirm)
    if any(h == a for h, a in games):
        raise ServiceError("Each game of a best-of match needs a winner.")
    home = sum(h > a for h, a in games)
    return submit_result(game, home, len(games) - home, winner_side, user=user, confirm=confirm,
                         sets=[[h, a] for h, a in games])


def submit_result(game, home_score, away_score, winner_side=None, *, user=None, confirm=False, sets=None):
    _check_live(game)
    _two_sided(game)
    if home_score is None or away_score is None or home_score < 0 or away_score < 0:
        raise ServiceError("Enter both scores (0 or more).")
    t = game.stage.category.tournament
    if home_score > away_score:
        side = "H"
    elif away_score > home_score:
        side = "A"
    else:
        draws_ok = t.allow_draws and not _elimination(game)
        if winner_side in ("H", "A"):
            side = winner_side
        elif draws_ok:
            side = "D"
        else:
            raise ServiceError("Scores are tied — pick the winner (e.g. overtime or shootout).")
    queue_space = game.space if game.status == Game.Status.IN_PROGRESS else None

    def change():
        game.home_score, game.away_score = home_score, away_score
        game.sets = sets or []
        game.winner_side, game.forfeit_side = side, ""
        game.status = Game.Status.COMPLETED
        game.finished_at = timezone.now()
        game.save()

    affected = apply_change(game.stage.category, change, confirm=confirm, user=user, verb="result",
                            text=f"#{game.number} {game.home_label} {home_score}–{away_score} {game.away_label}")
    if not affected:
        _after(game, queue_space)
    return affected


def forfeit(game, forfeiting_side, *, user=None, confirm=False):
    _check_live(game)
    _two_sided(game)
    if forfeiting_side not in ("H", "A"):
        raise ServiceError("Choose which team forfeits.")
    t = game.stage.category.tournament
    queue_space = game.space if game.status == Game.Status.IN_PROGRESS else None

    def change():
        game.status = Game.Status.FORFEIT
        game.forfeit_side = forfeiting_side
        game.winner_side = "A" if forfeiting_side == "H" else "H"
        win, loss = t.forfeit_win_score, t.forfeit_loss_score
        game.home_score, game.away_score = (loss, win) if forfeiting_side == "H" else (win, loss)
        game.sets = []
        game.finished_at = timezone.now()
        game.save()

    loser = game.home_label if forfeiting_side == "H" else game.away_label
    affected = apply_change(game.stage.category, change, confirm=confirm, user=user, verb="forfeit",
                            text=f"#{game.number} forfeited by {loser}")
    if not affected:
        _after(game, queue_space)
    return affected


def cancel(game, *, user=None, confirm=False):
    if _elimination(game):
        raise ServiceError("Elimination games can't be cancelled — record a " +
                           ("result" if game.is_multi else "forfeit") + " instead.")

    def change():
        if game.stage.kind == Stage.Kind.TABLES:
            game.delete()  # its players go back to the waiting list
            return
        game.status = Game.Status.CANCELLED
        game.home_score = game.away_score = None
        game.sets = []
        game.winner_side = game.forfeit_side = ""
        game.save()

    return apply_change(game.stage.category, change, confirm=confirm, user=user, verb="cancel",
                        text=f"#{game.number} {game.matchup} cancelled")


def clear_result(game, *, user=None, confirm=False):
    def change():
        game.status = Game.Status.SCHEDULED
        game.home_score = game.away_score = None
        game.sets = []
        game.winner_side = game.forfeit_side = ""
        game.finished_at = game.started_at = None
        game.seats.update(position=None, score=None)
        game.save()

    return apply_change(game.stage.category, change, confirm=confirm, user=user, verb="clear",
                        text=f"#{game.number} result cleared")


def set_note(game, note, *, user=None):
    game.note = (note or "").strip()[:300]
    game.save(update_fields=["note"])
    touch(game.stage.category.tournament)


def swap_home(game, *, user=None):
    _two_sided(game)

    def change():
        for a, b in (("home_entry", "away_entry"), ("home_prev", "away_prev"),
                     ("home_prev_outcome", "away_prev_outcome"), ("home_team", "away_team"),
                     ("home_bye", "away_bye"), ("home_score", "away_score")):
            va, vb = getattr(game, a), getattr(game, b)
            setattr(game, a, vb)
            setattr(game, b, va)
        flip = {"H": "A", "A": "H"}
        game.winner_side = flip.get(game.winner_side, game.winner_side)
        game.forfeit_side = flip.get(game.forfeit_side, game.forfeit_side)
        game.sets = [[a, h] for h, a in game.sets]
        game.save()

    apply_change(game.stage.category, change, confirm=True, user=user, verb="swap",
                 text=f"#{game.number} home/away swapped")


def change_seats(game, teams, *, user=None):
    """Replace the players of a multi-player match (in seat order)."""
    cat = game.stage.category
    if not game.is_multi or game.has_result:
        raise ServiceError("Clear the result before changing the players.")
    seats = list(game.seats.all())
    if len(teams) != len(seats) or len({x.id for x in teams}) != len(teams):
        raise ServiceError("Pick a different player for every seat.")
    if any(x.category_id != cat.id for x in teams):
        raise ServiceError("Players must belong to this category.")
    if game.status == Game.Status.IN_PROGRESS or game.stage.kind == Stage.Kind.TABLES:
        taken = GameSeat.objects.filter(game__stage__category=cat, team__in=teams).exclude(game=game)
        playing = taken.filter(game__status=Game.Status.IN_PROGRESS)
        planned = taken.filter(game__status=Game.Status.SCHEDULED, game__stage__kind=Stage.Kind.TABLES)
        other = (playing | planned).select_related("team").first()
        if other:
            raise ServiceError(f"{other.team} is already in another match.")

    def change():
        for s, team in zip(seats, teams):
            s.team = team
            s.save(update_fields=["team"])
        game.manual_teams = True
        game.save(update_fields=["manual_teams"])

    return apply_change(cat, change, confirm=True, user=user, verb="teams",
                        text=f"#{game.number} players changed to {', '.join(x.name for x in teams)}")


def change_teams(game, home: Team, away: Team, *, user=None):
    _two_sided(game)
    if game.has_result:
        raise ServiceError("Clear the result before changing the teams.")
    if home == away:
        raise ServiceError("Pick two different teams.")
    cat = game.stage.category
    if home.category_id != cat.id or away.category_id != cat.id:
        raise ServiceError("Teams must belong to this category.")

    def change():
        game.manual_teams = True
        game.home_team, game.away_team = home, away
        game.home_bye = game.away_bye = False
        game.save()

    return apply_change(cat, change, confirm=True, user=user, verb="teams",
                        text=f"#{game.number} teams changed to {home} vs {away}")


def restore_teams(game, *, user=None):
    def change():
        game.manual_teams = False
        game.save(update_fields=["manual_teams"])

    return apply_change(game.stage.category, change, confirm=True, user=user)
