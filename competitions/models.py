"""
Database models for competitions, rosters, schedules and scores.

Rule of thumb used throughout: a Registration is a participant's identity in
one competition. Matches point at Registrations (not Users), so history stays
intact when someone withdraws or is replaced.
"""
import hashlib
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models import Gender, Skill

User = settings.AUTH_USER_MODEL


class Organization(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class OrganizationMembership(models.Model):
    """Director and co-admins have EQUAL management rights."""

    class Role(models.TextChoices):
        DIRECTOR = "director", "Director"
        COADMIN = "coadmin", "Co-admin"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="org_memberships")
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.COADMIN)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "organization"], name="uniq_org_member")]

    def __str__(self):
        return f"{self.user} – {self.get_role_display()} @ {self.organization}"


class Competition(models.Model):
    class Kind(models.TextChoices):
        LEAGUE = "league", "League"
        TOURNAMENT = "tournament", "Tournament"

    class Division(models.TextChoices):
        MIXED_DOUBLES = "mixed_doubles", "Mixed doubles (fixed M+F teams)"
        GENDER_DOUBLES = "gender_doubles", "Gender doubles (fixed teams)"
        GENDER_SCRAMBLE = "gender_scramble", "Gender scramble (rotating partners)"
        MIXED_SCRAMBLE = "mixed_scramble", "Mixed scramble (any pairing)"

    class State(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    class RepeatScope(models.TextChoices):
        SESSION = "session", "Within one session only"
        COMPETITION = "competition", "Across the whole competition"

    class PointsMode(models.TextChoices):
        ALL = "all", "All points scored (incl. losses)"
        WINNING = "winning", "Points from winning games only"

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="competitions")
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.LEAGUE)
    division = models.CharField(max_length=20, choices=Division.choices)
    gender_division = models.CharField(
        max_length=1, choices=Gender.choices, blank=True,
        help_text="Required for gender doubles / gender scramble.")
    skill = models.CharField(max_length=20, choices=Skill.choices, default=Skill.INTERMEDIATE)
    venue = models.CharField(max_length=120, default="Waco Regional Tennis & Fitness")
    start_date = models.DateField()
    time_zone = models.CharField(max_length=50, default="America/Chicago")
    registration_opens = models.DateTimeField(null=True, blank=True)
    registration_closes = models.DateTimeField(null=True, blank=True)
    num_weeks = models.PositiveSmallIntegerField(default=1)
    capacity = models.PositiveIntegerField(null=True, blank=True, help_text="Max players. Blank = no limit.")
    state = models.CharField(max_length=20, choices=State.choices, default=State.DRAFT)

    # Scoring rules (proposed defaults pending client confirmation)
    win_score = models.PositiveSmallIntegerField(default=11)
    win_by = models.PositiveSmallIntegerField(default=2)
    allow_player_scores = models.BooleanField(
        default=False, help_text="League only: players may submit scores for their own matches.")
    points_mode = models.CharField(max_length=10, choices=PointsMode.choices, default=PointsMode.ALL)

    # Repeat rules
    allow_opponent_repeats = models.BooleanField(default=False)
    allow_partner_repeats = models.BooleanField(default=False, help_text="Scramble only.")
    repeat_scope = models.CharField(max_length=20, choices=RepeatScope.choices,
                                    default=RepeatScope.COMPETITION)
    auto_scramble_target = models.BooleanField(
        "Scramble: each player plays (players − 1) games", default=True,
        help_text="Everyone partners with everyone else once, so the number of games follows the "
                  "roster size. Turn off to set games per week yourself. Scramble divisions only.")

    public_board = models.BooleanField(default=True, help_text="Allow a read-only spectator link.")
    public_slug = models.SlugField(unique=True, editable=False)
    schedule_version = models.PositiveIntegerField(default=0)
    live_stamp = models.DateTimeField(default=timezone.now, help_text="Bumped on any score/schedule change.")
    seed = models.PositiveIntegerField(default=1)
    final_snapshot = models.JSONField(null=True, blank=True)

    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-start_date", "name"]
        indexes = [models.Index(fields=["organization", "state"])]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.public_slug:
            self.public_slug = secrets.token_urlsafe(9).replace("_", "x").replace("-", "y").lower()
        super().save(*args, **kwargs)

    # --- helpers -------------------------------------------------------
    @property
    def is_fixed(self):
        return self.division in (self.Division.MIXED_DOUBLES, self.Division.GENDER_DOUBLES)

    @property
    def is_scramble(self):
        return not self.is_fixed

    @property
    def mode(self):
        from scheduling.engine import FIXED, SCRAMBLE
        return FIXED if self.is_fixed else SCRAMBLE

    @property
    def tz(self):
        return ZoneInfo(self.time_zone)

    @property
    def is_closed(self):
        return self.state in (self.State.COMPLETED, self.State.CANCELLED)

    @property
    def players_can_score(self):
        return self.kind == self.Kind.LEAGUE and self.allow_player_scores

    @property
    def registration_is_open(self):
        if self.is_closed:
            return False
        now = timezone.now()
        if self.registration_opens and now < self.registration_opens:
            return False
        if self.registration_closes and now > self.registration_closes:
            return False
        return True

    def eligibility_problem(self, gender, skill):
        """Return None if eligible, otherwise a human-readable reason."""
        if skill != self.skill:
            return f"This division is for {self.get_skill_display().lower()} players."
        if self.division in (self.Division.GENDER_DOUBLES, self.Division.GENDER_SCRAMBLE):
            if gender != self.gender_division:
                return f"This is a {self.get_gender_division_display().lower()} division."
        if self.division == self.Division.MIXED_DOUBLES and gender not in (Gender.MALE, Gender.FEMALE):
            return "Mixed doubles needs your gender on your profile to form M+F teams."
        return None

    def bump_live(self, save=True):
        self.live_stamp = timezone.now()
        if save:
            Competition.objects.filter(pk=self.pk).update(live_stamp=self.live_stamp)


