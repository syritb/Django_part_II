# CourtFlow — Waco Pickleball League scheduler

A Django web app for **Rachel Carter, Director, Waco Pickleball League**. CourtFlow is the working name and you can change it with `APP_NAME`. Directors create leagues and tournaments, invite players, generate conflict-free doubles or scramble schedules, publish them, enter scores, and show live leaderboards.

---

## 1. What's in the box

```
courtflow/
├── config/            settings.py (env-based), urls.py, wsgi.py
├── accounts/          sign up / sign in (rate-limited), player profile (gender + skill for eligibility)
├── competitions/      models, permissions, roster & invite services, wizard, assistant, views, admin
├── scheduling/        engine.py  ← PURE Python solver (no Django)   services.py ← DB glue, publish, repair
├── scoring/           standings.py ← PURE score rules + rankings    services.py ← submit/void/standings
├── templates/         base layouts, partials, every screen
├── static/            css/courtflow.css (theme), js/courtflow.js, img/icons.svg (local icon sprite)
├── tests/             test_engine.py (pure, fast) · test_app.py (Django + DB)
├── .vscode/           run/debug configurations for VS Code
├── requirements.txt   .env.example   build.sh   render.yaml
```

**Design rule:** views handle HTTP and permissions. Business rules live in `services.py` files and the two pure modules, which you can test without a browser.

---

## 2. Run it on your computer (VS Code)

You need **Python 3.12 or 3.13** and **VS Code** with the *Python* extension. VS Code will suggest the recommended extensions when you open the folder.

1. **Open the folder:** VS Code → *File → Open Folder…* → pick `courtflow`.
2. **Open a terminal:** *Terminal → New Terminal*.
3. **Create a virtual environment** (a private Python just for this project):
   ```bash
   python -m venv .venv          # Windows: py -m venv .venv
   ```
4. **Activate it.** You'll see `(.venv)` at the start of the prompt.
   * macOS / Linux: `source .venv/bin/activate`
   * Windows PowerShell: `.venv\Scripts\Activate.ps1`
     (if blocked, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once)
   * Windows cmd: `.venv\Scripts\activate.bat`
