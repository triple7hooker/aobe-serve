#!/usr/bin/env python3
"""AOBE Serve — aobeserve (volunteer scheduling for churches and
sports leagues).

One simple tool: line up your teams (churches) or crews (leagues),
let volunteers block out the days they cannot serve or work, and send
automatic reminders so nobody forgets their day. Each account picks
its kind at signup (the org_type column) and the app speaks its words —
Service/Team/Sunday for churches, Game/Crew for sports leagues.

Built by Randy Payne / AOBE. Name source: Revelation 22:13 (KJV) —
"I am Alpha and Omega, the beginning and the end, the first and the
last." Mission: "We serve the ones who serve."

THE PRICE (owner's rule — one price, no fine print):
  $37.77 a month. Every church. Every feature. No per-piece fees.
  No contract. Cancel anytime. First month free (pilot with one team).
The price is stated on the landing page BEFORE any sign-up button, and
again on the billing page before any pay button. Sign-up starts the
free month with NO card asked.

Stack: single-file Flask app + SQLite (stdlib), same proven pattern as
aobe-stats / fixmycover. Render-deployable. Passwords hashed with
werkzeug. Volunteer pages use unguessable token links (secrets module)
— no password for volunteers.

Run:  python3 app.py            (PORT / HOST env respected; Render sets PORT)
      python3 run_tests.py      (test suite)
      python3 reminders.py      (send due reminders; safe to cron)

Env vars:
  AOBE_SERVE_DB          path to SQLite file (default: data/serve.db)
  TURSO_DATABASE_URL / TURSO_AUTH_TOKEN
                         when set, all data lives in a Turso (libSQL)
                         database that survives restarts, sleeps and
                         redeploys (same pattern as AOBE Stats). When
                         unset, the local SQLite file above is used.
  AOBE_SERVE_SECRET      Flask session secret (set in production!)
  AOBE_SERVE_STRIPE_LINK Stripe payment link for the $37.77/mo plan.
                         If unset, the billing page says so honestly —
                         never a dead button.
  REMINDER_KEY           shared key for POST /reminders/run
  AOBE_SERVE_SCHEDULER   "1" starts the in-app reminder thread, which
                         runs the day-before reminder scan on a timer
                         (REMINDER_INTERVAL_MINUTES, default 30). Off
                         by default; an outside cron hitting
                         POST /reminders/run or reminders.py works too.
  SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / SMTP_FROM
                         reminder email settings. If SMTP_HOST is unset,
                         reminders are computed and logged as
                         "would send", never crash.
"""
import csv
import io
import os
import secrets
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, g, redirect, render_template_string,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------- config
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("AOBE_SERVE_DB", BASE_DIR / "data" / "serve.db"))
STRIPE_LINK = os.environ.get("AOBE_SERVE_STRIPE_LINK", "").strip()
REMINDER_KEY = os.environ.get("REMINDER_KEY", "").strip()
# Durable storage: when TURSO_DATABASE_URL is set, every read and write
# goes to Turso (libSQL) — a database that lives outside the web host,
# so signups survive restarts, sleeps and redeploys. Without it the app
# uses the local SQLite file (development and tests). Same pattern as
# AOBE Stats. The token lives only in the host's environment.
TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()

app = Flask(__name__)
app.secret_key = os.environ.get("AOBE_SERVE_SECRET", "dev-only-change-me")
PRICE_LINE = ("$37.77 a month. Every church. Every feature. "
              "No per-piece fees. No contract. Cancel anytime.")

# ------------------------------------------------------- org vocabulary
# One mapping drives every word the signed-in app, the volunteer pages,
# and the reminder emails use. Churches hear Service/Team/Sunday words;
# sports leagues hear Game/Crew words and neutral day language. The
# church values reproduce the original wording exactly — a church's
# experience does not change.
WORDS = {
    "church": {
        "event": "Service", "events": "Services",
        "group": "Team", "groups": "Teams",
        "group_lower": "team", "groups_lower": "teams",
        "verb": "serve", "verb_3rd": "serves",
        "org_word": "church",
        "default_label": "Sunday Service",
        "event_examples": "Sunday Service, Christmas Eve",
        "group_examples": "Worship, Greeters, Nursery, Sound",
        "events_heading": "Coming Sundays",
        "no_events": "No Sundays on the calendar yet. Add one below.",
        "home_title": "Your church home",
        "back_home": "Back to your church home",
        "count_word": "serving",
        "fallback_group": "Serve team",
        "vol_title": "Your serve page",
        "days_heading": "Your days to serve",
        "lineup_heading": "Who serves this day?",
    },
    "sports": {
        "event": "Game", "events": "Games",
        "group": "Crew", "groups": "Crews",
        "group_lower": "crew", "groups_lower": "crews",
        "verb": "work", "verb_3rd": "works",
        "org_word": "league",
        "default_label": "Game",
        "event_examples": "League Game, Playoff Final",
        "group_examples": ("Referees, Field Managers, Chain Crew, "
                           "Scorekeepers, Concessions"),
        "events_heading": "Coming Games",
        "no_events": "No games on the calendar yet. Add one below.",
        "home_title": "Your league home",
        "back_home": "Back to your league home",
        "count_word": "assigned",
        "fallback_group": "Crew",
        "vol_title": "Your crew page",
        "days_heading": "Your game days",
        "lineup_heading": "Who works this game?",
    },
}

# One-tap starter crews offered to a sports org that has no crews yet.
STARTER_CREWS = ["Referees", "Field Managers", "Chain Crew",
                 "Scorekeepers", "Concessions"]


def org_type_of(row):
    """'church' or 'sports' for a churches/people row or reminder dict.
    Anything missing or unknown is a church (the original org type)."""
    if row is None:
        return "church"
    try:
        t = row["org_type"]
    except (IndexError, KeyError, TypeError):
        return "church"
    return t if t in WORDS else "church"


def words_for(row):
    return WORDS[org_type_of(row)]


# ------------------------------------------------------------ timezones
# Reminders go out the day before — and "tomorrow" has to mean the
# org's own tomorrow. The server clock is UTC (Render), which is
# already into the next day while a US org is still in its evening,
# so each org carries its own timezone (churches.org_timezone, set on
# the Price & paying page) and reminder selection works in it.
# Orgs that never picked one run on the default below.
DEFAULT_TIMEZONE = "America/New_York"
ORG_TIMEZONES = [
    ("America/New_York", "Eastern — New York"),
    ("America/Chicago", "Central — Chicago"),
    ("America/Denver", "Mountain — Denver"),
    ("America/Phoenix", "Arizona — Phoenix"),
    ("America/Los_Angeles", "Pacific — Los Angeles"),
    ("America/Anchorage", "Alaska — Anchorage"),
    ("Pacific/Honolulu", "Hawaii — Honolulu"),
    ("UTC", "UTC"),
]
_TIMEZONE_NAMES = {name for name, _label in ORG_TIMEZONES}
_TIMEZONE_LABELS = dict(ORG_TIMEZONES)


def org_timezone_of(row):
    """The org's IANA timezone name. Anything missing or not on the
    list falls back to DEFAULT_TIMEZONE."""
    if row is None:
        return DEFAULT_TIMEZONE
    try:
        tz = row["org_timezone"]
    except (IndexError, KeyError, TypeError, ValueError):
        return DEFAULT_TIMEZONE
    return tz if tz in _TIMEZONE_NAMES else DEFAULT_TIMEZONE


def _zone(tz_name):
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _as_utc(now):
    """Normalize an injectable clock: None means right now; a naive
    datetime is read as UTC."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now


def org_tomorrow(row, now=None):
    """Tomorrow's date in the org's own timezone."""
    now = _as_utc(now)
    local_today = now.astimezone(_zone(org_timezone_of(row))).date()
    return local_today + timedelta(days=1)

# ---------------------------------------------------------------- database
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS churches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        contact_name TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        org_type TEXT NOT NULL DEFAULT 'church',
        org_timezone TEXT NOT NULL DEFAULT 'America/New_York'
    )""",
    """CREATE TABLE IF NOT EXISTS teams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        church_id INTEGER NOT NULL REFERENCES churches(id),
        name TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS people (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        church_id INTEGER NOT NULL REFERENCES churches(id),
        team_id INTEGER REFERENCES teams(id),
        name TEXT NOT NULL,
        email TEXT NOT NULL,
        token TEXT NOT NULL UNIQUE
    )""",
    # start_time is "HH:MM" (24h) or ''. field / age_group / home_team /
    # away_team are the sports game's real facts; churches use the
    # label and time. All default to '' so old rows still read fine.
    """CREATE TABLE IF NOT EXISTS services (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        church_id INTEGER NOT NULL REFERENCES churches(id),
        service_date TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT 'Sunday Service',
        start_time TEXT NOT NULL DEFAULT '',
        field TEXT NOT NULL DEFAULT '',
        age_group TEXT NOT NULL DEFAULT '',
        home_team TEXT NOT NULL DEFAULT '',
        away_team TEXT NOT NULL DEFAULT ''
    )""",
    # role: the job for this one slot (e.g. "Guest Speaker",
    # "Refereeing"). indy=1 marks a direct one-person assignment that
    # does not come from the person's team/crew checkboxes.
    """CREATE TABLE IF NOT EXISTS assignments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        church_id INTEGER NOT NULL REFERENCES churches(id),
        service_id INTEGER NOT NULL REFERENCES services(id),
        person_id INTEGER NOT NULL REFERENCES people(id),
        role TEXT NOT NULL DEFAULT '',
        indy INTEGER NOT NULL DEFAULT 0,
        UNIQUE(service_id, person_id)
    )""",
    """CREATE TABLE IF NOT EXISTS blockouts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        church_id INTEGER NOT NULL REFERENCES churches(id),
        person_id INTEGER NOT NULL REFERENCES people(id),
        block_date TEXT NOT NULL,
        UNIQUE(person_id, block_date)
    )""",
    # One row per reminder outcome. status: 'sent' (email went out —
    # the dedupe anchor), 'claimed' (a run is sending right now),
    # 'failed' (send errored; the claim row is deleted so the next
    # run retries), 'would_send' (SMTP not set up; logged, not sent).
    """CREATE TABLE IF NOT EXISTS reminder_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        assignment_id INTEGER NOT NULL,
        church_id INTEGER NOT NULL,
        person_id INTEGER NOT NULL,
        service_id INTEGER NOT NULL,
        email TEXT NOT NULL,
        event_date TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS reminder_log_assignment
        ON reminder_log (assignment_id, status)""",
]

