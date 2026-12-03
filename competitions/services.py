"""
Roster, invitation and lifecycle services. Views call these; these never deal
with HTTP. Each raises ServiceError with a friendly message on failure.
"""
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from accounts.models import Gender, profile_for

from .models import (AuditEvent, Competition, Invitation, Match, MatchParticipant, Notification,
                     Registration, Team, TeamMembership)


class ServiceError(Exception):
    pass


def audit(competition, actor, action, **detail):
    AuditEvent.objects.create(competition=competition,
                              actor=actor if getattr(actor, "is_authenticated", False) else None,
                              action=action, detail=detail)


def notify(users, competition, message, url=""):
    Notification.objects.bulk_create([
        Notification(user=u, competition=competition, message=message[:255], url=url)
        for u in {u for u in users if u is not None}
    ])


def registered_users(competition):
    from django.contrib.auth import get_user_model
    return list(get_user_model().objects.filter(
        registrations__competition=competition,
        registrations__status=Registration.Status.ACTIVE))


# --------------------------------------------------------------------------
# Invitations & joining
# --------------------------------------------------------------------------
def create_invitation(competition, actor, days=14, max_uses=None, label=""):
    if competition.is_closed:
        raise ServiceError("This competition is closed.")
    inv, raw = Invitation.create(competition, actor, days=days, max_uses=max_uses, label=label)
    audit(competition, actor, "invite.create", invitation=inv.pk, days=days, max_uses=max_uses)
    return inv, raw


def find_invitation(raw_code):
    if not raw_code:
        return None
    return (Invitation.objects.select_related("competition")
            .filter(token_digest=Invitation.digest(raw_code)).first())


def join_competition(user, invitation):
    """Register `user` using an invitation. Safe under concurrent joins."""
    profile = profile_for(user)
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=invitation.competition_id)
        inv = Invitation.objects.select_for_update().get(pk=invitation.pk)
        if not inv.is_valid:
            raise ServiceError(f"This invite code is {inv.status}. Ask the director for a new one.")
        if not comp.registration_is_open:
            raise ServiceError("Registration for this competition is closed.")
        problem = comp.eligibility_problem(profile.gender, profile.skill)
        if problem:
            raise ServiceError(problem + " Update your profile if this is wrong.")
        existing = Registration.objects.filter(competition=comp, user=user).first()
        if existing and existing.is_active:
            raise ServiceError("You're already registered for this competition.")
        active = Registration.objects.filter(competition=comp, status=Registration.Status.ACTIVE).count()
        if comp.capacity and active >= comp.capacity:
            raise ServiceError("Sorry — this competition is full.")
        try:
            if existing:  # re-joining after withdrawing
                existing.status = Registration.Status.ACTIVE
                existing.display_name = profile.display_name
                existing.gender, existing.skill = profile.gender, profile.skill
                existing.save()
                reg = existing
            else:
                reg = Registration.objects.create(
                    competition=comp, user=user, display_name=profile.display_name,
                    gender=profile.gender, skill=profile.skill)
        except IntegrityError:
            raise ServiceError("You're already registered for this competition.")
        Invitation.objects.filter(pk=inv.pk).update(uses=F("uses") + 1)
        audit(comp, user, "registration.join", registration=reg.pk, invitation=inv.pk)
    return reg


def add_player_manually(competition, actor, name, gender, skill):
    if competition.is_closed:
        raise ServiceError("This competition is closed.")
    problem = competition.eligibility_problem(gender, skill)
    if problem:
        raise ServiceError(problem)
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        active = Registration.objects.filter(competition=comp, status=Registration.Status.ACTIVE).count()
        if comp.capacity and active >= comp.capacity:
            raise ServiceError("Competition is at capacity. Raise the capacity in Settings first.")
        reg = Registration.objects.create(competition=comp, display_name=name.strip(), gender=gender,
                                          skill=skill, added_by_admin=True)
        audit(comp, actor, "registration.add_manual", registration=reg.pk, name=reg.display_name)
    return reg

GUEST_FIELDS = ("display_name", "contact_email", "gender", "skill")


