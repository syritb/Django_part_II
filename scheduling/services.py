"""
Django glue for the pure engine: read the roster/courts from the database,
run the engine, save DRAFT matches, publish atomically, edit and repair.

Lifecycle:  generate → DRAFT matches (preview)  → publish → SCHEDULED
            → score entered → FINAL.   Regenerating a published session only
            replaces future, unplayed, unlocked matches.
"""
from collections import Counter

from django.db import transaction
from django.utils import timezone

from competitions.models import (Bye, Competition, Match, MatchParticipant, Registration, Session,
                                 Team)
from competitions.services import ServiceError, audit, notify, registered_users

from .engine import (DraftMatch, FixedTeam, LockedMatch, ScheduleRequest, check_feasibility,
                     generate_schedule, pair_key, validate_matches)

LIVE = [Match.Status.SCHEDULED, Match.Status.IN_PROGRESS, Match.Status.FINAL]


# --------------------------------------------------------------------------
# Reading inputs
# --------------------------------------------------------------------------
def eligible_teams(comp):
    teams = []
    for team in comp.teams.filter(is_active=True).prefetch_related("memberships__registration"):
        members = [tm.registration for tm in team.memberships.all() if tm.left_at is None]
        if len(members) == 2 and all(r.is_active for r in members):
            teams.append(FixedTeam(team.id, tuple(sorted(r.id for r in members))))
    return teams


def eligible_players(comp):
    return [r.id for r in comp.registrations.filter(status=Registration.Status.ACTIVE)
            if not comp.eligibility_problem(r.gender, r.skill)]


def entrant_count(comp):
    return len(eligible_teams(comp)) if comp.is_fixed else len(eligible_players(comp))


def _sides(match):
    s1, s2 = [], []
    for p in match.participants.all():
        (s1 if p.side == 1 else s2).append(p.registration_id)
    return tuple(sorted(s1)), tuple(sorted(s2))


def _is_locked(match, now):
    return (match.is_locked or match.status in (Match.Status.IN_PROGRESS, Match.Status.FINAL)
            or match.start <= now)


def history(session):
    """Prior meetings from OTHER sessions, used when repeat scope is the whole competition."""
    comp = session.competition
    opp, par = Counter(), Counter()
    if comp.repeat_scope != Competition.RepeatScope.COMPETITION:
        return opp, par
    # Other weeks' drafts count too: they are about to be published alongside this one.
    qs = (Match.objects.filter(competition=comp, status__in=LIVE + [Match.Status.DRAFT])
          .exclude(session=session)
          .prefetch_related("participants"))
    for m in qs:
        if comp.is_fixed:
            if m.team1_id and m.team2_id:
                opp[pair_key(m.team1_id, m.team2_id)] += 1
        else:
            s1, s2 = _sides(m)
            par[pair_key(*s1)] += 1
            par[pair_key(*s2)] += 1
            for a in s1:
                for b in s2:
                    opp[pair_key(a, b)] += 1
    return opp, par

def effective_target(session, entrants=None):
    """Games per entrant for this week.
    Scramble in auto mode: players − 1 (everyone partners with everyone once).
    Otherwise: the number the director set for the week."""
    comp = session.competition
    if comp.is_scramble and comp.auto_scramble_target:
        n = entrant_count(comp) if entrants is None else entrants
        return max(1, n - 1)
    return session.game_target

def build_request(session, seed=None):
    comp = session.competition
    now = timezone.now()
    locked = []
    for m in (Match.objects.filter(session=session, status__in=LIVE)
              .prefetch_related("participants")):
        if _is_locked(m, now) and m.court_id:
            s1, s2 = _sides(m)
            locked.append(LockedMatch(m.round_number, m.court_id, s1, s2, m.team1_id, m.team2_id))
    opp, par = history(session)
    return ScheduleRequest(
        mode=comp.mode, slots=session.slots,
        courts=[c.id for c in session.available_courts()],
        game_target=effective_target(session),        teams=eligible_teams(comp) if comp.is_fixed else [],
        players=eligible_players(comp) if comp.is_scramble else [],
        allow_opponent_repeats=comp.allow_opponent_repeats,
        allow_partner_repeats=comp.allow_partner_repeats,
        history_opponents=opp, history_partners=par, locked=locked,
        seed=seed or comp.seed)


