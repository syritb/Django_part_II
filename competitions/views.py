"""
HTTP layer: authorization + forms + calling services. Business rules live in
competitions/services.py, scheduling/ and scoring/.
"""
import csv
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, HttpResponseNotModified, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts import ratelimit
from accounts.models import Skill, profile_for
from scheduling import services as sched
from scoring import services as scoring

from . import assistant as assistant_parser
from . import roster_import, services
from .qr import qr_png, qr_png_data_uri
from django.utils.safestring import mark_safe
from .forms import (WIZARD_STEPS, AddPlayerForm, AssistantForm, CoadminForm, CourtForm, GuestEditForm,
                    InviteForm, RosterUploadForm, JoinCodeForm, MatchEditForm, ReasonForm, ReplaceForm, ScoreForm,
                    SessionForm, SettingsForm, TeamForm, parse_roster, parse_targets)
from .models import (AuditEvent, Competition, Court, CourtAdminAssignment, Invitation, Match,
                     MatchParticipant, Notification, Organization, OrganizationMembership,
                     Registration, Session, Team)
from .permissions import (admin_org_ids, can_submit_score, competition_admin_required,
                          is_admin_user, is_comp_admin, player_registration, visible_orgs)
from .services import ServiceError

JOIN_LIMIT = 20          # invite code attempts
JOIN_WINDOW = 15 * 60    # per 15 minutes per IP
LIVE = [Match.Status.SCHEDULED, Match.Status.IN_PROGRESS, Match.Status.FINAL]


# ==========================================================================
# Public pages
# ==========================================================================
def landing(request):
    if request.user.is_authenticated:
        return redirect("competitions:dashboard")
    return render(request, "landing.html", {"join_form": JoinCodeForm()})


def healthz(request):
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        return JsonResponse({"status": "ok"})
    except Exception:  # pragma: no cover
        return JsonResponse({"status": "db-error"}, status=503)


def error_403(request, exception=None):
    return render(request, "errors/403.html", status=403)


def error_404(request, exception=None):
    return render(request, "errors/404.html", status=404)


def error_500(request):
    return render(request, "errors/500.html", status=500)


# ==========================================================================
# Dashboards
# ==========================================================================
@login_required
def dashboard(request):
    if is_admin_user(request.user):
        return admin_dashboard(request)
    if request.user.is_superuser:          # site owner with no organization yet
        return redirect("competitions:org_create")
    return player_dashboard(request)


def admin_dashboard(request):
    org_ids = admin_org_ids(request.user)
    if not org_ids:
        return redirect("competitions:org_create")
    comps = Competition.objects.filter(organization_id__in=org_ids)
    active = comps.exclude(state__in=[Competition.State.COMPLETED, Competition.State.CANCELLED]) \
        .annotate(players=Count("registrations", filter=Q(registrations__status="active")))
    today = timezone.localdate()
    now = timezone.now()
    tz = timezone.get_current_timezone()
    day_start = datetime.combine(today, datetime.min.time(), tzinfo=tz)
    matches_today = Match.objects.filter(competition__in=active, status__in=LIVE,
                                         start__gte=day_start, start__lt=day_start + timedelta(days=1))
    upcoming = (Match.objects.filter(competition__in=active, status__in=[Match.Status.SCHEDULED,
                                                                        Match.Status.IN_PROGRESS],
                                     end__gte=now)
                .select_related("competition", "court", "team1", "team2")
                .prefetch_related("participants__registration").order_by("start", "court__order"))
    mine = request.GET.get("mine") == "1"
    if mine:
        assigned = CourtAdminAssignment.objects.filter(admin=request.user)
        upcoming = upcoming.filter(
            Q(*[Q(session_id=a.session_id, court_id=a.court_id) for a in assigned], _connector=Q.OR)
            if assigned else Q(pk__in=[]))
    sessions_today = Session.objects.filter(competition__in=active, date=today)
    courts_today = sum(len(s.available_courts()) for s in sessions_today)
    stats = {
        "active": active.count(),
        "players": Registration.objects.filter(competition__in=active, status="active").count(),
        "matches_today": matches_today.count(),
        "courts_today": courts_today,
    }
    next_to_schedule = active.filter(sessions__matches__isnull=True).distinct().first() or active.first()
    return render(request, "competitions/dashboard_admin.html", {
        "competitions": active[:12], "stats": stats, "upcoming": upcoming[:10], "mine": mine,
        "next_to_schedule": next_to_schedule,
        "past": comps.filter(state__in=[Competition.State.COMPLETED, Competition.State.CANCELLED])[:6],
    })


def _player_match_view(match, reg):
    """Partner / opponents from the player's point of view."""
    mine = [p for p in match.participants.all() if p.registration_id == reg.id]
    if not mine:
        return None
    side = mine[0].side
    partner = [p.registration.display_name for p in match.participants.all()
               if p.side == side and p.registration_id != reg.id]
    opponents = [p.registration.display_name for p in match.participants.all() if p.side != side]
    return {"match": match, "partner": ", ".join(partner), "opponents": " & ".join(opponents),
            "side": side}


def player_dashboard(request):
    regs = (Registration.objects.filter(user=request.user, status="active")
            .select_related("competition").order_by("competition__start_date"))
    now = timezone.now()
    items = []
    for reg in regs:
        qs = (Match.objects.filter(participants__registration=reg, status__in=LIVE)
              .select_related("court", "competition", "score", "team1", "team2")
              .prefetch_related("participants__registration").order_by("start"))
        for m in qs:
            v = _player_match_view(m, reg)
            if v:
                v["can_score"] = (m.competition.players_can_score and m.status != Match.Status.FINAL
                                  and m.start <= now + timedelta(hours=12))
                v["upcoming"] = m.end >= now and m.status != Match.Status.FINAL
                items.append(v)
    upcoming = [i for i in items if i["upcoming"]]
    return render(request, "competitions/dashboard_player.html", {
        "registrations": regs, "next": upcoming[0] if upcoming else None,
        "schedule": items, "join_form": JoinCodeForm(),
        "notifications": request.user.notifications.all()[:5],
        "profile": profile_for(request.user),
    })

#============================================================================
# All players (direct view)
#============================================================================
@login_required
def all_players(request):
    org_ids = admin_org_ids(request.user)
    if not org_ids:                 #players and spectators can't see this
        raise PermissionDenied
    q = request.GET.get("q","").strip()
    skill = request.GET.get("skill", "")
    sort = request.GET.get("sort", "name")
    players = scoring.all_players(org_ids, q=q, skill=skill, sort=sort)

    if request.GET.get("format")=="csv":
        return _players_csv(players)

    return render(request, "competitions/all_players.html", {
        "players": players, "q":q, "skill": skill, "sort": sort,
        "skills": Skill.choices, "query": request.GET.urlencode(),
        "min_games":scoring.MIN_GAMES_FOR_LEVEL,
    })

