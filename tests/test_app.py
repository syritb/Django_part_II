"""Django integration tests (database + views).  Run:  python manage.py test"""
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile
from competitions import services
from competitions.models import (Competition, Court, Invitation, Match, Organization,
                                 OrganizationMembership, Registration, Score, Session)
from scheduling import services as sched
from scoring import services as scoring

User = get_user_model()


def make_user(name, gender="M", skill="intermediate"):
    u = User.objects.create_user(name, f"{name}@example.com", "pw-Test-12345")
    Profile.objects.update_or_create(user=u, defaults={"display_name": name.title(), "gender": gender,
                                                       "skill": skill})
    return u


class Base(TestCase):
    def setUp(self):
        self.director = make_user("director")
        self.coadmin = make_user("coadmin")
        self.org = Organization.objects.create(name="Org", slug="org")
        OrganizationMembership.objects.create(user=self.director, organization=self.org, role="director")
        OrganizationMembership.objects.create(user=self.coadmin, organization=self.org, role="coadmin")

    def competition(self, division=Competition.Division.MIXED_SCRAMBLE, kind="league", players=8,
                    courts=2, target=5, **extra):
        day = timezone.localdate() + timedelta(days=3)
        extra.setdefault("auto_scramble_target", False)
        c = Competition.objects.create(organization=self.org, name="Test", kind=kind, division=division,
                                       skill="intermediate", start_date=day, num_weeks=1,
                                       allow_opponent_repeats=True, **extra)
        for i in range(courts):
            Court.objects.create(competition=c, name=f"C{i + 1}", order=i)
        Session.objects.create(competition=c, week_number=1, date=day, start_time=time(18, 0),
                               end_time=time(19, 30), slot_minutes=15, game_target=target)
        for i in range(players):
            Registration.objects.create(competition=c, display_name=f"P{i}", gender="MF"[i % 2],
                                        skill="intermediate", added_by_admin=True)
        return c


class InviteTests(Base):
    def test_join_expiry_duplicate_and_capacity(self):
        comp = self.competition(players=0, capacity=1)
        inv, raw = Invitation.create(comp, self.director, days=1)
        self.assertNotEqual(inv.token_digest, raw)              # only the digest is stored
        player = make_user("p1")
        services.join_competition(player, inv)
        with self.assertRaises(services.ServiceError):          # duplicate
            services.join_competition(player, inv)
        with self.assertRaises(services.ServiceError):          # capacity
            services.join_competition(make_user("p2"), inv)
        inv.expires_at = timezone.now() - timedelta(seconds=1)
        inv.save()
        comp.capacity = 10
        comp.save()
        with self.assertRaises(services.ServiceError):          # expired
            services.join_competition(make_user("p3"), inv)

    def test_gender_eligibility_is_explicit(self):
        comp = self.competition(division=Competition.Division.GENDER_SCRAMBLE, players=0, gender_division="F")
        inv, _ = Invitation.create(comp, self.director)
        with self.assertRaises(services.ServiceError):
            services.join_competition(make_user("bob", gender="M"), inv)
        services.join_competition(make_user("ann", gender="F"), inv)


class PermissionTests(Base):
    def test_player_cannot_use_admin_actions_and_spectator_sees_no_contacts(self):
        comp = self.competition()
        player = make_user("player")
        self.client.force_login(player)
        r = self.client.post(reverse("competitions:add_player", args=[comp.pk]), {"display_name": "X",
                                                                                  "skill": "intermediate"})
        self.assertEqual(r.status_code, 403)
        self.client.logout()
        r = self.client.get(reverse("competitions:board", args=[comp.public_slug]))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "@example.com")

    def test_coadmin_has_equal_rights(self):
        comp = self.competition()
        self.client.force_login(self.coadmin)
        r = self.client.get(reverse("competitions:detail", args=[comp.pk]) + "?tab=settings")
        self.assertEqual(r.status_code, 200)

    def test_health(self):
        self.assertEqual(self.client.get("/healthz").json()["status"], "ok")


class ScheduleLifecycleTests(Base):
    def test_generate_publish_and_stale_publish_rejected(self):
        comp = self.competition()
        session = comp.sessions.get()
        result = sched.generate_session(session, self.director)
        self.assertTrue(result.ok, result.diagnostics)
        self.assertEqual(comp.matches.filter(status="draft").count(), 10)
        v = sched.publish(comp, self.director, 0)
        self.assertEqual(v, 1)
        self.assertEqual(comp.matches.filter(status="scheduled").count(), 10)
        sched.generate_session(session, self.director)
        with self.assertRaises(services.ServiceError):
            sched.publish(comp, self.director, 0)  # stale version

    def test_repair_keeps_completed_scores(self):
        comp = self.competition()
        session = comp.sessions.get()
        sched.generate_session(session, self.director)
        sched.publish(comp, self.director, 0)
        first = comp.matches.order_by("round_number", "court__order").first()
        scoring.submit_score(first, self.director, 11, 7, first.version)
        sched.generate_session(session, self.director)
        comp.refresh_from_db()
        sched.publish(comp, self.director, comp.schedule_version)
        first.refresh_from_db()
        self.assertEqual(first.status, Match.Status.FINAL)
        self.assertEqual(first.score.score1, 11)


class ScoringTests(Base):
    def setUp(self):
        super().setUp()
        self.comp = self.competition()
        sched.generate_session(self.comp.sessions.get(), self.director)
        sched.publish(self.comp, self.director, 0)
        self.match = self.comp.matches.first()
        self.player = make_user("pl")
        reg = self.match.participants.first().registration
        reg.user = self.player
        reg.save()

    def test_player_scoring_toggle(self):
        with self.assertRaises(services.ServiceError):
            scoring.submit_score(self.match, self.player, 11, 5, self.match.version)
        self.comp.allow_player_scores = True
        self.comp.save()
        self.match.competition.refresh_from_db()
        scoring.submit_score(self.match, self.player, 11, 5, self.match.version)
        self.match.refresh_from_db()
        with self.assertRaises(services.ServiceError):        # duplicate from a player
            scoring.submit_score(self.match, self.player, 11, 6, self.match.version)

    def test_stale_version_and_rules(self):
        with self.assertRaises(services.ServiceError):
            scoring.submit_score(self.match, self.director, 11, 10, self.match.version)   # win by 2
        scoring.submit_score(self.match, self.director, 11, 4, self.match.version)
        with self.assertRaises(services.ServiceError):
            scoring.submit_score(self.match, self.director, 11, 6, 1, reason="fix")       # stale

    def test_void_removes_from_standings(self):
        scoring.submit_score(self.match, self.director, 11, 4, self.match.version)
        self.assertEqual(scoring.standings_payload(self.comp)["games_counted"], 1)
        scoring.void_score(self.match, self.director, "entered on wrong court")
        self.assertEqual(scoring.standings_payload(self.comp)["games_counted"], 0)
        self.assertEqual(Score.objects.get(match=self.match).status, Score.Status.VOID)

    def test_tournament_is_admin_only(self):
        comp = self.competition(kind="tournament", allow_player_scores=True)
        self.assertFalse(comp.players_can_score)