def feasibility(session):
    comp = session.competition
    n = entrant_count(comp)
    return check_feasibility(comp.mode, n, len(session.available_courts()),
                             session.slots, effective_target(session, n),
                             comp.allow_opponent_repeats, comp.allow_partner_repeats)

    
# --------------------------------------------------------------------------
# Generate → drafts
# --------------------------------------------------------------------------
def generate_session(session, actor, seed=None):
    comp = session.competition
    if comp.is_closed:
        raise ServiceError("This competition is closed.")
    req = build_request(session, seed)
    result = generate_schedule(req)  # expensive part runs OUTSIDE any lock

    with transaction.atomic():
        Competition.objects.select_for_update().get(pk=comp.pk)
        Match.objects.filter(session=session, status=Match.Status.DRAFT).delete()
        Bye.objects.filter(session=session, is_draft=True).delete()
        created = 0
        if result.feasibility.ok:
            for dm in result.matches:
                if dm.locked:
                    continue
                m = Match.objects.create(
                    competition=comp, session=session, court_id=dm.court, round_number=dm.slot,
                    start=session.slot_start(dm.slot), end=session.slot_end(dm.slot),
                    status=Match.Status.DRAFT, team1_id=dm.team1, team2_id=dm.team2,
                    schedule_version=comp.schedule_version)
                MatchParticipant.objects.bulk_create(
                    [MatchParticipant(match=m, registration_id=r, side=1, team_id=dm.team1) for r in dm.side1] +
                    [MatchParticipant(match=m, registration_id=r, side=2, team_id=dm.team2) for r in dm.side2])
                created += 1
            byes = []
            for slot, ids in result.byes.items():
                for e in ids:
                    byes.append(Bye(session=session, round_number=slot, is_draft=True,
                                    team_id=e if comp.is_fixed else None,
                                    registration_id=None if comp.is_fixed else e))
            Bye.objects.bulk_create(byes)
        session.last_diagnostics = {
            "ok": result.ok, "seed": result.seed, "diagnostics": result.diagnostics,
            "unmet": {str(k): v for k, v in result.unmet.items()},
            "feasibility": result.feasibility.as_dict(),
            "partner_repeats": result.partner_repeats,
            "opponent_repeats": result.opponent_repeats,
            "generated_at": timezone.now().isoformat(),
        }
        session.save(update_fields=["last_diagnostics"])
        audit(comp, actor, "schedule.generate", session=session.pk, week=session.week_number,
              seed=result.seed, drafts=created, ok=result.ok)
    return result


def discard_drafts(session, actor):
    with transaction.atomic():
        n, _ = Match.objects.filter(session=session, status=Match.Status.DRAFT).delete()
        Bye.objects.filter(session=session, is_draft=True).delete()
        audit(session.competition, actor, "schedule.discard_drafts", session=session.pk)
    return n


