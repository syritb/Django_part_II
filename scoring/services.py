"""Score submission, correction and live standings (Django glue)."""
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import timezone

from competitions.models import Competition, Match, Registration, Score
from competitions.permissions import can_submit_score, is_comp_admin
from competitions.services import ServiceError, audit, notify

from .standings import (MIN_GAMES_FOR_LEVEL, GameResult, compute_rows, level_check, rank_points, rank_win_loss, validate_score)


def submit_score(match, user, score1, score2, expected_version, reason=""):
    """Create or correct the single authoritative score for a match.
    Uses row locks + a version number so two people can't overwrite each other."""
    comp = match.competition
    if not can_submit_score(user, match):
        raise ServiceError("You're not allowed to enter a score for this match.")
    admin = is_comp_admin(user, comp)
    errors = validate_score(score1, score2, comp.win_score, comp.win_by)
    if errors:
        raise ServiceError(" ".join(errors))
    score1, score2 = int(score1), int(score2)

    with transaction.atomic():
        m = Match.objects.select_for_update().select_related("competition").get(pk=match.pk)
        comp = Competition.objects.select_for_update().get(pk=m.competition_id)
        if comp.is_closed:
            raise ServiceError("This competition is closed. Reopen it to change scores.")
        if m.version != int(expected_version):
            raise ServiceError("This match was updated by someone else while you were typing. "
                               "Reload to see the latest score.")
        if m.status not in (Match.Status.SCHEDULED, Match.Status.IN_PROGRESS, Match.Status.FINAL):
            raise ServiceError("Scores can only be entered for published matches.")
        existing = Score.objects.select_for_update().filter(match=m).first()
        if existing and existing.status == Score.Status.FINAL:
            if not admin:
                raise ServiceError("A score was already submitted. Ask an admin to correct it.")
            if not reason.strip():
                raise ServiceError("Give a reason for correcting a final score.")
        before = None
        if existing:
            before = {"score1": existing.score1, "score2": existing.score2, "status": existing.status}
            existing.score1, existing.score2 = score1, score2
            existing.status = Score.Status.FINAL
            existing.submitted_by = user
            existing.reason = reason[:200]
            existing.version += 1
            existing.save()
        else:
            Score.objects.create(match=m, score1=score1, score2=score2, submitted_by=user,
                                 reason=reason[:200])
        m.status = Match.Status.FINAL
        m.version += 1
        m.save(update_fields=["status", "version", "updated_at"])
        if comp.state == Competition.State.PUBLISHED:
            comp.state = Competition.State.IN_PROGRESS
        comp.live_stamp = timezone.now()
        comp.save(update_fields=["state", "live_stamp", "updated_at"])
        audit(comp, user, "score.correct" if before else "score.submit", match=m.pk,
              before=before, after={"score1": score1, "score2": score2}, reason=reason)
    if before:
        users = [p.registration.user for p in m.participants.select_related("registration__user")]
        notify(users, comp, f"{comp.name}: a score in round {m.round_label} was corrected.")
    return m


def void_score(match, user, reason):
    comp = match.competition
    if not is_comp_admin(user, comp):
        raise ServiceError("Only admins can void scores.")
    if not reason.strip():
        raise ServiceError("A reason is required to void a score.")
    with transaction.atomic():
        m = Match.objects.select_for_update().get(pk=match.pk)
        score = Score.objects.select_for_update().filter(match=m, status=Score.Status.FINAL).first()
        if not score:
            raise ServiceError("There is no final score to void.")
        before = {"score1": score.score1, "score2": score.score2}
        score.status = Score.Status.VOID
        score.reason = reason[:200]
        score.version += 1
        score.save()
        m.status = Match.Status.SCHEDULED
        m.version += 1
        m.save(update_fields=["status", "version", "updated_at"])
        Competition.objects.filter(pk=comp.pk).update(live_stamp=timezone.now())
        audit(comp, user, "score.void", match=m.pk, before=before, reason=reason)


def set_in_progress(match, user):
    if not is_comp_admin(user, match.competition):
        raise ServiceError("Only admins can start matches.")
    with transaction.atomic():
        m = Match.objects.select_for_update().get(pk=match.pk)
        if m.status != Match.Status.SCHEDULED:
            raise ServiceError("Only scheduled matches can be started.")
        m.status = Match.Status.IN_PROGRESS
        m.version += 1
        m.save(update_fields=["status", "version", "updated_at"])
        Competition.objects.filter(pk=m.competition_id, state=Competition.State.PUBLISHED) \
            .update(state=Competition.State.IN_PROGRESS)
        Competition.objects.filter(pk=m.competition_id).update(live_stamp=timezone.now())
        audit(m.competition, user, "match.start", match=m.pk)


