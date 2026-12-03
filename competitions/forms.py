from django import forms
from django.utils import timezone

from accounts.models import Gender, Skill

from .models import Competition, Court, Registration, Session

TIME_ZONES = [
    ("America/Chicago", "Central (Waco)"), ("America/New_York", "Eastern"),
    ("America/Denver", "Mountain"), ("America/Phoenix", "Arizona"),
    ("America/Los_Angeles", "Pacific"),
]
GENDER_OPTIONAL = [("", "—")] + list(Gender.choices)


class DateInput(forms.DateInput):
    input_type = "date"


class TimeInput(forms.TimeInput):
    input_type = "time"


class DateTimeInput(forms.DateTimeInput):
    input_type = "datetime-local"

    def format_value(self, value):
        if hasattr(value, "strftime"):
            return timezone.localtime(value).strftime("%Y-%m-%dT%H:%M") if timezone.is_aware(value) \
                else value.strftime("%Y-%m-%dT%H:%M")
        return value


def parse_targets(text, weeks):
    try:
        values = [int(v) for v in str(text).replace(" ", "").split(",") if v]
    except ValueError:
        raise forms.ValidationError("Use whole numbers separated by commas, e.g. 6,5.")
    if not values or any(v < 1 or v > 60 for v in values):
        raise forms.ValidationError("Each target must be between 1 and 60 games.")
    if len(values) == 1:
        return values * weeks
    if len(values) != weeks:
        raise forms.ValidationError(f"Give one number for every week, or {weeks} numbers (one per week).")
    return values


def parse_roster(text, division=None, gender_division=""):
    """Lines like 'Ann Lee, F'. Gender is explicit; never guessed from the name."""
    players, errors = [], []
    for n, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        name = parts[0]
        g = (parts[1].upper()[:1] if len(parts) > 1 and parts[1] else "")
        if g and g not in ("M", "F"):
            errors.append(f"Line {n}: gender must be M or F (or left blank).")
            continue
        if division == Competition.Division.MIXED_DOUBLES and not g:
            errors.append(f"Line {n} ({name}): mixed doubles needs M or F.")
        if division in (Competition.Division.GENDER_DOUBLES, Competition.Division.GENDER_SCRAMBLE):
            if g and g != gender_division:
                errors.append(f"Line {n} ({name}): not eligible for this gender division.")
            g = g or gender_division
        players.append({"name": name[:80], "gender": g})
    return players, errors


# --------------------------------------------------------------------------
# Creation wizard steps
# --------------------------------------------------------------------------
class BasicsStep(forms.Form):
    name = forms.CharField(max_length=120)
    kind = forms.ChoiceField(choices=Competition.Kind.choices, widget=forms.RadioSelect,
                             initial=Competition.Kind.LEAGUE, label="Type")
    venue = forms.CharField(max_length=120, initial="Waco Regional Tennis & Fitness")
    start_date = forms.DateField(widget=DateInput)
    time_zone = forms.ChoiceField(choices=TIME_ZONES, initial="America/Chicago")
    num_weeks = forms.IntegerField(min_value=1, max_value=52, initial=1, label="Number of weeks",
                                   help_text="Tournaments are usually 1.")
    registration_closes = forms.DateTimeField(required=False, widget=DateTimeInput,
                                              help_text="Optional. Blank = open until you close it.")
    capacity = forms.IntegerField(required=False, min_value=2, label="Max players",
                                  help_text="Optional registration cap.")


class DivisionStep(forms.Form):
    division = forms.ChoiceField(choices=Competition.Division.choices, widget=forms.RadioSelect)
    gender_division = forms.ChoiceField(choices=GENDER_OPTIONAL, required=False,
                                        label="Men's or women's?",
                                        help_text="Only for gender doubles / gender scramble.")
    skill = forms.ChoiceField(choices=Skill.choices, widget=forms.RadioSelect,
                              initial=Skill.INTERMEDIATE)

    def clean(self):
        data = super().clean()
        div = data.get("division")
        if div in (Competition.Division.GENDER_DOUBLES, Competition.Division.GENDER_SCRAMBLE):
            if not data.get("gender_division"):
                self.add_error("gender_division", "Pick the men's or women's division.")
        else:
            data["gender_division"] = ""
        return data


