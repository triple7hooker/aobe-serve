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
import hashlib
import io
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, abort, flash, g, jsonify, make_response, redirect,
                   render_template_string,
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
    # AOBE Alert billboard (Dec 17, 2026): the owner's headline
    # message plus the alert layer's durable stamps and snapshot
    # — the same settings store shape AOBE Stats uses.
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT ''
    )""",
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
        _seed_billboard_default(conn)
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
  background:#2a0050; color:#ffffff; overflow-x:hidden; }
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
/* Billboard (owner direction, Dec 16 2026): the owner's headline
   banner, set from /admin/billboard — bright gold, electric-blue
   headline type, on every page while a message is set. The cycle
   is paced by the small script in HEADER — NO SPEED READING: a
   short flash burst to grab the eye, then the message runs
   (sitting still if it fits; scrolling left at a slow walking
   pace only if it is wider than the bar), then a long still hold
   (10s base plus ~1s per 2-3 words) before the next burst. The
   bar's box never changes size, so nothing on the page shifts. */
.billboard { background: linear-gradient(180deg,#ffe066 0%,#ffc933 55%,#f5a300 100%);
  color:#0070f0; font-weight:900;
  font-size: clamp(20px, 4.6vw, 32px); line-height:1.22;
  letter-spacing:.01em; overflow:hidden;
  border-bottom: 3px solid #b97e00;
  display:flex; align-items:stretch; padding:0;
  /* Full-bleed (owner direction, Dec 18 2026): the sign spans the
     whole screen edge to edge like on AOBE Stats, breaking out of
     the centered .wrap column on phone and desktop alike. */
  width:100vw; margin-left:calc(50% - 50vw); margin-right:calc(50% - 50vw); }
/* AOBE Alert logo bookends (owner rule, Dec 16 2026 — on every
   board, not negotiable): the logo caps the BEGINNING and the END
   of the banner at its full height; the message lives fenced in
   the middle block and can never run under a cap. The caps are
   solid black (the logo's own ground), shrink proportionally on
   narrow screens, and never disappear. */
.billboard .bb-logo { background:#000; object-fit:contain;
  align-self:stretch; flex:0 1 auto;
  width: clamp(72px, 19vw, 190px); min-width:56px; }
.billboard .bb-mid { flex:1 1 auto; min-width:0; overflow:hidden;
  text-align:center; padding: 14px 10px; }
.billboard .bb-in { display:inline-block; white-space:nowrap;
  will-change: transform; }
.billboard.bb-run .bb-in {
  transform: translateX(calc(-1 * var(--bbshift, 0px)));
  transition: transform var(--bbdur, 6s) linear; }
.billboard.bb-flash { animation: bbflash 2.9s linear 1; }
/* Alert layer: an active AMBER / weather alert (or the alert
   test) takes the same gold board over with a red lead badge and
   a slightly quicker flash — same brand, unmistakably urgent. */
.billboard .bb-lead { background:#b00020; color:#ffffff;
  border-radius:6px; padding:1px 10px; margin-right:4px;
  white-space:nowrap; }
.billboard .bb-details { color:#0057c2; white-space:nowrap; }
.billboard.bb-amber, .billboard.bb-weather, .billboard.bb-test {
  border-bottom: 4px solid #b00020; }
.billboard.bb-amber.bb-flash, .billboard.bb-weather.bb-flash,
.billboard.bb-test.bb-flash { animation-duration: 2.2s; }
@keyframes bbflash {
  0% { opacity:1; } 12% { opacity:.1; } 24% { opacity:1; }
  36% { opacity:.1; } 48% { opacity:1; } 60% { opacity:.1; }
  72% { opacity:1; } 84% { opacity:.1; } 96%, 100% { opacity:1; } }
@media (prefers-reduced-motion: reduce) {
  .billboard, .billboard .bb-in { animation: none; transition: none; } }
"""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} — AOBE Serve</title><style>{{ css }}</style><!-- Google tag (gtag.js) -->
<script async src="https://www.googletagmanager.com/gtag/js?id=G-F1NNMTEV93"></script>
<script>
  window.dataLayer = window.dataLayer || [];
  function gtag(){dataLayer.push(arguments);}
  gtag('js', new Date());
  gtag('config', 'G-F1NNMTEV93');