5. **Pick the interpreter in VS Code:** `Ctrl/Cmd+Shift+P` → *Python: Select Interpreter* → choose the one in `.venv`.
6. **Install packages:**
   ```bash
   pip install -r requirements.txt
   ```
   (`gunicorn` is only used on the server. It installs on Windows but isn't needed there.)
7. **Create your settings file:**
   ```bash
   cp .env.example .env          # Windows: copy .env.example .env
   ```
8. **Create the database tables.** The first command writes migration files, so commit them to Git:
   ```bash
   python manage.py makemigrations accounts competitions
   python manage.py migrate
   ```
9. **Load demo data.** The command prints the demo logins and password **once**, so copy them:
   ```bash
   python manage.py seed_demo
   ```
10. **(Optional) Create your own admin account:**
    ```bash
    python manage.py createsuperuser
    ```
    When you sign in for the first time, CourtFlow asks you to name your organization, and you become its Director.
11. **Start the server:**
    ```bash
    python manage.py runserver
    ```
    Open **http://127.0.0.1:8000**. To stop it, press `Ctrl+C`.
    *Or* press **F5** in VS Code ("Django: runserver") to run with the debugger and breakpoints.
12. **Run the tests:**
    ```bash
    python manage.py test                     # everything
    python -m unittest tests.test_engine -v   # just the scheduler (no database needed)
    ```

### Optional: PostgreSQL locally
SQLite works for development. To match production, install PostgreSQL, create a database, and set this in `.env`:
`DATABASE_URL=postgres://courtflow:yourpassword@localhost:5432/courtflow`. Then run `python manage.py migrate` again.

---

## 3. Demo walkthroughs

**Admin / director** (log in as `demo_director`)
1. The dashboard shows active competitions, registered players, matches today, available courts, upcoming matches, and quick actions.
2. Open **Friday Mixed Doubles Tournament** (10 teams on 6 courts). On the **Schedule** tab there are 5 matches per round and one court is always empty, as the brief's worked example says. Rounds 1–2 are already scored.
3. On the **Leaderboards** tab, switch between Win/Loss and Total Points. The board refreshes every 8 seconds.
4. On the **Scores** tab, enter a score, then try `11-10` to see the win-by-2 check. To correct a final score you must give a reason. Voiding also needs a reason.
5. On the **Roster** tab: create an invite (copy, Email and Text buttons), withdraw a player, then **Replace** them. Only future unplayed matches change.
6. On the **Schedule** tab: close a court, then **Regenerate / repair week**. Played matches stay put. Preview the dashed draft cards, then **Publish**.
7. Click **Create with Assistant** and type *"Create a 4 person scramble league for Tuesday night"*. Review the summary, continue to the wizard, and fill in what's missing.
8. **Create Competition** runs the six-step wizard (Basics → Division & Skill → Roster → Courts & Weekly Games → Rules → Review), with a live feasibility check.
9. **Admins** page: add a co-admin with equal rights. **Settings** tab: court assignments (a dashboard filter only), lifecycle actions (Complete freezes standings; Reopen is audited), and the audit trail.

**Player** (log in as `demo_player1`)
1. The dashboard shows your next match (court, time, partner, opponents), your full schedule, and a join-code box.
2. In the **Tuesday Mixed Scramble League**, players may submit their own scores, so score forms appear on your matches.
3. To test joining, sign up as a new user, set gender and skill on your profile, and use the league invite code that `seed_demo` printed.

**Spectator:** open the `/board/<code>/` link printed by `seed_demo` in a private window. It's read-only, with no emails or phone numbers.

---

## 4. Deploy to Render (proposed host)

> ⚠️ **Free-plan limits (checked Dec 2026):** free web services sleep after 15 idle minutes and take about a minute to wake. A **free Render Postgres database expires 30 days after creation**. That's fine for a class demo, but use paid plans for the real league.

1. **Put the code on GitHub.** From the project folder:
   ```bash
   git init
   git add .
   git commit -m "CourtFlow initial version"
   ```
   Create an empty repo on GitHub, then run the `git remote add origin …` and `git push -u origin main` lines GitHub shows you.
   Check that `.env`, `.venv/` and `db.sqlite3` are **not** committed. `.gitignore` already excludes them.
   On Windows, mark the build script executable: `git update-index --chmod=+x build.sh`, then commit again.
2. **Create the services:** on render.com → **New → Blueprint** → connect GitHub → pick your repo. Render reads `render.yaml` and creates:
   * a PostgreSQL database `courtflow-db`
   * a web service `courtflow` with `SECRET_KEY` generated, `DEBUG=False` and `DATABASE_URL` linked.
3. Click **Apply**. The first build runs `build.sh`: install → `collectstatic` → `migrate`.
   Render then starts `gunicorn config.wsgi:application`. `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` pick up the `onrender.com` hostname automatically.
4. **Create your admin:** web service → **Shell** tab:
   ```bash
   python manage.py createsuperuser
   python manage.py seed_demo          # optional demo data
   ```
5. **Smoke test:** visit `https://<your-app>.onrender.com/healthz`. It should show `{"status": "ok"}`. Then sign in, create a competition, generate, publish, and score.
6. **Security check** (in the Render shell): `python manage.py check --deploy`.
7. **Custom domain (optional):** Settings → Custom Domains. Add the domain to the `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` env vars (comma-separated, with `https://` in front for CSRF).

**Updating:** `git push` redeploys automatically. If you changed models, run `python manage.py makemigrations` locally and commit the new migration files before pushing.

**Paid plan:** move `migrate` out of `build.sh` into `preDeployCommand` (see the comments in `render.yaml`).

**Rollback:** Render → service → *Events* → pick an earlier deploy → **Rollback**. Database migrations are **not** reversed automatically. To undo one, run `python manage.py migrate competitions <previous_migration_number>` in the Shell first.

**Backups:** paid Render Postgres plans include point-in-time recovery. On any plan you can export manually with
`pg_dump "$DATABASE_URL" > backup.sql` (from the Shell or your computer). Never rely on SQLite or local disk on Render, because files are wiped on every deploy.

---

## 5. How scheduling works (for your write-up)

* **Words used in the UI:** *games per entrant* (each team or player), *total matches* (2v2 contests), and *rounds* (time slots). A **BYE** means sitting out: never a win, never points, and never a game played.
* `slots = floor(session minutes ÷ slot minutes)`. At most `min(courts, players ÷ 4)` matches run at once (fixed teams: `teams ÷ 2`).
* Before solving, the engine checks capacity, the per-slot limit, divisibility, and unique-opponent or partner limits. An impossible request is **refused with options**, never a fake schedule.
* **Fixed doubles** uses round robin by the circle method, with a dummy BYE when the team count is odd, then packs matches into slots and courts.
* **Scramble** uses a bounded search for 4-player groups and the best 2v2 split. It rotates idle players and avoids partner and opponent repeats as configured.
* The engine makes 40 seeded attempts and keeps the best: fulfilment first, then fairness, then court use. The same seed always gives the same schedule.
* Completed, in-progress, already-started and pinned matches are **locked** during repair.

---

## 6. Status vs. the brief — honest notes

**Verified here:** the 18 pure engine and standings tests pass. They cover the 10-team / 6-court case, the 8-player scramble with 5 games, the odd-team BYE rotation, the odd scramble roster, 6-then-5 weekly targets, more than 12 games, rejection of impossible no-repeat and time-window requests, locked matches, seed reproducibility, score rules and tie ranks.

**Not verified here:** the Django layer (views, templates, migrations, `tests/test_app.py`) was written in an environment without Django installed, so it has **not been executed yet**. Run step 2 (`makemigrations`, `migrate`, `test`, `runserver`) and fix anything that comes up before submitting.

**Deferred or simplified (impact):**
* **LLM assistant:** not connected. The assistant is a labeled rule-based parser, so it works with no paid API. Adding a real model means a server-side call plus JSON-schema validation, and passing only validated values to the scheduler.
* **Court availability by time of day:** courts can be closed for a whole week (session), not for part of an evening. Partial closures need a `CourtAvailability` time-window model.
* **Real-time updates:** polling every 8 seconds with ETag and backoff. Sub-second updates would need Django Channels and Redis.
* **250-user load test:** not run. Use a tool like Locust against a deployed Postgres instance, and don't claim the capacity until you've measured it.
* **Email/SMS delivery:** not integrated, as the brief requires. Buttons open the user's own mail or SMS app.
* **One organization per admin:** an admin in several orgs uses the first one.
* **Exact version pins:** `requirements.txt` uses compatible ranges. After it works, run `pip freeze > requirements.lock.txt`.

## 7. Confirm with Rachel before production
These use **proposed defaults** that you can change in Settings:
* Is "weekly games" per entrant or total matches? (The app uses per entrant.)
* Total Points formula: all points (default) or points from winning games only (option available)? What are the tie-breaks?
* Scoring: is it 11, win by 2? Does the 90 minutes include setup and changeovers? (Slot length includes changeover.)
* Repeat scope (whole league by default), public spectator access (on by default), registration capacity, and invite expiry (14 days by default).