class RosterStep(forms.Form):
    roster_text = forms.CharField(
        required=False, label="Players (optional)",
        widget=forms.Textarea(attrs={"rows": 8, "placeholder": "Ann Lee, F\nBo Diaz, M\n…"}),
        help_text="One per line: Name, M or F. Players can also join later with an invite code.")
    expected_entrants = forms.IntegerField(
        required=False, min_value=0, label="Expected players",
        help_text="Used for feasibility checks if the roster isn't complete yet.")
    auto_pair = forms.BooleanField(required=False, initial=True,
                                   label="Auto-pair fixed teams from this list")

    def __init__(self, *args, division=None, gender_division="", **kwargs):
        super().__init__(*args, **kwargs)
        self.division, self.gender_division = division, gender_division

    def clean_roster_text(self):
        text = self.cleaned_data["roster_text"]
        _, errors = parse_roster(text, self.division, self.gender_division)
        if errors:
            raise forms.ValidationError(errors)
        return text


SCRAMBLES = (Competition.Division.MIXED_SCRAMBLE, Competition.Division.GENDER_SCRAMBLE)


class CourtsStep(forms.Form):
    court_count = forms.IntegerField(min_value=1, max_value=40, initial=6, label="Courts available")
    court_names = forms.CharField(required=False, label="Court names (optional)",
                                  help_text="Comma-separated, e.g. Court 1, Court 2. Blank = numbered.")
    start_time = forms.TimeField(widget=TimeInput, initial="18:00", label="Session start time")
    session_minutes = forms.IntegerField(min_value=10, max_value=720, initial=90,
                                         label="Session length (minutes)")
    slot_minutes = forms.IntegerField(min_value=5, max_value=180, initial=15,
                                      label="Match slot (minutes, incl. changeover)")
    auto_scramble_target = forms.BooleanField(
        required=False, initial=True,
        label="Scramble: each player plays (players − 1) games — partners with everyone once")
    weekly_targets = forms.CharField(
        required=False, initial="5", label="Games per entrant each week",
        help_text="One number for every week, or one per week like 6,5. No upper cap.")

    def __init__(self, *args, weeks=1, division=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.weeks = weeks
        self.is_scramble = division in SCRAMBLES
        if not self.is_scramble:                     # fixed doubles always uses a set number
            del self.fields["auto_scramble_target"]

    def clean_weekly_targets(self):
        text = (self.cleaned_data.get("weekly_targets") or "").strip()
        if self.is_scramble and self.cleaned_data.get("auto_scramble_target"):
            return ""                                # ignored: worked out from the roster
        if not text:
            raise forms.ValidationError("Enter games per entrant (or tick the automatic option).")
        return ",".join(str(v) for v in parse_targets(text, self.weeks))

    def clean(self):
        data = super().clean()
        names = [n.strip() for n in (data.get("court_names") or "").split(",") if n.strip()]
        if names and data.get("court_count") and len(names) != data["court_count"]:
            self.add_error("court_names", f"Give exactly {data['court_count']} names or leave blank.")
        if len(set(names)) != len(names):
            self.add_error("court_names", "Court names must be unique.")
        start, minutes = data.get("start_time"), data.get("session_minutes")
        if start and minutes and start.hour * 60 + start.minute + minutes > 24 * 60:
            self.add_error("session_minutes", "The session can't run past midnight.")
        if minutes and data.get("slot_minutes") and data["slot_minutes"] > minutes:
            self.add_error("slot_minutes", "A match slot can't be longer than the session.")
        return data

class RulesStep(forms.Form):
    win_score = forms.IntegerField(min_value=1, max_value=50, initial=11, label="Games to")
    win_by = forms.IntegerField(min_value=1, max_value=5, initial=2, label="Win by")
    allow_opponent_repeats = forms.BooleanField(required=False, label="Allow repeat opponents")
    allow_partner_repeats = forms.BooleanField(required=False, label="Allow repeat partners (scramble)")
    repeat_scope = forms.ChoiceField(choices=Competition.RepeatScope.choices,
                                     initial=Competition.RepeatScope.COMPETITION,
                                     label="Repeats are counted…")
    allow_player_scores = forms.BooleanField(required=False,
                                             label="Players may submit their own scores (league only)")
    points_mode = forms.ChoiceField(choices=Competition.PointsMode.choices,
                                    initial=Competition.PointsMode.ALL,
                                    label="Total Points leaderboard counts")
    public_board = forms.BooleanField(required=False, initial=True,
                                      label="Enable read-only spectator board link")
    seed = forms.IntegerField(min_value=1, initial=1, help_text="Same seed = same schedule.")


WIZARD_STEPS = [
    ("basics", "Basics", BasicsStep),
    ("division", "Division & Skill", DivisionStep),
    ("roster", "Roster", RosterStep),
    ("courts", "Courts & Weekly Games", CourtsStep),
    ("rules", "Rules", RulesStep),
    ("review", "Review", None),
]


# --------------------------------------------------------------------------
# Management forms
# --------------------------------------------------------------------------
class AssistantForm(forms.Form):
    text = forms.CharField(
        label="Describe the competition",
        widget=forms.Textarea(attrs={"rows": 4, "placeholder":
                                     "e.g. Create a 4 person scramble league for Tuesday night, "
                                     "3 courts, 5 games, 90 minute session"}))


class JoinCodeForm(forms.Form):
    code = forms.CharField(max_length=64, label="Invite code",
                           widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}))


