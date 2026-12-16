#!/usr/bin/env python3
"""AOBE Serve — combined-reminder (digest) test suite.

Run:  python3 run_tests_digest.py
Throwaway DB. Covers Randy's Dec 16 spec: a person with 2+ spots
tomorrow gets ONE day-before email listing the whole day in time
order; a person with one spot gets the original single reminder,
unchanged; a re-run sends nothing twice and skips nothing. Both
org kinds: a ref with 3 games + a ref with 1 game (sports), and a
church volunteer with 2 serving spots.
"""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

TMP = tempfile.mkdtemp(prefix="aobe-serve-digest-")
os.environ["AOBE_SERVE_DB"] = os.path.join(TMP, "test.db")
os.environ["AOBE_SERVE_SECRET"] = "test-secret"
os.environ.pop("SMTP_HOST", None)
os.environ.pop("AOBE_SERVE_SCHEDULER", None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as serve  # noqa: E402

serve.init_db()
PASSED = []
TOMORROW = (date.today() + timedelta(days=1)).isoformat()


def check(name, cond):
    assert cond, f"FAILED: {name}"
    PASSED.append(name)
    print(f"  ok — {name}")


def conn():
    c = sqlite3.connect(os.environ["AOBE_SERVE_DB"])
    c.row_factory = sqlite3.Row
    return c


db = conn()


def make_org(name, email, org_type):
    cur = db.execute(
        "INSERT INTO churches (name, contact_name, email,"
        " password_hash, created_at, org_type, org_timezone)"
        " VALUES (?,?,?,?,?,?, 'UTC')",
        (name, "Coordinator", email, "x", "2026-12-16", org_type))
    db.commit()
    return cur.lastrowid


def make_person(church_id, name, email, team_name=None):
    team_id = None
    if team_name:
        cur = db.execute(
            "INSERT INTO teams (church_id, name) VALUES (?,?)",
            (church_id, team_name))
        team_id = cur.lastrowid
    cur = db.execute(
        "INSERT INTO people (church_id, team_id, name, email, token)"
        " VALUES (?,?,?,?,?)",
        (church_id, team_id, name, email, "tok-" + email))
    db.commit()
    return cur.lastrowid


def make_spot(church_id, person_id, label, start_time, role="",
              indy=0, **facts):
    cur = db.execute(
        "INSERT INTO services (church_id, service_date, label,"
        " start_time, field, age_group, home_team, away_team)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (church_id, TOMORROW, label, start_time,
         facts.get("field", ""), facts.get("age_group", ""),
         facts.get("home_team", ""), facts.get("away_team", "")))
    sid = cur.lastrowid
    db.execute(
        "INSERT INTO assignments (church_id, service_id, person_id,"
        " role, indy) VALUES (?,?,?,?,?)",
        (church_id, sid, person_id, role, indy))
    db.commit()
    return sid


# ------------------------------------------------------------- sports
league_id = make_org("Elite Football", "coach@elite.example", "sports")
mike = make_person(league_id, "Mike Multi", "mike@elite.example",
                   team_name="Referees")
sue = make_person(league_id, "Sue Solo", "sue@elite.example",
                  team_name="Referees")
# Mike's three games, inserted OUT of time order on purpose.
make_spot(league_id, mike, "League Game", "10:30", role="Scorekeeper",
          indy=1, field="3", age_group="14U", home_team="Lions",
          away_team="Tigers")
make_spot(league_id, mike, "League Game", "08:00", role="Referee",
          indy=1, field="1", age_group="10U", home_team="Falcons",
          away_team="Bears")
make_spot(league_id, mike, "League Game", "09:15", field="2",
          age_group="12U", home_team="Hawks", away_team="Wolves")
# Sue's single game.
make_spot(league_id, sue, "League Game", "11:00", field="4",
          age_group="10U", home_team="Falcons", away_team="Wolves")

# ------------------------------------------------------------- church
church_id = make_org("Grace Church", "pat@grace.example", "church")
clara = make_person(church_id, "Clara Church", "clara@grace.example",
                    team_name="Welcome Team")
make_spot(church_id, clara, "Evening Service", "18:00",
          role="Guest Speaker", indy=1)
make_spot(church_id, clara, "Morning Service", "09:00")

# ------------------------------------------- selection + grouping
due = serve.find_due_reminders(conn())
ours = [d for d in due if d["email"] in (
    "mike@elite.example", "sue@elite.example", "clara@grace.example")]
