"""Loopback webhook receiver whose guarantees are switches.

A real HTTP server on 127.0.0.1, with no network beyond loopback. It keeps every
delivery it applied, in order, so a test counts consequences instead of requests. Each
property a real receiver may or may not have is a flag the test sets:

    dedups          a repeated Idempotency-Key applies nothing and returns the first id
    lookup          GET {base}/<key> answers 200 or 404 {"found": false}; off, the route
                    does not exist and answers a bare 404 like any unknown path
    lookup_lags     lookup answers not found for a delivery that did land
    enforce_fence   a fence older than one accepted for the key is refused with 409

Faults are scripted per POST, first in first out:

    Fault("hold")       apply, then hold the answer until release is set; `applied` is set
                        the moment the delivery is durable on this side
    Fault("drop")       apply, then close the socket without an answer
    Fault("status", n)  answer n without applying (503, 429, 400, 307)

`lookup_faults` is the same script for GET, consumed before the lookup route.

`down` answers 503 to every request, lookups included, until it is cleared.

The server lives in the test process and the sender may be a subprocess, so a SIGKILL of
the sender leaves this ledger intact, as a real receiver's would be.
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_PATH = "/hooks"


@dataclass
class Fault:
    kind: str                       # hold | drop | status
    status: int = 503
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Delivery:
    id: str
    key: str
    fence: int
    body: dict


class WebhookFixture:
    def __init__(self, dedups: bool = True, lookup: bool = True, lookup_lags: bool = False,
                 enforce_fence: bool = True) -> None:
        self.dedups = dedups
        self.lookup = lookup
        self.lookup_lags = lookup_lags
        self.enforce_fence = enforce_fence
        self.down = False
        self.deliveries: list[Delivery] = []
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.faults: list[Fault] = []
        self.lookup_faults: list[Fault] = []   # scripted GET answers, consumed first in first out
        self.fences: dict[str, int] = {}
        self.applied = threading.Event()        # a held POST has applied its delivery
        self.release = threading.Event()        # ends every hold
        self._lock = threading.Lock()
        fx = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a) -> None:
                pass

            def _json(self, status: int, obj: dict, headers: dict | None = None) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _note(self) -> None:
                with fx._lock:
                    fx.requests.append((self.command, self.path, dict(self.headers)))

            def _down(self) -> bool:
                if fx.down:
                    self._json(503, {"error": "down"}, {"Retry-After": "0"})
                return fx.down

            def do_GET(self) -> None:
                self._note()
                if self._down():
                    return
                with fx._lock:
                    fault = fx.lookup_faults.pop(0) if fx.lookup_faults else None
                if fault is not None and fault.kind == "status":
                    self._json(fault.status, {"error": "scripted"}, fault.headers)
                    return
                key = urllib.parse.unquote(self.path[len(BASE_PATH) + 1:])
                if not fx.lookup or not self.path.startswith(BASE_PATH + "/"):
                    self.send_error(404)                       # no such route: bare 404
                    return
                with fx._lock:
                    hit = next((d for d in fx.deliveries if d.key == key), None)
                if hit is None or fx.lookup_lags:
                    self._json(404, {"found": False})
                else:
                    self._json(200, {"id": hit.id})

            def do_POST(self) -> None:
                self._note()
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self._down():
                    return
                with fx._lock:
                    fault = fx.faults.pop(0) if fx.faults else None
                if fault is not None and fault.kind == "status":
                    self._json(fault.status, {"error": "scripted"}, fault.headers)
                    return
                key = self.headers.get("Idempotency-Key", "")
                fence = int(self.headers.get("X-GameShark-Fence", "0"))
                with fx._lock:
                    if fx.enforce_fence and fence < fx.fences.get(key, 0):
                        stale = True
                    else:
                        stale = False
                        fx.fences[key] = max(fence, fx.fences.get(key, 0))
                        prior = next((d for d in fx.deliveries if d.key == key), None)
                        if prior is not None and fx.dedups:
                            answer = {"id": prior.id, "replayed": True}
                        else:
                            d = Delivery(f"dlv-{len(fx.deliveries) + 1}", key, fence,
                                         json.loads(raw or b"{}"))
                            fx.deliveries.append(d)
                            answer = {"id": d.id, "replayed": False}
                if stale:
                    self._json(409, {"error": "stale_fence"})
                    return
                if fault is not None and fault.kind == "hold":
                    fx.applied.set()
                    fx.release.wait(30)
                if fault is not None and fault.kind == "drop":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)   # no answer ever leaves
                    return
                try:
                    self._json(201, answer)
                except OSError:
                    pass                                       # the sender is gone

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_port
        self.url = f"http://127.0.0.1:{self.port}{BASE_PATH}"
        threading.Thread(target=self.httpd.serve_forever, args=(0.02,), daemon=True).start()

    # ------------------------------------------------------------------ reads
    def count(self, key: str) -> int:
        with self._lock:
            return sum(d.key == key for d in self.deliveries)

    def posts(self) -> int:
        with self._lock:
            return sum(m == "POST" for m, _, _ in self.requests)

    def gets(self) -> int:
        with self._lock:
            return sum(m == "GET" for m, _, _ in self.requests)

    def stop(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
