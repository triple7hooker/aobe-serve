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
  AOBE_SERVE_SECRET      Flask session secret (set in production!)
  AOBE_SERVE_STRIPE_LINK Stripe payment link for the $37.77/mo plan.
                         If unset, the billing page says so honestly —
                         never a dead button.
  REMINDER_KEY           shared key for POST /reminders/run
  SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / SMTP_FROM
                         reminder email settings. If SMTP_HOST is unset,
                         reminders are logged, never crash.
"""
import csv
import io
import os
import secrets
import sqlite3
import sys
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, flash, g, redirect, render_template_string,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# ---------------------------------------------------------------- config
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("AOBE_SERVE_DB", BASE_DIR / "data" / "serve.db"))
STRIPE_LINK = os.environ.get("AOBE_SERVE_STRIPE_LINK", "").strip()
REMINDER_KEY = os.environ.get("REMINDER_KEY", "").strip()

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

# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS churches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    contact_name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    org_type TEXT NOT NULL DEFAULT 'church'
);
CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    church_id INTEGER NOT NULL REFERENCES churches(id),
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    church_id INTEGER NOT NULL REFERENCES churches(id),
    team_id INTEGER REFERENCES teams(id),
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    church_id INTEGER NOT NULL REFERENCES churches(id),
    service_date TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT 'Sunday Service'
);
CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    church_id INTEGER NOT NULL REFERENCES churches(id),
    service_id INTEGER NOT NULL REFERENCES services(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    UNIQUE(service_id, person_id)
);
CREATE TABLE IF NOT EXISTS blockouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    church_id INTEGER NOT NULL REFERENCES churches(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    block_date TEXT NOT NULL,
    UNIQUE(person_id, block_date)
);
"""


