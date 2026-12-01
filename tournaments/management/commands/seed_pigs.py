"""Create a Pass the Pigs demo in the middle of its open tables: `python manage.py seed_pigs`."""
import random
from datetime import date

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db import transaction

from tournaments.models import Game, Space, Team, Tournament, Venue
from tournaments.services import publishing, results, scheduling, structure, tables, transitions

NAMES = ["Anna", "Bram", "Carla", "Daan", "Eva", "Floor", "Gijs", "Hanna", "Ivo", "Jasmijn", "Koen", "Lotte", "Mees",
         "Nina", "Otto", "Puck", "Quinten", "Roos", "Sem", "Tess", "Umar", "Vera"]


def play_table(game, rng):
    """Enter a believable result: the winner passes 100."""
    seats = list(game.seats.all())
    rng.shuffle(seats)
    scores = sorted(rng.sample(range(20, 100), len(seats) - 1), reverse=True)
    outcome = {s.id: (i + 1, score) for i, (s, score) in enumerate(zip(seats, [rng.randint(100, 115), *scores]))}
    results.submit_positions(game, outcome)


def live(tournament):
    return Game.objects.filter(stage__category__tournament=tournament, status=Game.Status.IN_PROGRESS)


class Command(BaseCommand):
    help = "Create a Pass the Pigs demo (user: demo / demo-pass-123)."

    def add_arguments(self, parser):
        parser.add_argument("--people", type=int, default=len(NAMES))
        parser.add_argument("--tables", type=int, default=5)
        parser.add_argument("--matches", type=int, default=5, help="Matches per player.")
        parser.add_argument("--finish", action="store_true", help="Play the whole tournament to the end.")

    @transaction.atomic
    def handle(self, *args, people, matches, finish=False, **opts):
        rng = random.Random(7)
        user, created = User.objects.get_or_create(username="demo", defaults={"email": "demo@example.com"})
        if created:
            user.set_password("demo-pass-123")
            user.save()
        Tournament.objects.filter(slug="pass-the-pigs-demo").delete()
        t = Tournament.objects.create(name="Pass the Pigs demo", slug="pass-the-pigs-demo", sport="pass_the_pigs",
                                      start_date=date.today(), end_date=date.today(), owner=user)
        cat = structure.create_default_category(t)
        for i in range(people):
            Team.objects.create(category=cat, name=NAMES[i] if i < len(NAMES) else f"Player {i + 1}", order=i)
        structure.apply_format(cat, "tables", {"matches": matches, "finalists": 16})
        venue = Venue.objects.create(tournament=t, name="Clubhouse")
        for i in range(1, opts["tables"] + 1):
            Space.objects.create(venue=venue, name=f"Table {i}", order=i)
        publishing.publish(t)

        stage = structure.tables_stage(cat)
        scheduling.fill_free(t, force=True)
        n = 0
        while live(t).exists() and (finish or n < 2 * opts["tables"]):
            play_table(rng.choice(list(live(t))), rng)
            n += 1
        if finish:
            stage.refresh_from_db()
            tables.close(stage, min(16, len(tables.qualifier_pool(stage))), user)
            transitions.advance(stage, user)
            scheduling.fill_free(t)
            while live(t).exists():
                play_table(rng.choice(list(live(t))), rng)
                scheduling.fill_free(t)
            t.refresh_from_db()
            transitions.finish(t, user)
        self.stdout.write(self.style.SUCCESS(
            f"Demo ready: log in as demo / demo-pass-123 and open /manage/{t.slug}/queue/ (public: /t/{t.slug}/)"))
