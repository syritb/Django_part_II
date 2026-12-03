"""
Safe demo data:  python manage.py seed_demo
Creates an organization, a director, a co-admin, two player logins, and two
competitions (a 10-team mixed doubles tournament on 6 courts and an 8-player
mixed scramble league with 6 then 5 games). No real people or contact info.

Passwords are random unless you pass --password. They are printed ONCE.
"""
import secrets
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Profile
from competitions import services
from competitions.models import (Competition, Court, Invitation, Organization, OrganizationMembership,
                                 Registration, Session)
from scheduling import services as sched
from scoring import services as scoring

WOMEN = ["Ava", "Bella", "Cora", "Dana", "Eve", "Faye", "Gia", "Hana", "Iris", "Jade"]
MEN = ["Ari", "Ben", "Cal", "Dev", "Eli", "Finn", "Gus", "Hal", "Ike", "Jon"]
SLUG = "waco-pickleball-demo"


class Command(BaseCommand):
    help = "Create safe demo data for CourtFlow."

    def add_arguments(self, parser):
        parser.add_argument("--password", help="Password for all demo logins (default: random).")
        parser.add_argument("--reset", action="store_true", help="Delete existing demo data first.")

    def handle(self, *args, **opts):
        User = get_user_model()
        if Organization.objects.filter(slug=SLUG).exists():
            if not opts["reset"]:
                raise CommandError("Demo data already exists. Re-run with --reset to rebuild it.")
            org = Organization.objects.get(slug=SLUG)
            for comp in org.competitions.all():
                comp.matches.all().delete()
                comp.teams.all().delete()  # memberships cascade
                comp.registrations.all().delete()
                comp.delete()
            org.delete()
            User.objects.filter(username__startswith="demo_").delete()

        password = opts["password"] or secrets.token_urlsafe(9)

        def make_user(username, name, gender="", skill="intermediate", staff=False):
            u = User.objects.create_user(username=username, password=password,
                                         email=f"{username}@example.com", is_staff=staff)
            Profile.objects.update_or_create(user=u, defaults={"display_name": name, "gender": gender,
                                                               "skill": skill})
            return u

        with transaction.atomic():
            director = make_user("demo_director", "Director (demo)", "F", staff=True)
            coadmin = make_user("demo_coadmin", "Co-admin (demo)", "M")
            p1 = make_user("demo_player1", "Ava (demo player)", "F")
            p2 = make_user("demo_player2", "Ari (demo player)", "M")
            org = Organization.objects.create(name="Waco Pickleball League (demo)", slug=SLUG)
            OrganizationMembership.objects.create(user=director, organization=org,
                                                  role=OrganizationMembership.Role.DIRECTOR)
            OrganizationMembership.objects.create(user=coadmin, organization=org,
                                                  role=OrganizationMembership.Role.COADMIN)

            # ---- 1) 10-team mixed doubles tournament, 6 courts -----------------
            today = timezone.localdate()
            friday = today + timedelta(days=(4 - today.weekday()) % 7 or 7)
            t = Competition.objects.create(
                organization=org, name="Friday Mixed Doubles Tournament", kind=Competition.Kind.TOURNAMENT,
                division=Competition.Division.MIXED_DOUBLES, skill="intermediate", start_date=friday,
                num_weeks=1, created_by=director)
            for i in range(6):
                Court.objects.create(competition=t, name=f"Court {i + 1}", order=i)
            t_session = Session.objects.create(competition=t, week_number=1, date=friday, start_time=time(18, 0),
                                               end_time=time(19, 30), slot_minutes=15, game_target=5)
            Registration.objects.create(competition=t, user=p1, display_name="Ava (demo player)", gender="F",
                                        skill="intermediate")
            Registration.objects.create(competition=t, user=p2, display_name="Ari (demo player)", gender="M",
                                        skill="intermediate")
            for name in WOMEN[1:]:
                Registration.objects.create(competition=t, display_name=name, gender="F", skill="intermediate",
                                            added_by_admin=True)
            for name in MEN[1:]:
                Registration.objects.create(competition=t, display_name=name, gender="M", skill="intermediate",
                                            added_by_admin=True)
            services.auto_pair(t, director)

            # ---- 2) 8-player mixed scramble league, 2 weeks (6 then 5 games) ----
            tuesday = today + timedelta(days=(1 - today.weekday()) % 7 or 7)
            lg = Competition.objects.create(
                organization=org, name="Tuesday Mixed Scramble League", kind=Competition.Kind.LEAGUE,
                division=Competition.Division.MIXED_SCRAMBLE, skill="intermediate", start_date=tuesday,
                num_weeks=2, allow_opponent_repeats=True, allow_partner_repeats=False,
                auto_scramble_target=False,  # demo of different targets per week (6 then 5)
                repeat_scope=Competition.RepeatScope.SESSION, allow_player_scores=True, created_by=director)
            for i in range(2):
                Court.objects.create(competition=lg, name=f"Court {i + 1}", order=i)
            for w, target in enumerate([6, 5]):
                Session.objects.create(competition=lg, week_number=w + 1, date=tuesday + timedelta(days=7 * w),
                                       start_time=time(18, 30), end_time=time(20, 0), slot_minutes=15,
                                       game_target=target)
            Registration.objects.create(competition=lg, user=p1, display_name="Ava (demo player)", gender="F",
                                        skill="intermediate")
            Registration.objects.create(competition=lg, user=p2, display_name="Ari (demo player)", gender="M",
                                        skill="intermediate")
            for name in WOMEN[1:4] + MEN[1:4]:
                Registration.objects.create(competition=lg, display_name=name, skill="intermediate",
                                            gender="F" if name in WOMEN else "M", added_by_admin=True)

        # Generate + publish (outside the creation transaction, like the real app)
        sched.generate_session(t_session, director)
        sched.publish(t, director, t.schedule_version)
        for s in lg.sessions.all():
            sched.generate_session(s, director)
        lg.refresh_from_db()
        sched.publish(lg, director, lg.schedule_version)

        # Score the tournament's first two rounds so leaderboards have data.
        t.refresh_from_db()
        rng = secrets.SystemRandom()
        for m in t.matches.filter(round_number__lt=2).order_by("round_number", "court__order"):
            loser = rng.randint(3, 9)
            a, b = (11, loser) if rng.random() < .5 else (loser, 11)
            scoring.submit_score(m, director, a, b, m.version)

        _, code = Invitation.create(lg, director, days=30, label="Demo invite")

        self.stdout.write(self.style.SUCCESS("Demo data created."))
        self.stdout.write(f"  Logins (password for all): {password}")
        self.stdout.write("    demo_director  – director (full admin)")
        self.stdout.write("    demo_coadmin   – co-admin (equal rights)")
        self.stdout.write("    demo_player1 / demo_player2 – players")
        self.stdout.write(f"  League invite code (30 days): {code}")
        self.stdout.write(f"  Spectator board: /board/{t.public_slug}/")