</script>
</head>
<body><div class="wrap">
{% if billboard %}
<div class="billboard{% if billboard_kind %} bb-{{ billboard_kind }}{% endif %}" data-bb-kind="{{ billboard_kind }}" data-bb-tone="{{ 'on' if billboard_tone else 'off' }}">{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="AOBE Alert" onerror="this.remove()">{% endif %}<span class="bb-mid"><span class="bb-in">{% if billboard_lead %}<span class="bb-lead">{{ billboard_lead }}</span> {% endif %}{{ billboard }}{% if billboard_url %} <a class="bb-details" href="{{ billboard_url }}" target="_blank" rel="noopener">Details</a>{% endif %}</span></span>{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="" aria-hidden="true" onerror="this.remove()">{% endif %}</div>
<script>
(function(){var b=document.querySelector('.billboard');if(!b)return;
var i=b.querySelector('.bb-in');if(!i)return;
var m=b.querySelector('.bb-mid');
function bbToneShouldPlay(kind,toneOn){return kind==="test"||(!!toneOn&&(kind==="amber"||kind==="weather"));}
var bbCtx=null,bbArmed=false;
function bbArmTone(){try{var AC=window.AudioContext||window.webkitAudioContext;
if(!AC)return;if(!bbCtx){bbCtx=new AC();}
if(bbCtx.state==="suspended"){bbCtx.resume();}
if(bbCtx.state==="running"){bbArmed=true;}}catch(e){}}
if(window.addEventListener){["pointerdown","keydown","touchstart"].forEach(
function(ev){window.addEventListener(ev,bbArmTone,{passive:true});});}
function bbPlayTone(){if(!bbArmed||!bbCtx||bbCtx.state!=="running")return;
try{var t0=bbCtx.currentTime+0.02;var step=0.2;
for(var k=0;k<10;k++){var f=(k%2===0)?660:880;var s=t0+k*step;
[1,1.012].forEach(function(mul,idx){var o=bbCtx.createOscillator();
var g=bbCtx.createGain();o.type="sawtooth";o.frequency.value=f*mul;
g.gain.setValueAtTime(0.0001,s);
g.gain.exponentialRampToValueAtTime(idx===0?0.20:0.10,s+0.015);
g.gain.exponentialRampToValueAtTime(0.0001,s+step-0.02);
o.connect(g);g.connect(bbCtx.destination);
o.start(s);o.stop(s+step);});}}catch(e){}}
if(bbToneShouldPlay(b.getAttribute("data-bb-kind"),
b.getAttribute("data-bb-tone")==="on")){bbPlayTone();}
if(window.matchMedia&&
matchMedia('(prefers-reduced-motion: reduce)').matches)return;
var words=(i.textContent||'').trim().split(/\\s+/).filter(Boolean).length;
var hold=10000+Math.round(words/2.5)*1000;
var over=i.offsetWidth-((m?m.clientWidth:b.clientWidth)-20);
var shift=0,dur=0;
if(over>0){shift=over+10;dur=Math.max(4000,Math.round(shift/35)*1000);
(m||b).style.textAlign='left';
b.style.setProperty('--bbshift',shift+'px');
b.style.setProperty('--bbdur',(dur/1000)+'s');}
function flash(){b.classList.remove('bb-run');void b.offsetWidth;
b.classList.add('bb-flash');setTimeout(run,2900);}
function run(){b.classList.remove('bb-flash');
if(shift>0){void b.offsetWidth;b.classList.add('bb-run');}
setTimeout(flash,dur+hold);}
flash();})();
</script>
{% endif %}
{% with messages = get_flashed_messages() %}
  {% for m in messages %}<div class="flash">{{ m }}</div>{% endfor %}
{% endwith %}
{{ body|safe }}
</div>
<script>(function(){try{var i=new Image();i.src='https://aobestats.com/beacon?d='+location.hostname+'&p='+encodeURIComponent(location.pathname)+'&t='+Date.now();}catch(e){}})();</script>
</body></html>"""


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


# ---------------------------------------------------------------------------
# AOBE Alert billboard + community alert layer (ported from AOBE
# Stats, Dec 17, 2026 — the same sign Randy runs on aobestats.com,
# now on AOBE Serve too).
#
# The sign has two halves. The owner's headline (below) runs day
# to day; the emergency layer is NOT changeable or customizable:
# when a verified AMBER alert or severe weather warning is active
# for Colorado it takes the sign over with the official headline
# word for word, and when it ends the owner's message comes back
# on its own. The admin key is the same one AOBE Stats uses,
# stored only as a SHA-256 digest.
# ---------------------------------------------------------------------------

DENVER = ZoneInfo("America/Denver")
ADMIN_KEY_DIGEST = hashlib.sha256(b"Payne777").hexdigest()


def _admin_ok(key):
    return bool(key) and hashlib.sha256(
        key.encode()).hexdigest() == ADMIN_KEY_DIGEST


# ---------------------------------------------------------------------------
# Billboard — the owner's headline banner (Dec 16, 2026).
#
# Randy asked for "a place to send live messages from us like a
# billboard": one headline in front of every visitor — a thank-you,
# a game-night headline ("Thursday Night Football: full numbers
# live"), or a service apology when something is down. The message
# lives in the durable store (the settings table — Turso in
# production, the same home as the org accounts), so it
# survives restarts and redeploys. It renders at the top of PAGE on every
# page, bright gold with electric-blue headline type, only while a
# message is set, and runs the flash / run / sit-still attention
# cycle defined in CSS. Set or cleared from /admin/billboard
# behind the admin key (the same key AOBE Stats uses). Reads go through a
# short in-process cache so page loads never wait on the store;
# setting or clearing refreshes the cache on the spot.
# ---------------------------------------------------------------------------

_BILLBOARD_KEY = "billboard_message"
_BILLBOARD_TTL = 20.0
_billboard_cache = {"value": "", "at": 0.0}

# AOBE Alert logo bookends (owner rule, Dec 16 2026 — NOT
# negotiable): Randy's AOBE Alert logo sits at the BEGINNING and
# the END of the billboard, full height of the banner, on every
# page and in every state (owner message, alert, test). The file
# ships at the repo root next to app.py and is served by the
# /aobe-alert-logo.webp route below. If the asset is ever missing
# the banner simply renders without the caps — the billboard must
# never break or take a page down with it.
_BILLBOARD_LOGO_FILE = "aobe-alert-logo.webp"
_billboard_logo_cache = {"ok": False, "at": 0.0}


def _billboard_logo_ok():
    now = time.time()
    if now - _billboard_logo_cache["at"] < _BILLBOARD_TTL:
        return _billboard_logo_cache["ok"]
    try:
        ok = os.path.isfile(os.path.join(
            app.root_path, _BILLBOARD_LOGO_FILE))
    except Exception:
        ok = False
    _billboard_logo_cache.update(ok=ok, at=now)
    return ok


def _billboard_get(force=False):
    now = time.time()
    if not force and now - _billboard_cache["at"] < _BILLBOARD_TTL:
        return _billboard_cache["value"]
    value = _billboard_cache["value"]
    try:
        conn = connect_db()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (_BILLBOARD_KEY,)).fetchone()
        conn.close()
        value = (row["value"] or "") if row else ""
    except Exception:
        pass
    _billboard_cache.update(value=value, at=now)
    return value


def _billboard_set(message):
    message = (message or "").strip()[:300]
    conn = connect_db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_BILLBOARD_KEY, message))
    conn.commit()
    conn.close()
    _billboard_cache.update(value=message, at=time.time())


def _bb_setting_set(key, value):
    conn = connect_db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value))
    conn.commit()
    conn.close()


def _bb_setting_get(key):
    try:
        conn = connect_db()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,)).fetchone()
        conn.close()
        return (row["value"] or "") if row else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Alert tone — the owner's one switch (Randy, Dec 17, 2026).
#
# Randy's design, kept exactly as simple as he ordered it: ONE tone
# that we create, and in the same control panel where the owner
# types the message and clicks save there is ONE more switch —
# tone ON or tone OFF. No sound choices, no other options. The
# customer decides for their own site.
#
# Randy's three rulings (Dec 17, 2026):
# * DEFAULT IS OFF. Every sign starts silent; the owner turns the
#   tone on if they want sound on real alerts.
# * THE TEST ALWAYS SOUNDS. When the scheduled public self-test
#   runs, the tone sounds even if the owner's switch is off — the
#   test has to prove the sound works. Real alerts follow the
#   owner's switch; only the test overrides it. (Browser audio
#   rules still apply: a browser that won't allow sound shows the
#   visual test exactly as before.)
# * THE TONE SOUNDS LIKE AN ALERT. It is modeled on the familiar
#   AMBER/weather alert tone's character — loud, urgent, insistent
#   two-tone alternation — because that grab is the point. But it
#   is OUR OWN generated tone: it does NOT reproduce the EAS
#   broadcast attention signal (the 853+960 Hz pair) or the WEA
#   pattern, which are restricted to the broadcast system. Same
#   family, same grab, our notes.
#
# The tone is generated in the banner script above (Web Audio
# oscillators — no audio file): 660 Hz alternating with 880 Hz
# every ~0.2s for about 2 seconds at takeover, then it stops —
# never for the life of the alert. Each note is a sawtooth plus a
# slightly detuned second sawtooth: that roughness is the buzz,
# as close in character to the real alert buzz as our own notes
# can get. The switch controls ONLY the
# sound: the emergency takeover itself has no switch and is
# untouched (locked spec, non-negotiable 1). Covered by claim 13
# of the provisional filing.
# ---------------------------------------------------------------------------

_BILLBOARD_TONE_KEY = "billboard_tone"
_billboard_tone_cache = {"on": False, "at": 0.0}


def _billboard_tone_on(force=False):
    """The owner's tone switch. Default is OFF: the tone is on
    only when the store holds an explicit "on" — no settings row
    means off. Reads ride the same short cache as the message so
    page loads never wait on the store."""
    now = time.time()
    if not force and now - _billboard_tone_cache["at"] < _BILLBOARD_TTL:
        return _billboard_tone_cache["on"]
    on = _bb_setting_get(_BILLBOARD_TONE_KEY) == "on"
    _billboard_tone_cache.update(on=on, at=now)
    return on


def _billboard_tone_set(on):
    _bb_setting_set(_BILLBOARD_TONE_KEY, "on" if on else "off")
    _billboard_tone_cache.update(on=bool(on), at=time.time())


@app.route("/admin/billboard", methods=["GET", "POST"])
def admin_billboard():
    key = request.args.get("key", "")
    if not _admin_ok(key):
        abort(403)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "clear":
            _billboard_set("")
        elif action == "tone_on":
            _billboard_tone_set(True)
        elif action == "tone_off":
            _billboard_tone_set(False)
        elif action == "test_start":
            _alert_test_start()
        elif action == "test_stop":
            _alert_test_stop()
        else:
            _billboard_set(request.form.get("message", ""))
        return redirect(url_for("admin_billboard", key=key))
    state = _alert_admin_state()
    if state.get("poller_stale") and _alert_poller_wanted():
        # The watch itself is down: kick the poller from here.
        # This only starts the background poll thread — this
        # page never fetches a feed itself.
        _alerts_maybe_poll()
    return page("Billboard \u2014 admin", render_template_string(
        ADMIN_BILLBOARD_BODY, current=_billboard_get(force=True),
        tone_on=_billboard_tone_on(force=True),
        key=key, alerts=state, effective=_billboard_current()))


# ---------------------------------------------------------------------------
# Billboard alert layer (Dec 16, 2026) — phase 2 of the billboard.
#
# Randy's order: "I want AMBER alerts built in and I want weather
# alerts built in" — the billboard doubles as a community alert
# board, something no other stats site has. When a qualifying
# alert is active it OVERRIDES the owner's message (AMBER outranks
# weather); when the alert expires or leaves the feed, the owner's
# message comes back on its own. Alert headlines are shown
# VERBATIM from the official feed — never edited, never
# paraphrased — with a Details link to the official record.
#
# Sources (both verified live on Dec 16, 2026):
# * Weather: the National Weather Service API,
#   https://api.weather.gov/alerts/active?area=CO — free, no key.
#   Qualifying = status Actual, severity Severe or Extreme, and
#   the event is a Warning (Tornado, Flash Flood, Severe
#   Thunderstorm, Winter Storm, Blizzard, Flood, Extreme Wind…).
# * AMBER: FEMA IPAWS. NCMEC (missingkids.org) publishes no live
#   AMBER-alert feed — its RSS is missing-child cases ("These are
#   not AMBER Alerts") and its poster search is a case database,
#   not an alert stream — and the IPAWS /recent/ endpoints answer
#   200 with an empty alert list. What works in production is the
#   IPAWS EAS Atom feed, https://apps.fema.gov/IPAWSOPEN_EAS_
#   SERVICE/rest/feed : it lists current EAS activations with
#   their SAME event code and state FIPS. AMBER activations go
#   out over EAS with event code CAE; a Colorado entry (state
#   FIPS 08) links to the full CAP message, whose headline we
#   show verbatim. Details link = that official CAP record.
#
# Polling rides Serve's alert poller thread (a gated step,
# ~every 60 seconds, off the request path) and results are cached
# in process — page requests NEVER touch these feeds.
#
# Test mode: /admin/billboard can put the board into alert mode
# with the fixed TEST text for 20 minutes (auto-clear, or clear
# early from the same page). A monthly test can be driven by
# an external cron hitting the same trigger; every test run is
# logged (stdout + a settings row the admin page shows).
# ---------------------------------------------------------------------------

_ALERT_POLL_S = 60.0
# Fail-proofing (Dec 16, 2026, Randy's standard: "the whole site
# can go down but the safeguards in this WILL NOT FAIL"):
# * the FIRST poll after a boot comes ~30s in, not one cadence —
#   a restart must not leave a blind window. The poll
#   runs on its own thread, off the request path, so this does
#   not touch the render path's no-sync-fetch rule.
_ALERT_FIRST_POLL_S = 30.0
# * every feed fetch gets one immediate retry — a single
#   transient blip must not cost a whole cadence.
_ALERT_RETRY_PAUSE_S = 2.0
# * the watch watches itself: no completed poll in 15 minutes
#   (fifteen missed cadences) is STALE and says so, loudly, on the
#   admin page — never silently.
_ALERT_STALE_S = 900.0
_ALERT_UA = "AOBEServe/1.0 (aobeserve.com billboard alerts)"
_NWS_ALERTS_URL = "https://api.weather.gov/alerts/active?area=CO"
_IPAWS_FEED_URL = ("https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE"
                   "/rest/feed")
_ALERT_TEST_TEXT = (
    "THIS IS A TEST \u2014 This is a test of the AOBE Serve "
    "community alert billboard. If this were a real emergency, "
    "official information would appear here. This is only a test.")
_ALERT_TEST_SECONDS = 20 * 60
_TEST_UNTIL_KEY = "billboard_test_until"
_TEST_LOG_KEY = "billboard_test_log"
_ALERT_LAST_OK_KEY = "billboard_alert_last_ok"
_ALERT_LAST_POLL_KEY = "billboard_alert_last_poll"
_ALERT_SNAPSHOT_KEY = "billboard_alert_snapshot"
# A persisted alert snapshot is adopted after a restart only
# while it is fresh — at most two cadences old. Older than that
# it is history, not a live alert, and the board waits for the
# first post-boot poll instead.
_ALERT_SNAPSHOT_MAX_AGE_S = 2 * _ALERT_POLL_S

_alert_lock = threading.Lock()
_alert_state = {"amber": None, "weather": None, "amber_count": 0,
                "weather_count": 0, "last_poll": 0.0, "last_ok": 0.0,
                "last_errors": ""}
# Boot grace, shortened (Dec 16 hardening): the first poll comes
# _ALERT_FIRST_POLL_S after startup — long enough to stay clear
# of the boot burst, short enough that a restart's blind window
# is ~30 seconds, not a full cadence. The poll runs on its own
# thread, off the request path. The cadence gate is its own
# clock: _alert_state["last_poll"] is a display stamp that only
# a real, completed poll may set — a freshly booted process
# honestly shows "never" for Last check until its first poll
# lands, instead of dressing the boot time up as a check.
_alert_last_gate = time.time() - (_ALERT_POLL_S
                                  - _ALERT_FIRST_POLL_S)
_alert_poll_lock = threading.Lock()
_alert_polling = False
_alert_rehydrated = False
_ALERT_BOOTED_AT = time.time()
_test_cache = {"until": 0.0, "at": 0.0}


def _alert_fetch(url, timeout=12):
    req = urllib.request.Request(
        url, headers={"User-Agent": _ALERT_UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _alert_fetch_retry(url, fetch):
    """Fetch with one immediate retry. A single transient blip
    (connection reset, a 503) must not fail a whole leg for a
    full 5-minute cadence — the second attempt lands seconds
    later, still inside the same poll."""
    try:
        return fetch(url)
    except Exception:
        if _ALERT_RETRY_PAUSE_S:
            time.sleep(_ALERT_RETRY_PAUSE_S)
        return fetch(url)


def _alert_parse_ts(value):
    """ISO-8601 string -> epoch seconds, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _alert_expired(alert, now):
    exp = (alert or {}).get("expires")
    return bool(exp and exp <= now)


# --- Weather (National Weather Service) ------------------------------------

def _alerts_from_nws(payload):
    """Qualifying Colorado warnings from an api.weather.gov
    /alerts/active payload, best first (Extreme before Severe,
    then most recently sent). Headlines pass through verbatim."""
    out = []
    for feat in (payload or {}).get("features") or []:
        p = feat.get("properties") or {}
        if (p.get("status") or "").lower() != "actual":
            continue
        if p.get("severity") not in ("Severe", "Extreme"):
            continue
        event = p.get("event") or ""
        if not event.endswith("Warning"):
            continue
        headline = p.get("headline") or ""
        if not headline:
            continue
        out.append({
            "headline": headline,
            "url": p.get("@id") or feat.get("id") or "",
            "expires": _alert_parse_ts(p.get("expires")
                                       or p.get("ends")),
            "event": event,
            "severity": p.get("severity"),
            "sent": _alert_parse_ts(p.get("sent")) or 0.0})
    out.sort(key=lambda a: (0 if a["severity"] == "Extreme" else 1,
                            -a["sent"]))
    return out


# --- AMBER (FEMA IPAWS EAS feed -> CAP message) -----------------------------

_ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}


def _ipaws_entries(xml_text):
    """Entries of the IPAWS EAS Atom feed: event code, state FIPS
    list, and the link to the full CAP message."""
    root = ET.fromstring(xml_text)
    entries = []
    for e in root.findall("a:entry", _ATOM_NS):
        link_el = e.find("a:link", _ATOM_NS)
        states = [c.get("term") for c in e.findall("a:category",
                                                   _ATOM_NS)
                  if c.get("label") == "statefips"]
        entries.append({
            "event": (e.findtext("a:title", default="",
                                 namespaces=_ATOM_NS) or "").strip(),
            "link": link_el.get("href") if link_el is not None else "",
            "states": states})
    return entries


def _cap_text(root, name):
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == name:
            return (el.text or "").strip()
    return ""


def _alert_from_cap(xml_text):
    """One CAP message -> an AMBER alert dict, or None when the
    message is not a live child-abduction alert (wrong status,
    a cancel, no CAE event code, no Colorado geocode, or no
    headline to show verbatim)."""
    root = ET.fromstring(xml_text)
    if _cap_text(root, "status") != "Actual":
        return None
    if _cap_text(root, "msgType") not in ("Alert", "Update"):
        return None
    info = None
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "info":
            info = el
            break
    if info is None:
        return None

    def info_text(name):
        for el in info.iter():
            if el.tag.rsplit("}", 1)[-1] == name:
                return (el.text or "").strip()
        return ""

    codes, geos = [], []
    for el in info.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "eventCode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                codes.append(vv)
        elif tag == "geocode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                geos.append(vv)
    if "CAE" not in codes:
        return None
    if not any(g.startswith("008") for g in geos):
        return None
    headline = info_text("headline")
    if not headline:
        return None
    return {"headline": headline,
            "url": "",
            "expires": _alert_parse_ts(info_text("expires")),
            "event": info_text("event") or "Child Abduction Emergency",
            "severity": info_text("severity") or "",
            "sent": _alert_parse_ts(_cap_text(root, "sent")) or 0.0,
            "identifier": _cap_text(root, "identifier")}


# --- Polling -----------------------------------------------------------------

def _alert_last_ok_persisted():
    """The durable record of the last full-success poll, kept in
    the settings store next to the billboard message itself. The
    in-memory stamp resets on every restart; without this, the
    admin page claims a full success has "never" happened after
    every deploy until the first post-boot poll lands."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_OK_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_last_poll_persisted():
    """The durable record of the last COMPLETED poll (clean or
    not — a poll that ran proves the watch is alive). Kept next
    to the last-ok stamp so poller staleness can be judged
    across restarts, not just inside one process."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_POLL_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_poller_stale(now=None):
    """(stale, minutes) — is the alert watch itself down? The
    watch is stale when no poll has completed in _ALERT_STALE_S
    (three missed cadences). Measured from the later of the
    last completed poll (memory or the durable record) and
    this process's boot: a just-booted process is "starting",
    not stale — its first poll lands ~30s in."""
    now = now or time.time()
    with _alert_lock:
        last = _alert_state.get("last_poll") or 0.0
    last = max(last, _alert_last_poll_persisted())
    ref = max(last, _ALERT_BOOTED_AT)
    return (now - ref) > _ALERT_STALE_S, int((now - ref) // 60)


def _alert_maybe_rehydrate():
    """Adopt the last persisted alert snapshot, once per
    process, before the first post-boot poll lands — so a
    restart in the middle of a live alert does not blank the
    board back to the owner's message while the first poll is
    still ~30s out. Only the alerts are adopted, never the
    stamps (Last check stays honestly "never" until a real
    poll completes), and only while the snapshot is fresh
    (<= _ALERT_SNAPSHOT_MAX_AGE_S old): older than that it is
    history, not a live alert. The first real poll then
    confirms or clears what was adopted. Best-effort: any
    failure leaves the in-memory state exactly as it was."""
    global _alert_rehydrated
    if _alert_rehydrated:
        return
    _alert_rehydrated = True
    try:
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
        raw = _bb_setting_get(_ALERT_SNAPSHOT_KEY)
        if not raw:
            return
        snap = json.loads(raw)
        if (time.time() - float(snap.get("at") or 0.0)
                > _ALERT_SNAPSHOT_MAX_AGE_S):
            return
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
            _alert_state.update(
                amber=snap.get("amber"),
                weather=snap.get("weather"),
                amber_count=snap.get("amber_count") or 0,
                weather_count=snap.get("weather_count") or 0)
    except Exception:
        pass


def _alerts_poll(fetch=None):
    """One poll of both feeds -> refresh the cached alert state.
    The legs are isolated and best-effort: one feed failing
    never blocks the other's alerts, a failed leg keeps its
    last verified state (alert AND count), and every failure is
    noted for the admin page. Every fetch gets one retry inside
    the cycle. A completed poll — clean or not — stamps
    last_poll in memory AND in the durable store, and persists
    an alert snapshot, so the watch's liveness and its current
    alerts both survive a restart."""
    fetch = fetch or _alert_fetch
    now = time.time()
    errors = []
    with _alert_lock:
        prior = dict(_alert_state)
    weather = prior.get("weather")
    weather_count = prior.get("weather_count") or 0
    amber = prior.get("amber")
    amber_count = prior.get("amber_count") or 0
    try:
        payload = json.loads(_alert_fetch_retry(_NWS_ALERTS_URL,
                                                fetch))
        live = [a for a in _alerts_from_nws(payload)
                if not _alert_expired(a, now)]
        weather_count = len(live)
        weather = live[0] if live else None
    except Exception as exc:
        errors.append(f"weather: {exc}")
    try:
        entries = _ipaws_entries(
            _alert_fetch_retry(_IPAWS_FEED_URL, fetch))
        cands = [e for e in entries
                 if e["event"] == "CAE" and "08" in e["states"]
                 and e["link"]]
        amber_found = None
        verdicts = 0
        for e in cands[:3]:
            try:
                cap = _alert_from_cap(
                    _alert_fetch_retry(e["link"], fetch))
                verdicts += 1
            except Exception:
                # Unreadable (fetch failed twice, or the CAP
                # would not parse): NO verdict from this entry.
                cap = None
            if cap and not _alert_expired(cap, now):
                cap["url"] = e["link"]
                amber_found = cap
                break
        if amber_found is not None:
            amber, amber_count = amber_found, 1
        elif cands and verdicts < len(cands[:3]):
            # The feed still lists a Colorado AMBER activation
            # but at least one listed CAP could not be read at
            # all, and none verified. NEVER display anything
            # unverified — and never drop a verified alert over
            # a network blip either: keep the last verified
            # alert while its CAP link is still listed (the
            # next poll retries the fetch), and say so on the
            # admin page via the error line.
            errors.append(
                "amber: a listed CAP could not be fetched; "
                "keeping the last verified alert, retrying "
                "next check")
            if (amber and amber.get("url")
                    in [e["link"] for e in cands]
                    and not _alert_expired(amber, now)):
                amber_count = 1
            else:
                amber, amber_count = None, 0
        else:
            # The feed was read and every listed CAP gave a
            # verdict — none is a live Colorado AMBER alert.
            # Authoritative clear.
            amber, amber_count = None, 0
    except Exception as exc:
        errors.append(f"amber: {exc}")
    with _alert_lock:
        _alert_state.update(
            amber=amber, weather=weather, amber_count=amber_count,
            weather_count=weather_count, last_poll=now,
            last_errors="; ".join(errors))
        if not errors:
            _alert_state["last_ok"] = now
    # Durable stamps + snapshot (best-effort; a store failure
    # must never fail the poll itself).
    try:
        _bb_setting_set(_ALERT_LAST_POLL_KEY, repr(now))
    except Exception:
        pass
    if not errors:
        try:
            _bb_setting_set(_ALERT_LAST_OK_KEY, repr(now))
        except Exception:
            pass
    try:
        _bb_setting_set(_ALERT_SNAPSHOT_KEY, json.dumps({
            "amber": amber, "weather": weather,
            "amber_count": amber_count,
            "weather_count": weather_count, "at": now}))
    except Exception:
        pass
    return dict(_alert_state)


def _alerts_maybe_poll():
    """Poller step: start a background poll when one is due
    (~every 60 seconds). Never blocks the caller."""
    global _alert_polling, _alert_last_gate
    now = time.time()
    if now - _alert_last_gate < _ALERT_POLL_S:
        return
    _alert_last_gate = now
    with _alert_poll_lock:
        if _alert_polling:
            return
        _alert_polling = True

    def _run():
        global _alert_polling
        try:
            _alerts_poll()
        except Exception:
            pass
        finally:
            with _alert_poll_lock:
                _alert_polling = False

    try:
        threading.Thread(target=_run, daemon=True,
                         name="aobe-alerts").start()
    except Exception:
        # A thread that never started must not wedge the
        # polling flag — that would stop every future poll,
        # silently, forever.
        with _alert_poll_lock:
            _alert_polling = False


# --- Test mode ---------------------------------------------------------------

def _alert_test_until(force=False):
    now = time.time()
    if not force and now - _test_cache["at"] < 5.0:
        return _test_cache["until"]
    until = 0.0
    try:
        until = float(_bb_setting_get(_TEST_UNTIL_KEY) or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    _test_cache.update(until=until, at=now)
    return until


def _alert_test_active(now=None):
    return _alert_test_until() > (now or time.time())


def _alert_test_start():
    until = time.time() + _ALERT_TEST_SECONDS
    _bb_setting_set(_TEST_UNTIL_KEY, repr(until))
    stamp = datetime.now(DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    _bb_setting_set(_TEST_LOG_KEY, stamp)
    _test_cache.update(until=until, at=time.time())
    print(f"[billboard] ALERT TEST started {stamp} "
          f"(auto-clears in {_ALERT_TEST_SECONDS // 60} min)",
          flush=True)


def _alert_test_stop():
    _bb_setting_set(_TEST_UNTIL_KEY, "0")
    _test_cache.update(until=0.0, at=time.time())
    print("[billboard] ALERT TEST cleared from admin", flush=True)


# --- What the billboard shows -------------------------------------------------

def _billboard_current(now=None):
    """(text, kind, lead, url) — the billboard's content right
    now. Priority: test mode, then AMBER, then weather, then the
    owner's message. Alert headlines are the feed's own words."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    if _alert_test_active(now):
        return (_ALERT_TEST_TEXT, "test", "\u26a0 TEST", "")
    with _alert_lock:
        amber = _alert_state.get("amber")
        weather = _alert_state.get("weather")
    if amber and not _alert_expired(amber, now):
        return (amber["headline"], "amber", "\u26a0 AMBER ALERT",
                amber.get("url") or "")
    if weather and not _alert_expired(weather, now):
        return (weather["headline"], "weather",
                "\u26a0 WEATHER ALERT", weather.get("url") or "")
    return (_billboard_get(), "", "", "")


@app.route("/billboard.json")
def billboard_json():
    """Public, read-only status of the sign (Dec 17, 2026): the
    same state the HTML billboard is showing right now, as JSON,
    so other AOBE sites (aobeinc.com first) can carry the same
    sign. Built ONLY from _billboard_current() — the one source
    of truth the pages render from — so the JSON can never drift
    from the sign. The text is exactly what the sign shows,
    badge wording included (the "Details" link is page furniture,
    not sign text, and stays out). CORS is open: this is public
    information, printed on every page of the site."""
    text, kind, lead, _url = _billboard_current()
    full = f"{lead} {text}" if lead else text
    with _alert_lock:
        last_poll = _alert_state.get("last_poll") or 0.0
    if not last_poll:
        last_poll = _alert_last_poll_persisted()
    updated = (datetime.fromtimestamp(last_poll, timezone.utc)
               .isoformat(timespec="seconds") if last_poll else "")
    resp = make_response(jsonify({
        "state": kind or "message",
        "text": full,
        # The owner's tone switch (Dec 17, 2026): embeds apply
        # the same rule the banner script does — the public test
        # sounds the tone (browser permitting); a real alert
        # sounds it only when "tone" is true; the owner's message
        # never sounds it.
        "tone": bool(_billboard_tone_on()),
        "updated": updated}))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


def _alert_admin_state(now=None):
    """Alert-layer state for /admin/billboard: last poll, what is
    active, the test-mode status, and whether the poller itself
    has gone stale (the watch watching itself)."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    stale, stale_minutes = _alert_poller_stale(now)
    with _alert_lock:
        snap = dict(_alert_state)
    if not snap.get("last_ok"):
        # This process has not seen a full success yet (fresh
        # boot); fall back to the durable record before claiming
        # "never" on the admin page.
        snap["last_ok"] = _alert_last_ok_persisted()

    def label(ts):
        if not ts:
            return "never"
        return datetime.fromtimestamp(ts, DENVER).strftime(
            "%b %d · %I:%M %p")

    def brief(alert):
        if not alert:
            return None
        return {"headline": alert["headline"],
                "event": alert.get("event") or "",
                "expires_label": label(alert.get("expires") or 0)}

    test_until = _alert_test_until()
    return {
        "last_poll_label": label(snap.get("last_poll") or 0),
        "last_ok_label": label(snap.get("last_ok") or 0),
        "poller_stale": stale,
        "stale_minutes": stale_minutes,
        "errors": snap.get("last_errors") or "",
        "amber": brief(snap.get("amber")),
        "weather": brief(snap.get("weather")),
        "amber_count": snap.get("amber_count") or 0,
        "weather_count": snap.get("weather_count") or 0,
        "test_active": test_until > now,
        "test_until_label": label(test_until),
        "test_last": _bb_setting_get(_TEST_LOG_KEY) or "never"}


# --- Owner's default message -------------------------------------------------
# Randy's standing greeting for his own sites (Dec 17, 2026):
# seeded the first time the app boots against a database, so a
# fresh AOBE Serve install opens with the sign already saying it.
# INSERT OR IGNORE on the settings key: a message the owner
# later sets — or a deliberate clear — from /admin/billboard is
# never overwritten by a restart.
_BILLBOARD_DEFAULT = "Merry Christmas and God Bless"


def _seed_billboard_default(conn):
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
        (_BILLBOARD_KEY, _BILLBOARD_DEFAULT))


# --- Admin page body -----------------------------------------------------------
# The Stats admin page, re-dressed in Serve's own cards. Same
# controls, same words that matter: set/clear the message, the
# alert-layer state (last check, what is active, poller health),
# and the alert test start/stop.
ADMIN_BILLBOARD_BODY = """
<div class="card">
  <h2>Billboard — the headline on every page</h2>
  <p>Whatever you type here shows at the top of <b>every page</b>
  on the site — big, gold, headline-style — until you clear it.
  Use it for a headline, a holiday greeting, or a service apology
  when something is down. One or two short lines read best. It
  flashes a few times to catch the eye, then stays up long enough
  to read at an easy pace — no speed reading — on a loop.</p>
  {% if current %}
  <p><b>Now showing:</b> {{ current }}</p>
  {% else %}
  <p><b>The billboard is blank right now</b> — nothing is showing
  on the site.</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><textarea name="message" rows="3" maxlength="300"
      style="width:100%; font-size:17px; padding:10px; box-sizing:border-box;">{{ current }}</textarea></p>
    <p>
      <button class="btn small" type="submit" name="action"
        value="set">Set billboard</button>
      <button class="btn small" type="submit" name="action"
        value="clear">Clear billboard</button>
    </p>
  </form>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><b>Alert tone:</b>
    {% if tone_on %}ON — when an alert takes the billboard over,
    the sign sounds its alert tone (where a visitor's browser
    allows sound).{% else %}OFF — alerts take the billboard over
    in silence.{% endif %}
    The monthly test sounds the tone either way, so the sound
    itself stays proven.</p>
    <p>
      {% if tone_on %}
      <button class="btn small" type="submit" name="action"
        value="tone_off">Turn alert tone OFF</button>
      {% else %}
      <button class="btn small" type="submit" name="action"
        value="tone_on">Turn alert tone ON</button>
      {% endif %}
    </p>
  </form>
  <p class="small">Changes go live right away and stay up through
  restarts and redeploys until you clear them.</p>
</div>

<div class="card">
  <h2>Community alert layer — AMBER + weather</h2>
  <p>When a real alert is active for Colorado, it <b>takes the
  billboard over</b> — AMBER alerts first, then severe weather
  warnings — with the official headline word for word. When the
  alert ends, your message above comes back on its own. Weather
  comes from the National Weather Service; AMBER alerts come
  from FEMA IPAWS (the EAS feed). Both are checked about every
  minute.</p>
  {% if alerts.poller_stale %}
  <div class="warn">&#9888; ALERT POLLER STALE — no completed
  check in over {{ alerts.stale_minutes }} minutes. A live alert
  might not reach the board. The watch re-arms itself as pages
  load; if this warning is still here in 15 minutes, the server
  needs a look.</div>
  {% endif %}
  <p>Last check: <b>{{ alerts.last_poll_label }}</b>
  (last full success: {{ alerts.last_ok_label }})<br>
  {% if alerts.amber %}
  AMBER: <b>{{ alerts.amber.headline }}</b>
  (until {{ alerts.amber.expires_label }})<br>
  {% else %}AMBER: none active<br>{% endif %}
  {% if alerts.weather %}
  Weather: <b>{{ alerts.weather.headline }}</b>
  ({{ alerts.weather_count }} qualifying warning(s),
  until {{ alerts.weather.expires_label }})<br>
  {% else %}Weather: no qualifying warning<br>{% endif %}
  {% if alerts.errors %}Last check had trouble:
  {{ alerts.errors }}<br>{% endif %}
  {% if effective and effective[1] %}
  On the board right now: <b>{{ effective[2] }}</b> —
  {{ effective[0] }}
  {% endif %}</p>
  <h3>Alert test</h3>
  <p>The test puts the board into alert mode with a clearly
  marked TEST message for 20 minutes, then clears itself. Run
  it about once a month so the board is proven, not just
  promised. Last test run: <b>{{ alerts.test_last }}</b>.</p>
  {% if alerts.test_active %}
  <p><b>A test is running now</b> — it clears itself at
  {{ alerts.test_until_label }}, or stop it early:</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p>
      <button class="btn small" type="submit" name="action"
        value="test_start">Start alert test</button>
      <button class="btn small" type="submit" name="action"
        value="test_stop">Stop test</button>
    </p>
  </form>
</div>
"""


# --- Alert poller --------------------------------------------------------------
# Serve has no keeper thread, so the alert layer gets its own:
# the same shape as the Stats keeper's alert step — a short tick
# calling _alerts_maybe_poll (which keeps its own ~5-minute
# gate), off the request path, re-armed by page loads if the
# thread ever dies. It runs under the same switch as Serve's
# other in-app thread (AOBE_SERVE_SCHEDULER=1, set in
# production) or its own AOBE_SERVE_ALERTS=1: tests and tooling
# import this module with neither set and never start it.

_ALERT_POLLER_TICK_S = 20
_alert_poller_started = False
_alert_poller_thread = None
_alert_poller_lock = threading.Lock()


def _alert_poller_wanted():
    return (os.environ.get("AOBE_SERVE_SCHEDULER", "").strip() == "1"
            or os.environ.get("AOBE_SERVE_ALERTS", "").strip() == "1")


def _alert_poller_loop():
    while True:
        try:
            _alerts_maybe_poll()
        except Exception:
            pass
        time.sleep(_ALERT_POLLER_TICK_S)


def _start_alert_poller():
    """Start the alert poller — and RE-ARM it if its thread has
    died (the Stats keeper hardening, ported): the thread itself
    is the truth, so the next page load after a poller death
    revives it instead of trusting a once-set flag forever."""
    global _alert_poller_started, _alert_poller_thread
    with _alert_poller_lock:
        if _alert_poller_thread is not None:
            if _alert_poller_thread.is_alive():
                return
            _alert_poller_thread = None  # died — fall through, re-arm
        elif _alert_poller_started:
            return  # started once, unwanted here (tests/tooling)
        _alert_poller_started = True
    if not _alert_poller_wanted():
        return
    thread = threading.Thread(target=_alert_poller_loop, daemon=True,
                              name="aobe-serve-alerts")
    with _alert_poller_lock:
        _alert_poller_thread = thread
    thread.start()


@app.before_request
def _alert_poller_lazy_start():
    # The first request starts the poller (the __main__ path is
    # covered the same way); the call is a flag check after that.
    _start_alert_poller()
    return None


# --- What every page renders ---------------------------------------------------
# Serve renders every page through page()/PAGE, so the sign is
# injected once, here, and PAGE carries the markup at the top of
# every page — the same degrade-to-nothing rule as Stats: any
# failure in the billboard/alert path means no banner, never a
# broken page.

@app.context_processor
def inject_billboard():
    try:
        _bb_text, _bb_kind, _bb_lead, _bb_url = _billboard_current()
    except Exception:
        _bb_text, _bb_kind, _bb_lead, _bb_url = "", "", "", ""
    try:
        _bb_tone = _billboard_tone_on()
    except Exception:
        # Same rule as the banner itself: the tone flag must
        # never take a page down — fall back to the default (off).
        _bb_tone = False
    return {"billboard": _bb_text,
            "billboard_kind": _bb_kind,
            "billboard_lead": _bb_lead,
            "billboard_url": _bb_url,
            "billboard_tone": _bb_tone,
            "billboard_logo": _billboard_logo_ok()}


@app.route("/aobe-alert-logo.webp")
def aobe_alert_logo():
    """The AOBE Alert logo that bookends the billboard (beginning
    and end, full banner height — owner rule, Dec 16 2026). The
    file ships at the repo root next to app.py; served here the
    same way assetlinks.json is, with a long cache lifetime since
    the mark does not change. A missing file is a plain 404 and
    the billboard renders without the caps (see _billboard_logo_ok).
    """
    path = os.path.join(app.root_path, _BILLBOARD_LOGO_FILE)
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers["Content-Type"] = "image/webp"
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp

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
  <p><strong>Subscribe by midnight, December 31, 2026</strong> and you also
  get <strong>one free month of The Truth Bible study app</strong> on us.</p>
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
