"""
webapi.py — mandarin-api's HTTP front door (stdlib http.server).

    GET  /health     open   {"ok", "bank_ok", "phrases"}  no user data
    GET  /whoami     open   {"email_known": bool}          never echoes emails
    GET  /bank       known  the bank + derived words/grammar/tags/leitner_days
    GET  /progress   known  the caller's own rows only
    POST /progress   known  {item_id, mode, correct}; everything else ignored

Default-deny: anything not in OPEN needs a known email. The email is ONLY ever
taken from the identity header, never from a body or query string.
See identity.py for what that header does and does not guarantee.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .identity import HEADER

log = logging.getLogger("mandarin.web")

OPEN = {"/health", "/whoami"}
MODES = {"word_en", "en_word", "builder", "cloze", "full", "listen", "review"}
ITEM_ID = re.compile(r"[A-Za-z0-9_.:-]+")
LENGTH = re.compile(r"[ \t]*([0-9]{1,10})[ \t]*")
MAX_BODY = 2048
MAX_BLANK_LINES = 100


class RateLimiter:
    """N writes per rolling minute, per email."""

    def __init__(self, per_min: int, clock=time.monotonic):
        self.per_min, self.clock = per_min, clock
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            q.append(now)
            return True


def _blank(line: bytes) -> bool:
    """Blank the way the stdlib parser sees it (0x1c-0x1f, 0x85 and 0xa0 count as whitespace)."""
    return not line.decode("iso-8859-1").split()


class Handler(BaseHTTPRequestHandler):
    bank = store = identity = limiter = None
    allow_pending = True
    timeout = 10   # a client that sends half a request gets a 408, not a hang

    def log_message(self, *_a):
        pass

    def version_string(self) -> str:
        return "mandarin"   # no Python version in the Server header

    # Bad requests: the stdlib drops some connections and answers others with an
    # HTML page. Here every one of them gets the same short JSON.

    def handle_one_request(self) -> None:
        self.raw_requestline = None
        super().handle_one_request()
        if self.raw_requestline is None:   # timed out before the first line was complete
            self._refuse_line(408)

    def parse_request(self) -> bool:
        try:
            return self._parse_request()
        except TimeoutError:
            return self._refuse_line(408)

    def _parse_request(self) -> bool:
        blanks, odd = 0, False
        while self.raw_requestline and _blank(self.raw_requestline):
            blanks += 1
            odd = odd or bool(self.raw_requestline.strip(b"\r\n"))
            if blanks > MAX_BLANK_LINES:
                return self._refuse_line(400)
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                return self._refuse_line(414)
        if not self.raw_requestline:
            if odd:
                return self._refuse_line(400)
            self.close_connection = True   # only line breaks, then the client left
            return False
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":   # its replies have no status line
            self.send_error(400)
            return False
        return True

    def _refuse_line(self, status: int) -> bool:
        self.requestline, self.command = "", None
        self.send_error(status)
        return False

    def send_error(self, code, message=None, explain=None) -> None:
        code = 405 if code == 501 else code
        self.close_connection = True
        self.request_version = "HTTP/1.1"   # always send a status line
        data = json.dumps({"ok": False, "error": "bad request"}).encode("utf-8")
        try:
            self.send_response(code)
            if code == 405:
                self.send_header("Allow", "GET, POST")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        except OSError:
            pass   # the client has gone

    def _path(self) -> str | None:
        """The request path, or None after sending 400 (e.g. for `http://[x`)."""
        try:
            return urlparse(self.path).path
        except ValueError:
            self.send_error(400)
            return None

    def _length(self) -> int | None:
        """The body length, 0 if none is given, None if the headers don't say it clearly."""
        if "Transfer-Encoding" in self.headers:   # never read here
            return None
        values = self.headers.get_all("Content-Length", ["0"])
        m = LENGTH.fullmatch(values[0])
        return int(m[1]) if m and len(values) == 1 else None

    def _send(self, status: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _email(self) -> str:
        return (self.headers.get(HEADER, "") or "").strip().lower()

    def _gate(self) -> str | None:
        """Email if known, else sends 403 and returns None."""
        email = self._email()
        if self.identity.known(email):
            return email
        log.warning("refused %s %s (known=False)", self.command, self.path)
        self._send(403, {"ok": False, "error": "not allowed"})
        return None

    def do_GET(self):
        path = self._path()
        if path is None:
            return
        if path == "/health":
            n = self.bank.phrase_count(self.allow_pending)
            return self._send(200, {"ok": True, "bank_ok": self.bank.doc is not None
                                    and self.bank.error is None, "phrases": n})
        if path == "/whoami":
            return self._send(200, {"email_known": self.identity.known(self._email())})
        email = self._gate()
        if email is None:
            return
        if path == "/bank":
            view, err = self.bank.view(self.allow_pending)
            if view is None:
                return self._send(503, {"ok": False, "bank_error": err or "no bank loaded"})
            return self._send(200, {**view, "bank_error": err})
        if path == "/progress":
            return self._send(200, self.store.list(email))
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self._path()
        if path is None:
            return
        n = self._length()
        if n is None or n > 65536:   # unclear or far too big: refuse at once, read nothing
            return self.send_error(400)
        # Always consume the body before replying, or the client sees a reset
        # instead of our 403/400/429.
        try:
            raw = self.rfile.read(n)
        except TimeoutError:
            return self.send_error(408)
        if len(raw) < n:   # the client left part way: never store half a request
            return self.send_error(400)
        email = self._gate()
        if email is None:
            return
        if path != "/progress":
            return self._send(404, {"ok": False, "error": "not found"})
        if not self.limiter.allow(email):
            return self._send(429, {"ok": False, "error": "too many writes, slow down"})
        if n == 0 or n > MAX_BODY:
            return self._send(400, {"ok": False, "error": "body missing or too large"})
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):   # RecursionError: nested too deep
            return self._send(400, {"ok": False, "error": "body is not valid JSON"})
        if not isinstance(body, dict):
            return self._send(400, {"ok": False, "error": "body must be an object"})
        item_id, mode, correct = body.get("item_id"), body.get("mode"), body.get("correct")
        if not (isinstance(item_id, str) and len(item_id) <= 64 and ITEM_ID.fullmatch(item_id)):
            return self._send(400, {"ok": False, "error": "bad item_id"})
        if not isinstance(mode, str) or mode not in MODES:
            return self._send(400, {"ok": False, "error": "bad mode"})
        if not isinstance(correct, bool):
            return self._send(400, {"ok": False, "error": "correct must be true or false"})
        view, _ = self.bank.view(self.allow_pending)
        days = view["leitner_days"] if view else [1, 2, 4, 8, 16]
        self._send(200, {"ok": True, **self.store.record(email, item_id, mode, correct, days)})


def make_server(bank, store, identity, limiter, allow_pending=True,
                host="0.0.0.0", port=8080) -> ThreadingHTTPServer:
    h = type("BoundHandler", (Handler,), {
        "bank": bank, "store": store, "identity": identity,
        "limiter": limiter, "allow_pending": allow_pending})
    return ThreadingHTTPServer((host, port), h)
