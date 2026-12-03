"""Acceptance tests for the pure scheduling engine and standings.

These need no database, so they run with either
    python manage.py test tests
or  python -m unittest tests.test_engine
"""
import unittest
from collections import Counter

from scheduling.engine import (FIXED, SCRAMBLE, FixedTeam, LockedMatch, ScheduleRequest,
                               check_feasibility, compute_slots, generate_schedule,
                               pair_key, validate_matches)
from scoring.standings import (POINTS_WINNING, GameResult, compute_rows, rank_points,
                               rank_win_loss, validate_score)


def make_teams(n):
    return [FixedTeam(id=t, players=(t * 10 + 1, t * 10 + 2)) for t in range(1, n + 1)]


def assert_no_overlap(tc, result):
    seen_players, seen_courts = set(), set()
    for m in result.matches:
        tc.assertNotIn((m.slot, m.court), seen_courts)
        seen_courts.add((m.slot, m.court))
        tc.assertEqual(len(m.players), 4)
        for p in m.players:
            tc.assertNotIn((m.slot, p), seen_players)
            seen_players.add((m.slot, p))


class FeasibilityTests(unittest.TestCase):
    def test_slots_formula(self):
        self.assertEqual(compute_slots(90, 15), 6)
        self.assertEqual(compute_slots(90, 20), 4)

    def test_ten_teams_six_courts_concurrency(self):
        r = check_feasibility(FIXED, 10, 6, 6, 5)
        self.assertTrue(r.ok)
        self.assertEqual(r.concurrency, 5)
        self.assertEqual(r.required_matches, 25)
        self.assertEqual(r.min_slots_needed, 5)

    def test_four_teams_six_games_needs_repeats(self):
        r = check_feasibility(FIXED, 4, 2, 10, 6, allow_opponent_repeats=False)
        self.assertFalse(r.ok)
        self.assertTrue(any("distinct opponents" in e for e in r.errors))
        self.assertTrue(r.options)
        self.assertTrue(check_feasibility(FIXED, 4, 2, 10, 6, allow_opponent_repeats=True).ok)

    def test_scramble_no_repeat_rejected(self):
        r = check_feasibility(SCRAMBLE, 8, 2, 6, 5, False, False)
        self.assertFalse(r.ok)

    def test_time_window_rejected(self):
        r = check_feasibility(FIXED, 10, 6, 3, 5, allow_opponent_repeats=True)
        self.assertFalse(r.ok)


class FixedDoublesTests(unittest.TestCase):
    def test_ten_team_tournament_six_courts(self):
        req = ScheduleRequest(mode=FIXED, slots=6, courts=[1, 2, 3, 4, 5, 6], game_target=5,
                              teams=make_teams(10), seed=3)
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        self.assertEqual(len(res.matches), 25)
        per_slot = Counter(m.slot for m in res.matches)
        self.assertTrue(all(c <= 5 for c in per_slot.values()))
        self.assertEqual(max(per_slot.values()), 5)
        assert_no_overlap(self, res)
        self.assertTrue(all(g == 5 for g in res.games.values()))
        opp = Counter(pair_key(m.team1, m.team2) for m in res.matches)
        self.assertTrue(all(c == 1 for c in opp.values()))

    def test_odd_team_round_robin_fair_byes(self):
        req = ScheduleRequest(mode=FIXED, slots=5, courts=[1, 2], game_target=4,
                              teams=make_teams(5))
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        self.assertEqual(len(res.matches), 10)
        bye_counts = Counter(t for idle in res.byes.values() for t in idle)
        self.assertEqual(set(bye_counts.values()), {1})   # each team idles once
        self.assertTrue(all(g == 4 for g in res.games.values()))

    def test_repeats_used_only_when_allowed(self):
        base = dict(mode=FIXED, slots=8, courts=[1, 2], game_target=6, teams=make_teams(4))
        self.assertFalse(generate_schedule(ScheduleRequest(**base)).ok)
        res = generate_schedule(ScheduleRequest(**base, allow_opponent_repeats=True))
        self.assertTrue(res.ok, res.diagnostics)
        self.assertTrue(all(g == 6 for g in res.games.values()))
        assert_no_overlap(self, res)

    def test_more_than_twelve_games(self):
        req = ScheduleRequest(mode=FIXED, slots=20, courts=[1, 2, 3], game_target=15,
                              teams=make_teams(6), allow_opponent_repeats=True)
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        self.assertTrue(all(g == 15 for g in res.games.values()))

    def test_locked_matches_kept(self):
        teams = make_teams(4)
        locked = [LockedMatch(slot=0, court=1, side1=teams[0].players,
                              side2=teams[1].players, team1=1, team2=2)]
        req = ScheduleRequest(mode=FIXED, slots=4, courts=[1, 2], game_target=3,
                              teams=teams, locked=locked)
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        kept = [m for m in res.matches if m.locked]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0].slot, kept[0].court), (0, 1))
        self.assertTrue(all(g == 3 for g in res.games.values()))

    def test_seed_is_reproducible(self):
        req = lambda: ScheduleRequest(mode=FIXED, slots=6, courts=[1, 2, 3], game_target=4,
                                      teams=make_teams(7), seed=42)
        a, b = generate_schedule(req()), generate_schedule(req())
        self.assertEqual([(m.slot, m.court, m.team1, m.team2) for m in a.matches],
                         [(m.slot, m.court, m.team1, m.team2) for m in b.matches])