def _csv_safe(value):
    """Stop spreadsheet 'formula injection' (a name like =HYPERLINK(...))."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def _players_csv(players):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="players.csv"'
    writer = csv.writer(response)
    writer.writerow(["Name", "Email", "Skill", "Member since", "Competitions", "Games",
                     "Wins", "Losses", "Win %", "Avg +/- per game", "Level check"])
    for p in players:
        writer.writerow([_csv_safe(v) for v in [
            p["name"], p["email"], p["skill_label"], p["member_since"].date().isoformat(),
            "; ".join(p["competitions"]), p["played"], p["wins"], p["losses"],
            "" if p["win_pct"] is None else p["win_pct"],
            "" if p["avg_margin"] is None else p["avg_margin"], p["level_label"],
        ]])
    return response

# ==========================================================================
# Organization & co-admins
# ==========================================================================
@login_required
def org_create(request):
    if admin_org_ids(request.user):
        return redirect("competitions:dashboard")
    if not request.user.is_superuser:
        return render(request, "competitions/not_admin.html", status=403)
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        if name:
            from django.utils.text import slugify
            base = slugify(name)[:40] or "org"
            slug, n = base, 2
            while Organization.objects.filter(slug=slug).exists():
                slug, n = f"{base}-{n}", n + 1
            org = Organization.objects.create(name=name, slug=slug)
            OrganizationMembership.objects.create(user=request.user, organization=org,
                                                  role=OrganizationMembership.Role.DIRECTOR)
            services.audit(None, request.user, "org.create", org=org.pk)
            messages.success(request, f"{org.name} created. You're the director.")
            return redirect("competitions:dashboard")
        messages.error(request, "Give your organization a name.")
    return render(request, "competitions/org_create.html")


@login_required
def org_admins(request):
    org_ids = admin_org_ids(request.user)
    if not org_ids:
        raise PermissionDenied
    org = Organization.objects.get(pk=org_ids[0])
    form = CoadminForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        who = form.cleaned_data["who"].strip()
        User = get_user_model()
        user = User.objects.filter(Q(username__iexact=who) | Q(email__iexact=who)).first()
        if not user:
            form.add_error("who", "No account found. Ask them to sign up first.")
        else:
            _, created = OrganizationMembership.objects.get_or_create(
                user=user, organization=org, defaults={"role": OrganizationMembership.Role.COADMIN})
            if created:
                services.audit(None, request.user, "org.add_coadmin", org=org.pk, user=user.pk)
                services.notify([user], None, f"You're now a co-admin of {org.name}.")
                messages.success(request, f"{user.get_username()} is now a co-admin with full rights.")
            else:
                messages.info(request, "They're already an admin.")
            return redirect("competitions:org_admins")
    members = org.memberships.select_related("user", "user__profile")
    return render(request, "competitions/org_admins.html", {"org": org, "members": members, "form": form})

@login_required
def org_list(request):
    """All organizations you can see (the site owner sees every one)."""
    orgs = (visible_orgs(request.user)
            .annotate(n_comps=Count("competitions", distinct=True),
                      n_active=Count("competitions", distinct=True,
                                     filter=~Q(competitions__state__in=["completed", "cancelled"])),
                      n_players=Count("competitions__registrations", distinct=True,
                                      filter=Q(competitions__registrations__status="active")))
            .prefetch_related("memberships__user").order_by("name"))
    if not orgs and not request.user.is_superuser:
        raise PermissionDenied
    return render(request, "competitions/org_list.html",
                  {"orgs": orgs, "my_ids": set(admin_org_ids(request.user))})


@login_required
def org_detail(request, org_id):
    """One organization: its competitions (with a top-3 leaderboard each), upcoming
    matches and latest results. 404 if it isn't yours — it's not even revealed."""
    org = get_object_or_404(visible_orgs(request.user), pk=org_id)
    comps = list(org.competitions.annotate(
        players=Count("registrations", filter=Q(registrations__status="active"))).order_by("-start_date"))
    active = [c for c in comps if not c.is_closed]
    for c in active:
        c.top3 = scoring.standings_payload(c)["win_loss"][:3]
    now = timezone.now()
    upcoming = (Match.objects.filter(competition__organization=org, end__gte=now,
                                     status__in=[Match.Status.SCHEDULED, Match.Status.IN_PROGRESS])
                .select_related("competition", "court", "team1", "team2")
                .prefetch_related("participants__registration").order_by("start")[:8])
    results = (Match.objects.filter(competition__organization=org, status=Match.Status.FINAL,
                                    score__status="final")
               .select_related("competition", "court", "score", "team1", "team2")
               .prefetch_related("participants__registration").order_by("-score__updated_at")[:8])
    return render(request, "competitions/org_detail.html", {
        "org": org, "active": active, "past": [c for c in comps if c.is_closed],
        "upcoming": upcoming, "results": results,
        "admins": org.memberships.select_related("user", "user__profile"),
        "is_member": org.pk in admin_org_ids(request.user),
    })

@login_required
@require_POST
def org_remove_admin(request, membership_id):
    m = get_object_or_404(OrganizationMembership, pk=membership_id)
    if m.organization_id not in admin_org_ids(request.user):
        raise PermissionDenied
    if m.role == OrganizationMembership.Role.DIRECTOR:
        messages.error(request, "The director can't be removed here.")
    else:
        services.audit(None, request.user, "org.remove_coadmin", org=m.organization_id, user=m.user_id)
        m.delete()
        messages.success(request, "Co-admin removed.")
    return redirect("competitions:org_admins")


# ==========================================================================
# Joining with an invite code
# ==========================================================================
def join(request):
    form = JoinCodeForm(request.POST or request.GET or None)
    if form.is_bound and form.is_valid():
        return redirect("competitions:join_code", code=form.cleaned_data["code"].strip())
    return render(request, "competitions/join.html", {"form": form})


def join_code(request, code):
    if ratelimit.is_limited(request, "join", JOIN_LIMIT):
        return render(request, "competitions/join.html",
                      {"form": JoinCodeForm(), "error": "Too many attempts. Try again in 15 minutes."},
                      status=429)
    inv = services.find_invitation(code)
    if not inv or not inv.is_valid:
        ratelimit.hit(request, "join", JOIN_LIMIT, JOIN_WINDOW)
        reason = f"This code is {inv.status}." if inv else "That code wasn't recognised."
        return render(request, "competitions/join.html",
                      {"form": JoinCodeForm(initial={"code": code}), "error": reason}, status=404)
    comp = inv.competition
    if not request.user.is_authenticated:
        return render(request, "competitions/join_confirm.html",
                      {"competition": comp, "code": code, "needs_login": True})
    profile = profile_for(request.user)
    problem = comp.eligibility_problem(profile.gender, profile.skill)
    already = player_registration(request.user, comp)
    if request.method == "POST":
        try:
            services.join_competition(request.user, inv)
        except ServiceError as e:
            messages.error(request, str(e))
            return redirect("competitions:join_code", code=code)
        messages.success(request, f"You're in! Welcome to {comp.name}.")
        return redirect("competitions:detail", pk=comp.pk)
    return render(request, "competitions/join_confirm.html", {
        "competition": comp, "code": code, "problem": problem, "already": already,
        "profile": profile, "open": comp.registration_is_open})


@competition_admin_required
def edit_player(request, comp, reg_id):
    reg = get_object_or_404(Registration, pk=reg_id, competition=comp)
    # Where to go afterwards: the page we came from (only if it's on this site).
    back = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}):
        back = reverse("competitions:detail", args=[comp.pk]) + "?tab=roster"

    if reg.user_id:
        messages.info(request, f"{reg.display_name} has an account, so they update their own "
                               "email and details on their Profile page.")
        return redirect(back)

    form = GuestEditForm(request.POST or None, initial={
        "display_name": reg.display_name, "contact_email": reg.contact_email,
        "gender": reg.gender, "skill": reg.skill})
    if request.method == "POST" and form.is_valid():
        try:
            changed = services.update_guest(reg, request.user, form.cleaned_data)
            messages.success(request, f"Saved {reg.display_name}." if changed else "No changes to save.")
            return redirect(back)
        except ServiceError as e:
            form.add_error(None, str(e))
    return render(request, "competitions/edit_player.html",
                  {"competition": comp, "reg": reg, "form": form, "back": back})

@login_required
@require_POST
def withdraw_me(request, pk):
    comp = get_object_or_404(Competition, pk=pk)
    reg = player_registration(request.user, comp)
    if not reg:
        raise PermissionDenied
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Tick the confirmation box to withdraw.")
        return redirect("competitions:detail", pk=pk)
    affected = services.withdraw(reg, request.user)
    admins = get_user_model().objects.filter(org_memberships__organization=comp.organization)
    services.notify(admins, comp, f"{reg.display_name} withdrew from {comp.name} "
                                  f"({affected} future match(es) need repair).",
                    url=reverse("competitions:detail", args=[pk]) + "?tab=roster")
    messages.success(request, "You've withdrawn. The director has been notified.")
    return redirect("competitions:dashboard")


# ==========================================================================
# Creation wizard + assistant
# ==========================================================================
STEP_KEYS = [k for k, _, _ in WIZARD_STEPS]
STEP_FORMS = {k: c for k, _, c in WIZARD_STEPS if c}


def _wizard(request):
    wiz = request.session.get("wizard")
    if not isinstance(wiz, dict):
        wiz = {"data": {}, "prefill": {}}
        request.session["wizard"] = wiz
    return wiz


def _step_form(key, wiz, data=None):
    kwargs = {}
    if key == "roster":
        div = wiz["data"].get("division", {})
        kwargs = {"division": div.get("division"), "gender_division": div.get("gender_division", "")}
    if key == "courts":
        try:
            kwargs = {"weeks": max(1, int(wiz["data"].get("basics", {}).get("num_weeks") or 1))}
        except (TypeError, ValueError):
            kwargs = {"weeks": 1}
            kwargs["division"] = wiz["data"].get("division", {}).get("division")
    cls = STEP_FORMS[key]
    if data is not None:
        return cls(data=data, **kwargs)
    if wiz["data"].get(key):
        return cls(data=wiz["data"][key], **kwargs)
    return cls(initial=wiz["prefill"].get(key, {}), **kwargs)


def _wizard_entrants(cleaned):
    roster = cleaned.get("roster", {})
    div = cleaned.get("division", {})
    players, _ = parse_roster(roster.get("roster_text", ""), div.get("division"),
                              div.get("gender_division", ""))
    count = len(players) or (roster.get("expected_entrants") or 0)
    fixed = div.get("division") in (Competition.Division.MIXED_DOUBLES,
                                    Competition.Division.GENDER_DOUBLES)
    return (count // 2 if fixed else count), fixed, count


def _wizard_feasibility(cleaned):
    from scheduling.engine import FIXED, SCRAMBLE, check_feasibility, compute_slots
    if not all(k in cleaned for k in ("basics", "division", "courts", "rules")):
        return []
    entrants, fixed, players = _wizard_entrants(cleaned)
    c, r = cleaned["courts"], cleaned["rules"]
    slots = compute_slots(c["session_minutes"], c["slot_minutes"])
    out = []
    auto = not fixed and c.get("auto_scramble_target")
    weeks = cleaned["basics"]["num_weeks"]
    targets = [max(1, entrants - 1)] * weeks if auto else parse_targets(c["weekly_targets"], weeks)
    for week, target in enumerate(targets, 1):
        rep = check_feasibility(FIXED if fixed else SCRAMBLE, entrants, c["court_count"], slots, target,
                                r["allow_opponent_repeats"] or auto, r["allow_partner_repeats"])
        out.append({"week": week, "target": target, "report": rep})
    return out


@login_required
def wizard(request, step="basics"):
    if not is_admin_user(request.user):
        raise PermissionDenied
    if step not in STEP_KEYS:
        raise Http404
    if request.GET.get("reset"):
        request.session["wizard"] = {"data": {}, "prefill": {}}
        return redirect("competitions:wizard_step", step="basics")
    wiz = _wizard(request)
    idx = STEP_KEYS.index(step)

    if step == "review":
        cleaned, bad_steps = {}, []
        for key in STEP_FORMS:
            f = _step_form(key, wiz)
            if f.is_bound and f.is_valid():
                cleaned[key] = f.cleaned_data
            else:
                bad_steps.append(key)
        feas = _wizard_feasibility(cleaned) if not bad_steps else []
        if request.method == "POST" and request.POST.get("action") == "back":
            return redirect("competitions:wizard_step", step=STEP_KEYS[idx - 1])
        if request.method == "POST" and not bad_steps:
            org = Organization.objects.get(pk=admin_org_ids(request.user)[0])
            comp = _create_from_wizard(cleaned, request.user, org)
            request.session["wizard"] = {"data": {}, "prefill": {}}
            messages.success(request, f"{comp.name} created. Next: invite players, then generate "
                                      "the schedule.")
            return redirect(reverse("competitions:detail", args=[comp.pk]) + "?tab=roster")
        entrants, fixed, players = _wizard_entrants(cleaned) if not bad_steps else (0, False, 0)
        division_label = dict(Competition.Division.choices).get(
            cleaned.get("division", {}).get("division"), "")
        auto = not fixed and cleaned.get("courts", {}).get("auto_scramble_target")
        games_label = (f"Automatic: players − 1 ({max(entrants - 1, 0)} with {entrants} players)"
                       if auto else cleaned.get("courts", {}).get("weekly_targets", ""))
        return render(request, "competitions/wizard.html", {
            "steps": WIZARD_STEPS, "step": step, "idx": idx, "cleaned": cleaned,
            "division_label": division_label, "games_label": games_label, "auto": auto,
            "bad_steps": bad_steps, "feasibility": feas, "entrants": entrants, "fixed": fixed,
            "players": players})

    if request.method == "POST":
        raw = {k: v for k, v in request.POST.items() if k not in ("csrfmiddlewaretoken", "action")}
        wiz["data"][step] = raw
        request.session.modified = True
        action = request.POST.get("action", "next")
        if action == "back" and idx > 0:
            return redirect("competitions:wizard_step", step=STEP_KEYS[idx - 1])
        form = _step_form(step, wiz, data=raw)
        if form.is_valid():
            target = action[5:] if action.startswith("goto:") and action[5:] in STEP_KEYS \
                else STEP_KEYS[idx + 1]
            return redirect("competitions:wizard_step", step=target)
    else:
        form = _step_form(step, wiz)

    ctx = {"steps": WIZARD_STEPS, "step": step, "idx": idx, "form": form,
           "done": [k for k in STEP_FORMS if wiz["data"].get(k)]}
    if step == "courts":
        cleaned = {}
        for key in ("basics", "division", "roster"):
            f = _step_form(key, wiz)
            if f.is_bound and f.is_valid():
                cleaned[key] = f.cleaned_data
        entrants, fixed, _ = _wizard_entrants(cleaned)
        ctx.update({"entrants": entrants, "fixed": fixed})
    return render(request, "competitions/wizard.html", ctx)


def _create_from_wizard(cleaned, user, org):
    b, d, r, c, ru = (cleaned[k] for k in ("basics", "division", "roster", "courts", "rules"))
    auto = d["division"] in (Competition.Division.MIXED_SCRAMBLE, Competition.Division.GENDER_SCRAMBLE) \
        and bool(c.get("auto_scramble_target"))
    # In auto mode the per-week number is worked out from the roster, so store 0 as "not used".
    targets = [0] * b["num_weeks"] if auto else parse_targets(c["weekly_targets"], b["num_weeks"])    
    with transaction.atomic():
        comp = Competition.objects.create(
            organization=org, name=b["name"], kind=b["kind"], venue=b["venue"],
            start_date=b["start_date"], time_zone=b["time_zone"], num_weeks=b["num_weeks"],
            registration_closes=b.get("registration_closes"), capacity=b.get("capacity"),
            division=d["division"], gender_division=d.get("gender_division", ""), skill=d["skill"],
            win_score=ru["win_score"], win_by=ru["win_by"],
            allow_player_scores=ru["allow_player_scores"] and b["kind"] == Competition.Kind.LEAGUE,
            auto_scramble_target=auto,
            # players − 1 games means 2 opponents per game, so opponents MUST repeat.
            allow_opponent_repeats=ru["allow_opponent_repeats"] or auto,
            allow_partner_repeats=ru["allow_partner_repeats"], repeat_scope=ru["repeat_scope"],
            points_mode=ru["points_mode"], public_board=ru["public_board"], seed=ru["seed"],
            created_by=user)
        names = [n.strip() for n in (c.get("court_names") or "").split(",") if n.strip()]
        for i in range(c["court_count"]):
            Court.objects.create(competition=comp, name=names[i] if names else f"Court {i + 1}", order=i)
        start_dt = datetime.combine(b["start_date"], c["start_time"])
        end_time = (start_dt + timedelta(minutes=c["session_minutes"])).time()
        for w in range(b["num_weeks"]):
            Session.objects.create(competition=comp, week_number=w + 1,
                                   date=b["start_date"] + timedelta(days=7 * w),
                                   start_time=c["start_time"], end_time=end_time,
                                   slot_minutes=c["slot_minutes"], game_target=targets[w])
        players, _ = parse_roster(r.get("roster_text", ""), d["division"], d.get("gender_division", ""))
        for p in players:
            Registration.objects.create(competition=comp, display_name=p["name"], gender=p["gender"],
                                        skill=comp.skill, added_by_admin=True)
        services.audit(comp, user, "competition.create", players=len(players))
        if comp.is_fixed and r.get("auto_pair") and players:
            services.auto_pair(comp, user)
    return comp


@login_required
def assistant(request):
    if not is_admin_user(request.user):
        raise PermissionDenied
    parsed = request.session.get("assistant_parsed")
    if request.method == "POST" and request.POST.get("action") == "apply" and parsed:
        f = parsed["fields"]
        pick = lambda keys: {k: f[k] for k in keys if k in f and f[k] not in (None, "")}
        expected = f.get("expected_players") or (f.get("expected_teams") or 0) * 2 or None
        request.session["wizard"] = {"data": {}, "prefill": {
            "basics": pick(["name", "kind", "start_date", "num_weeks"]),
            "division": pick(["division", "gender_division", "skill"]),
            "roster": {**pick(["roster_text"]), **({"expected_entrants": expected} if expected else {})},
            "courts": pick(["court_count", "start_time", "session_minutes", "slot_minutes",
                            "weekly_targets"]),
            "rules": pick(["allow_opponent_repeats", "allow_partner_repeats"]),
        }}
        messages.info(request, "Draft filled from your description. Review each step — nothing is "
                               "created until you press Create on the Review step.")
        return redirect("competitions:wizard_step", step="basics")
    form = AssistantForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        parsed = assistant_parser.parse(form.cleaned_data["text"], timezone.localdate())
        parsed["text"] = form.cleaned_data["text"]
        request.session["assistant_parsed"] = parsed
    elif request.method == "GET":
        parsed = None
    labels = {"kind": "Type", "division": "Division", "gender_division": "Gender division",
              "skill": "Skill", "expected_players": "Players", "expected_teams": "Teams",
              "court_count": "Courts", "weekly_targets": "Games per entrant",
              "num_weeks": "Weeks", "slot_minutes": "Slot minutes", "session_minutes": "Session minutes",
              "start_date": "Start date", "start_time": "Start time", "name": "Name",
              "allow_opponent_repeats": "Repeat opponents", "allow_partner_repeats": "Repeat partners",
              "roster_text": "Players"}
    summary = [(labels.get(k, k), v) for k, v in (parsed or {}).get("fields", {}).items()]
    return render(request, "competitions/assistant.html",
                  {"form": form, "parsed": parsed, "summary": summary})


# ==========================================================================
# Competition detail (tabs)
# ==========================================================================
ADMIN_TABS = [("overview", "Overview", "home"), ("roster", "Roster", "users"),
              ("schedule", "Schedule", "calendar"), ("scores", "Scores", "edit"),
              ("leaderboards", "Leaderboards", "trophy"), ("settings", "Settings", "settings")]
PLAYER_TABS = [("overview", "Overview", "home"), ("schedule", "Schedule", "calendar"),
               ("leaderboards", "Leaderboards", "trophy")]


def _selected_session(request, comp):
    sessions = list(comp.sessions.all())
    week = request.GET.get("week")
    if week and week.isdigit():
        for s in sessions:
            if s.week_number == int(week):
                return s, sessions
    today = timezone.localdate()
    upcoming = [s for s in sessions if s.date >= today]
    return (upcoming[0] if upcoming else (sessions[-1] if sessions else None)), sessions


@login_required
def detail(request, pk):
    comp = get_object_or_404(Competition.objects.select_related("organization"), pk=pk)
    admin = is_comp_admin(request.user, comp)
    reg = player_registration(request.user, comp)
    if not admin and not reg:
        if comp.public_board:
            return redirect("competitions:board", slug=comp.public_slug)
        raise PermissionDenied
    tabs = ADMIN_TABS if admin else PLAYER_TABS
    tab = request.GET.get("tab", "overview")
    if tab not in [t[0] for t in tabs]:
        tab = "overview"
    session, sessions = _selected_session(request, comp)
    ctx = {"competition": comp, "admin": admin, "reg": reg, "tabs": tabs, "tab": tab,
           "session": session, "sessions": sessions,
           "board_url": request.build_absolute_uri(reverse("competitions:board", args=[comp.public_slug]))}
    builder = {"overview": _tab_overview, "roster": _tab_roster, "schedule": _tab_schedule,
               "scores": _tab_scores, "leaderboards": _tab_leaderboards, "settings": _tab_settings}[tab]
    ctx.update(builder(request, comp, session, admin, reg))
    if tab == "overview" and admin and comp.public_board:
        ctx["board_qr"] = qr_png_data_uri(ctx["board_url"])   # QR for the spectator link
    return render(request, "competitions/detail.html", ctx)


def _tab_overview(request, comp, session, admin, reg):
    ctx = {
        "player_count": comp.registrations.filter(status="active").count(),
        "team_count": comp.teams.filter(is_active=True).count(),
        "match_total": comp.matches.filter(status__in=LIVE).count(),
        "match_played": comp.matches.filter(status=Match.Status.FINAL).count(),
        "draft_count": comp.matches.filter(status=Match.Status.DRAFT).count(),
    }
    if admin:
        ctx["week_feasibility"] = [{"session": s, "report": sched.feasibility(s)}
                                   for s in comp.sessions.all()]
        ctx["recent"] = comp.audit_events.select_related("actor")[:8]
    if reg:
        now = timezone.now()
        nxt = (Match.objects.filter(participants__registration=reg, status__in=[Match.Status.SCHEDULED,
                                                                               Match.Status.IN_PROGRESS],
                                    end__gte=now)
               .select_related("court", "score").prefetch_related("participants__registration")
               .order_by("start").first())
        ctx["my_next"] = _player_match_view(nxt, reg) if nxt else None
    return ctx


def _tab_roster(request, comp, session, admin, reg):
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "active")
    regs = comp.registrations.select_related("user", "user__profile")
    if status in ("active", "withdrawn", "replaced"):
        regs = regs.filter(status=status)
    if q:
        regs = regs.filter(Q(display_name__icontains=q) | Q(user__email__icontains=q))
    team_of = {}
    for tm in (comp.teams.filter(is_active=True).prefetch_related("memberships__registration")):
        for m in tm.memberships.all():
            if m.left_at is None:
                team_of[m.registration_id] = tm
    rows = [{"reg": r, "team": team_of.get(r.id),
             "problem": comp.eligibility_problem(r.gender, r.skill)} for r in regs]
    teams = []
    for t in comp.teams.filter(is_active=True).prefetch_related("memberships__registration"):
        members = [m.registration for m in t.memberships.all() if m.left_at is None]
        teams.append({"team": t, "members": members, "complete": len(members) == 2})
    new_invite = request.session.pop("new_invite", None)
    if new_invite:
        # Draw the QR now (an image is too big to keep in the session).
        new_invite["qr_img"] = qr_png_data_uri(new_invite["url"])
    return {
        "rows": rows, "q": q, "status": status, "teams": teams,
        "add_form": AddPlayerForm(initial={"skill": comp.skill}),
        "invite_form": InviteForm(),
        "team_form": TeamForm(competition=comp) if comp.is_fixed else None,
        "invites": comp.invitations.all()[:20],
        "new_invite": new_invite,
        "unpaired": sum(1 for r in rows if r["reg"].is_active and not r["team"]) if comp.is_fixed else 0,
    }
def _tab_schedule(request, comp, session, admin, reg):
    if not session:
        return {}
    has_drafts = admin and session.matches.filter(status=Match.Status.DRAFT).exists()
    published_exists = session.matches.filter(status__in=LIVE).exists()
    g = sched.grid(session, drafts=has_drafts)
    my_match_ids = set()
    if reg:
        my_match_ids = set(MatchParticipant.objects.filter(registration=reg, match__session=session)
                           .values_list("match_id", flat=True))
    ctx = {"grid": g, "has_drafts": has_drafts, "published_exists": published_exists,
           "my_match_ids": my_match_ids, "target": sched.effective_target(session)}
    if admin:
        ctx.update({
            "feasibility": sched.feasibility(session),
            "diag": session.last_diagnostics,
            "conflicts": sched.conflicts(session) if published_exists else [],
            "all_courts": comp.courts.filter(is_active=True),
            "closed_ids": set(session.closed_courts.values_list("id", flat=True)),
            "total_drafts": comp.matches.filter(status=Match.Status.DRAFT).count(),
        })
    return ctx


def _tab_scores(request, comp, session, admin, reg):
    if not session:
        return {}
    show = request.GET.get("show", "open")
    qs = (session.matches.filter(status__in=LIVE).select_related("court", "score", "team1", "team2")
          .prefetch_related("participants__registration").order_by("round_number", "court__order"))
    if show == "open":
        qs = qs.exclude(status=Match.Status.FINAL)
    elif show == "final":
        qs = qs.filter(status=Match.Status.FINAL)
    return {"score_matches": qs, "show": show}


def _tab_leaderboards(request, comp, session, admin, reg):
    return {"standings": scoring.standings_payload(comp)}


def _tab_settings(request, comp, session, admin, reg):
    User = get_user_model()
    return {
        "settings_form": SettingsForm(instance=comp),
        "court_form": CourtForm(),
        "courts": comp.courts.all(),
        "audit": comp.audit_events.select_related("actor")[:30],
        "admins": User.objects.filter(org_memberships__organization=comp.organization).distinct(),
        "assignments": CourtAdminAssignment.objects.filter(session__competition=comp)
        .select_related("session", "court", "admin"),
        "reopen_form": ReasonForm(),
    }


def _back(comp, tab, extra=""):
    return redirect(reverse("competitions:detail", args=[comp.pk]) + f"?tab={tab}{extra}")


# ==========================================================================
# Roster actions
# ==========================================================================
@competition_admin_required
@require_POST
def add_player(request, comp):
    form = AddPlayerForm(request.POST)
    if form.is_valid():
        try:
            reg = services.add_player_manually(comp, request.user, form.cleaned_data["display_name"],
                                               form.cleaned_data["gender"], form.cleaned_data["skill"])
            messages.success(request, f"Added {reg.display_name}.")
        except ServiceError as e:
            messages.error(request, str(e))
    else:
        messages.error(request, "Enter a name for the player.")
    return _back(comp, "roster")


@competition_admin_required
def withdraw_player(request, comp, reg_id):
    reg = get_object_or_404(Registration, pk=reg_id, competition=comp)
    affected = services._future_unplayed(comp).filter(participants__registration=reg) \
        .select_related("court").order_by("start")
    if request.method == "POST":
        try:
            n = services.withdraw(reg, request.user)
            services.notify([reg.user], comp, f"You were withdrawn from {comp.name}.")
            messages.success(request, f"{reg.display_name} withdrawn. {n} future match(es) need repair: "
                                      "replace the player or regenerate those weeks.")
        except ServiceError as e:
            messages.error(request, str(e))
        return _back(comp, "roster")
    return render(request, "competitions/confirm.html", {
        "competition": comp, "title": f"Withdraw {reg.display_name}?",
        "body": "Completed scores are kept. Their future unplayed matches will be flagged so you can "
                "replace them or regenerate those weeks.",
        "affected": affected, "danger": True, "button": "Withdraw player"})


@competition_admin_required
def replace_player(request, comp, reg_id):
    old = get_object_or_404(Registration, pk=reg_id, competition=comp)
    form = ReplaceForm(request.POST or None, competition=comp, exclude=old)
    affected = services._future_unplayed(comp).filter(participants__registration=old) \
        .select_related("court").order_by("start")
    if request.method == "POST" and form.is_valid():
        try:
            new = form.cleaned_data["replacement"]
            with transaction.atomic():
                if not new:
                    new = services.add_player_manually(comp, request.user, form.cleaned_data["new_name"],
                                                       form.cleaned_data["new_gender"] or old.gender,
                                                       comp.skill)
                n = services.replace_registration(old, new, request.user)
            messages.success(request, f"{new.display_name} now takes {old.display_name}'s place "
                                      f"in {n} upcoming match(es).")
            return _back(comp, "roster")
        except ServiceError as e:
            form.add_error(None, str(e))
    return render(request, "competitions/replace.html",
                  {"competition": comp, "old": old, "form": form, "affected": affected})

@competition_admin_required
def roster_template(request, comp):
    """Download a blank roster template (Excel by default, ?format=csv for CSV)."""
    if request.GET.get("format") == "csv":
        response = HttpResponse(roster_import.build_template_csv(), content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="roster-template.csv"'
    else:
        response = HttpResponse(
            roster_import.build_template_xlsx(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        response["Content-Disposition"] = 'attachment; filename="roster-template.xlsx"'
    return response


@competition_admin_required
def roster_upload(request, comp):
    """Step 1: upload → preview with row-by-row checks.  Step 2: confirm → import."""
    session_key = f"roster_import_{comp.pk}"

    if request.method == "POST" and request.POST.get("action") == "confirm":
        rows = request.session.pop(session_key, None)
        if not rows:
            messages.error(request, "That preview expired. Please upload the file again.")
            return redirect("competitions:roster_upload", pk=comp.pk)
        try:
            n = services.import_players(comp, request.user, rows,
                                        auto_pair_teams=request.POST.get("auto_pair") == "on")
        except ServiceError as e:
            messages.error(request, str(e))
            return redirect("competitions:roster_upload", pk=comp.pk)
        messages.success(request, f"Imported {n} player{'s' if n != 1 else ''}.")
        return _back(comp, "roster")

    form = RosterUploadForm(request.POST or None, request.FILES or None)
    preview = None
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            if upload.size > roster_import.MAX_BYTES:
                raise ValueError("That file is larger than 1 MB.")
            parsed = roster_import.parse_rows(roster_import.read_rows(upload.name, upload.read()),
                                              default_skill=comp.skill)
        except ValueError as e:
            form.add_error("file", str(e))
        else:
            on_roster = {n.strip().lower() for n in comp.registrations.filter(
                status=Registration.Status.ACTIVE).values_list("display_name", flat=True)}
            for p in parsed:
                if p["errors"]:
                    continue
                problem = comp.eligibility_problem(p["gender"], p["skill"])
                if problem:
                    p["errors"].append(problem)
                elif p["name"].lower() in on_roster:
                    p["errors"].append("Already on the roster")
            good = [{k: p[k] for k in ("name", "gender", "skill", "email")}
                    for p in parsed if not p["errors"]]
            request.session[session_key] = good       # remembered until you press Import
            preview = {"rows": parsed, "good": len(good), "bad": len(parsed) - len(good)}
            if not parsed:
                form.add_error("file", "No players found. Is the first sheet filled in?")
    return render(request, "competitions/roster_upload.html",
                  {"competition": comp, "form": form, "preview": preview})

@competition_admin_required
@require_POST
def add_team(request, comp):
    form = TeamForm(request.POST, competition=comp)
    if form.is_valid():
        try:
            t = services.create_team(comp, request.user, form.cleaned_data["player_a"],
                                     form.cleaned_data["player_b"], form.cleaned_data["name"])
            messages.success(request, f"Team {t.name} created.")
        except ServiceError as e:
            messages.error(request, str(e))
    else:
        messages.error(request, "Pick two available players.")
    return _back(comp, "roster")


@competition_admin_required
@require_POST
def auto_pair(request, comp):
    try:
        n = services.auto_pair(comp, request.user)
        messages.success(request, f"Created {n} team(s)." if n else "No eligible unpaired players to pair.")
    except ServiceError as e:
        messages.error(request, str(e))
    return _back(comp, "roster")


@competition_admin_required
@require_POST
def dissolve_team(request, comp, team_id):
    team = get_object_or_404(Team, pk=team_id, competition=comp)
    try:
        services.dissolve_team(team, request.user)
        messages.success(request, f"Team {team.name} dissolved.")
    except ServiceError as e:
        messages.error(request, str(e))
    return _back(comp, "roster")


@competition_admin_required
@require_POST
def add_invite(request, comp):
    form = InviteForm(request.POST)
    if form.is_valid():
        try:
            inv, raw = services.create_invitation(comp, request.user, form.cleaned_data["days"],
                                                  form.cleaned_data["max_uses"], form.cleaned_data["label"])
            # Shown ONCE (only a digest is stored). Kept in the session just for the redirect.
            request.session["new_invite"] = {
                "code": raw, "url": request.build_absolute_uri(reverse("competitions:join_code", args=[raw])),
                "expires": timezone.localtime(inv.expires_at).strftime("%b %d, %Y %I:%M %p")}
            messages.success(request, "Invite created. Copy it now — for security it won't be shown again.")
        except ServiceError as e:
            messages.error(request, str(e))
    return _back(comp, "roster")

@competition_admin_required
@require_POST
def invite_qr(request, comp):
    """Download the QR for an invite as a PNG. POST, so the secret code never appears in a
    URL or the server log. Only works for a valid invite of THIS competition."""
    code = request.POST.get("code", "")
    inv = services.find_invitation(code)
    if not inv or inv.competition_id != comp.pk or not inv.is_valid:
        raise Http404
    url = request.build_absolute_uri(reverse("competitions:join_code", args=[code]))
    response = HttpResponse(qr_png(url), content_type="image/png")
    response["Content-Disposition"] = f'attachment; filename="invite-qr-{comp.pk}.png"'
    return response

@competition_admin_required
@require_POST
def revoke_invite(request, comp, inv_id):
    inv = get_object_or_404(Invitation, pk=inv_id, competition=comp)
    if not inv.revoked_at:
        inv.revoked_at = timezone.now()
        inv.save(update_fields=["revoked_at"])
        services.audit(comp, request.user, "invite.revoke", invitation=inv.pk)
    messages.success(request, "Invite revoked.")
    return _back(comp, "roster")


# ==========================================================================
# Schedule actions
# ==========================================================================
@competition_admin_required
def generate(request, comp, session_id):
    session = get_object_or_404(Session, pk=session_id, competition=comp)
    published = session.matches.filter(status__in=LIVE).exists()
    if request.method == "POST":
        if published and request.POST.get("confirm") != "yes":
            messages.error(request, "Confirm that you want to rebuild a published week.")
            return redirect("competitions:generate", pk=comp.pk, session_id=session.pk)
        seed = request.POST.get("seed")
        try:
            result = sched.generate_session(session, request.user,
                                            int(seed) if seed and seed.isdigit() else None)
        except ServiceError as e:
            messages.error(request, str(e))
            return _back(comp, "schedule", f"&week={session.week_number}")
        if not result.feasibility.ok:
            messages.error(request, "Can't build this week: " + " ".join(result.feasibility.errors))
        elif result.ok:
            messages.success(request, f"Draft ready: {len([m for m in result.matches if not m.locked])} "
                                      "matches. Review the preview, then Publish.")
        else:
            messages.warning(request, "Draft created with unmet targets — see diagnostics before "
                                      "publishing.")
        return _back(comp, "schedule", f"&week={session.week_number}")
    if not published:  # nothing to lose: generate straight away via a small form
        return _back(comp, "schedule", f"&week={session.week_number}")
    now = timezone.now()
    keep = session.matches.filter(Q(status__in=[Match.Status.FINAL, Match.Status.IN_PROGRESS]) |
                                  Q(is_locked=True) | Q(start__lte=now), status__in=LIVE).count()
    change = session.matches.filter(status=Match.Status.SCHEDULED, is_locked=False, start__gt=now).count()
    return render(request, "competitions/confirm_regenerate.html", {
        "competition": comp, "session": session, "keep": keep, "change": change,
        "feasibility": sched.feasibility(session)})


@competition_admin_required
@require_POST
def discard(request, comp, session_id):
    session = get_object_or_404(Session, pk=session_id, competition=comp)
    sched.discard_drafts(session, request.user)
    messages.success(request, "Draft discarded. The published schedule is unchanged.")
    return _back(comp, "schedule", f"&week={session.week_number}")


@competition_admin_required
@require_POST
def publish(request, comp):
    try:
        v = sched.publish(comp, request.user, request.POST.get("version", "-1"))
        messages.success(request, f"Schedule v{v} published. Players can see their courts now.")
    except ServiceError as e:
        messages.error(request, str(e))
    return _back(comp, "schedule", f"&week={request.POST.get('week', '')}")


@competition_admin_required
def edit_session(request, comp, session_id):
    session = get_object_or_404(Session, pk=session_id, competition=comp)
    before = sched.feasibility(session)
    form = SessionForm(request.POST or None, instance=session)
    if request.method == "POST" and form.is_valid():
        form.save()
        services.audit(comp, request.user, "session.edit", session=session.pk,
                       data={k: str(v) for k, v in form.cleaned_data.items()})
        after = sched.feasibility(session)
        if not after.ok:
            messages.warning(request, "Saved, but this week is now infeasible: " + " ".join(after.errors))
        else:
            messages.success(request, "Week updated. Regenerate it to apply the change to the schedule.")
        return _back(comp, "schedule", f"&week={session.week_number}")
    return render(request, "competitions/session_edit.html",
                  {"competition": comp, "session": session, "form": form, "feasibility": before})


@competition_admin_required
@require_POST
def toggle_court(request, comp, session_id, court_id):
    session = get_object_or_404(Session, pk=session_id, competition=comp)
    court = get_object_or_404(Court, pk=court_id, competition=comp)
    closing = not session.closed_courts.filter(pk=court.pk).exists()
    sched.set_court_closed(session, court, closing, request.user)
    if closing:
        messages.warning(request, f"{court.name} closed for week {session.week_number}. Matches on it "
                                  "are flagged; regenerate the week to repair (played matches stay put).")
    else:
        messages.success(request, f"{court.name} reopened.")
    return _back(comp, "schedule", f"&week={session.week_number}")


@competition_admin_required
def edit_match(request, comp, match_id):
    match = get_object_or_404(Match.objects.select_related("session"), pk=match_id, competition=comp)
    teams = [t for t in comp.teams.filter(is_active=True)] if comp.is_fixed else []
    players = list(comp.registrations.filter(status="active")) if comp.is_scramble else []
    s1 = [p.registration_id for p in match.participants.all() if p.side == 1]
    s2 = [p.registration_id for p in match.participants.all() if p.side == 2]
    initial = {"version": match.version, "round_number": match.round_number, "court": match.court_id,
               "team1": match.team1_id, "team2": match.team2_id}
    for i, rid in enumerate(s1 + s2, start=1):
        initial[f"p{i}"] = rid
    form = MatchEditForm(request.POST or None, match=match, teams=teams, players=players, initial=initial)
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        try:
            sched.edit_match(match, request.user, d["court"], d["round_number"],
                             [d.get("p1"), d.get("p2")], [d.get("p3"), d.get("p4")],
                             d.get("team1"), d.get("team2"), d["version"])
            messages.success(request, "Match updated.")
            return _back(comp, "schedule", f"&week={match.session.week_number}")
        except ServiceError as e:
            form.add_error(None, str(e))
    return render(request, "competitions/match_edit.html",
                  {"competition": comp, "match": match, "form": form})


@competition_admin_required
@require_POST
def toggle_lock(request, comp, match_id):
    match = get_object_or_404(Match, pk=match_id, competition=comp)
    match.is_locked = not match.is_locked
    match.version += 1
    match.save(update_fields=["is_locked", "version", "updated_at"])
    services.audit(comp, request.user, "match.lock" if match.is_locked else "match.unlock", match=match.pk)
    messages.success(request, "Match pinned — regeneration won't move it." if match.is_locked
                     else "Match unpinned.")
    return _back(comp, "schedule", f"&week={match.session.week_number}")


# ==========================================================================
# Scores
# ==========================================================================
@login_required
@require_POST
def submit_score(request, pk, match_id):
    comp = get_object_or_404(Competition, pk=pk)
    match = get_object_or_404(Match.objects.select_related("competition", "session"), pk=match_id,
                              competition=comp)
    if not can_submit_score(request.user, match):
        raise PermissionDenied
    form = ScoreForm(request.POST)
    if form.is_valid():
        d = form.cleaned_data
        try:
            scoring.submit_score(match, request.user, d["score1"], d["score2"], d["version"], d["reason"])
            messages.success(request, f"Score saved: {d['score1']}–{d['score2']}.")
        except ServiceError as e:
            messages.error(request, str(e))
    else:
        messages.error(request, "Enter both scores as whole numbers (0 or more).")
    nxt = request.POST.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return _back(comp, "scores", f"&week={match.session.week_number}")


@competition_admin_required
@require_POST
def void_score(request, comp, match_id):
    match = get_object_or_404(Match.objects.select_related("session"), pk=match_id, competition=comp)
    try:
        scoring.void_score(match, request.user, request.POST.get("reason", ""))
        messages.success(request, "Score voided. Standings recalculated.")
    except ServiceError as e:
        messages.error(request, str(e))
    return _back(comp, "scores", f"&week={match.session.week_number}&show=all")


@competition_admin_required
@require_POST
def start_match(request, comp, match_id):
    match = get_object_or_404(Match.objects.select_related("session"), pk=match_id, competition=comp)
    try:
        scoring.set_in_progress(match, request.user)
        messages.success(request, "Match marked in progress.")
    except ServiceError as e:
        messages.error(request, str(e))
    return _back(comp, "scores", f"&week={match.session.week_number}")


# ==========================================================================
# Settings & lifecycle
# ==========================================================================
@competition_admin_required
@require_POST
def update_settings(request, comp):
    before = {f: getattr(comp, f) for f in SettingsForm.Meta.fields}
    form = SettingsForm(request.POST, instance=comp)
    if form.is_valid():
        comp = form.save(commit=False)
        if comp.kind == Competition.Kind.TOURNAMENT:
            comp.allow_player_scores = False
        comp.save()
        changed = {f: [str(before[f]), str(getattr(comp, f))] for f in before if before[f] != getattr(comp, f)}
        services.audit(comp, request.user, "competition.settings", changed=changed)
        messages.success(request, "Settings saved. Check each week's feasibility on the Schedule tab.")
    else:
        messages.error(request, "Please fix the highlighted settings: " +
                       "; ".join(f"{k}: {v[0]}" for k, v in form.errors.items()))
    return _back(comp, "settings")


@competition_admin_required
@require_POST
def add_court(request, comp):
    form = CourtForm(request.POST)
    if form.is_valid():
        name = form.cleaned_data["name"].strip()
        if comp.courts.filter(name__iexact=name).exists():
            messages.error(request, "A court with that name already exists.")
        else:
            Court.objects.create(competition=comp, name=name, order=comp.courts.count())
            services.audit(comp, request.user, "court.add", name=name)
            messages.success(request, f"{name} added.")
    return _back(comp, "settings")


@competition_admin_required
@require_POST
def toggle_court_active(request, comp, court_id):
    court = get_object_or_404(Court, pk=court_id, competition=comp)
    court.is_active = not court.is_active
    court.save(update_fields=["is_active"])
    services.audit(comp, request.user, "court.activate" if court.is_active else "court.deactivate",
                   court=court.pk)
    messages.success(request, f"{court.name} {'enabled' if court.is_active else 'disabled'} for all weeks.")
    return _back(comp, "settings")


@competition_admin_required
@require_POST
def assign_court_admin(request, comp):
    try:
        session = comp.sessions.get(pk=request.POST.get("session"))
        court = comp.courts.get(pk=request.POST.get("court"))
        user = get_user_model().objects.get(pk=request.POST.get("admin"),
                                            org_memberships__organization=comp.organization)
    except (Session.DoesNotExist, Court.DoesNotExist, get_user_model().DoesNotExist, ValueError):
        messages.error(request, "Pick a week, court and admin.")
        return _back(comp, "settings")
    CourtAdminAssignment.objects.get_or_create(session=session, court=court, admin=user)
    services.audit(comp, request.user, "court.assign_admin", session=session.pk, court=court.pk, admin=user.pk)
    messages.success(request, f"{user.get_username()} assigned to {court.name}, week {session.week_number}. "
                              "(Dashboard filter only — admin rights stay equal.)")
    return _back(comp, "settings")


@competition_admin_required
def change_state(request, comp, action):
    if action not in ("complete", "reopen", "cancel"):
        raise Http404
    if request.method == "POST":
        try:
            if action == "complete":
                services.complete_competition(comp, request.user)
                messages.success(request, "Competition completed. Final standings frozen.")
            elif action == "reopen":
                services.reopen_competition(comp, request.user, request.POST.get("reason", ""))
                messages.success(request, "Competition reopened (logged in the audit trail).")
            else:
                services.cancel_competition(comp, request.user, request.POST.get("reason", ""))
                messages.success(request, "Competition cancelled.")
        except ServiceError as e:
            messages.error(request, str(e))
        return _back(comp, "settings")
    text = {
        "complete": ("Complete this competition?", "Final standings will be frozen as a snapshot. "
                     "You can reopen later (audited).", "Complete", False),
        "reopen": ("Reopen this competition?", "The frozen snapshot is cleared and scores can be "
                   "edited again. A reason is required.", "Reopen", False),
        "cancel": ("Cancel this competition?", "All unplayed matches are cancelled and players are "
                   "notified. Completed scores are kept.", "Cancel competition", True),
    }[action]
    return render(request, "competitions/confirm.html", {
        "competition": comp, "title": text[0], "body": text[1], "button": text[2], "danger": text[3],
        "need_reason": action in ("reopen", "cancel")})


# ==========================================================================
# Live data (polling) & spectator board
# ==========================================================================
def _etag_response(request, comp, build):
    etag = f'"{comp.pk}-{comp.live_stamp.timestamp():.3f}-{comp.state}"'
    if request.headers.get("If-None-Match") == etag:
        resp = HttpResponseNotModified()
    else:
        resp = JsonResponse(build())
    resp["ETag"] = etag
    resp["Cache-Control"] = "no-cache"
    return resp


def _board_session(comp):
    today = timezone.localdate()
    live = comp.sessions.filter(matches__status__in=LIVE).distinct()
    return live.filter(date__gte=today).first() or live.order_by("-week_number").first()


def _board_matches(session):
    if not session:
        return []
    out = []
    for m in (session.matches.filter(status__in=LIVE).select_related("court", "score", "team1", "team2")
              .prefetch_related("participants__registration").order_by("round_number", "court__order")):
        score = m.score if hasattr(m, "score") and m.score.status == "final" else None
        out.append({"round": m.round_label, "court": m.court.name if m.court else "—",
                    "time": timezone.localtime(m.start).strftime("%I:%M %p").lstrip("0"),
                    "side1": m.side_name(1), "side2": m.side_name(2), "status": m.status,
                    "status_label": m.get_status_display(),
                    "score": f"{score.score1}–{score.score2}" if score else ""})
    return out


@login_required
def standings_json(request, pk):
    comp = get_object_or_404(Competition, pk=pk)
    if not (is_comp_admin(request.user, comp) or player_registration(request.user, comp) or comp.public_board):
        raise PermissionDenied
    return _etag_response(request, comp, lambda: {"standings": scoring.standings_payload(comp)})


def board(request, slug):
    comp = get_object_or_404(Competition, public_slug=slug)
    if not comp.public_board:
        raise Http404
    session = _board_session(comp)
    return render(request, "competitions/board.html", {
        "competition": comp, "session": session, "matches": _board_matches(session),
        "standings": scoring.standings_payload(comp)})


def board_json(request, slug):
    comp = get_object_or_404(Competition, public_slug=slug)
    if not comp.public_board:
        raise Http404
    return _etag_response(request, comp, lambda: {
        "standings": scoring.standings_payload(comp),
        "matches": _board_matches(_board_session(comp))})


@login_required
def notifications(request):
    items = request.user.notifications.select_related("competition")[:50]
    if request.method == "POST":
        request.user.notifications.filter(is_read=False).update(is_read=True)
        messages.success(request, "All caught up.")
        return redirect("competitions:notifications")
    return render(request, "competitions/notifications.html", {"items": items})