class Court(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="courts")
    name = models.CharField(max_length=40)
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "id"]
        constraints = [models.UniqueConstraint(fields=["competition", "name"], name="uniq_court_name")]

    def __str__(self):
        return self.name


class Session(models.Model):
    """One play date (a league week, or the tournament day)."""
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="sessions")
    week_number = models.PositiveSmallIntegerField()
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    slot_minutes = models.PositiveSmallIntegerField(
        default=15, help_text="Match length INCLUDING changeover.")
    game_target = models.PositiveSmallIntegerField(default=5, help_text="Games per entrant this session.")
    closed_courts = models.ManyToManyField(Court, blank=True, related_name="closed_sessions")
    last_diagnostics = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["week_number"]
        constraints = [models.UniqueConstraint(fields=["competition", "week_number"], name="uniq_week")]

    def __str__(self):
        return f"{self.competition} – Week {self.week_number}"

    @property
    def session_minutes(self):
        start = datetime.combine(self.date, self.start_time)
        end = datetime.combine(self.date, self.end_time)
        return max(0, int((end - start).total_seconds() // 60))

    @property
    def slots(self):
        from scheduling.engine import compute_slots
        return compute_slots(self.session_minutes, self.slot_minutes)

    def available_courts(self):
        closed = set(self.closed_courts.values_list("id", flat=True))
        return [c for c in self.competition.courts.filter(is_active=True) if c.id not in closed]

    def slot_start(self, slot):
        start = datetime.combine(self.date, self.start_time, tzinfo=self.competition.tz)
        return start + timedelta(minutes=self.slot_minutes * slot)

    def slot_end(self, slot):
        return self.slot_start(slot) + timedelta(minutes=self.slot_minutes)


class Registration(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        WITHDRAWN = "withdrawn", "Withdrawn"
        REPLACED = "replaced", "Replaced"

    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="registrations")
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="registrations")
    display_name = models.CharField(max_length=80)
    gender = models.CharField(max_length=1, choices=Gender.choices, blank=True)
    skill = models.CharField(max_length=20, choices=Skill.choices)
    contact_email = models.EmailField(
        blank=True, help_text="For guests added by an admin (no account). Private — admins only.")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    added_by_admin = models.BooleanField(default=False)
    replaced_by = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["display_name"]
        constraints = [
            models.UniqueConstraint(fields=["competition", "user"], condition=Q(user__isnull=False),
                                    name="uniq_registration_user"),
        ]
        indexes = [models.Index(fields=["competition", "status"])]

    def __str__(self):
        return self.display_name

    @property
    def is_active(self):
        return self.status == self.Status.ACTIVE

    def current_team(self):
        tm = (self.team_memberships.filter(left_at__isnull=True, team__is_active=True)
              .select_related("team").first())
        return tm.team if tm else None


class Team(models.Model):
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def active_members(self):
        return [tm.registration for tm in self.memberships.filter(left_at__isnull=True)
                .select_related("registration").order_by("id")]


class TeamMembership(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="memberships")
    registration = models.ForeignKey(Registration, on_delete=models.PROTECT, related_name="team_memberships")
    joined_at = models.DateTimeField(auto_now_add=True)
    left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["registration"], condition=Q(left_at__isnull=True),
                                    name="one_current_team_per_registration"),
        ]


class Invitation(models.Model):
    """Only a SHA-256 digest of the code is stored; the raw code is shown once."""
    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="invitations")
    token_digest = models.CharField(max_length=64, unique=True)
    hint = models.CharField(max_length=8, help_text="First characters, to recognise the code.")
    label = models.CharField(max_length=80, blank=True)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    uses = models.PositiveIntegerField(default=0)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def digest(raw):
        return hashlib.sha256(raw.strip().encode()).hexdigest()

    @classmethod
    def create(cls, competition, actor, days=14, max_uses=None, label=""):
        raw = secrets.token_urlsafe(16)  # ~128 bits of entropy
        inv = cls.objects.create(
            competition=competition, token_digest=cls.digest(raw), hint=raw[:6], label=label,
            created_by=actor, expires_at=timezone.now() + timedelta(days=days), max_uses=max_uses)
        return inv, raw

    @property
    def status(self):
        if self.revoked_at:
            return "revoked"
        if timezone.now() >= self.expires_at:
            return "expired"
        if self.max_uses is not None and self.uses >= self.max_uses:
            return "used up"
        return "active"

    @property
    def is_valid(self):
        return self.status == "active"


