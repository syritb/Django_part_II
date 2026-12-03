"""
Score validation and standings — PURE PYTHON, no Django imports.

Standings are always recomputed from the authoritative list of finalised
results (never kept as running counters), so a corrected or voided score
fixes the leaderboard automatically.
"""
from __future__ import annotations

from dataclasses import dataclass, field

POINTS_ALL = "all"            # proposed default: every point scored counts
POINTS_WINNING = "winning"    # alternative: only points from games you won


def validate_score(score1, score2, win_score=11, win_by=2):
    """Return a list of errors for a pickleball game score."""
    errors = []
    try:
        s1, s2 = int(score1), int(score2)
    except (TypeError, ValueError):
        return ["Scores must be whole numbers."]
    if s1 < 0 or s2 < 0:
        return ["Scores can't be negative."]
    if s1 == s2:
        return ["Ties aren't allowed — one side must win."]
    hi, lo = max(s1, s2), min(s1, s2)
    if hi < win_score:
        errors.append(f"The winner must reach at least {win_score}.")
    elif hi - lo < win_by:
        errors.append(f"The winner must win by {win_by}.")
    elif hi > win_score and hi - lo != win_by:
        errors.append(
            f"A game past {win_score} ends as soon as someone leads by {win_by} "
            f"(e.g. {hi}-{hi - win_by}).")
    return errors


@dataclass
class GameResult:
    side1: tuple      # entrant ids credited with side 1 (1 team, or 2 players)
    side2: tuple
    score1: int
    score2: int


@dataclass
class Row:
    entrant: int
    name: str
    played: int = 0
    wins: int = 0
    losses: int = 0
    points_for: int = 0
    points_against: int = 0
    winning_points: int = 0
    rank: int = 0

    @property
    def diff(self):
        return self.points_for - self.points_against

    def as_dict(self):
        return {"entrant": self.entrant, "name": self.name, "rank": self.rank,
                "played": self.played, "wins": self.wins, "losses": self.losses,
                "points_for": self.points_for, "points_against": self.points_against,
                "diff": self.diff, "winning_points": self.winning_points}


def compute_rows(entrants: dict, results):
    """entrants: {id: display name}. results: iterable of GameResult (final,
    valid games only — BYEs, cancelled and unplayed matches are never passed)."""
    rows = {eid: Row(eid, name) for eid, name in entrants.items()}
    for r in results:
        if r.score1 == r.score2:
            continue
        sides = ((r.side1, r.score1, r.score2), (r.side2, r.score2, r.score1))
        for members, mine, theirs in sides:
            for e in members:
                row = rows.get(e)
                if row is None:
                    continue
                row.played += 1
                row.points_for += mine
                row.points_against += theirs
                if mine > theirs:
                    row.wins += 1
                    row.winning_points += mine
                else:
                    row.losses += 1
    return list(rows.values())


def _rank(rows, key):
    rows = sorted(rows, key=lambda r: (key(r), r.name.lower()))
    out = []
    prev_key, prev_rank = None, 0
    for i, row in enumerate(rows, start=1):
        k = key(row)
        row.rank = prev_rank if k == prev_key else i
        prev_key, prev_rank = k, row.rank
        out.append(row)
    return out


def rank_win_loss(rows):
    """Wins desc, losses asc, then point differential desc. Full ties share a rank."""
    return _rank([Row(**{**r.__dict__}) for r in rows],
                 key=lambda r: (-r.wins, r.losses, -r.diff))


def rank_points(rows, mode=POINTS_ALL):
    """Points desc (all points or winning-game points), then wins, then diff."""
    if mode == POINTS_WINNING:
        k = lambda r: (-r.winning_points, -r.wins, -r.diff)
    else:
        k = lambda r: (-r.points_for, -r.wins, -r.diff)
    return _rank([Row(**{**r.__dict__}) for r in rows], key=k)

#---------------------------------------------------------------------------
# Level check - helps directors spot players placed in the wrong skill level
#---------------------------------------------------------------------------
MIN_GAMES_FOR_LEVEL = 6 # don't judge anyone on fewer games that this

def level_check(row, min_games=MIN_GAMES_FOR_LEVEL):
    """Return (code, label) suggesting whether a playler looks mis=placed
    
    Uses BOTH win rate and average point margin, so a few lucky close wins
    don't trigger a suggestion. This is a hint for the director, not an official 
    rating (pickleball's official ratings come from systems like DUPR)
    """

    if row.played < min_games:
        return "unkown", f"Needs {min_games - row.played} more game(s)"
    win_rate = row.wins / row.played
    avg_margin = row.diff / row.played
    if win_rate >= 0.75 and avg_margin >= 3:
        return "up", "Consider moving up"
    if win_rate <= 0.25 and avg_margin <= -3:
        return "down", "Consider moving down"
    return "ok", "On level"