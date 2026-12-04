"""
CourtFlow scheduling engine — PURE PYTHON, no Django imports.

Keeping this file free of Django means the hard part of the project (making a
fair, conflict-free schedule) can be unit-tested on its own and reused from
views, management commands or the assistant.

Vocabulary used everywhere in the UI and code
---------------------------------------------
* entrant  – the thing that earns standings: a fixed TEAM (fixed doubles) or a
             single PLAYER (scramble).
* game     – one match from one entrant's point of view. "5 games per entrant"
             means each team (or player) plays 5 times.
* match    – one 2-vs-2 contest on one court in one slot (4 distinct players).
* slot     – a time window (e.g. 15 min) inside a session. Slots are also the
             "rounds" shown in the UI: round 1 = slot 1.
* BYE      – an entrant who is idle in a slot. A BYE is never a win, never
             points, and never counts as a game played.

Strategy (deterministic for a given seed)
-----------------------------------------
Fixed doubles: circle-method round robin (a dummy BYE team is added when the
team count is odd), pairings taken in order until every team reaches its
target, then packed into slots/courts.
Scramble: slot-by-slot bounded search over four-player groups and their three
possible 2-vs-2 splits, rotating idle players and minimising partner /
opponent repeats.
Both run several seeded attempts and keep the best: fewest unmet games first
(fulfilment), then fewest repeats (fairness), then fewest slots (utilisation).
Hard rules are never relaxed; if something can't be satisfied it is reported in
`unmet` / `diagnostics` and `ok` is False.
"""
from __future__ import annotations

import itertools
import random
import time
from collections import Counter
from dataclasses import dataclass, field

FIXED = "fixed"
SCRAMBLE = "scramble"


def pair_key(a, b):
    return frozenset((a, b))


# --------------------------------------------------------------------------
# Data passed in / out
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class FixedTeam:
    id: int
    players: tuple  # two player ids


@dataclass
class LockedMatch:
    """A match that must stay exactly where it is (completed, in progress, or
    pinned by the director). It occupies its court/slot and counts toward
    games and repeat history."""
    slot: int
    court: int
    side1: tuple
    side2: tuple
    team1: int | None = None
    team2: int | None = None


@dataclass
class ScheduleRequest:
    mode: str                      # FIXED or SCRAMBLE
    slots: int                     # number of time slots in the session
    courts: list                   # available court ids
    game_target: int               # games per entrant this session
    teams: list = field(default_factory=list)    # FixedTeam list (fixed)
    players: list = field(default_factory=list)  # player ids (scramble)
    allow_opponent_repeats: bool = False
    allow_partner_repeats: bool = False
    # Prior meetings when the repeat scope is the whole league:
    history_opponents: Counter = field(default_factory=Counter)
    history_partners: Counter = field(default_factory=Counter)
    locked: list = field(default_factory=list)
    seed: int = 1
    attempts: int = 40
        # Stop trying new variations after this many seconds and keep the best so far.
    # Keeps the web request well under the server's timeout on slow (free) hosting.
    time_budget: float = 6.0


@dataclass
class DraftMatch:
    slot: int
    court: int
    side1: tuple
    side2: tuple
    team1: int | None = None
    team2: int | None = None
    locked: bool = False

    @property
    def players(self):
        return set(self.side1) | set(self.side2)


@dataclass
class FeasibilityReport:
    mode: str
    entrants: int
    courts: int
    slots: int
    game_target: int
    concurrency: int = 0        # matches that can run at the same time
    capacity: int = 0           # concurrency * slots
    required_matches: int = 0   # total matches needed for the target
    min_slots_needed: int = 0
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    options: list = field(default_factory=list)

    @property
    def ok(self):
        return not self.errors

    def as_dict(self):
        return {
            "ok": self.ok, "mode": self.mode, "entrants": self.entrants,
            "courts": self.courts, "slots": self.slots,
            "game_target": self.game_target, "concurrency": self.concurrency,
            "capacity": self.capacity, "required_matches": self.required_matches,
            "min_slots_needed": self.min_slots_needed, "errors": self.errors,
            "warnings": self.warnings, "options": self.options,
        }


