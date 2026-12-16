# AOBE Serve

Church volunteer scheduling, made simple. **We serve the ones who serve.**

One simple tool for churches: line up your serve teams, let volunteers
block out the days they can't serve, and send automatic reminders so
nobody forgets their Sunday. A website — no app to download; volunteers
just tap their personal link.

Name source: Revelation 22:13 (KJV) — "I am Alpha and Omega, the
beginning and the end, the first and the last." (See also Rev 22:3.)

## The price — one price, no fine print

**$37.77 a month. Every church. Every feature. No per-piece fees.
No contract. Cancel anytime.** First month free (pilot with one team).
No card needed to start the free month. The price is stated on the
landing page before any sign-up button, and again on the billing page
before any pay button.

## How to run it locally

```bash
cd ~/workspace/aobe-serve
python3 -m venv venv && venv/bin/pip install -r requirements.txt
venv/bin/python app.py            # serves on http://localhost:5067
```

Then open http://localhost:5067 in a browser.

Run the tests (original suite + rebuild suite):

```bash
venv/bin/python run_tests.py
venv/bin/python run_tests_rebuild.py
```

Send due reminders by hand (safe — logs instead of sending when SMTP
is not set up):

```bash
venv/bin/python reminders.py
```

## Env vars

| Var | What it does |
| --- | --- |
| `PORT` / `HOST` | Listen port/host (Render sets `PORT`). Default port 5067. |
| `AOBE_SERVE_DB` | SQLite file path (only used when Turso is not set). Default `data/serve.db` next to app.py. |
| `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN` | **Production storage.** When set, all data lives in a Turso (libSQL) database that survives restarts, sleeps and redeploys (same pattern as AOBE Stats). When unset, the local SQLite file is used. |
| `AOBE_SERVE_SECRET` | Flask session secret. **Set this in production.** |
| `AOBE_SERVE_STRIPE_LINK` | Stripe payment link for the $37.77/mo plan. If unset, the billing page honestly says the payment link is coming right after launch and the free month runs either way — never a dead button. |
| `REMINDER_KEY` | Key required to call `POST /reminders/run` (header `X-Reminder-Key`). If unset, that endpoint always refuses (403). |
| `AOBE_SERVE_SCHEDULER` | Set to `1` to run the day-before reminder scan inside the app on a timer (`REMINDER_INTERVAL_MINUTES`, default 30). Off by default — an outside cron hitting `POST /reminders/run` or running `reminders.py` does the same job. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM` | Reminder email settings. If `SMTP_HOST` is unset, reminders are computed and logged as "would send" (and recorded on the in-app Reminders page) instead of sent — nothing crashes, and the whole pipeline can be tested before real mail exists. |

## What is built (v1)

- **Landing page** — purple + gold, big type, plain words: name and
  mission line, the "Why AOBE?" scripture block (Rev 22:13 + 22:3,
  verbatim), what it does, the one price stated before the sign-up
  button, and a footer link to The Truth (https://777thetruth.com).
- **Church accounts** — sign up (church name, contact name, email,
  password hashed with werkzeug), log in/out. One church = one account.
  Sign-up starts the free month; no card asked.
- **Teams + roster** — create teams (Worship, Greeters, Nursery,
  Sound…), add people one by one, or import a whole list from a CSV
  file with `name,email,team` columns (missing teams are created).
- **Schedule grid** — add service dates, then tick who serves each day,
  team by team.
- **Blockouts** — every volunteer gets a personal link (unguessable
  token, no password). On their page they see their serve days and can
  block out days they can't serve (and undo it). The coordinator sees
  blockouts in red on the lineup page and gets a plain warning if they
  assign someone on a day that person blocked out.
- **Reminders (the core)** — when a person is put in a time slot, they
  get ONE reminder email the day before, naming the date, the time,
  and the job they are to do. Automatic: the in-app scheduler
  (`AOBE_SERVE_SCHEDULER=1`), `reminders.py`, or `POST /reminders/run`
  scans tomorrow's assignments. "Tomorrow" is each org's own
  tomorrow, in the org's timezone (set on the Price & paying page;
  orgs that never pick one run on America/New_York) — never the
  server's UTC date. The app remembers what it sent, so
  nobody ever gets two for the same slot, and a failed send is
  retried on the next run. Without SMTP settings the reminders are
  computed and recorded as "would send" — the pipeline is fully
  testable before real mail exists. Coordinators see tomorrow's
  pending reminders and the full record on the Reminders page.
- **One-person (indy) spots** — a slot can be filled by one named
  person directly, not only through a team or crew, in both church
  and sports mode. Churches get standing preacher roles (Pastor,
  Associate Pastor, Guest Speaker): the pastor preaches by default
  and never needs a spot; when he blocks a day out, the Associate
  Pastor or a Guest Speaker fills the preaching spot and gets a
  "You're preaching" reminder. A person who blocked a date out
  cannot be put in a one-person spot for that date.
- **Real game facts (sports)** — games carry a field, a time, an age
  group, and the home and away teams, and all of it rides along into
  the lineup page and the reminder ("Field 3, Saturday 10:00 AM,
  10U Falcons vs Bears").
- **Durable storage** — with `TURSO_DATABASE_URL` /
  `TURSO_AUTH_TOKEN` set, everything lives in Turso (libSQL), the
  same pattern as AOBE Stats, so signups survive restarts, sleeps
  and redeploys. The local SQLite file is only a dev fallback.
- **Sponsor credit** — every page footer carries "Sponsored by
  AOBE Inc." with the gold AOBE logo, next to The Truth and AOBE
  Publishing links.
- **Isolation** — a church only ever sees its own teams, people, and
  dates. Other churches' pages return 404.

## What is NOT built yet

- **Taking payment.** The Stripe link is wired through the
  `AOBE_SERVE_STRIPE_LINK` env var (the link itself exists — created
  Dec 15, 2026, with a 30-day free trial), but nothing marks a church
  "paid" — the free month is the only state so far. Billing
  enforcement (what happens after the free month) is a v2 decision
  for the owner.
- **Text-message (SMS) reminders** — email only.
- **Repeating schedules** ("every Sunday" auto-fill) and volunteer
  swap requests.
- **Password reset / email confirmation** at sign-up.

## Deploy path (when the owner says go)

Same as his other sites — nothing deploys from the build machine:

1. Upload `app.py`, `reminders.py`, `requirements.txt` to a new GitHub
   repo via the owner's PC Chrome (GitHub is signed in there only).
2. Create a Render web service from that repo; start command:
   `gunicorn app:app` (or `python app.py`); set the env vars above
   (`AOBE_SERVE_SECRET` at minimum; `AOBE_SERVE_STRIPE_LINK` and SMTP
   vars when ready).
3. Point the domain at Render once the domain is bought and verified.

## Files

- `app.py` — the whole site (Flask, single file; Turso/libSQL or
  local SQLite storage).
- `reminders.py` — standalone reminder runner for cron/schedulers.
- `run_tests.py` — original test suite (plain asserts, throwaway DB).
- `run_tests_rebuild.py` — rebuild suite: reminders, indy spots,
  preacher roles, game fields, sponsor credit, storage layer.
- `requirements.txt` — flask + gunicorn + libsql.
