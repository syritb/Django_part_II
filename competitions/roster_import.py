"""
Roster import from a spreadsheet (.xlsx or .csv) — PURE Python (no Django),
so it can be unit-tested on its own.

Expected columns (header row, any order, extra columns ignored):
    Name | Gender | Skill | Email
Only Name is required. Gender: M/F (or Male/Female). Skill: Beginner /
Intermediate / Advanced (blank = the competition's level). Email: optional.
"""
import csv
import io
import re

MAX_BYTES = 1_000_000      # 1 MB is thousands of rows; protects the server
MAX_ROWS = 500
HEADERS = ["Name", "Gender", "Skill", "Email"]

GENDER_WORDS = {"m": "M", "male": "M", "man": "M", "men": "M",
                "f": "F", "female": "F", "woman": "F", "women": "F", "": ""}
SKILL_WORDS = {"b": "beginner", "beginner": "beginner",
               "i": "intermediate", "intermediate": "intermediate",
               "a": "advanced", "advanced": "advanced"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def read_rows(filename, data):
    """Turn an uploaded file into a list of rows (lists of strings)."""
    name = (filename or "").lower()
    if len(data) > MAX_BYTES:
        raise ValueError("That file is larger than 1 MB. Split it into smaller files.")
    if name.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text))]
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            rows = [["" if v is None else str(v).strip() for v in row]
                    for row in ws.iter_rows(values_only=True)]
            wb.close()
        except Exception:
            raise ValueError("Couldn't read that Excel file. Save it as .xlsx and try again.")
        return rows
    if name.endswith((".doc", ".docx")):
        raise ValueError("Word documents aren't supported — tables in Word are too inconsistent to "
                         "read reliably. Download the Excel template, paste your list in, and upload that.")
    raise ValueError("Upload a .xlsx (Excel) or .csv file.")


def _column_map(header):
    cols = {}
    for i, h in enumerate(header):
        h = h.lower()
        for key in ("name", "gender", "skill", "email"):
            if key in h and key not in cols:
                cols[key] = i
    return cols


def parse_rows(rows, default_skill="intermediate"):
    """Validate rows. Returns a list of dicts, each with `errors` (empty = OK)."""
    rows = [r for r in rows if any(c.strip() for c in r)]          # drop blank lines
    if not rows:
        return []
    cols = _column_map(rows[0])
    start = 1
    if "name" not in cols:                                          # no header: assume template order
        cols, start = {"name": 0, "gender": 1, "skill": 2, "email": 3}, 0
    body = rows[start:start + MAX_ROWS]

    def cell(row, key):
        i = cols.get(key)
        return row[i].strip() if i is not None and i < len(row) else ""

    out, seen = [], {}
    for n, row in enumerate(body, start=start + 1):
        name = cell(row, "name")
        g_raw, s_raw, email = cell(row, "gender"), cell(row, "skill"), cell(row, "email").lower()
        errors = []
        if not name:
            errors.append("Name is missing")
        elif len(name) > 80:
            errors.append("Name is longer than 80 characters")
        gender = GENDER_WORDS.get(g_raw.lower())
        if gender is None:
            errors.append(f"Gender '{g_raw}' should be M or F")
            gender = ""
        skill = SKILL_WORDS.get(s_raw.lower()) if s_raw else default_skill
        if skill is None:
            errors.append(f"Skill '{s_raw}' should be Beginner, Intermediate or Advanced")
            skill = default_skill
        if email and not EMAIL_RE.match(email):
            errors.append(f"'{email}' isn't a valid email")
        key = (name.lower(), email)
        if name and key in seen:
            errors.append(f"Duplicate of row {seen[key]}")
        seen.setdefault(key, n)
        out.append({"line": n, "name": name, "gender": gender, "skill": skill, "email": email,
                    "errors": errors})
    return out


def build_template_xlsx():
    """An Excel template with dropdowns for Gender and Skill."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "Players"
    ws.append(HEADERS)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="14532D")
    for col, width in zip("ABCD", (28, 10, 16, 32)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    gender = DataValidation(type="list", formula1='"M,F"', allow_blank=True)
    skill = DataValidation(type="list", formula1='"Beginner,Intermediate,Advanced"', allow_blank=True)
    ws.add_data_validation(gender)
    ws.add_data_validation(skill)
    gender.add(f"B2:B{MAX_ROWS + 1}")
    skill.add(f"C2:C{MAX_ROWS + 1}")

    notes = wb.create_sheet("How to fill in")
    for line in ["One player per row on the Players sheet. Only Name is required.",
                 "Gender: M or F (needed for mixed doubles and men's/women's divisions).",
                 "Skill: Beginner, Intermediate or Advanced. Blank = the competition's level.",
                 "Email: optional. Private — only admins can see it.",
                 "Don't rename the header row. Save as .xlsx, then upload on the Roster tab."]:
        notes.append([line])
    notes.column_dimensions["A"].width = 90
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_csv():
    return ",".join(HEADERS) + "\r\n"