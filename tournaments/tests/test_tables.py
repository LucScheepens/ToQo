"""Open tables and table knockouts: four players per match."""
import io
import json
import random
from collections import Counter

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from engine.tables import Person, draw_group, next_table_size, table_knockout, table_standings
from tournaments.management.commands.seed_pigs import live, play_table
from tournaments.models import Entry, Game, Team, Tournament
from tournaments.services import publishing, results, scheduling, structure, tables, transitions
from tournaments.services.common import ServiceError
from tournaments.services.resolution import stage_status
from tournaments.services.standings import category_final_standings, pool_standings

from .helpers import add_venue, make_tournament


class EngineTests(SimpleTestCase):
    def sizes(self, n, free):
        out = []
        while free and (size := next_table_size(n, free)):
            out.append(size)
            n, free = n - size, free - 1
        return out, n

    def test_table_sizes(self):
        self.assertEqual(self.sizes(16, 4), ([4, 4, 4, 4], 0))
        self.assertEqual(self.sizes(18, 5), ([5, 5, 4, 4], 0))
        self.assertEqual(self.sizes(21, 5), ([5, 4, 4, 4, 4], 0))
        self.assertEqual(self.sizes(23, 5), ([5, 5, 5, 4, 4], 0))
        self.assertEqual(self.sizes(30, 5), ([4] * 5, 10))  # fives wouldn't seat everyone anyway
        self.assertEqual(self.sizes(3, 5), ([], 3))

    def test_draw_prefers_least_played_and_new_opponents(self):
        people = [Person(i, played=1, last_match=i // 4) for i in range(8)]
        for p in people:
            p.met = Counter({q.id: 1 for q in people if q.last_match == p.last_match and q is not p})
        people.append(Person(99, played=0))
        for seed in range(10):
            group = draw_group(people, 4, random.Random(seed))
            self.assertIn(99, [p.id for p in group])
            self.assertLessEqual(max(Counter(p.last_match for p in group).values()), 2)

    def test_knockout_shapes(self):
        for n in range(4, 41):
            ts = table_knockout(n)
            self.assertEqual(sum(len(t.seats) for t in ts if t.round == 1), n)
            self.assertEqual([t.key for t in ts if t.key == "F"], ["F"])
            self.assertTrue(all(2 < len(t.seats) <= 5 for t in ts), n)
            for t in ts:
                if t.round > 1 and t.key != "F":
                    self.assertEqual(len({s[1] for s in t.seats}), len(t.seats), n)

    def test_standings_count_only_first_matches(self):
        m = [[("a", 1, 100), ("b", 2, 50)], [("b", 1, 100), ("a", 2, 10)], [("c", 1, 100), ("a", 2, 90)]]
        rows = table_standings(["a", "b", "c"], m, [4, 3], limit=1)
        self.assertEqual([(r.team, r.pts, r.gp, r.counted) for r in rows],
                         [("a", 4, 3, 1), ("c", 4, 1, 1), ("b", 3, 2, 1)])
        self.assertTrue(rows[0].tie_unresolved and rows[1].tie_unresolved)
        self.assertEqual(table_standings(["a", "b", "c"], m, [4, 3])[0].team, "a")
        # average first: c's single win beats a's 4+3+3
        self.assertEqual(table_standings(["a", "b", "c"], m, [4, 3], ["average"])[0].team, "c")


class PigsCase(TestCase):
    n_people, n_tables, params = 18, 5, {"finalists": 8}

    def setUp(self):
        self.t, self.cat = make_tournament(self.n_people, sport="pass_the_pigs")
        structure.apply_format(self.cat, "tables", self.params)
        add_venue(self.t, self.n_tables)
        publishing.publish(self.t)
        self.stage = structure.tables_stage(self.cat)
        self.rng = random.Random(1)

    def live(self):
        return list(live(self.t).prefetch_related("seats__team").order_by("id"))

    def play(self, game):
        play_table(Game.objects.get(pk=game.pk), self.rng)

    def finish_live(self):
        self.t.auto_queue = False
        self.t.save()
        for g in self.live():
            self.play(g)

    def rows(self):
        self.stage.refresh_from_db()
        return pool_standings(self.stage.pools.get())


class OpenTablesTests(PigsCase):
    def test_everyone_seated_once(self):
        self.assertEqual(self.t.schedule_mode, Tournament.ScheduleMode.QUEUE)
        scheduling.fill_free(self.t)
        games = self.live()
        self.assertEqual(sorted(len(g.team_ids) for g in games), [4, 4, 5, 5])
        ids = [i for g in games for i in g.team_ids]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIsNone(tables.draw_any(self.t, 1, force=True))

    def test_points_by_position(self):
        scheduling.fill_free(self.t)
        g = next(g for g in self.live() if len(g.team_ids) == 5)
        seats = g.seat_list
        results.submit_positions(g, {s.id: (i, None) for i, s in enumerate(reversed(seats), 1)})
        pts = {r.team.id: r.pts for r in self.rows()}
        self.assertEqual([pts[s.team_id] for s in reversed(seats)], [4, 3, 2, 1, 1])

    def test_shared_places(self):
        scheduling.fill_free(self.t)
        four = next(g for g in self.live() if len(g.team_ids) == 4)
        a, b, c, d = four.seat_list
        # typed as 1, 2, 3, 3: both tied players become last
        results.submit_positions(four, {a.id: (1, None), b.id: (2, None), c.id: (3, None), d.id: (3, None)})
        self.assertEqual([s.position for s in Game.objects.get(pk=four.pk).seat_list], [1, 2, 4, 4])
        # from equal scores, at a table of five
        five = next(g for g in self.live() if len(g.team_ids) == 5)
        scores = [104, 0, 61, 0, 30]
        results.submit_positions(five, {s.id: (None, x) for s, x in zip(five.seat_list, scores)})
        self.assertEqual([s.position for s in Game.objects.get(pk=five.pk).seat_list], [1, 5, 2, 5, 3])
        pts = {r.team.id: r.pts for r in self.rows()}
        self.assertEqual([pts[s.team_id] for s in four.seat_list], [4, 3, 1, 1])
        self.assertEqual([pts[s.team_id] for s in five.seat_list], [4, 1, 3, 1, 2])

    def test_positions_validated_and_derived_from_scores(self):
        scheduling.fill_free(self.t)
        g = self.live()[0]
        seats = g.seat_list
        for bad in ({}, {seats[0].id: (1, None)}, {s.id: (i + 2, None) for i, s in enumerate(seats)},
                    {s.id: (None, 50 if i else None) for i, s in enumerate(seats)}):
            with self.assertRaises(ServiceError):
                results.submit_positions(g, bad)
        results.submit_positions(g, {s.id: (None, 10 * i) for i, s in enumerate(seats)})
        g = Game.objects.get(pk=g.pk)
        self.assertEqual(g.winner, seats[-1].team)
        with self.assertRaises(ServiceError):
            results.submit_result(g, 1, 0)

    def test_waits_for_new_opponents(self):
        """A lone finished table isn't redrawn with the same people; the second one mixes them."""
        Team.objects.filter(name__in=["Team 17", "Team 18"]).update(present=False)  # 16 people, 4 tables in use
        scheduling.fill_free(self.t)
        first, second, *_ = self.live()
        self.play(first)
        self.assertEqual(len(self.live()), 3)
        self.play(second)
        new = [g for g in self.live() if g.id > second.id and g.index > 4]
        self.assertEqual(len(new), 2)
        for g in new:
            self.assertEqual(len(g.team_ids & first.team_ids), 2)
            self.assertEqual(len(g.team_ids & second.team_ids), 2)

    def test_walk_in_and_leaving_keep_results(self):
        scheduling.fill_free(self.t)
        g = self.live()[0]
        self.play(g)
        before = {r.team.id: r.pts for r in self.rows()}
        structure.bulk_add_teams(self.cat, "Late Larry")
        structure.teams_changed(self.cat)
        tables.set_present(g.seats.first().team, False)
        after = {r.team.id: r.pts for r in self.rows()}
        self.assertEqual(len(after), self.n_people + 1)
        self.assertEqual({k: after[k] for k in before}, before)
        for a in tables.attendees(self.stage):
            self.assertEqual(a.state == "away", not a.team.present)

    def test_hand_made_match_and_discard(self):
        people = list(self.cat.teams.all()[:4])
        g = tables.make_match(self.stage, people)
        with self.assertRaises(ServiceError):
            tables.make_match(self.stage, people[:2] + list(self.cat.teams.all()[8:10]))
        self.assertEqual([x.id for x in scheduling.ready_games(self.t)], [g.id])
        results.cancel(g)
        self.assertFalse(Game.objects.filter(pk=g.pk).exists())
        tables.make_match(self.stage, people)

    def test_close_advance_and_correction(self):
        scheduling.fill_free(self.t)
        self.assertRaises(ServiceError, tables.close, self.stage, 8)
        self.finish_live()
        gone = self.rows()[0].team
        tables.set_present(gone, False)
        self.stage.refresh_from_db()
        tables.close(self.stage, 10)
        self.assertEqual(stage_status(self.stage), "complete")
        transitions.advance(self.stage)
        ko = self.cat.stages.last()
        entries = list(Entry.objects.filter(pool__stage=ko))
        self.assertEqual(len(entries), 10)
        self.assertNotIn(gone.id, [e.team_id for e in entries])
        self.assertEqual([len(g.team_ids) for g in ko.games.order_by("id")], [5, 5, 0])
        # a knockout result, then a correction of the open tables that would undo it needs confirmation
        first = ko.games.order_by("id").first()
        tied = {s.id: (1 if i < 2 else 3, None) for i, s in enumerate(first.seat_list)}
        self.assertRaisesMessage(ServiceError, "can't be shared", results.submit_positions, first, tied)
        tied = {s.id: (min(i + 1, 3), None) for i, s in enumerate(first.seat_list)}  # 1, 2, then a shared last
        results.submit_positions(first, tied)
        self.assertEqual(sorted(s.position for s in first.seats.all()), [1, 2, 5, 5, 5])
        g = self.stage.games.order_by("id").first()
        flipped = {s.id: (len(g.seat_list) + 1 - s.position, None) for s in g.seat_list}
        self.assertTrue(results.submit_positions(g, flipped))
        self.assertTrue(ko.games.filter(status=Game.Status.COMPLETED).exists())
        self.assertTrue(tables.reopen(self.stage))
        self.stage.refresh_from_db()
        self.assertIsNotNone(self.stage.closed_at)

    def test_knockout_to_final(self):
        scheduling.fill_free(self.t)
        self.finish_live()
        tables.close(self.stage, 16)
        transitions.advance(self.stage)
        ko = self.cat.stages.last()
        for r in (1, 2, 3):
            games = list(ko.games.filter(round=r))
            self.assertTrue(all(g.teams_known for g in games))
            for g in games:
                self.play(g)
        final = ko.games.get(code="F")
        placed = category_final_standings(self.cat)
        self.assertEqual([x[1].id for x in placed[:4]], [s.team_id for s in final.ranked_seats])
        self.assertEqual(len(placed), self.n_people)
        self.assertEqual(len({x[1].id for x in placed}), self.n_people)
        # changing a semifinal that feeds the played final needs confirmation and then clears it
        semi = ko.games.filter(round=2).first()
        flipped = {s.id: (len(semi.seat_list) + 1 - s.position, None) for s in semi.seat_list}
        self.assertTrue(results.submit_positions(semi, flipped))
        self.assertFalse(results.submit_positions(semi, flipped, confirm=True))
        final.refresh_from_db()
        self.assertEqual(final.status, Game.Status.SCHEDULED)
        self.assertFalse(final.seats.filter(position__isnull=False).exists())


class TargetTests(PigsCase):
    n_people, n_tables, params = 18, 4, {"matches": 3, "finalists": 0}

    def test_everyone_reaches_the_target_and_it_stops(self):
        for n in (9, 13, 18):  # also awkward numbers
            Team.objects.filter(category=self.cat).update(present=True)
            Team.objects.filter(category=self.cat, order__gt=n).update(present=False)
            Game.objects.filter(stage=self.stage).delete()
            scheduling.fill_free(self.t)
            for _ in range(100):
                games = self.live()
                if not games:
                    break
                self.play(self.rng.choice(games))
            rows = [r for r in self.rows() if r.team.present]
            self.assertEqual({r.counted for r in rows}, {3}, n)
            self.assertLessEqual(sum(r.gp - 3 for r in rows), 3, n)  # only to fill the last table
            self.assertTrue(tables.board(self.stage)["all_done"])
        tables.close(self.stage)
        self.assertTrue(transitions.all_complete(self.t))


class PageTests(TestCase):
    def check_pages(self, t):
        cat, game = t.categories.first(), Game.objects.filter(stage__category__tournament=t).first()
        names = ["m_dashboard", "m_settings", "m_teams", "m_format", "m_schedule", "m_standings", "m_queue", "m_review",
                 "public_home", "public_teams", "public_schedule", "public_standings", "api_tournament",
                 "api_schedule", "api_standings"]
        urls = [reverse(n, args=[t.slug]) for n in names] + [
            reverse("m_schedule", args=[t.slug]) + "?view=setup", reverse("m_schedule", args=[t.slug]) + "?view=grid",
            reverse("m_format_category", args=[t.slug, cat.id]), reverse("m_game", args=[t.slug, game.id]),
            reverse("public_team", args=[t.slug, cat.teams.first().id]),
            reverse("public_schedule", args=[t.slug]) + f"?team={cat.teams.first().id}",
            *[reverse("m_stage", args=[t.slug, s.id]) for s in cat.stages.all()],
            *[reverse("m_game", args=[t.slug, g.id]) for g in Game.objects.filter(stage=cat.stages.last())[:2]]]
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_mid_event_and_finished(self):
        for args in ([], ["--finish"]):
            call_command("seed_pigs", *args, stdout=io.StringIO())
            t = Tournament.objects.get(slug="pass-the-pigs-demo")
            self.client.login(username="demo", password="demo-pass-123")
            self.check_pages(t)
        self.assertEqual(t.status, Tournament.Status.COMPLETED)

    def test_run_through_the_ui(self):
        call_command("seed_pigs", "--matches", "2", stdout=io.StringIO())
        t = Tournament.objects.get(slug="pass-the-pigs-demo")
        cat = t.categories.get()
        stage = structure.tables_stage(cat)
        self.client.login(username="demo", password="demo-pass-123")
        queue = reverse("m_queue", args=[t.slug])

        self.client.post(queue, {"action": "add_person", "stage": stage.id, "name": " Late  Larry "})
        larry = cat.teams.get(name="Late Larry")
        self.client.post(queue, {"action": "present", "team": larry.id, "on": "0"})
        self.client.post(queue, {"action": "add_person", "stage": stage.id, "name": "late larry"})
        larry.refresh_from_db()
        self.assertTrue(larry.present)

        rng = random.Random(3)
        for _ in range(60):
            self.client.post(queue, {"action": "fill_all"})
            game = live(t).first()
            if not game:
                break
            seats = list(game.seats.all())
            rng.shuffle(seats)
            data = {"action": "result", **{f"pos_{s.id}": i for i, s in enumerate(seats, 1)}}
            self.client.post(reverse("m_game", args=[t.slug, game.id]), data)
            game.refresh_from_db()
            self.assertEqual(game.status, Game.Status.COMPLETED)
        self.assertContains(self.client.get(queue), "You can close the tables")
        first = cat.teams.first()
        self.client.post(reverse("m_teams", args=[t.slug]), {"action": "delete", "id": first.id})
        self.assertTrue(cat.teams.filter(pk=first.pk).exists())

        self.client.post(queue, {"action": "close_tables", "stage": stage.id, "finalists": "8"})
        stage.refresh_from_db()
        self.assertIsNotNone(stage.closed_at)
        advance = reverse("m_advance", args=[t.slug, stage.id])
        self.assertContains(self.client.get(advance), "pts")
        self.client.post(advance, {"checked": "1"})
        ko = cat.stages.last()
        game = ko.games.order_by("id").first()
        body = {"players": [{"team": s.team_id, "position": i} for i, s in enumerate(game.seats.all(), 1)]}
        res = self.client.post(reverse("api_result", args=[t.slug, game.id]), json.dumps(body), "application/json")
        self.assertEqual(res.status_code, 200, res.content)
        final = ko.games.get(code="F")
        self.assertEqual(final.seats.filter(team__isnull=False).count(), 2)

    def test_new_tournament_is_ready_for_tables(self):
        call_command("seed_pigs", stdout=io.StringIO())
        self.client.login(username="demo", password="demo-pass-123")
        self.client.post(reverse("m_new"), {"name": "NK Biggen", "sport": "pass_the_pigs", "visibility": "public",
                                            "start_date": "2026-12-12", "end_date": "2026-12-12"})
        t = Tournament.objects.get(slug="nk-biggen")
        cat = t.categories.get()
        self.assertEqual([s.kind for s in cat.stages.all()], ["tables", "tko"])
        self.client.post(reverse("m_teams", args=[t.slug]), {"action": "bulk", "names": "A\nB\nC\nD\nE"})
        self.assertEqual(Entry.objects.filter(pool__stage__category=cat, team__isnull=False).count(), 5)
        self.assertEqual(publishing.validate(t)[0], [])
        stage = structure.tables_stage(cat)
        self.client.post(reverse("m_stage", args=[t.slug, stage.id]),
                         {"action": "settings", "name": "Voorronde", "points": "5, 3, 1, 0", "matches": "4"})
        stage.refresh_from_db()
        self.assertEqual(stage.config, {"points": [5, 3, 1, 0], "matches": 4})