@dataclass
class ScheduleResult:
    ok: bool
    matches: list
    byes: dict          # slot -> sorted list of idle entrant ids
    games: dict         # entrant id -> games scheduled (incl. locked)
    unmet: dict         # entrant id -> games short of target
    partner_repeats: int
    opponent_repeats: int
    diagnostics: list
    feasibility: FeasibilityReport
    seed: int

    @property
    def rounds_used(self):
        return len({m.slot for m in self.matches})


# --------------------------------------------------------------------------
# Feasibility
# --------------------------------------------------------------------------
def compute_slots(session_minutes: int, slot_minutes: int) -> int:
    """floor(session minutes / slot minutes) — slot includes changeover."""
    if slot_minutes <= 0 or session_minutes <= 0:
        return 0
    return session_minutes // slot_minutes


def check_feasibility(mode, entrants, courts, slots, game_target,
                      allow_opponent_repeats=False, allow_partner_repeats=False):
    """Fast arithmetic checks run BEFORE solving (and live in the wizard)."""
    r = FeasibilityReport(mode=mode, entrants=entrants, courts=courts,
                          slots=slots, game_target=game_target)
    per_match = 2 if mode == FIXED else 4
    unit = "teams" if mode == FIXED else "players"

    if entrants < per_match:
        r.errors.append(f"Need at least {per_match} {unit}; you have {entrants}.")
        return r
    if courts < 1:
        r.errors.append("No courts are available.")
        return r
    if slots < 1:
        r.errors.append("The session is shorter than one match slot.")
        return r
    if game_target < 1:
        r.errors.append("Games per entrant must be at least 1.")
        return r

    r.concurrency = min(courts, entrants // per_match)
    r.capacity = r.concurrency * slots
    total_entries = entrants * game_target
    r.required_matches = total_entries // per_match
    r.min_slots_needed = -(-r.required_matches // r.concurrency)  # ceil

    if total_entries % per_match:
        short = per_match - (total_entries % per_match)
        r.warnings.append(
            f"{entrants} {unit} × {game_target} games doesn't divide evenly into "
            f"matches of {per_match}; about {short} entrant(s) will finish one game short.")
        r.options.append("Change the games target or add/remove an entrant to even it out.")

    if game_target > slots:
        r.errors.append(
            f"Each entrant can play at most once per slot, so {slots} slots allow at "
            f"most {slots} games each (target is {game_target}).")
        r.options.append("Lengthen the session or shorten the match slot.")

    if r.required_matches > r.capacity:
        max_target = (r.capacity * per_match) // entrants
        r.errors.append(
            f"{r.required_matches} matches are needed but only {r.capacity} fit "
            f"({r.concurrency} at a time × {slots} slots).")
        r.options.append(f"Lower the target to {max_target} games per entrant.")
        r.options.append("Add courts, lengthen the session, or shorten the slot.")

    if courts > r.concurrency:
        r.warnings.append(
            f"Only {r.concurrency} match(es) can run at once with {entrants} {unit}; "
            f"{courts - r.concurrency} court(s) will sit unused.")

    if mode == FIXED and not allow_opponent_repeats and game_target > entrants - 1:
        r.errors.append(
            f"With {entrants} teams each team has only {entrants - 1} distinct opponents, "
            f"so {game_target} games requires repeat opponents.")
        r.options.append("Allow opponent repeats, or lower the target to "
                         f"{entrants - 1}.")
    if mode == SCRAMBLE:
        if not allow_partner_repeats and game_target > entrants - 1:
            r.errors.append(
                f"With {entrants} players each person has only {entrants - 1} possible "
                f"partners, so {game_target} games requires repeat partners.")
            r.options.append("Allow partner repeats or lower the target.")
        if not allow_opponent_repeats and 2 * game_target > entrants - 1:
            r.errors.append(
                f"Each game has 2 opponents, so {game_target} games needs "
                f"{2 * game_target} different opponents but only {entrants - 1} exist.")
            r.options.append("Allow opponent repeats (common in scramble), or lower the "
                             f"target to {(entrants - 1) // 2}.")
    return r


# --------------------------------------------------------------------------
# Validation shared by generation AND manual admin edits
# --------------------------------------------------------------------------
def validate_matches(matches, mode, teams=None, allow_opponent_repeats=True,
                     allow_partner_repeats=True, history_opponents=None,
                     history_partners=None, courts=None, slots=None):
    """Return a list of human-readable errors (empty list = valid)."""
    errors = []
    team_of = {}
    team_players = {}
    for t in teams or []:
        team_players[t.id] = set(t.players)
        for p in t.players:
            team_of[p] = t.id
    seen_player = {}
    seen_court = {}
    opp = Counter(history_opponents or {})
    par = Counter(history_partners or {})

    for m in sorted(matches, key=lambda x: (x.slot, x.court)):
        label = f"Round {m.slot + 1}, court {m.court}"
        players = list(m.side1) + list(m.side2)
        if len(m.side1) != 2 or len(m.side2) != 2 or len(set(players)) != 4:
            errors.append(f"{label}: a match needs four different players (2 per side).")
        if slots is not None and not (0 <= m.slot < slots):
            errors.append(f"{label}: outside the session's time slots.")
        if courts is not None and m.court not in courts:
            errors.append(f"{label}: court is closed or unavailable.")
        key = (m.slot, m.court)
        if key in seen_court:
            errors.append(f"{label}: court double-booked.")
        seen_court[key] = m
        for p in players:
            if (m.slot, p) in seen_player:
                errors.append(f"{label}: player {p} is already playing in this slot.")
            seen_player[(m.slot, p)] = m
        if mode == FIXED:
            for side, team in ((m.side1, m.team1), (m.side2, m.team2)):
                if team is None:
                    errors.append(f"{label}: sides must be registered fixed teams.")
                elif not getattr(m, "locked", False) and set(side) != team_players.get(team, set()):
                    errors.append(f"{label}: sides must be registered fixed teams.")
            if m.team1 is not None and m.team2 is not None:
                k = pair_key(m.team1, m.team2)
                if opp[k] and not allow_opponent_repeats:
                    errors.append(f"{label}: these teams already met (repeats disabled).")
                opp[k] += 1
        else:
            for a, b in (tuple(m.side1), tuple(m.side2)):
                k = pair_key(a, b)
                if par[k] and not allow_partner_repeats:
                    errors.append(f"{label}: partners {a} & {b} repeat (disabled).")
                par[k] += 1
            for a in m.side1:
                for b in m.side2:
                    k = pair_key(a, b)
                    if opp[k] and not allow_opponent_repeats:
                        errors.append(f"{label}: opponents {a} & {b} repeat (disabled).")
                    opp[k] += 1
    return errors


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def circle_rounds(ids):
    """Round-robin rounds via the circle method. None = BYE dummy."""
    arr = list(ids)
    if len(arr) % 2:
        arr.append(None)
    n = len(arr)
    rounds = []
    for _ in range(n - 1):
        rounds.append([(arr[i], arr[n - 1 - i]) for i in range(n // 2)])
        arr = [arr[0], arr[-1]] + arr[1:-1]
    return rounds


def _slot_courts(req):
    """Per slot: which courts are still free after locked matches."""
    free = {s: list(req.courts) for s in range(req.slots)}
    busy = {s: set() for s in range(req.slots)}
    for lm in req.locked:
        if lm.slot in free and lm.court in free[lm.slot]:
            free[lm.slot].remove(lm.court)
        busy.setdefault(lm.slot, set()).update(lm.side1, lm.side2)
    return free, busy


# --------------------------------------------------------------------------
# Fixed doubles
# --------------------------------------------------------------------------
def _fixed_attempt(req, rng, shuffle):
    team_ids = [t.id for t in req.teams]
    players_of = {t.id: tuple(t.players) for t in req.teams}
    team_of_player = {p: t.id for t in req.teams for p in t.players}
    games = Counter()
    opp = Counter(req.history_opponents)
    for lm in req.locked:
        t1 = lm.team1 if lm.team1 is not None else team_of_player.get(lm.side1[0])
        t2 = lm.team2 if lm.team2 is not None else team_of_player.get(lm.side2[0])
        games[t1] += 1
        games[t2] += 1
        opp[pair_key(t1, t2)] += 1

    order = team_ids[:]
    if shuffle:
        rng.shuffle(order)
    rounds = circle_rounds(order)
    n_real = len(team_ids)
    passes = 1
    if req.allow_opponent_repeats and n_real > 1:
        passes = -(-req.game_target // max(1, n_real - 1)) + 1

    need = {t: max(0, req.game_target - games[t]) for t in team_ids}
    pending = []  # (order index, t1, t2)
    idx = 0
    for _ in range(passes):
        for rnd in rounds:
            for a, b in rnd:
                if a is None or b is None:
                    continue
                if need[a] <= 0 or need[b] <= 0:
                    continue
                k = pair_key(a, b)
                if opp[k] and not req.allow_opponent_repeats:
                    continue
                pending.append((idx, a, b))
                idx += 1
                need[a] -= 1
                need[b] -= 1
                opp[k] += 1
    # Fix-up: pair leftover needy teams with each other if allowed.
    changed = True
    while changed:
        changed = False
        needy = sorted([t for t in team_ids if need[t] > 0], key=lambda t: -need[t])
        for a, b in itertools.combinations(needy, 2):
            if need[a] <= 0 or need[b] <= 0:
                continue
            k = pair_key(a, b)
            if opp[k] and not req.allow_opponent_repeats:
                continue
            pending.append((idx, a, b))
            idx += 1
            need[a] -= 1
            need[b] -= 1
            opp[k] += 1
            changed = True

    free, busy_players = _slot_courts(req)
    busy = {s: {team_of_player[p] for p in ps if p in team_of_player}
            for s, ps in busy_players.items()}
    for lm in req.locked:
        busy.setdefault(lm.slot, set()).update({lm.team1, lm.team2} - {None})
    remaining = pending
    placed = []
    for s in range(req.slots):
        if not remaining:
            break
        courts = list(free[s])
        used = set(busy.get(s, set()))
        load = Counter()
        for _, a, b in remaining:
            load[a] += 1
            load[b] += 1
        remaining.sort(key=lambda x: (-(load[x[1]] + load[x[2]]), x[0]))
        nxt = []
        for item in remaining:
            _, a, b = item
            if courts and a not in used and b not in used:
                placed.append(DraftMatch(slot=s, court=courts.pop(0),
                                         side1=players_of[a], side2=players_of[b],
                                         team1=a, team2=b))
                used.update((a, b))
            else:
                nxt.append(item)
        remaining = nxt

    # `remaining` pairings didn't fit in the time available; they are simply
    # not scheduled, so they don't count as games.
    final_games = Counter(games)
    for m in placed:
        final_games[m.team1] += 1
        final_games[m.team2] += 1
    repeats = sum(1 for m in placed
                  if req.history_opponents.get(pair_key(m.team1, m.team2), 0) > 0)
    seen = Counter()
    for m in placed:
        seen[pair_key(m.team1, m.team2)] += 1
    repeats += sum(c - 1 for c in seen.values() if c > 1)
    return placed, final_games, len(remaining), 0, repeats


# --------------------------------------------------------------------------
# Scramble
# --------------------------------------------------------------------------
def _splits(group):
    a, b, c, d = group
    return [((a, b), (c, d)), ((a, c), (b, d)), ((a, d), (b, c))]


def _scramble_attempt(req, rng, shuffle):
    players = list(req.players)
    if shuffle:
        rng.shuffle(players)
    games = Counter()
    partners = Counter(req.history_partners)
    opps = Counter(req.history_opponents)
    last_played = {p: -1 for p in players}
    for lm in req.locked:
        for side in (lm.side1, lm.side2):
            partners[pair_key(*side)] += 1
        for x in lm.side1:
            for y in lm.side2:
                opps[pair_key(x, y)] += 1
        for p in list(lm.side1) + list(lm.side2):
            games[p] += 1
            last_played[p] = max(last_played.get(p, -1), lm.slot)

    free, busy = _slot_courts(req)
    placed = []
    partner_repeats = 0
    opponent_repeats = 0

    def options_for(pool):
        """Best few (group, split) options from the top of the priority pool."""
        out = []
        for width in (12, 16):
            cand = pool[:width]
            pos = {p: i for i, p in enumerate(cand)}
            for combo in itertools.combinations(cand, 4):
                for s1, s2 in _splits(combo):
                    pr = partners[pair_key(*s1)] + partners[pair_key(*s2)]
                    orr = sum(opps[pair_key(x, y)] for x in s1 for y in s2)
                    if pr and not req.allow_partner_repeats:
                        continue
                    if orr and not req.allow_opponent_repeats:
                        continue
                    fairness = sum(games[p] for p in combo)
                    out.append(((fairness, pr * 3 + orr, sum(pos[p] for p in combo),
                                 rng.random()), s1, s2))
            if out or len(pool) <= width:
                break
        out.sort(key=lambda x: x[0])
        return out[:6]

    for s in range(req.slots):
        courts = list(free[s])
        if not courts:
            continue
        used = set(busy.get(s, set()))
        pool = [p for p in players if p not in used and games[p] < req.game_target]
        if len(pool) < 4:
            continue
        pool.sort(key=lambda p: (games[p], last_played[p], rng.random()))

        # Bounded DFS: fill as many courts as possible in this slot.
        best = []

        def dfs(avail, chosen, depth):
            nonlocal best
            if len(chosen) > len(best):
                best = list(chosen)
            if depth >= len(courts) or len(avail) < 4 or len(best) == len(courts):
                return
            for _, s1, s2 in options_for(avail)[:3]:
                taken = set(s1) | set(s2)
                chosen.append((s1, s2))
                dfs([p for p in avail if p not in taken], chosen, depth + 1)
                chosen.pop()
                if len(best) == len(courts):
                    return

        dfs(pool, [], 0)
        for court, (s1, s2) in zip(courts, best):
            if partners[pair_key(*s1)]:
                partner_repeats += 1
            if partners[pair_key(*s2)]:
                partner_repeats += 1
            for x in s1:
                for y in s2:
                    if opps[pair_key(x, y)]:
                        opponent_repeats += 1
                    opps[pair_key(x, y)] += 1
            partners[pair_key(*s1)] += 1
            partners[pair_key(*s2)] += 1
            for p in s1 + s2:
                games[p] += 1
                last_played[p] = s
            placed.append(DraftMatch(slot=s, court=court, side1=tuple(s1), side2=tuple(s2)))
    return placed, games, 0, partner_repeats, opponent_repeats


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------
def generate_schedule(req: ScheduleRequest) -> ScheduleResult:
    fixed = req.mode == FIXED
    entrant_ids = [t.id for t in req.teams] if fixed else list(req.players)
    report = check_feasibility(
        req.mode, len(entrant_ids), len(req.courts), req.slots, req.game_target,
        req.allow_opponent_repeats, req.allow_partner_repeats)

    diagnostics = []
    if fixed:
        for t in req.teams:
            if len(set(t.players)) != 2:
                report.errors.append(f"Team {t.id} must have exactly two players.")
    lock_errors = validate_matches(
        [DraftMatch(lm.slot, lm.court, tuple(lm.side1), tuple(lm.side2),
                    lm.team1, lm.team2, locked=True) for lm in req.locked],
        req.mode, teams=req.teams)
    report.errors.extend(f"Locked match problem: {e}" for e in lock_errors)

    if not report.ok:
        return ScheduleResult(False, [], {}, {}, {}, 0, 0,
                              ["Schedule not generated — fix the problems above."],
                              report, req.seed)

    attempt_fn = _fixed_attempt if fixed else _scramble_attempt
    # Fewest games anyone can be short when the numbers don't divide evenly
    # (e.g. 15 players x 14 games = 210 player-slots, 210 / 4 leaves 2 over).
    min_unmet = (len(entrant_ids) * req.game_target) % (2 if fixed else 4)
    started = time.monotonic()
    best = None
    for i in range(max(1, req.attempts)):
        rng = random.Random(req.seed * 7919 + i)
        placed, games, unscheduled, pr, orr = attempt_fn(req, rng, shuffle=i > 0)
        unmet_total = sum(max(0, req.game_target - games[e]) for e in entrant_ids)
        slots_used = len({m.slot for m in placed})
        score = (unmet_total, unscheduled, pr + orr, slots_used)
        if best is None or score < best[0]:
            best = (score, placed, games, unscheduled, pr, orr)
        if unmet_total == 0 and pr + orr == 0:
            break                                   # perfect
        # "As good as it gets": minimum possible shortfall and no repeat partners.
        # (In scramble, repeat OPPONENTS are unavoidable at players − 1 games.)
        if unmet_total <= min_unmet and not unscheduled and pr == 0 and (orr == 0 or not fixed):
            break
        if time.monotonic() - started > req.time_budget:
            break                                   # out of time: keep the best so far

    _, placed, games, unscheduled, pr, orr = best
    locked_drafts = [DraftMatch(lm.slot, lm.court, tuple(lm.side1), tuple(lm.side2),
                                lm.team1, lm.team2, locked=True) for lm in req.locked]
    all_matches = sorted(locked_drafts + placed, key=lambda m: (m.slot, m.court))

    # BYEs: idle entrants in every slot that has at least one match.
    byes = {}
    for s in sorted({m.slot for m in all_matches}):
        active = set()
        for m in all_matches:
            if m.slot == s:
                if fixed:
                    active.update({m.team1, m.team2})
                else:
                    active.update(m.players)
        idle = sorted(e for e in entrant_ids if e not in active)
        if idle:
            byes[s] = idle

    unmet = {e: req.game_target - games[e] for e in entrant_ids
             if games[e] < req.game_target}
    if unmet:
        diagnostics.append(
            f"{len(unmet)} entrant(s) are short of the {req.game_target}-game target "
            f"({sum(unmet.values())} game(s) total). Try allowing repeats, adding a "
            "slot or court, or adjusting the target.")
    if unscheduled:
        diagnostics.append(f"{unscheduled} pairing(s) did not fit in the time available.")
    if pr:
        diagnostics.append(f"{pr} repeat partner pairing(s) used (allowed by settings).")
    if orr:
        diagnostics.append(f"{orr} repeat opponent meeting(s) used (allowed by settings).")

    final_errors = validate_matches(
        all_matches, req.mode, teams=req.teams,
        allow_opponent_repeats=req.allow_opponent_repeats,
        allow_partner_repeats=req.allow_partner_repeats,
        history_opponents=req.history_opponents,
        history_partners=req.history_partners,
        courts=set(req.courts) | {lm.court for lm in req.locked}, slots=req.slots)
    if final_errors:   # safety net — should never happen
        diagnostics.extend(final_errors)

    ok = not unmet and not unscheduled and not final_errors
    return ScheduleResult(ok, all_matches, byes, dict(games), unmet, pr, orr,
                          diagnostics, report, req.seed)