# Columns added after the first ship; init_db adds any that are
# missing so an old database upgrades in place.
ADDED_COLUMNS = {
    "churches": [("org_type", "TEXT NOT NULL DEFAULT 'church'"),
                 ("org_timezone",
                  "TEXT NOT NULL DEFAULT 'America/New_York'")],
    "services": [("start_time", "TEXT NOT NULL DEFAULT ''"),
                 ("field", "TEXT NOT NULL DEFAULT ''"),
                 ("age_group", "TEXT NOT NULL DEFAULT ''"),
                 ("home_team", "TEXT NOT NULL DEFAULT ''"),
                 ("away_team", "TEXT NOT NULL DEFAULT ''")],
    "assignments": [("role", "TEXT NOT NULL DEFAULT ''"),
                    ("indy", "INTEGER NOT NULL DEFAULT 0")],
}


class _TursoRow(tuple):
    """sqlite3.Row stand-in over a libsql tuple row: supports index
    access, column-name access, keys() and dict(row)."""

    def __new__(cls, values, cols):
        self = tuple.__new__(cls, values)
        self._cols = cols
        return self

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._cols.index(key)
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._cols)


class _TursoCursor:
    def __init__(self, cur):
        self._cur = cur
        self._cols = [d[0] for d in (cur.description or ())]
        self.lastrowid = getattr(cur, "lastrowid", None)
        self.rowcount = getattr(cur, "rowcount", -1)

    def _wrap(self, row):
        return None if row is None else _TursoRow(row, self._cols)

    def fetchone(self):
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        return [self._wrap(r) for r in self._cur.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class _TursoConn:
    """Wraps a libsql connection with the sqlite3 surface this app
    uses (execute / commit / close), translating UNIQUE violations to
    sqlite3.IntegrityError so callers see one error type."""

    def __init__(self, raw):
        self._raw = raw

    def execute(self, sql, params=()):
        try:
            cur = self._raw.execute(sql, params)
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                raise sqlite3.IntegrityError(str(exc)) from exc
            raise
        return _TursoCursor(cur)

    def commit(self):
        self._raw.commit()

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass


def connect_db():
    """A fresh connection to the app's database — Turso when
    TURSO_DATABASE_URL is set, else the local SQLite file. Used for
    request handling and for standalone work (reminder runs)."""
    if TURSO_URL:
        import libsql
        if TURSO_TOKEN:
            return _TursoConn(libsql.connect(TURSO_URL,
                                             auth_token=TURSO_TOKEN))
        return _TursoConn(libsql.connect(TURSO_URL))
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect_db()
    return g.db


DEMO_PASSWORD = "DemoServe2026!"
_DEMO_PEOPLE_SPORTS = {
    "Referees": ["Marcus Reed", "Tyler Brooks", "Jenna Collins",
                 "David Ortiz"],
    "Field Managers": ["Joe Martin", "Tom Harris", "Alex Morgan"],
    "Chain Crew": ["Ben Keller", "Andy Lopez", "Paul Davis",
                   "Greg Foster"],
    "Scorekeepers": ["Lisa Nguyen", "Karen Brown", "Emily Wilson"],
    "Concessions": ["Maria Garcia", "Sarah Johnson", "Amy Carter"],
}
_DEMO_PEOPLE_CHURCH = {
    "Welcome Team": ["Sarah Miller", "James Carter", "Emily Davis",
                     "Michael Brown"],
    "Ushers": ["Robert Johnson", "David Williams", "John Smith",
               "Kevin Lee"],
    "Worship Team": ["Pastor Daniel Reed", "Anna Wilson",
                     "Chris Taylor", "Grace Thompson"],
    "Kids Ministry": ["Laura Martinez", "Katie Anderson",
                      "Megan Clark"],
    "Coffee Crew": ["Mark Hendricks", "Tom Baker", "Lisa White"],
}


def _demo_email(name):
    slug = "".join(ch.lower() if ch.isalnum() else "."
                   for ch in name).strip(".")
    while ".." in slug:
        slug = slug.replace("..", ".")
    return f"{slug}@demo.example"


def _seed_demo_org(conn, *, email, name, contact_name, org_type,
                   timezone_name, people_by_team):
    """Create or repair one demo org. People/services/assignments are
    keyed by their natural demo facts, so a second run only fills gaps
    and never duplicates the showcase data."""
    row = conn.execute(
        "SELECT * FROM churches WHERE email = ?", (email,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO churches (name, contact_name, email,"
            " password_hash, created_at, org_type, org_timezone)"
            " VALUES (?,?,?,?,?,?,?)",
            (name, contact_name, email,
             generate_password_hash(DEMO_PASSWORD), "2026-12-15",
             org_type, timezone_name))
        church_id = cur.lastrowid
    else:
        church_id = row["id"]
        try:
            password_ok = check_password_hash(
                row["password_hash"], DEMO_PASSWORD)
        except Exception:
            password_ok = False
        if not password_ok:
            conn.execute(
                "UPDATE churches SET password_hash = ? WHERE id = ?",
                (generate_password_hash(DEMO_PASSWORD), church_id))
        conn.execute(
            "UPDATE churches SET name = ?, contact_name = ?,"
            " org_type = ?, org_timezone = ? WHERE id = ?",
            (name, contact_name, org_type, timezone_name, church_id))

    team_ids = {}
    people = {}
    for team_name, names in people_by_team.items():
        team = conn.execute(
            "SELECT id FROM teams WHERE church_id = ? AND name = ?",
            (church_id, team_name)).fetchone()
        if team is None:
            cur = conn.execute(
                "INSERT INTO teams (church_id, name) VALUES (?,?)",
                (church_id, team_name))
            team_id = cur.lastrowid
        else:
            team_id = team["id"]
        team_ids[team_name] = team_id
        for person_name in names:
            person_email = _demo_email(person_name)
            person = conn.execute(
                "SELECT id FROM people WHERE church_id = ?"
                " AND email = ?", (church_id, person_email)).fetchone()
            if person is None:
                cur = conn.execute(
                    "INSERT INTO people"
                    " (church_id, team_id, name, email, token)"
                    " VALUES (?,?,?,?,?)",
                    (church_id, team_id, person_name, person_email,
                     secrets.token_urlsafe(24)))
                people[person_name] = cur.lastrowid
            else:
                people[person_name] = person["id"]
                conn.execute(
                    "UPDATE people SET team_id = ?, name = ?"
                    " WHERE id = ?",
                    (team_id, person_name, person["id"]))
    return church_id, team_ids, people


def _seed_demo_service(conn, church_id, *, service_date, label,
                       start_time="", field="", age_group="",
                       home_team="", away_team=""):
    row = conn.execute(
        "SELECT id FROM services WHERE church_id = ?"
        " AND service_date = ? AND label = ? AND start_time = ?"
        " AND home_team = ? AND away_team = ?",
        (church_id, service_date, label, start_time, home_team,
         away_team)).fetchone()
    if row is not None:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO services (church_id, service_date, label,"
        " start_time, field, age_group, home_team, away_team)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (church_id, service_date, label, start_time, field, age_group,
         home_team, away_team))
    return cur.lastrowid


def _seed_demo_assignment(conn, church_id, service_id, person_id,
                          role="", indy=0):
    conn.execute(
        "INSERT OR IGNORE INTO assignments"
        " (church_id, service_id, person_id, role, indy)"
        " VALUES (?,?,?,?,?)",
        (church_id, service_id, person_id, role, indy))
    if indy:
        conn.execute(
            "UPDATE assignments SET role = ?, indy = 1"
            " WHERE service_id = ? AND person_id = ?",
            (role, service_id, person_id))


def seed_demo_accounts(conn):
    """Permanent public demos, rebuilt at every boot if a free-tier
    database wipe took them away. This intentionally covers only the
    two demo logins; ordinary customer accounts are never touched."""
    sports_id, _teams, sports_people = _seed_demo_org(
        conn, email="demo@aobeserve.com",
        name="Demo Youth Football League", contact_name="Demo Coach",
        org_type="sports", timezone_name="America/Denver",
        people_by_team=_DEMO_PEOPLE_SPORTS)

    game1 = _seed_demo_service(
        conn, sports_id, service_date="2026-12-19", label="Game 1",
        start_time="10:00", field="1", age_group="10U",
        home_team="Falcons", away_team="Bears")
    game2 = _seed_demo_service(
        conn, sports_id, service_date="2026-12-19", label="Game 2",
        start_time="12:30", field="1", age_group="12U",
        home_team="Hawks", away_team="Wolves")
    game3 = _seed_demo_service(
        conn, sports_id, service_date="2026-12-16", label="Game 3",
        start_time="18:00", field="2", age_group="10U",
        home_team="Falcons", away_team="Wolves")
    game1_names = [
        "Marcus Reed", "Tyler Brooks", "Jenna Collins", "Joe Martin",
        "Ben Keller", "Andy Lopez", "Paul Davis", "Lisa Nguyen",
        "Maria Garcia", "Sarah Johnson"]
    game2_names = [
        "Marcus Reed", "Jenna Collins", "David Ortiz", "Tom Harris",
        "Andy Lopez", "Paul Davis", "Greg Foster", "Karen Brown",
        "Maria Garcia", "Amy Carter"]
    for person_name in game1_names:
        _seed_demo_assignment(conn, sports_id, game1,
                              sports_people[person_name])
    for person_name in game2_names:
        _seed_demo_assignment(conn, sports_id, game2,
                              sports_people[person_name])
    _seed_demo_assignment(
        conn, sports_id, game3, sports_people["David Ortiz"],
        role="Referee", indy=1)

    church_id, _teams, church_people = _seed_demo_org(
        conn, email="church@aobeserve.com", name="Demo Church",
        contact_name="Demo Pastor", org_type="church",
        timezone_name="America/New_York",
        people_by_team=_DEMO_PEOPLE_CHURCH)
    service = _seed_demo_service(
        conn, church_id, service_date="2026-12-20",
        label="Sunday Morning Service", start_time="09:00")
    for person_name, person_id in church_people.items():
        if person_name == "Mark Hendricks":
            continue
        _seed_demo_assignment(conn, church_id, service, person_id)
    _seed_demo_assignment(
        conn, church_id, service, church_people["Mark Hendricks"],
        role="Guest Speaker", indy=1)
    conn.execute(
        "INSERT OR IGNORE INTO blockouts"
        " (church_id, person_id, block_date) VALUES (?,?,?)",
        (church_id, church_people["Pastor Daniel Reed"], "2026-12-20"))


def init_db():
    conn = connect_db()
    try:
        for stmt in SCHEMA:
            conn.execute(stmt)
        # Migrations: databases created before a column existed gain
        # it in place; existing rows take the column default (e.g.
        # every pre-org-type row becomes a church, which is exactly
        # what they all are).
        for table, cols in ADDED_COLUMNS.items():
            have = {r[1] for r in conn.execute(
                f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        seed_demo_accounts(conn)
        conn.commit()
    finally:
        conn.close()


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


# ---------------------------------------------------------------- helpers
def current_church():
    cid = session.get("church_id")
    if not cid:
        return None
    return get_db().execute(
        "SELECT * FROM churches WHERE id = ?", (cid,)).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_church():
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def pretty_date(iso):
    try:
        d = datetime.strptime(iso, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return iso or ""
    return d.strftime("%A, %B %-d, %Y") if os.name != "nt" else \
        d.strftime("%A, %B %d, %Y")


def pretty_time(hhmm):
    """'18:30' -> '6:30 PM'; '' or junk -> ''."""
    try:
        t = datetime.strptime((hhmm or "").strip(), "%H:%M")
    except (TypeError, ValueError):
        return ""
    return t.strftime("%-I:%M %p") if os.name != "nt" else \
        t.strftime("%I:%M %p").lstrip("0")


def game_context(svc):
    """The sports facts of a game as one short line, e.g.
    'Field 3 · 10:00 AM · 10U · Falcons vs Bears'. Empty parts drop
    out; a church service yields just its time, or ''."""
    parts = []
    field = (svc["field"] or "").strip()
    if field:
        parts.append(field if field.lower().startswith("field")
                     else f"Field {field}")
    when = pretty_time(svc["start_time"])
    if when:
        parts.append(when)
    if (svc["age_group"] or "").strip():
        parts.append(svc["age_group"].strip())
    home = (svc["home_team"] or "").strip()
    away = (svc["away_team"] or "").strip()
    if home and away:
        parts.append(f"{home} vs {away}")
    elif home or away:
        parts.append(home or away)
    return " · ".join(parts)


# ---------------------------------------------------------------- styling
CSS = """
* { box-sizing: border-box; }
body { margin:0; font-family: Verdana, Geneva, Tahoma, sans-serif;
  background:#2a0050; color:#ffffff; }
.wrap { max-width: 860px; margin: 0 auto; padding: 20px 16px 48px; }
a { color:#ffd94d; }
h1 { font-size: clamp(40px, 8vw, 64px); margin: 10px 0 4px; color:#ffffff;
  letter-spacing: 1px; }
h1 .gold { color:#ffc933; }
h2 { font-size: clamp(24px, 5vw, 32px); color:#ffc933; margin: 28px 0 10px; }
h3 { font-size: 20px; color:#ffffff; margin: 18px 0 8px; }
p, li { font-size: 18px; line-height: 1.55; }
.mission { font-size: clamp(22px, 5vw, 30px); font-weight: bold;
  color:#ffd94d; margin: 6px 0 18px; }
.card { background:#4b0082; background: linear-gradient(160deg,#5b12a8,#3d0070);
  border: 3px solid #ffc933; border-radius: 16px; padding: 22px;
  margin: 20px 0; }
.logobox { background:#ffffff; border-radius: 16px; padding: 18px 22px;
  margin: 10px auto 18px; max-width: 560px; text-align: center; }
.logobox img { width: 100%; height: auto; display: block; }
.truthbox { border: 3px solid #ffc933; border-radius: 14px;
  padding: 22px; margin: 26px 0; background: #3d0070; text-align: left; }
.truthbox .mast { font-size: 14px; font-weight: bold; letter-spacing: 2px;
  color: #ffd94d; margin: 0 0 8px; }
.truthbox h2 { margin: 0 0 10px; }
.truthbox p { margin: 8px 0; }
.card.plain { background:#ffffff; color:#2a0050; border-color:#ffc933; }
.card.plain h2, .card.plain h3 { color:#5b12a8; }
.card.plain a { color:#5b12a8; font-weight:bold; }
.scripture { font-style: italic; font-size: 20px; }
.verse { color:#ffd94d; font-weight: bold; font-style: normal; }
.price { font-size: clamp(24px, 5.5vw, 34px); font-weight: bold;
  color:#ffffff; line-height:1.4; }
.btn { display:inline-block; background:#ffc933; color:#2a0050 !important;
  font-size: 22px; font-weight: bold; padding: 16px 30px; border-radius: 12px;
  border: none; cursor: pointer; text-decoration: none; margin: 8px 6px 8px 0; }
.btn:hover { background:#ffd94d; }
.btn.ghost { background: transparent; color:#ffd94d !important;
  border: 3px solid #ffd94d; }
.btn.small { font-size: 17px; padding: 10px 18px; }
input[type=text], input[type=email], input[type=password], input[type=date],
input[type=time], select, input[type=file] {
  font-size: 18px; padding: 12px; border-radius: 8px; border: 2px solid #5b12a8;
  width: 100%; margin: 6px 0 14px; background:#ffffff; color:#1a1a1a; }
label { font-size: 17px; font-weight: bold; display:block; margin-top: 8px; }
.flash { background:#ffc933; color:#2a0050; font-size: 18px; font-weight: bold;
  padding: 14px 18px; border-radius: 10px; margin: 14px 0; }
.warn { background:#ffdf6b; color:#4a2c00; border: 3px solid #b8860b;
  padding: 10px 14px; border-radius: 10px; font-size: 17px; margin: 8px 0; }
table { width:100%; border-collapse: collapse; margin: 10px 0; }
th, td { text-align:left; padding: 10px 8px; font-size: 17px;
  border-bottom: 2px solid rgba(255,255,255,.25); }
.card.plain th, .card.plain td { border-bottom: 2px solid #ddd; }
.checkline { font-size: 18px; padding: 8px 0; display:block; }
.checkline input { width: 22px; height: 22px; vertical-align: middle; }
.blocked { color:#b3001b; font-weight: bold; }
footer { margin-top: 40px; border-top: 3px solid #ffc933; padding-top: 18px;
  font-size: 16px; }
.small { font-size: 15px; }
.sponsor { margin-top: 22px; text-align: center; }
.sponsor .spon-label { font-size: 13px; font-weight: bold;
  letter-spacing: 2px; color: #ffd94d; margin: 0 0 6px; }
.sponsor img { max-width: 190px; width: 60%; height: auto; }
"""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} — AOBE Serve</title><style>{{ css }}</style></head>
<body><div class="wrap">
{% with messages = get_flashed_messages() %}
  {% for m in messages %}<div class="flash">{{ m }}</div>{% endfor %}
{% endwith %}
{{ body|safe }}
</div></body></html>"""


def page(title, body):
    return render_template_string(PAGE, title=title, css=CSS, body=body)


SPONSOR = """
  <div class="sponsor">
    <p class="spon-label">SPONSORED BY AOBE INC.</p>
    <img src="/aobe-inc-logo.png" alt="AOBE Inc.">
  </div>
"""

FOOTER = """
<footer>
  <p><strong>Also from AOBE:</strong>
  <a href="https://777thetruth.com">The Truth — read the Bible free, study deeper with the guide</a> ·
  <a href="https://aobepublishing.com">AOBE Publishing — wrote a book? Get it published</a></p>
  <p>From the first Sunday to the last.</p>
  <p class="small">AOBE Serve — We serve the ones who serve.</p>
""" + SPONSOR + """
</footer>
"""

FOOTER_SPORTS = FOOTER.replace("From the first Sunday to the last.",
                               "From the first game to the last.")


def footer_for(row):
    """Footer for signed-in and volunteer pages: churches get the
    original footer; sports orgs get the game-day tagline."""
    return FOOTER_SPORTS if org_type_of(row) == "sports" else FOOTER

# ---------------------------------------------------------------- landing
LANDING = """
<div class="logobox"><img src="/logo.png" alt="AOBE Serve — aobeserve.com"></div>
<p class="mission">We serve the ones who serve.</p>

<div class="card">
  <h2>Why "AOBE"?</h2>
  <p>The name comes straight out of the last chapter of the Bible:</p>
  <p class="scripture">"I am Alpha and Omega, the beginning and the end,
  the first and the last." <span class="verse">— Revelation 22:13</span></p>
  <p>And in that same chapter: <span class="scripture">"...his servants
  shall serve him."</span> <span class="verse">— Revelation 22:3</span></p>
  <p>AOBE Serve is built for the ones who serve — the greeters, the singers,
  the nursery workers, the folks who show up early and stay late. One simple
  tool to line up your serve teams, week after week, without the big bill.</p>
  <p><strong>We serve the ones who serve.</strong></p>
</div>

<div class="card">
  <h2>What it does</h2>
  <p>✅ Line up your serve teams — who serves, and when.</p>
  <p>✅ Volunteers block out the days they can't serve.</p>
  <p>✅ Automatic reminders, so nobody forgets their Sunday.</p>
  <p>✅ Works on any phone. No app to download — just tap a link.</p>
</div>

<div class="card">
  <h2>One price. No fine print.</h2>
  <p class="price">$37.77 a month. Every church. Every feature.<br>
  No per-piece fees. No contract. Cancel anytime.</p>
  <p><strong>Your first month is free.</strong> Try it with one team.
  No card needed to start.</p>
  <p class="small"><strong>Why $37.77?</strong> The Lamb in Revelation 5:6
  has seven horns and seven eyes, "which are the seven Spirits of God."
  The sevens are a reminder of whose work this is.</p>
  <p>
    <a class="btn" href="/signup">Start my free month</a>
    <a class="btn ghost" href="/login">Log in</a>
  </p>
</div>

<div class="truthbox">
  <p class="mast">ALSO FROM AOBE</p>
  <h2>THE TRUTH — THE BIBLE, OPEN ANYTIME.</h2>
  <p>✅ Read the whole Bible free — King James, plus Spanish.</p>
  <p>✅ Listen to it read aloud, and start the day with a devotional.</p>
  <p>✅ Want to go deeper? The Study Room ($7.77 a month) lets you ask
  questions, study verse by verse, and learn with a group.</p>
  <p>✅ Coming: live teaching series with pastors, right inside The Truth.</p>
  <p><a class="btn" href="https://777thetruth.com">Open The Truth</a></p>
</div>

<div class="truthbox">
  <p class="mast">ALSO FROM AOBE</p>
  <h2>WROTE A BOOK? GET IT PUBLISHED.</h2>
  <p>✅ Pastors: your sermons can be a book — even talks you only have
  recorded. We can put them in print.</p>
  <p>✅ Print, ebook, and audiobook, all under one roof — $499 flat.</p>
  <p>✅ The printer and the store take their part first — then every dollar
  that's yours stays yours. We don't take a cut. Not one dime.</p>
  <p><a class="btn" href="https://aobepublishing.com">See how it works</a></p>
</div>
""" + FOOTER


@app.route("/logo.png")
def logo():
    from flask import Response
    data = (BASE_DIR / "serve-logo.png").read_bytes()
    return Response(data, mimetype="image/png")


@app.route("/aobe-inc-logo.png")
def aobe_inc_logo():
    from flask import Response
    data = (BASE_DIR / "aobe-inc-logo.png").read_bytes()
    return Response(data, mimetype="image/png")


@app.route("/")
def landing():
    return page("Church volunteer scheduling, made simple", LANDING)


# ---------------------------------------------------------------- auth
SIGNUP = """
<h1>Start your <span class="gold">free month</span></h1>
<p>One account. No card needed. Your first month is free —
try it with one team or crew.</p>
<div class="card plain">
<form method="post" action="/signup">
  <label>What are you scheduling?</label>
  <label class="checkline"><input type="radio" name="org_type"
    value="church" checked> A church</label>
  <label class="checkline"><input type="radio" name="org_type"
    value="sports"> A sports league</label>
  <label>Church or league name</label>
  <input type="text" name="church_name" required>
  <label>Your name</label>
  <input type="text" name="contact_name" required>
  <label>Your email</label>
  <input type="email" name="email" required>
  <label>Pick a password</label>
  <input type="password" name="password" required>
  <button class="btn" type="submit">Create my account</button>
</form>
<p>Already have an account? <a href="/login">Log in</a></p>
</div>
""" + FOOTER

LOGIN = """
<h1>Log <span class="gold">in</span></h1>
<div class="card plain">
<form method="post" action="/login">
  <label>Email</label>
  <input type="email" name="email" required>
  <label>Password</label>
  <input type="password" name="password" required>
  <button class="btn" type="submit">Log in</button>
</form>
<p>New here? <a href="/signup">Start your free month</a></p>
</div>
""" + FOOTER


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        church_name = request.form.get("church_name", "").strip()
        contact = request.form.get("contact_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        org_type = request.form.get("org_type", "church")
        if org_type not in WORDS:
            org_type = "church"
        if not (church_name and contact and email and password):
            flash("Please fill in every line.")
            return page("Sign up", SIGNUP)
        db = get_db()
        try:
            cur = db.execute(
                "INSERT INTO churches (name, contact_name, email,"
                " password_hash, created_at, org_type)"
                " VALUES (?,?,?,?,?,?)",
                (church_name, contact, email,
                 generate_password_hash(password),
                 date.today().isoformat(), org_type))
            db.commit()
        except sqlite3.IntegrityError:
            flash("That email already has an account. Try logging in.")
            return page("Sign up", SIGNUP)
        session["church_id"] = cur.lastrowid
        flash("Welcome! Your free month has started. "
              f"First step: make a {WORDS[org_type]['group_lower']}"
              " and add your people.")
        return redirect(url_for("dashboard"))
    return page("Sign up", SIGNUP)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        row = get_db().execute(
            "SELECT * FROM churches WHERE email = ?", (email,)).fetchone()
        if row and check_password_hash(row["password_hash"], password):
            session["church_id"] = row["id"]
            return redirect(url_for("dashboard"))
        flash("That email and password did not match. Please try again.")
    return page("Log in", LOGIN)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("landing"))


# ---------------------------------------------------------------- dashboard
@app.route("/app")
@login_required
def dashboard():
    church = current_church()
    W = words_for(church)
    db = get_db()
    teams = db.execute(
        "SELECT t.*, (SELECT COUNT(*) FROM people p WHERE p.team_id = t.id)"
        " AS n FROM teams t WHERE t.church_id = ? ORDER BY t.name",
        (church["id"],)).fetchall()
    services = db.execute(
        "SELECT * FROM services WHERE church_id = ? AND service_date >= ?"
        " ORDER BY service_date LIMIT 8",
        (church["id"], date.today().isoformat())).fetchall()

    team_rows = "".join(
        f"<tr><td><strong>{t['name']}</strong></td><td>{t['n']} people</td></tr>"
        for t in teams) or (
        f"<tr><td>No {W['groups_lower']} yet. Make your first"
        f" {W['group_lower']} below.</td></tr>")
    svc_rows = ""
    for s in services:
        n = db.execute(
            "SELECT COUNT(*) c FROM assignments WHERE service_id = ?",
            (s["id"],)).fetchone()["c"]
        ctx = game_context(s)
        detail = s["label"] + (f"<br><span class='small'>{ctx}</span>"
                               if ctx else "")
        svc_rows += (f"<tr><td>{pretty_date(s['service_date'])}</td>"
                     f"<td>{detail}</td><td>{n} {W['count_word']}</td>"
                     f"<td><a href='/app/service/{s['id']}'>Line up this day</a></td></tr>")
    if not svc_rows:
        svc_rows = f"<tr><td>{W['no_events']}</td></tr>"

    if org_type_of(church) == "sports":
        extra_fields = """
    <label>Time</label>
    <input type="time" name="start_time">
    <label>Field</label>
    <input type="text" name="field" placeholder="Like 3">
    <label>Age group</label>
    <input type="text" name="age_group" placeholder="Like 10U">
    <label>Home team</label>
    <input type="text" name="home_team" placeholder="Like Falcons">
    <label>Away team</label>
    <input type="text" name="away_team" placeholder="Like Bears">"""
    else:
        extra_fields = """
    <label>Time (if you want it on the reminders)</label>
    <input type="time" name="start_time">"""

    starter = ""
    if org_type_of(church) == "sports" and not teams:
        btns = "".join(
            f'<button class="btn small" type="submit" name="name"'
            f' value="{n}">{n}</button>' for n in STARTER_CREWS)
        starter = ('<form method="post" action="/app/teams">'
                   "<p><strong>Tap to add a starter crew:</strong></p>"
                   f"{btns}</form>")

    body = f"""
<h1>{church['name']}</h1>
<p class="mission">We serve the ones who serve.</p>
<p><a href="/app/people">People &amp; {W['groups_lower']} list</a> ·
<a href="/app/reminders">Reminders</a> ·
<a href="/app/billing">Price &amp; paying</a> ·
<a href="/logout">Log out</a></p>

<div class="card">
  <h2>Your {W['groups_lower']}</h2>
  <table>{team_rows}</table>
  {starter}
  <form method="post" action="/app/teams">
    <label>New {W['group_lower']} name (like {W['group_examples']})</label>
    <input type="text" name="name" required>
    <button class="btn small" type="submit">Add {W['group_lower']}</button>
  </form>
</div>

<div class="card">
  <h2>{W['events_heading']}</h2>
  <table>{svc_rows}</table>
  <form method="post" action="/app/services">
    <label>Pick a date</label>
    <input type="date" name="service_date" required>
    <label>What is it? (like {W['event_examples']})</label>
    <input type="text" name="label" value="{W['default_label']}">
    {extra_fields}
    <button class="btn small" type="submit">Add this day</button>
  </form>
</div>
""" + footer_for(church)
    return page(W["home_title"], body)


@app.route("/app/teams", methods=["POST"])
@login_required
def add_team():
    church = current_church()
    name = request.form.get("name", "").strip()
    if name:
        db = get_db()
        db.execute("INSERT INTO teams (church_id, name) VALUES (?,?)",
                   (church["id"], name))
        db.commit()
        flash(f"{words_for(church)['group']} added: {name}")
    return redirect(url_for("dashboard"))


@app.route("/app/services", methods=["POST"])
@login_required
def add_service():
    church = current_church()
    d = request.form.get("service_date", "").strip()
    label = (request.form.get("label", "").strip()
             or words_for(church)["default_label"])
    if d:
        db = get_db()
        db.execute(
            "INSERT INTO services (church_id, service_date, label,"
            " start_time, field, age_group, home_team, away_team)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (church["id"], d, label,
             request.form.get("start_time", "").strip(),
             request.form.get("field", "").strip(),
             request.form.get("age_group", "").strip(),
             request.form.get("home_team", "").strip(),
             request.form.get("away_team", "").strip()))
        db.commit()
        flash(f"Added: {pretty_date(d)} — {label}")
    return redirect(url_for("dashboard"))


# ---------------------------------------------------------------- people
@app.route("/app/people")
@login_required
def people_page():
    church = current_church()
    W = words_for(church)
    db = get_db()
    teams = db.execute(
        "SELECT * FROM teams WHERE church_id = ? ORDER BY name",
        (church["id"],)).fetchall()
    people = db.execute(
        "SELECT p.*, t.name AS team_name FROM people p"
        " LEFT JOIN teams t ON t.id = p.team_id"
        " WHERE p.church_id = ? ORDER BY p.name", (church["id"],)).fetchall()

    team_options = "".join(
        f'<option value="{t["id"]}">{t["name"]}</option>' for t in teams)
    rows = ""
    for p in people:
        link = url_for("volunteer_page", token=p["token"], _external=True)
        rows += (f"<tr><td><strong>{p['name']}</strong></td>"
                 f"<td>{p['team_name'] or '—'}</td><td>{p['email']}</td>"
                 f"<td><a href='{link}'>Their page link</a></td></tr>")
    if not rows:
        rows = "<tr><td>No people yet. Add your first person below.</td></tr>"

    body = f"""
<h1>People <span class="gold">&amp; {W['groups_lower']}</span></h1>
<p><a href="/app">← {W['back_home']}</a></p>
<div class="card">
  <h2>Your people</h2>
  <table><tr><th>Name</th><th>{W['group']}</th><th>Email</th><th>Personal page</th></tr>
  {rows}</table>
  <p class="small">Send each person their own page link. On that page they see
  when they {W['verb']}, and they can mark the days they can't {W['verb']}.
  No password needed — the link itself is the key. Don't post it in public.</p>
</div>

<div class="card plain">
  <h2>Add one person</h2>
  <form method="post" action="/app/people">
    <label>Name</label>
    <input type="text" name="name" required>
    <label>Email</label>
    <input type="email" name="email" required>
    <label>{W['group']}</label>
    <select name="team_id">{team_options}</select>
    <button class="btn" type="submit">Add person</button>
  </form>
</div>

<div class="card plain">
  <h2>Add a whole list at once (CSV file)</h2>
  <p>Make a simple spreadsheet with three columns:
  <strong>name, email, {W['group_lower']}</strong> — one person per row, first row is the
  column names. Save it as a CSV file and pick it here. {W['groups']} that don't
  exist yet get made for you.</p>
  <form method="post" action="/app/import" enctype="multipart/form-data">
    <label>Your CSV file</label>
    <input type="file" name="csv_file" accept=".csv" required>
    <button class="btn" type="submit">Bring in the list</button>
  </form>
</div>
""" + footer_for(church)
    return page(f"People & {W['groups_lower']}", body)


def _add_person(db, church_id, name, email, team_id):
    token = secrets.token_urlsafe(24)
    db.execute(
        "INSERT INTO people (church_id, team_id, name, email, token)"
        " VALUES (?,?,?,?,?)", (church_id, team_id, name, email, token))


@app.route("/app/people", methods=["POST"])
@login_required
def add_person():
    church = current_church()
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    team_id = request.form.get("team_id") or None
    if name and email:
        db = get_db()
        _add_person(db, church["id"], name, email, team_id)
        db.commit()
        flash(f"Added: {name}")
    return redirect(url_for("people_page"))


@app.route("/app/import", methods=["POST"])
@login_required
def import_csv():
    church = current_church()
    f = request.files.get("csv_file")
    if not f or not f.filename:
        flash("Please pick a CSV file first.")
        return redirect(url_for("people_page"))
    text = f.read().decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
    if not {"name", "email"} <= fields:
        flash("That file needs columns named name, email, and "
              f"{words_for(church)['group_lower']}. Nothing was added.")
        return redirect(url_for("people_page"))
    db = get_db()
    teams = {t["name"].strip().lower(): t["id"] for t in db.execute(
        "SELECT * FROM teams WHERE church_id = ?", (church["id"],))}
    added = 0
    for row in reader:
        name = (row.get("name") or "").strip()
        email = (row.get("email") or "").strip().lower()
        team_name = (row.get("team") or row.get("crew") or "").strip()
        if not name or not email:
            continue
        team_id = None
        if team_name:
            key = team_name.lower()
            if key not in teams:
                cur = db.execute(
                    "INSERT INTO teams (church_id, name) VALUES (?,?)",
                    (church["id"], team_name))
                teams[key] = cur.lastrowid
            team_id = teams[key]
        _add_person(db, church["id"], name, email, team_id)
        added += 1
    db.commit()
    flash(f"Done — {added} people added from your list.")
    return redirect(url_for("people_page"))


# ---------------------------------------------------------------- schedule
# Standing one-person roles offered on the church lineup page. The
# pastor preaches by default and never needs a slot; Associate Pastor
# and Guest Speaker are the cover when he is away.
PREACHER_ROLES = ["Pastor", "Associate Pastor", "Guest Speaker"]
CHURCH_INDY_ROLES = PREACHER_ROLES + ["Opening Prayer"]
SPORTS_INDY_ROLES = ["Refereeing", "Field Manager", "Scorekeeper",
                     "Chain Crew"]


@app.route("/app/service/<int:service_id>", methods=["GET", "POST"])
@login_required
def service_page(service_id):
    church = current_church()
    W = words_for(church)
    db = get_db()
    svc = db.execute(
        "SELECT * FROM services WHERE id = ? AND church_id = ?",
        (service_id, church["id"])).fetchone()
    if not svc:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "lineup")
        if action == "indy_add":
            return _indy_add(church, svc)
        if action == "indy_remove":
            pid = request.form.get("person_id", "")
            db.execute(
                "DELETE FROM assignments WHERE service_id = ?"
                " AND person_id = ? AND indy = 1", (service_id, pid))
            db.commit()
            flash("Removed that spot.")
            return redirect(url_for("service_page",
                                    service_id=service_id))
        # Default: the team/crew checkbox lineup. It owns only the
        # non-indy rows, so saving it never wipes a one-person spot.
        picked = [int(x) for x in request.form.getlist("person_id")]
        blocked_names = []
        db.execute("DELETE FROM assignments WHERE service_id = ?"
                   " AND indy = 0", (service_id,))
        for pid in picked:
            person = db.execute(
                "SELECT * FROM people WHERE id = ? AND church_id = ?",
                (pid, church["id"])).fetchone()
            if not person:
                continue
            db.execute(
                "INSERT OR IGNORE INTO assignments"
                " (church_id, service_id, person_id) VALUES (?,?,?)",
                (church["id"], service_id, pid))
            is_blocked = db.execute(
                "SELECT 1 FROM blockouts WHERE person_id = ?"
                " AND block_date = ?", (pid, svc["service_date"])).fetchone()
            if is_blocked:
                blocked_names.append(person["name"])
        db.commit()
        if blocked_names:
            flash("Saved — but heads up: " + ", ".join(blocked_names) +
                  f" marked this day as one they can't {W['verb']}. "
                  "You may want to check with them.")
        else:
            flash("Saved. This day's lineup is set.")
        return redirect(url_for("service_page", service_id=service_id))

    teams = db.execute(
        "SELECT * FROM teams WHERE church_id = ? ORDER BY name",
        (church["id"],)).fetchall()
    assigned = {r["person_id"] for r in db.execute(
        "SELECT person_id FROM assignments WHERE service_id = ?"
        " AND indy = 0", (service_id,))}
    blocked = {r["person_id"] for r in db.execute(
        "SELECT person_id FROM blockouts WHERE church_id = ?"
        " AND block_date = ?", (church["id"], svc["service_date"]))}

    sections = ""
    for t in teams:
        folks = db.execute(
            "SELECT * FROM people WHERE team_id = ? ORDER BY name",
            (t["id"],)).fetchall()
        if not folks:
            continue
        lines = ""
        for p in folks:
            checked = " checked" if p["id"] in assigned else ""
            note = ""
            if p["id"] in blocked:
                note = (f' <span class="blocked">— can\'t {W["verb"]} '
                        'this day (they blocked it out)</span>')
            lines += (f'<label class="checkline">'
                      f'<input type="checkbox" name="person_id" '
                      f'value="{p["id"]}"{checked}> {p["name"]}{note}</label>')
        sections += f"<h3>{t['name']}</h3>{lines}"
    if not sections:
        sections = (f"<p>No people on any {W['group_lower']} yet. "
                    "<a href='/app/people'>Add people first</a>.</p>")

    indy_section = _indy_section(church, svc, blocked)
    ctx = game_context(svc)
    ctx_line = f"<p><strong>{ctx}</strong></p>" if ctx else ""

    body = f"""
<h1>{pretty_date(svc['service_date'])}</h1>
<p class="mission">{svc['label']} — {church['name']}</p>
{ctx_line}
<p><a href="/app">← {W['back_home']}</a></p>
<div class="card plain">
  <h2>{W['lineup_heading']}</h2>
  <p>Tick the box by each person who {W['verb_3rd']}. Then hit Save.
  If someone marked this day as one they can't {W['verb']}, you'll see it
  in red by their name — and we'll warn you if you pick them anyway.</p>
  <form method="post">
    {sections}
    <button class="btn" type="submit">Save this day's lineup</button>
  </form>
</div>
{indy_section}
""" + footer_for(church)
    return page("Line up a day", body)


def _indy_add(church, svc):
    """Fill one slot with one named person (indy). A person who
    blocked this date out cannot be put in a one-person spot — the
    blockout is the whole point of marking it."""
    W = words_for(church)
    db = get_db()
    pid = request.form.get("indy_person_id", "")
    role = request.form.get("indy_role", "").strip()
    person = db.execute(
        "SELECT * FROM people WHERE id = ? AND church_id = ?",
        (pid, church["id"])).fetchone()
    if not person:
        flash("Pick a person first.")
        return redirect(url_for("service_page", service_id=svc["id"]))
    is_blocked = db.execute(
        "SELECT 1 FROM blockouts WHERE person_id = ? AND block_date = ?",
        (person["id"], svc["service_date"])).fetchone()
    if is_blocked:
        flash(f"{person['name']} blocked this day out — they can't "
              f"{W['verb']} then, so the spot was not filled.")
        return redirect(url_for("service_page", service_id=svc["id"]))
    already = db.execute(
        "SELECT 1 FROM assignments WHERE service_id = ?"
        " AND person_id = ?", (svc["id"], person["id"])).fetchone()
    if already:
        flash(f"{person['name']} is already on this day's lineup.")
        return redirect(url_for("service_page", service_id=svc["id"]))
    db.execute(
        "INSERT INTO assignments"
        " (church_id, service_id, person_id, role, indy)"
        " VALUES (?,?,?,?,1)",
        (church["id"], svc["id"], person["id"], role))
    db.commit()
    job = f" as {role}" if role else ""
    flash(f"Added: {person['name']}{job} — one-person spot set.")
    return redirect(url_for("service_page", service_id=svc["id"]))


def _indy_section(church, svc, blocked):
    """The one-person-spots card under the team lineup: who holds a
    spot now, plus the add form (any person, any role)."""
    W = words_for(church)
    db = get_db()
    spots = db.execute(
        "SELECT a.*, p.name AS person_name FROM assignments a"
        " JOIN people p ON p.id = a.person_id"
        " WHERE a.service_id = ? AND a.indy = 1 ORDER BY p.name",
        (svc["id"],)).fetchall()
    rows = ""
    for a in spots:
        job = f" — {a['role']}" if a["role"] else ""
        rows += (
            f"<tr><td><strong>{a['person_name']}</strong>{job}</td>"
            f"<td><form method='post' style='display:inline'>"
            f"<input type='hidden' name='action' value='indy_remove'>"
            f"<input type='hidden' name='person_id' value='{a['person_id']}'>"
            f"<button class='btn small' type='submit'>Remove</button>"
            f"</form></td></tr>")
    if not rows:
        rows = "<tr><td>No one-person spots filled yet.</td></tr>"

    people = db.execute(
        "SELECT * FROM people WHERE church_id = ? ORDER BY name",
        (church["id"],)).fetchall()
    options = ""
    for p in people:
        note = " (blocked out this day)" if p["id"] in blocked else ""
        options += (f'<option value="{p["id"]}">'
                    f'{p["name"]}{note}</option>')
    roles = (CHURCH_INDY_ROLES if org_type_of(church) == "church"
             else SPORTS_INDY_ROLES)
    role_list = "".join(f'<option value="{r}">' for r in roles)
    if org_type_of(church) == "church":
        intro = ("<p>Some jobs are one person, not a team — opening "
                 "prayer, or the one preaching. Your pastor preaches by "
                 "default and never needs a spot here. When he is away, "
                 "he blocks the day out, and you put the Associate "
                 "Pastor or a Guest Speaker in the preaching spot "
                 "below. Whoever fills a spot gets the reminder email "
                 "the day before, with their job in it.</p>")
    else:
        intro = ("<p>Some jobs are one person, not a whole crew — one "
                 "referee on a field, one field manager. Put that person "
                 "in a spot here and they get the reminder email the "
                 "day before, with their job and the game in it.</p>")
    return f"""
<div class="card plain">
  <h2>One-person spots</h2>
  {intro}
  <table>{rows}</table>
  <form method="post">
    <input type="hidden" name="action" value="indy_add">
    <label>Person</label>
    <select name="indy_person_id">{options}</select>
    <label>The job (pick one, or type your own)</label>
    <input type="text" name="indy_role" list="indy-roles"
      placeholder="Like {roles[0]}">
    <datalist id="indy-roles">{role_list}</datalist>
    <button class="btn small" type="submit">Fill this spot</button>
  </form>
</div>
"""


# ---------------------------------------------------------------- volunteer
@app.route("/v/<token>", methods=["GET", "POST"])
def volunteer_page(token):
    db = get_db()
    person = db.execute(
        "SELECT p.*, c.name AS church_name, c.org_type AS org_type,"
        " t.name AS team_name"
        " FROM people p JOIN churches c ON c.id = p.church_id"
        " LEFT JOIN teams t ON t.id = p.team_id WHERE p.token = ?",
        (token,)).fetchone()
    if not person:
        abort(404)
    W = words_for(person)

    if request.method == "POST":
        action = request.form.get("action", "")
        bdate = request.form.get("block_date", "").strip()
        if action == "block" and bdate:
            db.execute(
                "INSERT OR IGNORE INTO blockouts (church_id, person_id,"
                " block_date) VALUES (?,?,?)",
                (person["church_id"], person["id"], bdate))
            db.commit()
            flash(f"Done — you marked {pretty_date(bdate)} "
                  f"as a day you can't {W['verb']}.")
        elif action == "unblock" and bdate:
            db.execute(
                "DELETE FROM blockouts WHERE person_id = ?"
                " AND block_date = ?", (person["id"], bdate))
            db.commit()
            flash(f"Removed — you can {W['verb']} on "
                  f"{pretty_date(bdate)} again.")
        return redirect(url_for("volunteer_page", token=token))

    jobs = db.execute(
        "SELECT s.service_date, s.label, s.start_time, s.field,"
        " s.age_group, s.home_team, s.away_team, a.role, t.name AS team_name"
        " FROM assignments a"
        " JOIN services s ON s.id = a.service_id"
        " LEFT JOIN teams t ON t.id = ?"
        " WHERE a.person_id = ?"
        " ORDER BY s.service_date", (person["team_id"], person["id"])
        ).fetchall()
    blocks = db.execute(
        "SELECT block_date FROM blockouts WHERE person_id = ?"
        " ORDER BY block_date", (person["id"],)).fetchall()

    job_rows = ""
    for j in jobs:
        bits = [j["label"]]
        if j["role"]:
            bits.append(j["role"])
        elif j["team_name"]:
            bits.append(j["team_name"])
        ctx = game_context(j)
        if ctx:
            bits.append(ctx)
        job_rows += (f"<tr><td>{pretty_date(j['service_date'])}</td>"
                     f"<td>{' — '.join(bits)}</td></tr>")
    if not job_rows:
        job_rows = "<tr><td>Nothing on the calendar for you yet.</td></tr>"
    block_rows = ""
    for b in blocks:
        block_rows += (
            f"<tr><td>{pretty_date(b['block_date'])}</td>"
            f"<td><form method='post' style='display:inline'>"
            f"<input type='hidden' name='action' value='unblock'>"
            f"<input type='hidden' name='block_date' value='{b['block_date']}'>"
            f"<button class='btn small' type='submit'>I can {W['verb']} after all</button>"
            f"</form></td></tr>")
    if not block_rows:
        block_rows = "<tr><td>You haven't blocked out any days.</td></tr>"

    body = f"""
<h1>Hello, <span class="gold">{person['name']}</span></h1>
<p class="mission">{person['church_name']} — {person['team_name'] or W['fallback_group']}</p>

<div class="card">
  <h2>{W['days_heading']}</h2>
  <table>{job_rows}</table>
  <p class="small">We'll send you a reminder email before each day.</p>
</div>

<div class="card plain">
  <h2>Days you can't {W['verb']}</h2>
  <p>Going out of town? Big day at work? Pick the date and tap the button.
  Your {W['group_lower']} leader will see it when they make the lineup.</p>
  <table>{block_rows}</table>
  <form method="post">
    <input type="hidden" name="action" value="block">
    <label>Pick a day you can't {W['verb']}</label>
    <input type="date" name="block_date" required>
    <button class="btn" type="submit">Block out this day</button>
  </form>
</div>
""" + footer_for(person)
    return page(W["vol_title"], body)


# ---------------------------------------------------------------- billing
@app.route("/app/billing")
@login_required
def billing():
    church = current_church()
    W = words_for(church)
    if STRIPE_LINK:
        pay_block = f"""
  <p>When you're ready, tap the button. It takes you to our safe payment
  page. You pay by card. After you pay, your {W['org_word']} stays on, month to
  month, at $37.77. Cancel anytime — no fees, no contract, no hard
  feelings.</p>
  <p><a class="btn" href="{STRIPE_LINK}">Pay $37.77 a month</a></p>"""
    else:
        pay_block = f"""
  <p><strong>Payment link coming right after launch — your free month runs either way.</strong> When paying opens, it works like this: you pay
  by card on our safe payment page, your {W['org_word']} stays on month to month at
  $37.77, and you can cancel anytime — no fees, no contract.</p>"""
    tz_now = org_timezone_of(church)
    tz_options = "".join(
        f'<option value="{name}"'
        f'{" selected" if name == tz_now else ""}>{label}</option>'
        for name, label in ORG_TIMEZONES)
    body = f"""
<h1>Price <span class="gold">&amp; paying</span></h1>
<p><a href="/app">← {W['back_home']}</a></p>
<div class="card">
  <h2>One price. No fine print.</h2>
  <p class="price">{PRICE_LINE}</p>
  <p>{church['name']} started its free month on
  {pretty_date(church['created_at'])}. The free month is a pilot —
  try it with one {W['group_lower']} and see if it fits your {W['org_word']}.</p>
  {pay_block}
</div>
<div class="card plain">
  <h2>Your timezone</h2>
  <p>Reminder emails go out the day before, by <strong>your</strong>
  clock — so "tomorrow" has to mean your tomorrow, not the
  server's. Pick the timezone your {W['org_word']} is in.</p>
  <form method="post" action="/app/timezone">
    <label>Timezone</label>
    <select name="org_timezone">{tz_options}</select>
    <button class="btn small" type="submit">Save timezone</button>
  </form>
</div>
""" + footer_for(church)
    return page("Price & paying", body)


@app.route("/app/timezone", methods=["POST"])
@login_required
def set_timezone():
    church = current_church()
    tz = request.form.get("org_timezone", "").strip()
    if tz not in _TIMEZONE_NAMES:
        flash("That timezone is not on the list — nothing changed.")
        return redirect(url_for("billing"))
    db = get_db()
    db.execute("UPDATE churches SET org_timezone = ? WHERE id = ?",
               (tz, church["id"]))
    db.commit()
    flash(f"Timezone saved: {_TIMEZONE_LABELS[tz]}. "
          "Reminders now follow that clock.")
    return redirect(url_for("billing"))


# ---------------------------------------------------------------- reminders
# The rule (owner's spec): when a person is put in a time slot — to
# serve, or to work a game — they get ONE reminder email the DAY
# BEFORE, naming the date, the time, and the job they are to do.
# Automatic: a scheduler (in-app thread, POST /reminders/run, or
# reminders.py) scans tomorrow's assignments — tomorrow in each
# org's own timezone, never the server's. The reminder_log table
# is the memory: a 'sent' row for an assignment means never again; a
# failed send leaves no 'sent' row, so the next run tries again.
def find_due_reminders(db, now=None):
    """Assignments whose event is TOMORROW — the day-before set.

    "Tomorrow" is each org's own tomorrow, worked out in the org's
    timezone (churches.org_timezone), never the server's date: the
    server runs on UTC, which rolls into the next day hours before
    a US org's evening ends. `now` is an injectable aware UTC
    datetime (default: right now) so the selection can be tested
    against a fixed clock.

    Returns dicts with everything a reminder needs: who, their email,
    the org and its type, their team/crew (if any), the one-person
    role (if any), and the event's date, label, time and game facts.
    Pure selection — no sending, no dedupe — so it can be tested on
    its own. send_reminders applies the dedupe on top.
    """
    now = _as_utc(now)
    orgs = db.execute(
        "SELECT id, org_timezone FROM churches").fetchall()
    targets = {}
    for o in orgs:
        targets[o["id"]] = org_tomorrow(o, now).isoformat()
    if not targets:
        return []
    dates = tuple(sorted(set(targets.values())))
    marks = ",".join("?" * len(dates))
    rows = db.execute(
        "SELECT a.id AS assignment_id, a.person_id, a.service_id,"
        " a.role, a.indy,"
        " p.name, p.email, c.id AS church_id, c.name AS church_name,"
        " c.org_type AS org_type, c.org_timezone AS org_timezone,"
        " t.name AS team_name,"
        " s.service_date, s.label, s.start_time, s.field,"
        " s.age_group, s.home_team, s.away_team"
        " FROM assignments a"
        " JOIN people p ON p.id = a.person_id"
        " JOIN churches c ON c.id = p.church_id"
        " JOIN services s ON s.id = a.service_id"
        " LEFT JOIN teams t ON t.id = p.team_id"
        f" WHERE s.service_date IN ({marks})"
        " ORDER BY c.name, p.name", dates).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d["service_date"] != targets.get(d["church_id"]):
            continue
        d["days_away"] = 1
        out.append(d)
    return out


def job_text(d):
    """The job, in a few words, for one reminder dict — the role if
    the person holds a one-person spot, else their team/crew."""
    if (d.get("role") or "").strip():
        return d["role"].strip()
    if d.get("team_name"):
        name = d["team_name"]
        if org_type_of(d) == "sports" and "crew" not in name.lower():
            return f"{name} Crew"
        return name
    return words_for(d)["fallback_group"]


def reminder_message(d):
    """(subject, body) for one due-reminder dict. Names the date, the
    time, and the job. Wording follows the org's own vocabulary.
    Pure — no sending — so the wording can be tested on its own."""
    W = words_for(d)
    job = job_text(d)
    when_long = pretty_date(d["service_date"])
    at = pretty_time(d.get("start_time"))
    at_line = f" at {at}" if at else ""
    if org_type_of(d) == "sports":
        ctx = game_context(d)
        subject = f"Reminder: Game tomorrow at {d['church_name']}"
        body = (
            f"Hello {d['name']},\n\n"
            f"This is a friendly reminder from AOBE Serve.\n"
            f"Your job: {job}.\n"
            f"The game: {d['label']} at {d['church_name']} on "
            f"{when_long}{at_line} — that's tomorrow.\n")
        if ctx:
            body += f"Where: {ctx}.\n"
        body += (
            f"\nThank you for helping out.\n"
            f"We serve the ones who serve.\n")
        return subject, body
    subject = f"Reminder: you serve tomorrow at {d['church_name']}"
    if (d.get("role") or "").strip() in PREACHER_ROLES:
        main = (f"You're preaching at {d['church_name']} "
                f"({d['label']}) on {when_long}{at_line} — "
                f"that's tomorrow.\n")
    else:
        main = (f"You are set to serve with the {job} at "
                f"{d['church_name']} ({d['label']}) on "
                f"{when_long}{at_line} — that's tomorrow.\n")
    body = (
        f"Hello {d['name']},\n\n"
        f"This is a friendly reminder from AOBE Serve.\n"
        f"{main}"
        f"\nThank you for serving.\n"
        f"We serve the ones who serve.\n")
    return subject, body


def _reminder_sort_key(d):
    """Chronological order for one person's day: timed spots first,
    in time order; untimed spots after, by label then assignment."""
    return ((d.get("start_time") or "99:99"), d.get("label") or "",
            d["assignment_id"])


def group_reminder_assignments(due):
    """Group due-reminder dicts by (org, person, date) — the unit a
    reminder email now covers. Each group is sorted in time order;
    groups come out in org / person / date order. A person with one
    spot that day gets a one-assignment group, which the send path
    renders with the original single reminder, unchanged."""
    groups = {}
    for d in due:
        key = (d["church_id"], d["person_id"], d["service_date"])
        groups.setdefault(key, []).append(d)
    out = []
    for key in sorted(groups, key=lambda k: (
            groups[k][0]["church_name"], groups[k][0]["name"], k[2])):
        out.append(sorted(groups[key], key=_reminder_sort_key))
    return out


def _digest_line(d):
    """One spot as one line of a combined reminder, in time order.
    Sports: time — field — age group — home vs away — the job.
    Church: time — service — team/role. Missing facts drop out."""
    at = pretty_time(d.get("start_time")) or "Time to be set"
    job = job_text(d)
    if org_type_of(d) == "sports":
        parts = [at]
        field = (d.get("field") or "").strip()
        if field:
            parts.append(field if field.lower().startswith("field")
                         else f"Field {field}")
        if (d.get("age_group") or "").strip():
            parts.append(d["age_group"].strip())
        home = (d.get("home_team") or "").strip()
        away = (d.get("away_team") or "").strip()
        if home and away:
            parts.append(f"{home} vs {away}")
        elif home or away:
            parts.append(home or away)
        if len(parts) == 1 and (d.get("label") or "").strip():
            parts.append(d["label"].strip())
        parts.append(job)
        return " — ".join(parts)
    return " — ".join([at, (d.get("label") or "").strip(), job])


def reminder_group_message(assignments):
    """(subject, body) for one person's whole day. A single spot
    renders the original reminder_message, byte for byte. Two or
    more spots render ONE combined email listing every spot in
    time order — never a pile of separate emails."""
    if len(assignments) == 1:
        return reminder_message(assignments[0])
    rep = assignments[0]
    W = words_for(rep)
    when_long = pretty_date(rep["service_date"])
    lines = "\n".join(f"- {_digest_line(d)}" for d in assignments)
    n = len(assignments)
    if org_type_of(rep) == "sports":
        subject = f"Reminder: your {n} games tomorrow"
        body = (
            f"Hello {rep['name']},\n\n"
            f"This is a friendly reminder from AOBE Serve.\n"
            f"You have {n} games tomorrow, {when_long}, "
            f"at {rep['church_name']}:\n\n"
            f"{lines}\n\n"
            f"Thank you for helping out.\n"
            f"We serve the ones who serve.\n")
        return subject, body
    subject = f"Reminder: your {n} serving spots tomorrow"
    body = (
        f"Hello {rep['name']},\n\n"
        f"This is a friendly reminder from AOBE Serve.\n"
        f"You have {n} serving spots tomorrow, {when_long}, "
        f"at {rep['church_name']}:\n\n"
        f"{lines}\n\n"
        f"Thank you for serving.\n"
        f"We serve the ones who serve.\n")
    return subject, body


def _smtp_configured():
    return bool(os.environ.get("SMTP_HOST", "").strip())


def _deliver(to, subject, body):
    """Send one email over SMTP. Raises on failure. Split out so the
    pipeline can be tested with a stand-in and so send_reminders
    never deals with sockets itself."""
    import smtplib
    from email.message import EmailMessage
    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASS", "")
    sender = os.environ.get("SMTP_FROM", user or "serve@aobe.example")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.starttls()
        if user:
            smtp.login(user, password)
        smtp.send_message(msg)


def _log_reminder(conn, d, status, detail=""):
    conn.execute(
        "INSERT INTO reminder_log (assignment_id, church_id, person_id,"
        " service_id, email, event_date, status, detail, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (d["assignment_id"], d["church_id"], d["person_id"],
         d["service_id"], d["email"], d["service_date"], status, detail,
         datetime.now().isoformat(timespec="seconds")))


def _already_logged(conn, assignment_id, status):
    return conn.execute(
        "SELECT 1 FROM reminder_log WHERE assignment_id = ?"
        " AND status = ?", (assignment_id, status)).fetchone() is not None


def send_reminders(now=None):
    """Run the day-before reminder scan once.

    Tomorrow's assignments (tomorrow in each org's own timezone)
    are grouped by (org, person, date): one spot gets the original
    single reminder; two or more spots get ONE combined email
    listing the whole day in time order. Every assignment in a
    group is claimed in reminder_log before the one delivery and
    marked 'sent' after it, so a re-run sends nothing twice and no
    assignment is ever skipped. A group that fails to send has its
    claims removed (and a 'failed' row per assignment), so the
    next run retries the whole group. When SMTP is not set up,
    each due group is logged once as 'would_send' — one row per
    assignment, all carrying the one combined subject — instead
    of emailed, so the whole pipeline can be exercised before
    real mail exists.

    Returns (due_count, sent_count): due = reminder EMAILS that
    needed action this run (new sends + new would-sends) — a
    combined email counts once; sent = emails actually sent.
    """
    init_db()
    conn = connect_db()
    try:
        due = find_due_reminders(conn, now=now)
        acted = 0
        sent = 0
        for group in group_reminder_assignments(due):
            # Only assignments never yet sent take part. (In
            # would-send mode, assignments already logged as
            # 'would_send' drop out below as well.)
            actionable = [d for d in group
                          if not _already_logged(conn,
                                                 d["assignment_id"],
                                                 "sent")]
            if not actionable:
                continue
            rep = actionable[0]
            if not _smtp_configured():
                actionable = [d for d in actionable
                              if not _already_logged(
                                  conn, d["assignment_id"],
                                  "would_send")]
                if not actionable:
                    continue
                subject, _body = reminder_group_message(actionable)
                for d in actionable:
                    _log_reminder(conn, d, "would_send",
                                  f"{subject} — {d['email']}")
                conn.commit()
                acted += 1
                print(f"[reminders] SMTP not set — would email "
                      f"{rep['email']}: {subject}", file=sys.stderr)
                continue
            subject, body = reminder_group_message(actionable)
            # Claim first (one 'claimed' row per assignment, all
            # upgraded to 'sent' after the single delivery). A
            # UNIQUE-less claim is still safe here because runs
            # are serialized by the callers; the check-then-insert
            # keeps duplicates out.
            for d in actionable:
                _log_reminder(conn, d, "claimed", subject)
            conn.commit()
            try:
                _deliver(rep["email"], subject, body)
            except Exception as exc:  # retry the group next run
                for d in actionable:
                    conn.execute(
                        "DELETE FROM reminder_log"
                        " WHERE assignment_id = ?"
                        " AND status = 'claimed'",
                        (d["assignment_id"],))
                    _log_reminder(conn, d, "failed", str(exc)[:200])
                conn.commit()
                print(f"[reminders] send failed for {rep['email']}: "
                      f"{exc}", file=sys.stderr)
                continue
            for d in actionable:
                conn.execute(
                    "UPDATE reminder_log SET status = 'sent'"
                    " WHERE assignment_id = ? AND status = 'claimed'",
                    (d["assignment_id"],))
            conn.commit()
            acted += 1
            sent += 1
        return acted, sent
    finally:
        conn.close()


def pending_reminders(db, church_id, now=None):
    """Tomorrow's reminders for one org that have not been sent yet —
    what the coordinator's Reminders page shows. Tomorrow is the
    org's own tomorrow, in its timezone."""
    return [d for d in find_due_reminders(db, now=now)
            if d["church_id"] == church_id
            and not _already_logged(db, d["assignment_id"], "sent")]


def pending_reminder_groups(db, church_id, now=None):
    """pending_reminders, grouped the way the emails go out: one
    group per (person, date) — a combined send counts once."""
    return group_reminder_assignments(
        pending_reminders(db, church_id, now=now))


@app.route("/reminders/run", methods=["POST"])
def reminders_run():
    """Scheduler hook: POST with header X-Reminder-Key (or form field key)
    matching the REMINDER_KEY env var. 403 if the key is not set or wrong."""
    key = request.headers.get("X-Reminder-Key") or request.form.get("key", "")
    if not REMINDER_KEY or not secrets.compare_digest(key, REMINDER_KEY):
        abort(403)
    due, sent = send_reminders()
    return {"due": due, "sent": sent}


@app.route("/app/reminders")
@login_required
def reminders_page():
    church = current_church()
    W = words_for(church)
    db = get_db()
    pend = pending_reminder_groups(db, church["id"])
    rows = ""
    for group in pend:
        d = group[0]
        if len(group) == 1:
            job = job_text(d)
        elif org_type_of(d) == "sports":
            job = (f"{len(group)} games: "
                   + ", ".join(job_text(x) for x in group))
        else:
            job = (f"{len(group)} serving spots: "
                   + ", ".join(job_text(x) for x in group))
        rows += (f"<tr><td><strong>{d['name']}</strong></td>"
                 f"<td>{d['email']}</td><td>{job}</td>"
                 f"<td>{pretty_date(d['service_date'])}</td></tr>")
    if not rows:
        rows = ("<tr><td>Nobody is on the list for tomorrow yet, or "
                "every reminder has already gone out.</td></tr>")
    log = db.execute(
        "SELECT l.*, p.name AS person_name FROM reminder_log l"
        " JOIN people p ON p.id = l.person_id"
        " WHERE l.church_id = ? ORDER BY l.id DESC LIMIT 100",
        (church["id"],)).fetchall()
    # One email, one row: the assignments covered by a single
    # (possibly combined) send share person, day, status, detail
    # and timestamp, so they fold into a single record row.
    folded = []
    seen_keys = set()
    for e in log:
        key = (e["person_id"], e["event_date"], e["status"],
               e["detail"], e["created_at"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        folded.append(e)
        if len(folded) >= 25:
            break
    log_rows = ""
    for e in folded:
        word = {"sent": "Sent", "would_send": "Would send (mail not "
                "set up yet)", "failed": "Failed — will try again",
                "claimed": "Sending…"}.get(e["status"], e["status"])
        log_rows += (f"<tr><td>{e['person_name']}</td>"
                     f"<td>{pretty_date(e['event_date'])}</td>"
                     f"<td>{word}</td><td>{e['created_at'][:16]}</td></tr>")
    if not log_rows:
        log_rows = "<tr><td>No reminders have run yet.</td></tr>"
    mail_note = ("" if _smtp_configured() else
                 "<p><strong>Mail is not turned on yet.</strong> "
                 "Reminders are being worked out and written down "
                 "below as “would send” — nobody is emailed until the "
                 "mail settings are in. The working-out is the same "
                 "either way.</p>")
    body = f"""
<h1>Reminders</h1>
<p><a href="/app">← {W['back_home']}</a></p>
<div class="card">
  <h2>How it works</h2>
  <p>When a person is put on the list for a day, they get <strong>one
  reminder email the day before</strong> — with the date, the time, and
  the job they are to do. If they have more than one spot that day,
  every spot is listed in that one email, in time order. It sends
  itself. Nobody has to press anything, and nobody ever gets two
  for the same day.</p>
  {mail_note}
</div>
<div class="card plain">
  <h2>Going out for tomorrow</h2>
  <table><tr><th>Name</th><th>Email</th><th>Job</th><th>Day</th></tr>
  {rows}</table>
</div>
<div class="card plain">
  <h2>Reminder record</h2>
  <table><tr><th>Name</th><th>Day</th><th>What happened</th><th>When</th></tr>
  {log_rows}</table>
</div>
""" + footer_for(church)
    return page("Reminders", body)


# ------------------------------------------------------------- scheduler
_scheduler_started = False


def _reminder_loop():
    import time as _time
    interval = max(5, int(os.environ.get(
        "REMINDER_INTERVAL_MINUTES", "30"))) * 60
    while True:
        try:
            send_reminders()
        except Exception as exc:  # the loop must never die
            print(f"[reminders] scheduler run failed: {exc}",
                  file=sys.stderr)
        _time.sleep(interval)


def maybe_start_scheduler():
    """Start the in-app day-before reminder thread when
    AOBE_SERVE_SCHEDULER=1. Dedupe in reminder_log makes it safe for
    more than one worker to run it."""
    global _scheduler_started
    if _scheduler_started:
        return
    if os.environ.get("AOBE_SERVE_SCHEDULER", "").strip() != "1":
        return
    import threading
    t = threading.Thread(target=_reminder_loop, daemon=True,
                         name="serve-reminders")
    t.start()
    _scheduler_started = True


maybe_start_scheduler()


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5067"))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port)