class AddPlayerForm(forms.Form):
    display_name = forms.CharField(max_length=80, label="Name")
    gender = forms.ChoiceField(choices=GENDER_OPTIONAL, required=False)
    skill = forms.ChoiceField(choices=Skill.choices)

class GuestEditForm(forms.Form):
    """Edit a guest player (added by an admin, no account)."""
    display_name = forms.CharField(max_length=80, label="Name")
    contact_email = forms.EmailField(required=False, label="Contact email",
                                     help_text="Optional. Private — visible to admins only.")
    gender = forms.ChoiceField(choices=GENDER_OPTIONAL, required=False)
    skill = forms.ChoiceField(choices=Skill.choices)

class RosterUploadForm(forms.Form):
    file = forms.FileField(label="Spreadsheet (.xlsx or .csv)",
                           widget=forms.ClearableFileInput(attrs={"accept": ".xlsx,.csv"}))

class InviteForm(forms.Form):
    label = forms.CharField(max_length=80, required=False, help_text="e.g. 'Tuesday group text'")
    days = forms.IntegerField(min_value=1, max_value=90, initial=14, label="Expires after (days)")
    max_uses = forms.IntegerField(min_value=1, required=False, label="Max uses",
                                  help_text="Blank = unlimited until it expires.")


class TeamForm(forms.Form):
    player_a = forms.ModelChoiceField(queryset=Registration.objects.none(), label="Player 1")
    player_b = forms.ModelChoiceField(queryset=Registration.objects.none(), label="Player 2")
    name = forms.CharField(max_length=80, required=False, label="Team name (optional)")

    def __init__(self, *args, competition=None, **kwargs):
        super().__init__(*args, **kwargs)
        free = [r.pk for r in competition.registrations.filter(status=Registration.Status.ACTIVE)
                if not r.current_team()]
        qs = Registration.objects.filter(pk__in=free).order_by("display_name")
        self.fields["player_a"].queryset = qs
        self.fields["player_b"].queryset = qs


