"""Only the UC02 isolated target can serve these allowlisted fault modes."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import urlopen


DIRECT = 8080
EDGE = 8081
MODES = {"healthy", "once503", "app503", "bad_json", "proxy502"}
state = {"mode": "healthy", "generation": 0}
lock = Lock()
marker = {"application": "devops-release-tracker", "environment": "lab", "version": "uc02-fixture-v1",
          "commit": "a" * 40}
token = Path("/run/uc02/control").read_text().strip()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def send(self, status, value):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def do_POST(self):
        if self.server.server_port != EDGE or self.path != "/control":
            self.send(404, {})
            return
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
            self.send(401, {})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size < 400:
                raise ValueError
            mode = json.loads(self.rfile.read(size))["mode"]
            if mode not in MODES:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            self.send(400, {})
            return
        with lock:
            state.update(mode=mode, generation=state["generation"] + 1)
            self.send(200, state.copy())

    def do_GET(self):
        edge = self.server.server_port == EDGE
        if self.path == "/state" and edge:
            with lock:
                self.send(200, state.copy())
            return
        if self.path not in ("/health", "/api/info"):
            self.send(404, {})
            return
        with lock:
            mode = state["mode"]
            if mode == "once503" and edge and self.path == "/api/info":
                state["mode"] = "healthy"
        if edge:
            if mode == "proxy502":
                self.send(502, {"error": "isolated_fixture_edge"})
            elif mode == "once503" and self.path == "/api/info":
                self.send(503, {"error": "single_probe_epoch"})
            else:
                try:
                    response = urlopen(f"http://127.0.0.1:{DIRECT}{self.path}", timeout=1)
                except HTTPError as error:
                    response = error
                with response:
                    self.send(response.status, response.read())
        elif self.path == "/health":
            self.send(200, {"status": "healthy"})
        elif mode == "app503":
            self.send(503, {"error": "fixture_app_failure"})
        elif mode == "bad_json":
            self.send(200, {"service": "unrelated", "version": 0})
        else:
            self.send(200, marker)


Thread(target=ThreadingHTTPServer(("0.0.0.0", DIRECT), Handler).serve_forever, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", EDGE), Handler).serve_forever()