def get_db():
    if "db" not in g:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    # Migration: databases created before org types existed have no
    # org_type column. Add it; every existing row becomes a church,
    # which is exactly what they all are.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(churches)")}
    if "org_type" not in cols:
        conn.execute("ALTER TABLE churches ADD COLUMN org_type"
                     " TEXT NOT NULL DEFAULT 'church'")
    conn.commit()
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
select, input[type=file] {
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


FOOTER = """
<footer>
  <p><strong>Also from AOBE:</strong>
  <a href="https://777thetruth.com">The Truth — read the Bible free, study deeper with the guide</a> ·
  <a href="https://aobepublishing.com">AOBE Publishing — wrote a book? Get it published</a></p>
  <p>From the first Sunday to the last.</p>
  <p class="small">AOBE Serve — We serve the ones who serve.</p>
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
        svc_rows += (f"<tr><td>{pretty_date(s['service_date'])}</td>"
                     f"<td>{s['label']}</td><td>{n} {W['count_word']}</td>"
                     f"<td><a href='/app/service/{s['id']}'>Line up this day</a></td></tr>")
    if not svc_rows:
        svc_rows = f"<tr><td>{W['no_events']}</td></tr>"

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
            "INSERT INTO services (church_id, service_date, label)"
            " VALUES (?,?,?)", (church["id"], d, label))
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
        picked = [int(x) for x in request.form.getlist("person_id")]
        blocked_names = []
        db.execute("DELETE FROM assignments WHERE service_id = ?",
                   (service_id,))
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
        "SELECT person_id FROM assignments WHERE service_id = ?",
        (service_id,))}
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

    body = f"""
<h1>{pretty_date(svc['service_date'])}</h1>
<p class="mission">{svc['label']} — {church['name']}</p>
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
""" + footer_for(church)
    return page("Line up a day", body)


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
        "SELECT s.service_date, s.label FROM assignments a"
        " JOIN services s ON s.id = a.service_id WHERE a.person_id = ?"
        " ORDER BY s.service_date", (person["id"],)).fetchall()
    blocks = db.execute(
        "SELECT block_date FROM blockouts WHERE person_id = ?"
        " ORDER BY block_date", (person["id"],)).fetchall()

    job_rows = "".join(
        f"<tr><td>{pretty_date(j['service_date'])}</td><td>{j['label']}</td></tr>"
        for j in jobs) or "<tr><td>Nothing on the calendar for you yet.</td></tr>"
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
""" + footer_for(church)
    return page("Price & paying", body)


# ---------------------------------------------------------------- reminders
def find_due_reminders(db, today=None, days_before=(3, 1)):
    """Assignments whose service date is `days_before` days after today.

    Returns a list of dicts: name, email, church_name, org_type,
    team_name, service_date, label, days_away. Pure selection logic —
    no sending — so it can be tested on its own.
    """
    today = today or date.today()
    out = []
    for days in days_before:
        target = (today + timedelta(days=days)).isoformat()
        rows = db.execute(
            "SELECT p.name, p.email, c.name AS church_name,"
            " c.org_type AS org_type,"
            " t.name AS team_name, s.service_date, s.label"
            " FROM assignments a"
            " JOIN people p ON p.id = a.person_id"
            " JOIN churches c ON c.id = p.church_id"
            " JOIN services s ON s.id = a.service_id"
            " LEFT JOIN teams t ON t.id = p.team_id"
            " WHERE s.service_date = ?", (target,)).fetchall()
        for r in rows:
            d = dict(r)
            d["days_away"] = days
            out.append(d)
    return out


def reminder_message(d):
    """(subject, body) for one due-reminder dict. Wording follows the
    org's own vocabulary: churches get the original serve wording,
    sports orgs get Game/Crew wording. Pure — no sending — so the
    wording can be tested on its own."""
    W = words_for(d)
    when = ("today" if d["days_away"] == 0 else
            "tomorrow" if d["days_away"] == 1 else
            f"in {d['days_away']} days")
    if org_type_of(d) == "sports":
        crew = d["team_name"] or W["group"]
        subject = f"Reminder: Game {when} at {d['church_name']}"
        body = (
            f"Hello {d['name']},\n\n"
            f"This is a friendly reminder from AOBE Serve.\n"
            f"You are set to work a Game with the {crew} Crew "
            f"at {d['church_name']} "
            f"({d['label']}) on {pretty_date(d['service_date'])} — "
            f"that's {when}.\n\n"
            f"Thank you for helping out.\n"
            f"We serve the ones who serve.\n")
        return subject, body
    subject = (f"Reminder: you serve {when} "
               f"at {d['church_name']}")
    body = (
        f"Hello {d['name']},\n\n"
        f"This is a friendly reminder from AOBE Serve.\n"
        f"You are set to serve at {d['church_name']} "
        f"({d['label']}) on {pretty_date(d['service_date'])} — "
        f"that's {when}.\n\n"
        f"Thank you for serving.\n"
        f"We serve the ones who serve.\n")
    return subject, body


def send_reminders(today=None):
    """Send due reminder emails. If SMTP is not set up, log and move on —
    never crash. Returns (due_count, sent_count)."""
    import smtplib
    from email.message import EmailMessage
    init_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        due = find_due_reminders(conn, today=today)
    finally:
        conn.close()
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        for d in due:
            print(f"[reminders] SMTP not set — would email {d['email']}: "
                  f"you {words_for(d)['verb']} {d['service_date']} "
                  f"at {d['church_name']}",
                  file=sys.stderr)
        return len(due), 0
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASS", "")
    sender = os.environ.get("SMTP_FROM", user or "serve@aobe.example")
    sent = 0
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.starttls()
        if user:
            smtp.login(user, password)
        for d in due:
            subject, body = reminder_message(d)
            msg = EmailMessage()
            msg["From"] = sender
            msg["To"] = d["email"]
            msg["Subject"] = subject
            msg.set_content(body)
            smtp.send_message(msg)
            sent += 1
    return len(due), sent


@app.route("/reminders/run", methods=["POST"])
def reminders_run():
    """Scheduler hook: POST with header X-Reminder-Key (or form field key)
    matching the REMINDER_KEY env var. 403 if the key is not set or wrong."""
    key = request.headers.get("X-Reminder-Key") or request.form.get("key", "")
    if not REMINDER_KEY or not secrets.compare_digest(key, REMINDER_KEY):
        abort(403)
    due, sent = send_reminders()
    return {"due": due, "sent": sent}


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5067"))
    host = os.environ.get("HOST", "0.0.0.0")
    app.run(host=host, port=port)
