#!/usr/bin/env python3
"""AOBE Serve — rebuild test suite (plain asserts, throwaway DB).

Run:  python3 run_tests_rebuild.py
Covers the rebuild spec: sponsor credit, sports game fields, indy
assignments (both modes) + their reminder content, preacher roles and
the pastor blockout rule, reminder dedupe + failed-send retry, the
Stripe link switch, and the storage layer (local SQLite and the
libSQL/Turso path against a local libsql file).
"""
import os
import sqlite3
import sys
import tempfile
from datetime import date, timedelta

TMP = tempfile.mkdtemp(prefix="aobe-serve-rebuild-")
os.environ["AOBE_SERVE_DB"] = os.path.join(TMP, "test.db")
os.environ["AOBE_SERVE_SECRET"] = "test-secret"
os.environ.pop("SMTP_HOST", None)
os.environ.pop("AOBE_SERVE_SCHEDULER", None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as serve  # noqa: E402

serve.init_db()
client = serve.app.test_client()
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


# ------------------------------------------------------- sponsor credit
r = client.get("/")
body = r.get_data(as_text=True)
check("landing carries the AOBE Inc. sponsor credit",
      "SPONSORED BY AOBE INC." in body and "/aobe-inc-logo.png" in body)
r = client.get("/aobe-inc-logo.png")
check("gold AOBE Inc. logo is served",
      r.status_code == 200 and r.data[:4] == b"\x89PNG")
check("landing still links The Truth and AOBE Publishing",
      "https://777thetruth.com" in body
      and "https://aobepublishing.com" in body)

# ------------------------------------------------------------- a church
r = client.post("/signup", data={
    "church_name": "Grace Church", "contact_name": "Pat Pastor",
    "email": "pat@grace.example", "password": "sunday123"},
    follow_redirects=True)
check("church signup works", b"Grace Church" in r.data)
db = conn()
church = db.execute(
    "SELECT * FROM churches WHERE email='pat@grace.example'").fetchone()
client.post("/app/teams", data={"name": "Welcome Team"})
team = db.execute("SELECT * FROM teams WHERE name='Welcome Team'"
                  ).fetchone()
client.post("/app/people", data={
    "name": "Mary Greeter", "email": "mary@example.com",
    "team_id": str(team["id"])})
# the pastor and a guest preacher are people too (team-less is fine)
client.post("/app/people", data={"name": "Paul Pastor",
                                 "email": "paul@example.com"})
client.post("/app/people", data={"name": "Gary Guest",
                                 "email": "gary@example.com"})
people = {p["email"]: p for p in db.execute("SELECT * FROM people")}
mary, paul, gary = (people["mary@example.com"],
                    people["paul@example.com"],
                    people["gary@example.com"])
check("team-less people can be added", paul["team_id"] is None)

# tomorrow's service, with a time
client.post("/app/services", data={
    "service_date": TOMORROW, "label": "Sunday Morning Service",
    "start_time": "09:00"})
svc = db.execute("SELECT * FROM services WHERE service_date=?",
                 (TOMORROW,)).fetchone()
check("service time is saved", svc["start_time"] == "09:00")

# team assignment for Mary
client.post(f"/app/service/{svc['id']}",
            data={"person_id": [str(mary["id"])]})

# ------------------------------------------- preacher blockout + indy
# Paul (the pastor) blocks tomorrow out on his own page.
r = client.post(f"/v/{paul['token']}", data={
    "action": "block", "block_date": TOMORROW}, follow_redirects=True)
check("pastor can block a day out", b"can't serve" in r.data)
# The lineup page carries the default-preacher note.
r = client.get(f"/app/service/{svc['id']}")
check("lineup page says the pastor preaches by default",
      b"preaches by default" in r.data)
# A blocked-out person cannot be put in a one-person spot.
r = client.post(f"/app/service/{svc['id']}", data={
    "action": "indy_add", "indy_person_id": str(paul["id"]),
    "indy_role": "Pastor"}, follow_redirects=True)
check("blocked-out pastor cannot be indy-assigned",
      b"blocked this day out" in r.data)
check("no assignment row was made for the blocked pastor",
      db.execute("SELECT COUNT(*) c FROM assignments"
                 " WHERE person_id=?", (paul["id"],)
                 ).fetchone()["c"] == 0)
# So the Guest Speaker covers — and that works.
r = client.post(f"/app/service/{svc['id']}", data={
    "action": "indy_add", "indy_person_id": str(gary["id"]),
    "indy_role": "Guest Speaker"}, follow_redirects=True)
check("guest speaker fills the preaching spot", b"Gary Guest" in r.data)
grow = db.execute(
    "SELECT * FROM assignments WHERE person_id=?", (gary["id"],)
).fetchone()
check("preacher assignment is indy with the role saved",
      grow["indy"] == 1 and grow["role"] == "Guest Speaker")

# saving the team lineup must not wipe the indy spot
client.post(f"/app/service/{svc['id']}",
            data={"person_id": [str(mary["id"])]})
check("team lineup save keeps indy spots",
      db.execute("SELECT COUNT(*) c FROM assignments"
                 " WHERE service_id=? AND indy=1", (svc["id"],)
                 ).fetchone()["c"] == 1)

# ------------------------------------------------- reminder content
due = serve.find_due_reminders(conn())
by_email = {d["email"]: d for d in due}
check("tomorrow's team + indy assignments are both due",
      "mary@example.com" in by_email
      and "gary@example.com" in by_email)
subj, text = serve.reminder_message(by_email["mary@example.com"])
check("church team reminder names date, time and job",
      "Welcome Team" in text and "9:00 AM" in text
      and "tomorrow" in text and subj.startswith("Reminder: you serve"))
subj, text = serve.reminder_message(by_email["gary@example.com"])
check("preacher reminder says you're preaching",
      "You're preaching" in text and "tomorrow" in text)

# ------------------------------------------------------------- sports
league = serve.app.test_client()
r = league.post("/signup", data={
    "church_name": "Elite Football", "contact_name": "Chris Coach",
    "email": "coach@elite.example", "password": "gametime1",
    "org_type": "sports"}, follow_redirects=True)
check("league signup works", b"Elite Football" in r.data)
ldb = conn()
lg = ldb.execute("SELECT * FROM churches"
                 " WHERE email='coach@elite.example'").fetchone()
league.post("/app/teams", data={"name": "Referees"})
crew = ldb.execute("SELECT * FROM teams WHERE church_id=?",
                   (lg["id"],)).fetchone()
league.post("/app/people", data={
    "name": "Rick Ref", "email": "rick@elite.example",
    "team_id": str(crew["id"])})
rick = ldb.execute("SELECT * FROM people WHERE email='rick@elite.example'"
                   ).fetchone()
# tomorrow's game with the full set of real fields
league.post("/app/services", data={
    "service_date": TOMORROW, "label": "League Game",
    "start_time": "10:00", "field": "3", "age_group": "10U",
    "home_team": "Falcons", "away_team": "Bears"})
game = ldb.execute("SELECT * FROM services WHERE church_id=?"
                   " AND service_date=?", (lg["id"], TOMORROW)).fetchone()
check("game fields are saved",
      game["field"] == "3" and game["age_group"] == "10U"
      and game["home_team"] == "Falcons" and game["away_team"] == "Bears"
      and game["start_time"] == "10:00")
r = league.get("/app")
check("league dashboard shows the game facts",
      "Field 3" in r.get_data(as_text=True)
      and "Falcons vs Bears" in r.get_data(as_text=True))
r = league.get(f"/app/service/{game['id']}")
check("lineup page shows the game facts",
      "Field 3" in r.get_data(as_text=True)
      and "10:00 AM" in r.get_data(as_text=True))
# indy: Rick alone on this game as the referee
r = league.post(f"/app/service/{game['id']}", data={
    "action": "indy_add", "indy_person_id": str(rick["id"]),
    "indy_role": "Refereeing"}, follow_redirects=True)
check("sports indy spot fills", b"Rick Ref" in r.data)
due = serve.find_due_reminders(conn())
rick_due = [d for d in due if d["email"] == "rick@elite.example"]
check("sports indy assignment is due tomorrow", len(rick_due) == 1)
subj, text = serve.reminder_message(rick_due[0])
check("sports indy reminder carries job + field + time + game",
      "Refereeing" in text and "Field 3" in text
      and "10:00 AM" in text and "10U" in text
      and "Falcons vs Bears" in text)

# ------------------------------------------------- dedupe + retry
# would-send mode first: nothing is marked sent.
due_n, sent_n = serve.send_reminders()
check("would-send run acts but sends nothing",
      due_n >= 3 and sent_n == 0)
check("would-send is written to the reminder record",
      db.execute("SELECT COUNT(*) c FROM reminder_log"
                 " WHERE status='would_send'").fetchone()["c"] >= 3)

deliveries = []
serve._deliver = lambda to, subject, body: deliveries.append(to)
os.environ["SMTP_HOST"] = "test.invalid"
due_n, sent_n = serve.send_reminders()
check("first real run sends the due reminders",
      sent_n >= 3 and len(deliveries) == sent_n)
check("the preacher got his reminder email",
      "gary@example.com" in deliveries)
due_n, sent_n = serve.send_reminders()
check("second run sends nothing new (dedupe)",
      sent_n == 0 and len(deliveries) >= 3)

# a failed send is retried next run, without duplicating successes
client.post("/app/people", data={"name": "Late Larry",
                                 "email": "larry@example.com"})
larry = db.execute("SELECT * FROM people WHERE email='larry@example.com'"
                   ).fetchone()
client.post(f"/app/service/{svc['id']}", data={
    "action": "indy_add", "indy_person_id": str(larry["id"]),
    "indy_role": "Opening Prayer"})


def boom(to, subject, body):
    raise RuntimeError("mailbox full")


serve._deliver = boom
due_n, sent_n = serve.send_reminders()
check("a failed send sends nothing and does not crash",
      sent_n == 0)
check("the failure is written down",
      db.execute("SELECT COUNT(*) c FROM reminder_log"
                 " WHERE status='failed'").fetchone()["c"] >= 1)
serve._deliver = lambda to, subject, body: deliveries.append(to)
due_n, sent_n = serve.send_reminders()
check("the failed reminder goes out on the retry",
      sent_n == 1 and deliveries[-1] == "larry@example.com")
due_n, sent_n = serve.send_reminders()
check("and it is not sent twice either", sent_n == 0)
os.environ.pop("SMTP_HOST", None)

# the coordinator can see all of this on the Reminders page
r = client.get("/app/reminders")
check("reminders page loads with the record",
      r.status_code == 200 and b"Reminder record" in r.data
      and b"Sent" in r.data)

# ------------------------------------------------------- stripe switch
serve.STRIPE_LINK = "https://buy.stripe.com/test-serve"
r = client.get("/app/billing")
check("billing links to Stripe when the link is set",
      "https://buy.stripe.com/test-serve" in r.get_data(as_text=True))
serve.STRIPE_LINK = ""
r = client.get("/app/billing")
check("billing has no dead link when the link is unset",
      "buy.stripe.com" not in r.get_data(as_text=True)
      and "free month runs either way" in r.get_data(as_text=True))

# -------------------------------------------------------- storage layer
c = serve.connect_db()
tables = {r[0] for r in c.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
check("storage: all tables exist on a fresh connection",
      {"churches", "teams", "people", "services", "assignments",
       "blockouts", "reminder_log"} <= tables)
svc_cols = {r[1] for r in c.execute("PRAGMA table_info(services)")}
check("storage: services carry the game fields",
      {"start_time", "field", "age_group", "home_team",
       "away_team"} <= svc_cols)
asg_cols = {r[1] for r in c.execute("PRAGMA table_info(assignments)")}
check("storage: assignments carry role + indy",
      {"role", "indy"} <= asg_cols)
c.close()

# the libSQL/Turso path, against a local libsql file (no network):
# flipping TURSO_URL must route the whole app — signup included —
# through the wrapper, and rows must read back by name and dict().
libsql_path = os.path.join(TMP, "turso-local.db")
serve.TURSO_URL = libsql_path
serve.init_db()
tc = serve.app.test_client()
r = tc.post("/signup", data={
    "church_name": "Turso Church", "contact_name": "Tess",
    "email": "tess@turso.example", "password": "durable1"},
    follow_redirects=True)
check("signup works through the Turso storage path",
      b"Turso Church" in r.data)
raw = serve.connect_db()
row = raw.execute("SELECT * FROM churches WHERE email=?",
                  ("tess@turso.example",)).fetchone()
check("turso row reads by column name", row["name"] == "Turso Church")
check("turso row turns into a dict", dict(row)["org_type"] == "church")
dupe = tc.post("/signup", data={
    "church_name": "Turso Church", "contact_name": "Tess",
    "email": "tess@turso.example", "password": "durable1"},
    follow_redirects=True)
check("turso UNIQUE violation surfaces as a friendly rejection",
      b"already has an account" in dupe.data)
raw.close()
serve.TURSO_URL = ""

print(f"\nALL {len(PASSED)} REBUILD CHECKS PASSED")