class ReplaceForm(forms.Form):
    replacement = forms.ModelChoiceField(queryset=Registration.objects.none(), required=False,
                                         label="Existing player")
    new_name = forms.CharField(max_length=80, required=False, label="…or add a new player")
    new_gender = forms.ChoiceField(choices=GENDER_OPTIONAL, required=False, label="Gender")
    confirm = forms.BooleanField(label="I've reviewed the changes")

    def __init__(self, *args, competition=None, exclude=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = competition.registrations.filter(status=Registration.Status.ACTIVE)
        if exclude:
            qs = qs.exclude(pk=exclude.pk)
        self.fields["replacement"].queryset = qs

    def clean(self):
        data = super().clean()
        if not data.get("replacement") and not data.get("new_name"):
            raise forms.ValidationError("Pick an existing player or type a new name.")
        return data


class ScoreForm(forms.Form):
    score1 = forms.IntegerField(min_value=0, max_value=99)
    score2 = forms.IntegerField(min_value=0, max_value=99)
    version = forms.IntegerField(widget=forms.HiddenInput)
    reason = forms.CharField(max_length=200, required=False,
                             help_text="Required when correcting a final score.")


class ReasonForm(forms.Form):
    reason = forms.CharField(max_length=200)


class MatchEditForm(forms.Form):
    version = forms.IntegerField(widget=forms.HiddenInput)
    round_number = forms.TypedChoiceField(coerce=int, label="Round")
    court = forms.TypedChoiceField(coerce=int)

    def __init__(self, *args, match=None, teams=None, players=None, **kwargs):
        super().__init__(*args, **kwargs)
        session = match.session
        self.fields["round_number"].choices = [
            (i, f"Round {i + 1} · {session.slot_start(i):%I:%M %p}") for i in range(session.slots)]
        self.fields["court"].choices = [(c.id, c.name) for c in session.available_courts()]
        self.is_fixed = match.competition.is_fixed
        if self.is_fixed:
            choices = [(t.pk, t.name) for t in teams]
            self.fields["team1"] = forms.TypedChoiceField(coerce=int, choices=choices, label="Side 1 team")
            self.fields["team2"] = forms.TypedChoiceField(coerce=int, choices=choices, label="Side 2 team")
        else:
            choices = [(r.pk, r.display_name) for r in players]
            for i, label in enumerate(["Side 1 – player A", "Side 1 – player B",
                                       "Side 2 – player A", "Side 2 – player B"], start=1):
                self.fields[f"p{i}"] = forms.TypedChoiceField(coerce=int, choices=choices, label=label)

    def clean(self):
        data = super().clean()
        if not self.is_fixed:
            ids = [data.get(f"p{i}") for i in range(1, 5)]
            if None not in ids and len(set(ids)) != 4:
                raise forms.ValidationError("Pick four different players.")
        return data


class SessionForm(forms.ModelForm):
    class Meta:
        model = Session
        fields = ("date", "start_time", "end_time", "slot_minutes", "game_target")
        widgets = {"date": DateInput, "start_time": TimeInput, "end_time": TimeInput}
        help_texts = {"game_target": "Ignored for scramble when the automatic (players − 1) "
                                     "setting is on."}
    def clean(self):
        data = super().clean()
        if data.get("start_time") and data.get("end_time") and data["end_time"] <= data["start_time"]:
            raise forms.ValidationError("End time must be after start time.")
        return data


class SettingsForm(forms.ModelForm):
    class Meta:
        model = Competition
        fields = ("name", "kind", "venue", "capacity", "registration_opens", "registration_closes",
                  "win_score", "win_by", "allow_player_scores", "points_mode",
                  "auto_scramble_target","allow_opponent_repeats", "allow_partner_repeats", "repeat_scope",
                  "public_board", "seed")
        widgets = {"registration_opens": DateTimeInput, "registration_closes": DateTimeInput}


class CourtForm(forms.ModelForm):
    class Meta:
        model = Court
        fields = ("name",)


class CoadminForm(forms.Form):
    who = forms.CharField(max_length=150, label="Username or email")