# --------------------------------------------------------------------------
# Validation of what is stored
# --------------------------------------------------------------------------
def validate_session(session, include_drafts=True, override=None):
    """Validate the matches that would be live after publishing.
    `override` = (match_pk, DraftMatch) to test a manual edit before saving."""
    comp = session.competition
    statuses = LIVE + ([Match.Status.DRAFT] if include_drafts else [])
    now = timezone.now()
    drafts_exist = include_drafts and session.matches.filter(status=Match.Status.DRAFT).exists()
    items = []
    played_courts = set()
    for m in session.matches.filter(status__in=statuses).prefetch_related("participants"):
        # When drafts exist, unlocked future published matches are about to be superseded.
        if drafts_exist and m.status == Match.Status.SCHEDULED and not _is_locked(m, now):
            continue
        s1, s2 = _sides(m)
        dm = DraftMatch(m.round_number, m.court_id, s1, s2, m.team1_id, m.team2_id,
                        locked=_is_locked(m, now))
        if override and override[0] == m.pk:
            dm = override[1]
        if dm.locked:
            played_courts.add(dm.court)
        items.append(dm)
    opp, par = history(session)
    teams = eligible_teams(comp) if comp.is_fixed else []
    errors = validate_matches(
        items, comp.mode, teams=teams,
        allow_opponent_repeats=comp.allow_opponent_repeats,
        allow_partner_repeats=comp.allow_partner_repeats,
        history_opponents=opp, history_partners=par,
        courts={c.id for c in session.available_courts()} | played_courts,
        slots=session.slots)
    if comp.is_scramble:
        active = set(eligible_players(comp))
        for dm in items:
            if not dm.locked and not dm.players <= active:
                errors.append(f"Round {dm.slot + 1}: includes a withdrawn or ineligible player.")
    return errors


def conflicts(session):
    """Problems in the PUBLISHED schedule that need repair (shown in red)."""
    return [e for e in validate_session(session, include_drafts=False)]


# --------------------------------------------------------------------------
# Publish (atomic, version-checked)
# --------------------------------------------------------------------------
def publish(competition, actor, expected_version):
    now = timezone.now()
    with transaction.atomic():
        comp = Competition.objects.select_for_update().get(pk=competition.pk)
        if comp.schedule_version != int(expected_version):
            raise ServiceError("The schedule changed since you loaded this page (someone else "
                               "published). Reload, review the preview and publish again.")
        if comp.is_closed:
            raise ServiceError("This competition is closed.")
        sessions = list(Session.objects.filter(competition=comp, matches__status=Match.Status.DRAFT)
                        .distinct())
        if not sessions:
            raise ServiceError("There are no draft matches to publish. Generate a schedule first.")
        new_version = comp.schedule_version + 1
        replaced = 0
        for s in sessions:
            errors = validate_session(s, include_drafts=True)
            if errors:
                raise ServiceError(f"Week {s.week_number}: " + "; ".join(errors[:3]))
            superseded = Match.objects.filter(session=s, status=Match.Status.SCHEDULED,
                                              is_locked=False, start__gt=now)
            replaced += superseded.count()
            superseded.delete()
            Bye.objects.filter(session=s, is_draft=False).delete()
            Bye.objects.filter(session=s, is_draft=True).update(is_draft=False)
            Match.objects.filter(session=s, status=Match.Status.DRAFT).update(
                status=Match.Status.SCHEDULED, schedule_version=new_version)
        comp.schedule_version = new_version
        if comp.state == Competition.State.DRAFT:
            comp.state = Competition.State.PUBLISHED
        comp.live_stamp = timezone.now()
        comp.save(update_fields=["schedule_version", "state", "live_stamp", "updated_at"])
        audit(comp, actor, "schedule.publish", version=new_version,
              weeks=[s.week_number for s in sessions], replaced_matches=replaced)
    notify(registered_users(comp), comp,
           f"{comp.name}: schedule published (v{new_version}). Check your next match.",
           url=f"/competitions/{comp.pk}/")
    return new_version


