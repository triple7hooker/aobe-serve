#!/usr/bin/env python3
"""AOBE Serve — org-timezone test suite (plain asserts, throwaway DB).

Run:  python3 run_tests_timezone.py
Covers the reminder-timing fix: "tomorrow" is each org's own
tomorrow, in the org's timezone — never the server's (UTC) date.

The pinned clock: NOW = Sun 2026-12-20 06:30 UTC.
  - In Denver (MST, UTC-7) that is Sat Dec 19, 23:30 — Denver's
    tomorrow is Dec 20. The old server-date rule targeted Dec 21
    for everyone, so Denver's Dec 20 service would have been
    missed entirely.
  - In New York (EST, UTC-5) that is Sun Dec 20, 01:30 — New
    York's tomorrow is Dec 21.
So at the same instant, a Dec 20 assignment is due for the Denver
org and NOT for the New York org, and a Dec 21 assignment is the
reverse. An org that never picked a timezone runs on the default,
America/New_York.
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

TMP = tempfile.mkdtemp(prefix="aobe-serve-tz-")
os.environ["AOBE_SERVE_DB"] = os.path.join(TMP, "test.db")
os.environ["AOBE_SERVE_SECRET"] = "test-secret"
os.environ.pop("SMTP_HOST", None)
os.environ.pop("AOBE_SERVE_SCHEDULER", None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as serve  # noqa: E402

serve.init_db()
PASSED = []
NOW = datetime(2026, 12, 20, 6, 30, tzinfo=timezone.utc)
DEC20 = "2026-12-20"
DEC21 = "2026-12-21"


def check(name, cond):
    assert cond, f"FAILED: {name}"
    PASSED.append(name)
    print(f"  ok — {name}")


def conn():
    c = sqlite3.connect(os.environ["AOBE_SERVE_DB"])
    c.row_factory = sqlite3.Row
    return c


def signup(email, name):
    client = serve.app.test_client()
    r = client.post("/signup", data={
        "church_name": name, "contact_name": "Coordinator",
        "email": email, "password": "sunday123"}, follow_redirects=True)
    assert name.encode() in r.data, f"signup failed for {email}"
    return client


def add_assignment(db, church_id, email, day):
    """One person + one service on `day` + one assignment, by SQL
    (the HTTP paths are covered by the other suites)."""
    cur = db.execute(
        "INSERT INTO people (church_id, team_id, name, email, token)"
        " VALUES (?,?,?,?,?)",
        (church_id, None, email.split("@")[0].title(), email,
         "tok-" + email))
    pid = cur.lastrowid
    cur = db.execute(
        "INSERT INTO services (church_id, service_date, label)"
        " VALUES (?,?,?)", (church_id, day, "Sunday Service"))
    sid = cur.lastrowid
    db.execute(
        "INSERT INTO assignments (church_id, service_id, person_id)"
        " VALUES (?,?,?)", (church_id, sid, pid))
    db.commit()
    return pid


db = conn()

# ------------------------------------------------------------ defaults
check("default timezone is America/New_York",
      serve.DEFAULT_TIMEZONE == "America/New_York")
check("org_timezone_of falls back on junk",
      serve.org_timezone_of(None) == "America/New_York"
      and serve.org_timezone_of({}) == "America/New_York"
      and serve.org_timezone_of({"org_timezone": "Mars/Olympus"})
      == "America/New_York")
check("the pick list carries every required US zone plus UTC",
      {"America/New_York", "America/Chicago", "America/Denver",
       "America/Phoenix", "America/Los_Angeles", "America/Anchorage",
       "Pacific/Honolulu", "UTC"}
      <= {n for n, _ in serve.ORG_TIMEZONES})

# ------------------------------------------------------------ the orgs
denver = signup("coord@denver.example", "Denver Church")
r = denver.post("/app/timezone", data={"org_timezone": "America/Denver"},
                follow_redirects=True)
check("settings save flashes the new zone", b"Timezone saved" in r.data)
denver_row = db.execute("SELECT * FROM churches WHERE email=?",
                        ("coord@denver.example",)).fetchone()
check("Denver org stored America/Denver",
      denver_row["org_timezone"] == "America/Denver")
r = denver.get("/app/billing")
check("billing picker shows Denver selected",
      b'<option value="America/Denver" selected>' in r.data)

york = signup("coord@york.example", "New York Church")
york.post("/app/timezone", data={"org_timezone": "America/New_York"})
york_row = db.execute("SELECT * FROM churches WHERE email=?",
                      ("coord@york.example",)).fetchone()

plain = signup("coord@plain.example", "Plain Church")
plain_row = db.execute("SELECT * FROM churches WHERE email=?",
                       ("coord@plain.example",)).fetchone()
check("an org that never picks runs on America/New_York",
      plain_row["org_timezone"] == "America/New_York")

# org_tomorrow against the pinned clock
check("Denver's tomorrow at NOW is Dec 20",
      serve.org_tomorrow(denver_row, NOW).isoformat() == DEC20)
check("New York's tomorrow at NOW is Dec 21",
      serve.org_tomorrow(york_row, NOW).isoformat() == DEC21)

# ------------------------------------------------------- the assignments
add_assignment(db, denver_row["id"], "den20@denver.example", DEC20)
add_assignment(db, denver_row["id"], "den21@denver.example", DEC21)
add_assignment(db, york_row["id"], "ny20@york.example", DEC20)
add_assignment(db, york_row["id"], "ny21@york.example", DEC21)
add_assignment(db, plain_row["id"], "pl21@plain.example", DEC21)

# ---------------------------------------------------------- selection
due = serve.find_due_reminders(conn(), now=NOW)
pairs = {(d["email"], d["service_date"]) for d in due}
check("Denver's Dec 20 assignment IS due (its own tomorrow)",
      ("den20@denver.example", DEC20) in pairs)
check("Denver's Dec 21 assignment is NOT due yet",
      ("den21@denver.example", DEC21) not in pairs)
check("New York's Dec 20 assignment is NOT due (already its today)",
      ("ny20@york.example", DEC20) not in pairs)
check("New York's Dec 21 assignment IS due",
      ("ny21@york.example", DEC21) in pairs)
check("the default-zone org behaves like New York",
      ("pl21@plain.example", DEC21) in pairs)
check("exactly the three org-local tomorrows are due", len(due) == 3)
check("due rows carry the org's timezone",
      {d["org_timezone"] for d in due}
      == {"America/Denver", "America/New_York"})

# the Reminders page list uses the same org-local rule
pend = serve.pending_reminders(conn(), denver_row["id"], now=NOW)
check("Denver's pending list is its Dec 20 assignment only",
      [(d["email"], d["service_date"]) for d in pend]
      == [("den20@denver.example", DEC20)])

# ------------------------------------------- send run + dedupe (would-send)
acted, sent = serve.send_reminders(now=NOW)
check("would-send run acts on the three due, sends none",
      acted == 3 and sent == 0)
acted, sent = serve.send_reminders(now=NOW)
check("second run at the same clock acts on nothing (dedupe)",
      acted == 0 and sent == 0)
check("would-send rows written for exactly the due set",
      db.execute("SELECT COUNT(*) c FROM reminder_log"
                 " WHERE status='would_send'").fetchone()["c"] == 3)

# ------------------------------------------------------------ migration
old_path = os.path.join(TMP, "old.db")
old = sqlite3.connect(old_path)
old.executescript(
    "CREATE TABLE churches (id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " name TEXT NOT NULL, contact_name TEXT NOT NULL,"
    " email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,"
    " created_at TEXT NOT NULL, org_type TEXT NOT NULL"
    " DEFAULT 'church');"
    "INSERT INTO churches (name, contact_name, email, password_hash,"
    " created_at) VALUES ('Old Church', 'Pat', 'old@example.com',"
    " 'x', '2026-01-01');")
old.commit()
old.close()
real_path = serve.DB_PATH
serve.DB_PATH = serve.Path(old_path)
serve.init_db()
chkdb = sqlite3.connect(old_path)
chkdb.row_factory = sqlite3.Row
cols = [r[1] for r in chkdb.execute("PRAGMA table_info(churches)")]
check("migration adds org_timezone to an old database",
      "org_timezone" in cols)
check("migrated orgs land on America/New_York",
      chkdb.execute("SELECT org_timezone FROM churches"
                    " WHERE email='old@example.com'"
                    ).fetchone()["org_timezone"] == "America/New_York")
chkdb.close()
serve.DB_PATH = real_path
serve.init_db()

print(f"\nALL {len(PASSED)} TIMEZONE CHECKS PASSED")
