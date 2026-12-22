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


def call(url, data=None, *, bearer=None, timeout=2.4):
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
        payload = response.read(32769)
        if len(payload) > 32768:
            raise ValueError("response_too_large")
        return response.status, payload


def secret(variable):
    return Path(os.environ[variable]).read_text().strip()


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class Ledger:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table if not exists audit (seq integer primary key, at real, data text)")
            db.execute("create table if not exists visible (key text primary key, at real, data text)")

    def event(self, at, payload, key=None):
        raw = json.dumps(payload, separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("insert into audit(at,data) values (?,?)", (at, raw))
            if key:
                db.execute("insert or ignore into visible values (?,?,?)", (key, at, raw))

    def rows(self, audit=False):
        table = "audit" if audit else "visible"
        with closing(sqlite3.connect(self.path)) as db, db:
            return [{"at": t, **json.loads(data)} for t, data in db.execute(
                f"select at,data from {table} order by rowid")]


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