def update_guest(registration, actor, data):
    """Edit a guest's details. Players WITH an account manage their own details."""
    if registration.user_id:
        raise ServiceError("This player has an account, so they update their own details "
                           "on their Profile page.")
    comp = registration.competition
    data = {**data, "display_name": data["display_name"].strip(),
            "contact_email": data["contact_email"].lower()}
    if registration.is_active:
        problem = comp.eligibility_problem(data["gender"], data["skill"])
        if problem:
            raise ServiceError(f"That would make them ineligible for {comp.name}: {problem}")
        if data["gender"] != registration.gender and registration.current_team():
            raise ServiceError("This player is on a team. Dissolve the team before changing gender.")
    changed = {f: [getattr(registration, f), data[f]] for f in GUEST_FIELDS
               if getattr(registration, f) != data[f]}
    if not changed:
        return {}
    for f in changed:
        setattr(registration, f, data[f])
    registration.save()
    if "contact_email" in changed:            # keep personal data out of the audit log
        changed["contact_email"] = ["(hidden)", "(hidden)"]
    audit(comp, actor, "registration.edit", registration=registration.pk, changed=changed)
    if "display_name" in changed:
        comp.bump_live()                      # live boards pick up the new name
    return changed

def import_players(competition, actor, rows, auto_pair_teams=False):
    """Add many admin-entered players at once (from a spreadsheet). All-or-nothing."""
    if competition.is_closed:
        raise ServiceError("This competition is closed.")
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        active = Registration.objects.filter(competition=comp, status=Registration.Status.ACTIVE).count()
        if comp.capacity and active + len(rows) > comp.capacity:
            raise ServiceError(f"That would put {active + len(rows)} players in a competition capped at "
                               f"{comp.capacity}. Raise the capacity in Settings or import fewer rows.")
        for r in rows:  # re-check: the preview could be stale
            problem = comp.eligibility_problem(r["gender"], r["skill"])
            if problem:
                raise ServiceError(f"{r['name']}: {problem}")
        Registration.objects.bulk_create([
            Registration(competition=comp, display_name=r["name"], gender=r["gender"], skill=r["skill"],
                         contact_email=r["email"], added_by_admin=True) for r in rows])
        audit(comp, actor, "registration.import", count=len(rows))
    if comp.is_fixed and auto_pair_teams:
        auto_pair(comp, actor)
    return len(rows)

def _future_unplayed(competition):
    now = timezone.now()
    return Match.objects.filter(
        competition=competition, start__gt=now, is_locked=False,
        status__in=[Match.Status.DRAFT, Match.Status.SCHEDULED])


def withdraw(registration, actor):
    """Withdraw a player. Completed results are kept; future matches must be
    repaired (replace, or regenerate the affected sessions)."""
    with transaction.atomic():
        reg = Registration.objects.select_for_update().get(pk=registration.pk)
        if not reg.is_active:
            raise ServiceError("Already withdrawn.")
        reg.status = Registration.Status.WITHDRAWN
        reg.save(update_fields=["status", "updated_at"])
        TeamMembership.objects.filter(registration=reg, left_at__isnull=True).update(left_at=timezone.now())
        affected = _future_unplayed(reg.competition).filter(participants__registration=reg).count()
        audit(reg.competition, actor, "registration.withdraw", registration=reg.pk,
              affected_future_matches=affected)
    return affected


def replace_registration(old, new, actor):
    """Put `new` into `old`'s roster slot: future unplayed matches and team.
    Completed / in-progress / locked matches keep the original player."""
    comp = old.competition
    if new.competition_id != comp.id or not new.is_active:
        raise ServiceError("Replacement must be an active player in this competition.")
    if new.pk == old.pk:
        raise ServiceError("Choose a different player.")
    if comp.eligibility_problem(new.gender, new.skill):
        raise ServiceError("Replacement isn't eligible: " + comp.eligibility_problem(new.gender, new.skill))
    if comp.is_fixed and new.current_team():
        raise ServiceError(f"{new.display_name} is already on a team.")
    with transaction.atomic():
        old = Registration.objects.select_for_update().get(pk=old.pk)
        future = list(_future_unplayed(comp).filter(participants__registration=old).select_for_update())
        clashes = MatchParticipant.objects.filter(match__in=future, registration=new).exists()
        if clashes:
            raise ServiceError(f"{new.display_name} is already in one of those matches; regenerate instead.")
        team = old.current_team()
        now = timezone.now()
        if team:
            TeamMembership.objects.filter(team=team, registration=old, left_at__isnull=True).update(left_at=now)
            TeamMembership.objects.create(team=team, registration=new)
        MatchParticipant.objects.filter(match__in=future, registration=old).update(registration=new)
        Match.objects.filter(pk__in=[m.pk for m in future]).update(version=F("version") + 1)
        old.status = Registration.Status.REPLACED
        old.replaced_by = new
        old.save(update_fields=["status", "replaced_by", "updated_at"])
        audit(comp, actor, "registration.replace", old=old.pk, new=new.pk,
              matches=[m.pk for m in future])
        comp.bump_live()
    notify([old.user, new.user], comp,
           f"{comp.name}: {new.display_name} replaces {old.display_name} in upcoming matches.")
    return len(future)


