#!/usr/bin/env python3
"""AOBE Serve — reminder runner.

Sends reminder emails to volunteers whose serve day is 3 days away or
1 day away. Safe to run on a schedule (cron, Render cron job, etc.):

    python3 reminders.py

Needs SMTP env vars to actually send: SMTP_HOST, SMTP_PORT, SMTP_USER,
SMTP_PASS, SMTP_FROM. If SMTP_HOST is not set, it prints what it WOULD
send and exits clean — it never crashes.

There is also an HTTP hook on the web app: POST /reminders/run with the
REMINDER_KEY env var as header X-Reminder-Key.
"""
import sys

from app import send_reminders

if __name__ == "__main__":
    due, sent = send_reminders()
    print(f"Reminders due: {due}. Emails sent: {sent}.")
    sys.exit(0)
