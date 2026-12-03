"""
"Create with Assistant" — a DETERMINISTIC guided parser (no AI model).

It pulls competition details out of plain English such as
    "Create a 4 person scramble league for Tuesday night"
and turns them into wizard fields. Anything it can't find is listed as
missing so the director fills it in. It never creates or publishes anything
by itself: the result only pre-fills the creation wizard for review.

An LLM back-end is intentionally NOT wired in (see README "Deferred").
"""
import re
from datetime import date, timedelta

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WORD_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "sixteen": 16,
             "twenty": 20}


def _num(token):
    token = token.lower()
    return int(token) if token.isdigit() else WORD_NUMS.get(token)


NUM = r"(\d+|" + "|".join(WORD_NUMS) + r")"


def _time(text):
    """Find a time like 6pm, 6:30 pm, 18:00. 'night' alone -> 6:00 PM."""
    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", text)
    if m:
        h, mins, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if ampm == "pm" and h != 12:
            h += 12
        if ampm == "am" and h == 12:
            h = 0
        return f"{h:02d}:{mins:02d}"
    m = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    if "night" in text or "evening" in text:
        return "18:00"
    if "morning" in text:
        return "09:00"
    return None


def _date(text, today):
    if "today" in text or "tonight" in text:
        return today
    if "tomorrow" in text:
        return today + timedelta(days=1)
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text)
    if m:
        year = int(m.group(3)) if m.group(3) else today.year
        if year < 100:
            year += 2000
        try:
            d = date(year, int(m.group(1)), int(m.group(2)))
            if not m.group(3) and d < today:
                d = date(year + 1, d.month, d.day)
            return d
        except ValueError:
            return None
    for i, name in enumerate(WEEKDAYS):
        if re.search(rf"\b{name}s?\b", text):
            ahead = (i - today.weekday()) % 7
            return today + timedelta(days=ahead or 7)  # next occurrence, never "today"
    return None


def parse(text, today=None):
    today = today or date.today()
    raw = text
    text = " " + text.lower() + " "
    data, notes = {}, []

    if "tournament" in text:
        data["kind"] = "tournament"
    elif "league" in text:
        data["kind"] = "league"

    mixed = "mixed" in text or "coed" in text or "co-ed" in text
    scramble = "scramble" in text or "rotating" in text or "round robin social" in text
    gender = None
    if re.search(r"\b(men'?s|male|guys)\b", text) and not re.search(r"\bwomen'?s\b", text):
        gender = "M"
    if re.search(r"\b(women'?s|female|ladies)\b", text):
        gender = "F"
    if scramble:
        data["division"] = "mixed_scramble" if (mixed or not gender) else "gender_scramble"
    elif "doubles" in text or "team" in text:
        data["division"] = "mixed_doubles" if mixed else ("gender_doubles" if gender else None)
        if data["division"] is None:
            del data["division"]
    if gender and data.get("division", "").startswith("gender"):
        data["gender_division"] = gender

    for lvl in ("beginner", "intermediate", "advanced"):
        if lvl in text:
            data["skill"] = lvl

    m = re.search(NUM + r"[\s-]*(?:person|people|player|players)\b", text)
    if m:
        data["expected_players"] = _num(m.group(1))
    m = re.search(NUM + r"[\s-]*teams?\b", text)
    if m:
        data["expected_teams"] = _num(m.group(1))
    m = re.search(NUM + r"[\s-]*courts?\b", text)
    if m:
        data["court_count"] = _num(m.group(1))
    m = re.search(NUM + r"[\s-]*(?:games?|matches)\b", text)
    if m:
        data["weekly_targets"] = str(_num(m.group(1)))
    m = re.search(NUM + r"[\s-]*weeks?\b", text)
    if m:
        data["num_weeks"] = _num(m.group(1))
    m = re.search(r"(\d+)\s*(?:-|\s)?\s*(?:min|minute)s?\s*(?:slot|game|match)", text)
    if m:
        data["slot_minutes"] = int(m.group(1))
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:hour|hr)s?\b", text)
    if m:
        data["session_minutes"] = int(float(m.group(1)) * 60)
    m = re.search(r"(\d+)\s*(?:min|minute)s?\s*(?:session|window)", text)
    if m:
        data["session_minutes"] = int(m.group(1))
    if "no repeat" in text or "no rematch" in text:
        data["allow_opponent_repeats"] = False
        data["allow_partner_repeats"] = False
    elif "repeats ok" in text or "allow repeats" in text:
        data["allow_opponent_repeats"] = True
        data["allow_partner_repeats"] = True

    d = _date(text, today)
    if d:
        data["start_date"] = d.isoformat()
        weekday = d.strftime("%A")
        notes.append(f"Start date read as {d:%A, %B} {d.day}, {d.year} — please confirm.")
        if any(re.search(rf"\b{w}s?\b", text) for w in WEEKDAYS) and d - today == timedelta(days=7):
            notes.append("That weekday is today; I picked next week. Change the date if you meant today.")
    else:
        weekday = None
    t = _time(text)
    if t:
        data["start_time"] = t

    m = re.search(r"(?:players?|names?)\s*:\s*(.+)$", raw, re.IGNORECASE | re.DOTALL)
    if m:
        names = [n.strip() for n in re.split(r",|\n|;", m.group(1)) if n.strip()]
        data["roster_text"] = "\n".join(names)
        notes.append(f"{len(names)} player name(s) found — add each player's gender on the Roster "
                     "step if the division needs it (it is never guessed from names).")

    kind = data.get("kind", "competition")
    division_label = (data.get("division") or "").replace("_", " ")
    parts = [p for p in [data.get("skill"), division_label, kind] if p]
    data["name"] = " ".join(w.capitalize() for p in parts for w in p.split()) + \
        (f" – {weekday}" if weekday else "")

    required = {"kind": "League or tournament?", "division": "Which division type?",
                "start_date": "What date does it start?", "start_time": "What time does play start?",
                "court_count": "How many courts?", "weekly_targets": "How many games per entrant?"}
    missing = [q for k, q in required.items() if k not in data]
    if data.get("division", "").startswith("gender") and "gender_division" not in data:
        missing.append("Men's or women's division?")
    return {"fields": data, "missing": missing, "notes": notes}
