"""Small HTTP and durable receipt helpers for isolated monitoring roles."""
from contextlib import closing
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def call(url, data=None, *, bearer=None, timeout=2.4, max_bytes=32768):
    headers = {"Accept": "application/json", "User-Agent": "uc02-monitor/1"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    body = None if data is None else json.dumps(data).encode()
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        payload = response.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError("response_too_large")
        return response.status, payload


def secret(variable):
    return Path(os.environ[variable]).read_text().strip()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class Ledger:
    def __init__(self, path, *, mail=False):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table if not exists audit (seq integer primary key, at real, data text)")
            db.execute("create table if not exists visible (key text primary key, at real, data text)")

            if mail:
                db.execute("""create table if not exists mail (
                    key text primary key, payload text, created_at real, due real,
                    attempts integer default 0, state text default 'pending', finished_at real, smtp_code integer
                )""")
                db.execute("""create table if not exists mail_attempt (
                    key text, at real, state text, smtp_code integer
                )""")

    def event(self, at, payload, key=None, *, mail=False):
        raw = json.dumps(payload, separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("insert into audit(at,data) values (?,?)", (at, raw))
            if key:
                db.execute("insert or ignore into visible values (?,?,?)", (key, at, raw))

            if mail:
                db.execute("insert or ignore into mail(key,payload,created_at,due) values (?,?,?,?)",
                           (key, json.dumps({**payload, "at": at}), at, at))

    def mail_rows(self, session):
        with closing(sqlite3.connect(self.path)) as db:
            result = []
            rows = db.execute("""select m.key, m.created_at, m.state, m.attempts, m.finished_at, m.smtp_code
                                 from mail m where substr(m.key,1,instr(m.key,'/')-1)=?
                                 order by m.rowid""", (session,))
            for key, created, status, attempts, finished, code in rows:
                delivery = db.execute("select at,state,smtp_code from mail_attempt where key=? order by rowid", (key,))
                result.append({"key": key, "created_at": created, "state": status, "attempts": attempts,
                               "finished_at": finished, "smtp_code": code,
                               "history": [{"at": at, "state": phase, "smtp_code": value}
                                           for at, phase, value in delivery]})
            return result

    def rows(self, audit=False, session=None):
        table = "audit" if audit else "visible"
        with closing(sqlite3.connect(self.path)) as db, db:
            rows = [{"at": t, **json.loads(data)} for t, data in db.execute(
                f"select at,data from {table} order by rowid")]
            return rows if session is None else [r for r in rows if r.get("session") == session]


def serve(host, port, dispatch, token=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def respond(self):
            try:
                if self.command == "POST":
                    if token and not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                        result = 401, {"error": "unauthorized"}
                    else:
                        size = int(self.headers.get("Content-Length", "0"))
                        if not 0 < size <= 32768:
                            raise ValueError("invalid body size")
                        result = dispatch(self.path, json.loads(self.rfile.read(size)))
                else:
                    result = dispatch(self.path, None)
            except (ValueError, TypeError, KeyError, AttributeError):
                result = 400, {"error": "invalid request"}
            code, data = result
            payload = data.encode() if isinstance(data, str) else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; version=0.0.4" if isinstance(data, str) else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        do_GET = respond
        do_POST = respond

    ThreadingHTTPServer((host, port), Handler).serve_forever()