# --------------------------------------------------------------------------
# Teams (fixed doubles)
# --------------------------------------------------------------------------
def team_problem(competition, regs):
    if len(regs) != 2 or regs[0].pk == regs[1].pk:
        return "A team needs two different players."
    for r in regs:
        if not r.is_active:
            return f"{r.display_name} is not active."
        if r.current_team():
            return f"{r.display_name} is already on a team."
        p = competition.eligibility_problem(r.gender, r.skill)
        if p:
            return f"{r.display_name}: {p}"
    if competition.division == Competition.Division.MIXED_DOUBLES:
        if {regs[0].gender, regs[1].gender} != {Gender.MALE, Gender.FEMALE}:
            return "Mixed doubles teams need one male and one female player."
    return None


def create_team(competition, actor, reg_a, reg_b, name=""):
    if not competition.is_fixed:
        raise ServiceError("Scramble divisions rotate partners; no fixed teams needed.")
    problem = team_problem(competition, [reg_a, reg_b])
    if problem:
        raise ServiceError(problem)
    with transaction.atomic():
        team = Team.objects.create(competition=competition,
                                   name=name.strip() or f"{reg_a.display_name} / {reg_b.display_name}")
        try:
            TeamMembership.objects.create(team=team, registration=reg_a)
            TeamMembership.objects.create(team=team, registration=reg_b)
        except IntegrityError:
            raise ServiceError("One of those players was just added to another team.")
        audit(competition, actor, "team.create", team=team.pk, players=[reg_a.pk, reg_b.pk])
    return team


def auto_pair(competition, actor):
    """Pair unassigned eligible players (mixed: one M + one F)."""
    free = [r for r in competition.registrations.filter(status=Registration.Status.ACTIVE)
            if not r.current_team() and not competition.eligibility_problem(r.gender, r.skill)]
    made = 0
    if competition.division == Competition.Division.MIXED_DOUBLES:
        men = [r for r in free if r.gender == Gender.MALE]
        women = [r for r in free if r.gender == Gender.FEMALE]
        pairs = list(zip(men, women))
    else:
        pairs = list(zip(free[0::2], free[1::2]))
    for a, b in pairs:
        create_team(competition, actor, a, b)
        made += 1
    return made


def dissolve_team(team, actor):
    if Match.objects.filter(team1=team).exclude(status=Match.Status.CANCELLED).exists() or \
       Match.objects.filter(team2=team).exclude(status=Match.Status.CANCELLED).exists():
        raise ServiceError("This team has scheduled matches. Replace a player instead, or "
                           "discard drafts / regenerate first.")
    with transaction.atomic():
        TeamMembership.objects.filter(team=team, left_at__isnull=True).update(left_at=timezone.now())
        team.is_active = False
        team.save(update_fields=["is_active"])
        audit(team.competition, actor, "team.dissolve", team=team.pk)


# --------------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------------
def complete_competition(competition, actor):
    from scoring.services import standings_payload
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        comp.final_snapshot = standings_payload(comp, use_snapshot=False)
        comp.state = Competition.State.COMPLETED
        comp.save(update_fields=["final_snapshot", "state", "updated_at"])
        audit(comp, actor, "competition.complete")
        comp.bump_live()
    notify(registered_users(comp), comp, f"{comp.name} is complete — final standings are posted.")


def reopen_competition(competition, actor, reason):
    if not reason.strip():
        raise ServiceError("Give a reason for reopening (kept in the audit log).")
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        snapshot = comp.final_snapshot
        comp.final_snapshot = None
        comp.state = Competition.State.IN_PROGRESS
        comp.save(update_fields=["final_snapshot", "state", "updated_at"])
        audit(comp, actor, "competition.reopen", reason=reason, previous_snapshot=snapshot)
        comp.bump_live()


def cancel_competition(competition, actor, reason=""):
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        comp.state = Competition.State.CANCELLED
        comp.save(update_fields=["state", "updated_at"])
        Match.objects.filter(competition=comp, status__in=[Match.Status.DRAFT, Match.Status.SCHEDULED]) \
            .update(status=Match.Status.CANCELLED)
        audit(comp, actor, "competition.cancel", reason=reason)
        comp.bump_live()
    notify(registered_users(comp), comp, f"{comp.name} has been cancelled.")