class ScrambleTests(unittest.TestCase):
    def test_eight_player_scramble_five_games(self):
        req = ScheduleRequest(mode=SCRAMBLE, slots=6, courts=[1, 2, 3], game_target=5,
                              players=list(range(1, 9)), allow_opponent_repeats=True,
                              allow_partner_repeats=False)
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        self.assertEqual(len(res.matches), 10)
        self.assertTrue(all(g == 5 for g in res.games.values()))
        assert_no_overlap(self, res)
        partners = Counter()
        for m in res.matches:
            partners[pair_key(*m.side1)] += 1
            partners[pair_key(*m.side2)] += 1
        self.assertTrue(all(c == 1 for c in partners.values()))

    def test_odd_scramble_idle_rotation(self):
        req = ScheduleRequest(mode=SCRAMBLE, slots=6, courts=[1, 2], game_target=4,
                              players=list(range(1, 10)), allow_opponent_repeats=True,
                              allow_partner_repeats=True)
        res = generate_schedule(req)
        self.assertTrue(res.ok, res.diagnostics)
        self.assertEqual(len(res.matches), 9)
        self.assertTrue(all(g == 4 for g in res.games.values()))
        assert_no_overlap(self, res)

    def test_week_two_uses_history(self):
        players = list(range(1, 9))
        w1 = generate_schedule(ScheduleRequest(
            mode=SCRAMBLE, slots=6, courts=[1, 2], game_target=6, players=players,
            allow_opponent_repeats=True, allow_partner_repeats=False))
        self.assertTrue(w1.ok, w1.diagnostics)
        hist_p, hist_o = Counter(), Counter()
        for m in w1.matches:
            hist_p[pair_key(*m.side1)] += 1
            hist_p[pair_key(*m.side2)] += 1
            for a in m.side1:
                for b in m.side2:
                    hist_o[pair_key(a, b)] += 1
        w2 = generate_schedule(ScheduleRequest(
            mode=SCRAMBLE, slots=6, courts=[1, 2], game_target=5, players=players,
            allow_opponent_repeats=True, allow_partner_repeats=True,
            history_partners=hist_p, history_opponents=hist_o))
        self.assertTrue(w2.ok, w2.diagnostics)
        self.assertTrue(all(g == 5 for g in w2.games.values()))


class ValidationTests(unittest.TestCase):
    def test_manual_edit_double_booking_rejected(self):
        from scheduling.engine import DraftMatch
        teams = make_teams(4)
        ms = [DraftMatch(0, 1, teams[0].players, teams[1].players, 1, 2),
              DraftMatch(0, 2, teams[0].players, teams[2].players, 1, 3)]
        errs = validate_matches(ms, FIXED, teams=teams)
        self.assertTrue(any("already playing" in e for e in errs))


class StandingsTests(unittest.TestCase):
    def test_score_rules(self):
        self.assertEqual(validate_score(11, 9), [])
        self.assertEqual(validate_score(13, 11), [])
        self.assertTrue(validate_score(11, 10))
        self.assertTrue(validate_score(15, 11))
        self.assertTrue(validate_score(9, 7))
        self.assertTrue(validate_score(-1, 11))
        self.assertTrue(validate_score(11, 11))
        self.assertEqual(validate_score(15, 12, win_score=15, win_by=1), [])

    def test_ranks_and_ties(self):
        names = {1: "A", 2: "B", 3: "C", 4: "D"}
        results = [GameResult((1,), (2,), 11, 5), GameResult((3,), (4,), 11, 5)]
        wl = rank_win_loss(compute_rows(names, results))
        self.assertEqual([(r.name, r.rank) for r in wl], [("A", 1), ("C", 1), ("B", 3), ("D", 3)])

    def test_scramble_credits_both_partners_and_points_modes(self):
        names = {1: "Ann", 2: "Bo", 3: "Cy", 4: "Di"}
        results = [GameResult((1, 2), (3, 4), 11, 9), GameResult((1, 3), (2, 4), 4, 11)]
        rows = {r.entrant: r for r in compute_rows(names, results)}
        self.assertEqual((rows[1].wins, rows[1].losses, rows[1].points_for), (1, 1, 15))
        self.assertEqual(rows[2].wins, 2)
        pts = rank_points(compute_rows(names, results))
        self.assertEqual(pts[0].name, "Bo")
        win_pts = rank_points(compute_rows(names, results), POINTS_WINNING)
        self.assertEqual(win_pts[0].winning_points, 22)


if __name__ == "__main__":
    unittest.main()