# --------------------------------------------------------------------------
# Standings — always recomputed from authoritative final scores
# --------------------------------------------------------------------------
def _entrants_and_results(comp):
    final = (Match.objects.filter(competition=comp, status=Match.Status.FINAL,
                                  score__status=Score.Status.FINAL)
             .select_related("score", "team1", "team2").prefetch_related("participants"))
    if comp.is_fixed:
        entrants = {t.id: t.name for t in comp.teams.all()}
        results = [GameResult((m.team1_id,), (m.team2_id,), m.score.score1, m.score.score2)
                   for m in final if m.team1_id and m.team2_id]
        # Hide inactive teams that never played.
        played = {e for r in results for e in r.side1 + r.side2}
        active = set(comp.teams.filter(is_active=True).values_list("id", flat=True))
        entrants = {k: v for k, v in entrants.items() if k in played or k in active}
    else:
        regs = comp.registrations.all()
        results = []
        for m in final:
            s1 = tuple(p.registration_id for p in m.participants.all() if p.side == 1)
            s2 = tuple(p.registration_id for p in m.participants.all() if p.side == 2)
            results.append(GameResult(s1, s2, m.score.score1, m.score.score2))
        played = {e for r in results for e in r.side1 + r.side2}
        entrants = {r.id: r.display_name for r in regs
                    if r.status == Registration.Status.ACTIVE or r.id in played}
    return entrants, results


def standings_payload(comp, use_snapshot=True):
    if use_snapshot and comp.state == Competition.State.COMPLETED and comp.final_snapshot:
        return comp.final_snapshot
    entrants, results = _entrants_and_results(comp)
    rows = compute_rows(entrants, results)
    return {
        "competition": comp.name,
        "unit": "Team" if comp.is_fixed else "Player",
        "final": comp.state == Competition.State.COMPLETED,
        "points_mode": comp.points_mode,
        "points_label": comp.get_points_mode_display(),
        "games_counted": len(results),
        "updated": timezone.localtime(comp.live_stamp).strftime("%b %d, %I:%M:%S %p"),
        "win_loss": [r.as_dict() for r in rank_win_loss(rows)],
        "points": [r.as_dict() for r in rank_points(rows, comp.points_mode)],
    }

#---------------------------------------------------------------------------
# All players (direct view) - one row per PERSON across all competitions
#---------------------------------------------------------------------------
PLAYER_SORTS = {
    "name": lambda p: p["name"].lower(),
    "joined": lambda p: -p["member_since"].timestamp(),     # newest first
    "games": lambda p: -p["played"],                    #most games first
    "win": lambda p: (p["win_pct"] is None, -(p["win_pct"] or 0)),  #best first, unrated last
}

def _profile(user):
    try:
        return user.profile
    except ObjectDoesNotExist:
        return None


def all_players(org_ids, q="", skill="", sort="name"):
    """Players registered in any competition of the admin's organization(s).

    People with an account are merged into ONE row even if they joined several
    competitions. Guests added by an admin (no account) can't be safely merged
    by name, so each stays its own row.
    """
    # 1) Build one "person" per account (or per guest registration).
    regs = (Registration.objects.filter(competition__organization_id__in=org_ids)
            .select_related("user", "user__profile", "competition")
            .order_by("created_at"))
    people, reg_to_person = {}, {}
    for r in regs:
        key = f"u{r.user_id}" if r.user_id else f"g{r.id}"
        reg_to_person[r.id] = key
        if key not in people:
            prof = _profile(r.user) if r.user_id else None
            people[key] = {
                "name": prof.display_name if prof else r.display_name,
                "email": r.user.email if r.user_id else r.contact_email,
                "reg_id": None if r.user_id else r.id,          # guests are editable
                "comp_id": r.competition_id,
                "skill": prof.skill if prof else r.skill,
                "skill_label": prof.get_skill_display() if prof else r.get_skill_display(),
                "member_since": r.user.date_joined if r.user_id else r.created_at,
                "is_guest": not r.user_id,
                "competitions": [],
            }
        people[key]["competitions"].append(r.competition.name)

    # 2) Turn every finalized game into a result credited to each PERSON.
    final = (Match.objects.filter(competition__organization_id__in=org_ids,
                                  status=Match.Status.FINAL, score__status=Score.Status.FINAL)
             .select_related("score").prefetch_related("participants"))
    results = []
    for m in final:
        s1 = tuple(reg_to_person[p.registration_id] for p in m.participants.all()
                   if p.side == 1 and p.registration_id in reg_to_person)
        s2 = tuple(reg_to_person[p.registration_id] for p in m.participants.all()
                   if p.side == 2 and p.registration_id in reg_to_person)
        results.append(GameResult(s1, s2, m.score.score1, m.score.score2))

    # 3) Reuse the same tested math as the leaderboards.
    rows = {row.entrant: row for row in compute_rows({k: p["name"] for k, p in people.items()}, results)}

    out = []
    for key, p in people.items():
        row = rows[key]
        code, label = level_check(row)
        p.update(
            played=row.played, wins=row.wins, losses=row.losses,
            points_for=row.points_for, points_against=row.points_against,
            win_pct=round(100 * row.wins / row.played) if row.played else None,
            avg_margin=round(row.diff / row.played, 1) if row.played else None,
            level_code=code, level_label=label,
        )
        out.append(p)

    # 4) Search, filter and sort.
    if q:
        ql = q.lower()
        out = [p for p in out if ql in p["name"].lower() or ql in p["email"].lower()]
    if skill:
        out = [p for p in out if p["skill"] == skill]
    out.sort(key=PLAYER_SORTS.get(sort, PLAYER_SORTS["name"]))
    return out