check("all six spots are due tomorrow", len(ours) == 6)
groups = serve.group_reminder_assignments(ours)
by_email = {g[0]["email"]: g for g in groups}
check("spots group into three people", len(groups) == 3)
check("Mike's group holds all three games",
      len(by_email["mike@elite.example"]) == 3)
check("Mike's games are in time order",
      [d["start_time"] for d in by_email["mike@elite.example"]]
      == ["08:00", "09:15", "10:30"])
check("the page's pending groups match the send groups",
      {g[0]["email"]: len(g) for g in
       serve.pending_reminder_groups(conn(), league_id)}
      == {"mike@elite.example": 3, "sue@elite.example": 1})

# Sue's single reminder must be the original, byte for byte.
sue_due = by_email["sue@elite.example"][0]
single_subj, single_body = serve.reminder_message(sue_due)
group_subj, group_body = serve.reminder_group_message(
    by_email["sue@elite.example"])
check("one spot renders the unchanged single reminder",
      (group_subj, group_body) == (single_subj, single_body))

# ------------------------------------------------------------- sending
deliveries = []
serve._deliver = lambda to, subject, body: deliveries.append(
    (to, subject, body))
os.environ["SMTP_HOST"] = "test.invalid"
acted, sent = serve.send_reminders()
mine = [d for d in deliveries if d[0] in (
    "mike@elite.example", "sue@elite.example", "clara@grace.example")]
check("one email per person, not per spot", len(mine) == 3)
check("run counts emails, so a combined send counts once",
      acted >= 3 and sent == len(deliveries))

mike_mail = [d for d in mine if d[0] == "mike@elite.example"]
check("Mike got exactly ONE email for his three games",
      len(mike_mail) == 1)
_subj, mbody = mike_mail[0][1], mike_mail[0][2]
check("sports combined subject counts the games",
      mike_mail[0][1] == "Reminder: your 3 games tomorrow")
lines = [ln for ln in mbody.splitlines() if ln.startswith("- ")]
check("the combined email lists all three games", len(lines) == 3)
check("games are listed in time order",
      lines[0].startswith("- 8:00 AM") and lines[1].startswith("- 9:15 AM")
      and lines[2].startswith("- 10:30 AM"))
check("each line carries field, age group, teams and the job",
      "Field 1" in lines[0] and "10U" in lines[0]
      and "Falcons vs Bears" in lines[0] and "Referee" in lines[0]
      and "Field 2" in lines[1] and "12U" in lines[1]
      and "Hawks vs Wolves" in lines[1]
      and "Field 3" in lines[2] and "14U" in lines[2]
      and "Lions vs Tigers" in lines[2] and "Scorekeeper" in lines[2])
check("combined email keeps the sign-off",
      "We serve the ones who serve." in mbody
      and "Thank you for helping out." in mbody)

sue_mail = [d for d in mine if d[0] == "sue@elite.example"]
check("Sue's single game sent the original single reminder",
      len(sue_mail) == 1
      and (sue_mail[0][1], sue_mail[0][2]) == (single_subj, single_body))

clara_mail = [d for d in mine if d[0] == "clara@grace.example"]
check("Clara got exactly ONE email for her two spots",
      len(clara_mail) == 1)
check("church combined subject counts the serving spots",
      clara_mail[0][1] == "Reminder: your 2 serving spots tomorrow")
clines = [ln for ln in clara_mail[0][2].splitlines()
          if ln.startswith("- ")]
check("church lines carry time, service and team/role, in order",
      len(clines) == 2
      and clines[0].startswith("- 9:00 AM")
      and "Morning Service" in clines[0] and "Welcome Team" in clines[0]
      and clines[1].startswith("- 6:00 PM")
      and "Evening Service" in clines[1]
      and "Guest Speaker" in clines[1])
check("church combined email keeps its sign-off",
      "Thank you for serving." in clara_mail[0][2]
      and "We serve the ones who serve." in clara_mail[0][2])

# every assignment is marked sent — nothing skipped
check("every grouped assignment is marked sent",
      db.execute("SELECT COUNT(*) c FROM reminder_log"
                 " WHERE status='sent' AND email IN"
                 " ('mike@elite.example','sue@elite.example',"
                 " 'clara@grace.example')").fetchone()["c"] == 6)

# ------------------------------------------------------------- dedupe
before = len(deliveries)
acted, sent = serve.send_reminders()
check("second run produces ZERO new emails (dedupe holds)",
      sent == 0 and acted == 0 and len(deliveries) == before)
os.environ.pop("SMTP_HOST", None)

print(f"\nALL {len(PASSED)} DIGEST CHECKS PASSED")
