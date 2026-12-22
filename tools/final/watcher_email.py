"""Send watcher notifications from a durable SQLite spool over verified STARTTLS."""
from contextlib import closing
from email.message import EmailMessage
from email.utils import formatdate
import json
from pathlib import Path
import smtplib
import sqlite3
import ssl
import time

from tools.final.monitoring_http import iso


SMTP_HOST = "smtp.gmail.com"
SENDER = "alerting502@gmail.com"
RECIPIENT = "lehoangnam3678@gmail.com"
RETRY_DELAYS = (15, 60, 180)


def message(key, event):
    label = "PRODUCTION" if event["session"].startswith("production-") else "LAB"
    state = event["status"].upper()
    alert = event["alert"]
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["To"] = RECIPIENT
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = "<" + key.replace("/", ".") + "@uc02-watcher.local>"
    msg["Subject"] = f"[UC02 {label}] {state} {alert} {event['incident']}"
    msg.set_content(
        f"Environment: {label}\nSession: {event['session']}\nAlert type: {alert}\n"
        f"Incident: {event['incident']}\nState: {state}\n"
        f"Detected at (UTC): {iso(int(event['incident']) / 1000)}\n"
        f"Transition at (UTC): {iso(event['at'])}\nLast heartbeat (UTC): {iso(event['last_heartbeat'])}\n"
        "Target: UC02 external monitoring and primary delivery path\n"
        "HTTP, semantic contract and release version: Not measured by the watcher\n"
        "Review the Secondary Inbox and monitoring components before attributing an application outage.\n"
    )
    return msg


def submit(msg, password):
    smtp = None
    data_attempted = False
    try:
        smtp = smtplib.SMTP(SMTP_HOST, 587, timeout=10)
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
        smtp.login(SENDER, password)
        for reply in (lambda: smtp.mail(SENDER), lambda: smtp.rcpt(RECIPIENT)):
            status, _ = reply()
            if status not in (250, 251):
                return ("retry" if 400 <= status < 500 else "failed"), status
        data_attempted = True
        status, _ = smtp.data(msg.as_bytes())
        return ("accepted" if status == 250 else "retry" if 400 <= status < 500 else "failed"), status
    except smtplib.SMTPResponseException as exc:
        return ("retry" if 400 <= exc.smtp_code < 500 else "failed"), exc.smtp_code
    except (ssl.SSLCertVerificationError, smtplib.SMTPNotSupportedError):
        return "failed", None
    except (OSError, smtplib.SMTPException):
        return ("unknown" if data_attempted else "retry"), None
    finally:
        if smtp is not None:
            smtp.close()


class WatcherMail:
    def __init__(self, path, password_file):
        self.path = path
        self.password_file = Path(password_file)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("update mail set state='unknown', finished_at=? where state='sending'", (time.time(),))

    def process_due(self, now):
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                """select key,payload,attempts from mail where state='pending' and due<=?
                   order by created_at, key limit 1""", (now,)
            ).fetchone()
            if row is None:
                return
            key, payload, attempts = row
            db.execute("update mail set state='sending', attempts=attempts+1 where key=?", (key,))
        try:
            pwd = self.password_file.read_text(encoding="ascii").strip()
            result, code = submit(message(key, json.loads(payload)), pwd)
        except (OSError, ValueError):
            result, code = "failed", None
        finished = time.time()
        if result == "retry":
            if attempts < len(RETRY_DELAYS):
                result, due = "pending", finished + RETRY_DELAYS[attempts]
            else:
                result, due = "failed", finished
        else:
            due = finished
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("update mail set state=?,due=?,finished_at=?,smtp_code=? where key=?",
                       (result, due, finished, code, key))
            db.execute("insert into mail_attempt(key, at, state, smtp_code) values (?,?,?,?)",
                       (key, finished, result, code))
