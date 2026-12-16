#!/usr/bin/env python3
"""AOBE Serve — reminder runner.

Sends the day-before reminder email to every person whose serve or
game day is tomorrow and who has not already been reminded (the app
remembers in its database, so running this twice never double-sends;
a failed send is retried on the next run). Safe to run on a schedule
(cron, Render cron job, etc.):

    python3 reminders.py

Needs SMTP env vars to actually send: SMTP_HOST, SMTP_PORT, SMTP_USER,
SMTP_PASS, SMTP_FROM. If SMTP_HOST is not set, it logs what it WOULD
send and exits clean — it never crashes.

There is also an HTTP hook on the web app: POST /reminders/run with the
REMINDER_KEY env var as header X-Reminder-Key — and an in-app thread
when AOBE_SERVE_SCHEDULER=1.
"""
import sys

from app import send_reminders

if __name__ == "__main__":
    due, sent = send_reminders()
    print(f"Reminders due: {due}. Emails sent: {sent}.")
    sys.exit(0)