class CourtAdminAssignment(models.Model):
    """Optional: filters an admin's dashboard to their courts. Does NOT reduce rights."""
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="court_admins")
    court = models.ForeignKey(Court, on_delete=models.CASCADE, related_name="admin_assignments")
    admin = models.ForeignKey(User, on_delete=models.CASCADE, related_name="court_assignments")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "court", "admin"], name="uniq_court_admin")]


class Match(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SCHEDULED = "scheduled", "Scheduled"
        IN_PROGRESS = "in_progress", "In progress"
        FINAL = "final", "Final"
        CANCELLED = "cancelled", "Cancelled"

    LIVE_STATUSES = (Status.SCHEDULED, Status.IN_PROGRESS, Status.FINAL)

    competition = models.ForeignKey(Competition, on_delete=models.CASCADE, related_name="matches")
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="matches")
    court = models.ForeignKey(Court, null=True, on_delete=models.SET_NULL, related_name="matches")
    round_number = models.PositiveSmallIntegerField(help_text="0-based slot index.")
    start = models.DateTimeField()
    end = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    team1 = models.ForeignKey(Team, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    team2 = models.ForeignKey(Team, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    is_locked = models.BooleanField(default=False, help_text="Pinned: regeneration will not move it.")
    version = models.PositiveIntegerField(default=1)
    schedule_version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start", "court__order"]
        indexes = [models.Index(fields=["competition", "status"]),
                   models.Index(fields=["session", "status"])]
        constraints = [
            models.UniqueConstraint(fields=["session", "round_number", "court"],
                                    condition=Q(status="draft"), name="uniq_draft_slot_court"),
            models.UniqueConstraint(fields=["session", "round_number", "court"],
                                    condition=Q(status__in=["scheduled", "in_progress", "final"]),
                                    name="uniq_live_slot_court"),
        ]

    def __str__(self):
        return f"Match {self.pk} – R{self.round_number + 1} {self.court}"

    @property
    def round_label(self):
        return self.round_number + 1

    @property
    def is_played(self):
        return self.status in (self.Status.FINAL, self.Status.IN_PROGRESS)

    def side(self, n):
        return [p.registration for p in self.participants.all() if p.side == n]

    @property
    def side1_name(self):
        return self.side_name(1)

    @property
    def side2_name(self):
        return self.side_name(2)

    def side_name(self, n):
        team = self.team1 if n == 1 else self.team2
        if team:
            return team.name
        return " & ".join(r.display_name for r in self.side(n))


class MatchParticipant(models.Model):
    match = models.ForeignKey(Match, on_delete=models.CASCADE, related_name="participants")
    registration = models.ForeignKey(Registration, on_delete=models.PROTECT, related_name="match_entries")
    side = models.PositiveSmallIntegerField(choices=[(1, "Side 1"), (2, "Side 2")])
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.PROTECT, related_name="+")

    class Meta:
        ordering = ["side", "id"]
        constraints = [
            models.UniqueConstraint(fields=["match", "registration"], name="uniq_match_participant"),
            models.CheckConstraint(condition=Q(side__in=[1, 2]), name="valid_side"),
        ]


class Bye(models.Model):
    """An idle entrant in a slot. Never a win, never points, never a game played."""
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="byes")
    round_number = models.PositiveSmallIntegerField()
    registration = models.ForeignKey(Registration, null=True, blank=True, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, null=True, blank=True, on_delete=models.CASCADE)
    is_draft = models.BooleanField(default=True)

    class Meta:
        ordering = ["round_number"]

    @property
    def name(self):
        return self.team.name if self.team else self.registration.display_name


class Score(models.Model):
    """One authoritative result per match."""

    class Status(models.TextChoices):
        FINAL = "final", "Final"
        VOID = "void", "Voided"

    match = models.OneToOneField(Match, on_delete=models.CASCADE, related_name="score")
    score1 = models.PositiveSmallIntegerField()
    score2 = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.FINAL)
    submitted_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="+")
    reason = models.CharField(max_length=200, blank=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(score1=models.F("score2")), name="no_tied_scores"),
        ]


class AuditEvent(models.Model):
    competition = models.ForeignKey(Competition, null=True, blank=True, on_delete=models.CASCADE,
                                    related_name="audit_events")
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=60)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["competition", "-created_at"])]

    def __str__(self):
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action}"


class Notification(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    competition = models.ForeignKey(Competition, null=True, blank=True, on_delete=models.CASCADE)
    message = models.CharField(max_length=255)
    url = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