# --------------------------------------------------------------------------
# Manual edit (same validation as generation)
# --------------------------------------------------------------------------
def edit_match(match, actor, court_id, round_number, side1, side2, team1_id, team2_id,
               expected_version):
    comp = match.competition
    session = match.session
    with transaction.atomic():
        m = Match.objects.select_for_update().get(pk=match.pk)
        if m.version != int(expected_version):
            raise ServiceError("This match was changed by someone else. Reload and try again.")
        if m.status not in (Match.Status.DRAFT, Match.Status.SCHEDULED):
            raise ServiceError("Played or cancelled matches can't be moved.")
        if not (0 <= round_number < session.slots):
            raise ServiceError("That round is outside the session.")
        if comp.is_fixed:
            teams = {t.id: t for t in eligible_teams(comp)}
            if team1_id not in teams or team2_id not in teams or team1_id == team2_id:
                raise ServiceError("Choose two different active teams.")
            side1, side2 = teams[team1_id].players, teams[team2_id].players
        dm = DraftMatch(round_number, court_id, tuple(sorted(side1)), tuple(sorted(side2)),
                        team1_id if comp.is_fixed else None, team2_id if comp.is_fixed else None)
        errors = validate_session(session, include_drafts=m.status == Match.Status.DRAFT,
                                  override=(m.pk, dm))
        if errors:
            raise ServiceError(" ".join(errors[:3]))
        before = {"court": m.court_id, "round": m.round_number, "sides": _sides(m)}
        m.court_id, m.round_number = court_id, round_number
        m.start, m.end = session.slot_start(round_number), session.slot_end(round_number)
        m.team1_id, m.team2_id = dm.team1, dm.team2
        m.version += 1
        m.save()
        m.participants.all().delete()
        MatchParticipant.objects.bulk_create(
            [MatchParticipant(match=m, registration_id=r, side=1, team_id=dm.team1) for r in dm.side1] +
            [MatchParticipant(match=m, registration_id=r, side=2, team_id=dm.team2) for r in dm.side2])
        if m.status == Match.Status.SCHEDULED:
            Competition.objects.filter(pk=comp.pk).update(live_stamp=timezone.now())
        audit(comp, actor, "match.edit", match=m.pk, before=before,
              after={"court": court_id, "round": round_number, "sides": [dm.side1, dm.side2]})
    if m.status == Match.Status.SCHEDULED:
        users = [r.user for r in Registration.objects.filter(pk__in=list(dm.side1) + list(dm.side2))]
        notify(users, comp, f"{comp.name}: one of your matches was moved to round "
                            f"{round_number + 1}.", url=f"/competitions/{comp.pk}/")
    return m


def set_court_closed(session, court, closed, actor):
    if closed:
        session.closed_courts.add(court)
    else:
        session.closed_courts.remove(court)
    audit(session.competition, actor, "court.close" if closed else "court.reopen",
          session=session.pk, court=court.pk)


# --------------------------------------------------------------------------
# Presentation helpers (used by templates)
# --------------------------------------------------------------------------
def grid(session, drafts=False):
    """Court grid: rows = time slots, columns = courts."""
    courts = list(session.competition.courts.filter(is_active=True))
    closed = set(session.closed_courts.values_list("id", flat=True))
    if drafts:
        now = timezone.now()
        qs = session.matches.filter(status__in=[Match.Status.DRAFT] + LIVE)
    else:
        qs = session.matches.filter(status__in=LIVE)
    matches = list(qs.select_related("court", "team1", "team2", "score")
                   .prefetch_related("participants__registration"))
    if drafts and any(m.status == Match.Status.DRAFT for m in matches):
        matches = [m for m in matches if m.status == Match.Status.DRAFT
                   or _is_locked(m, now)]
    by_cell = {(m.round_number, m.court_id): m for m in matches}
    byes = {}
    for b in session.byes.filter(is_draft=drafts).select_related("team", "registration"):
        byes.setdefault(b.round_number, []).append(b.name)
    used_rounds = {m.round_number for m in matches}
    rows = []
    for slot in range(session.slots):
        if slot not in used_rounds and not drafts:
            continue
        rows.append({
            "round": slot + 1,
            "start": session.slot_start(slot),
            "cells": [by_cell.get((slot, c.id)) for c in courts],
            "byes": byes.get(slot, []),
        })
    games = Counter()
    for m in matches:
        if m.team1_id:
            games[m.team1.name] += 1
            games[m.team2.name] += 1
        else:
            for p in m.participants.all():
                games[p.registration.display_name] += 1
    return {"courts": courts, "closed": closed, "rows": rows,
            "matches": sorted(matches, key=lambda m: (m.round_number, m.court.order if m.court else 0)),
            "games": sorted(games.items()), "match_count": len(matches)}
