"""Loopback-only ingestion server for the Chrome extension.

Bound strictly to 127.0.0.1:18923 (never 0.0.0.0), so Windows Firewall never
prompts and nothing outside this PC can reach it. Defences against web pages
abusing the endpoint from inside the browser:

* only ``chrome-extension://`` origins (or no Origin) are accepted;
* the ``X-FlowMiner`` header is required, which forces a CORS pre-flight that
  is only answered for extension origins;
* the Host header must be the loopback address (blocks DNS rebinding);
* bodies are capped at 256 KB and must be JSON.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

import appconfig

log = logging.getLogger("flowminer.http")

MAX_BODY = 256 * 1024
ALLOWED_TYPES = {
    "CHROME_TAB_ACTIVATED", "CHROME_NAVIGATE", "CHROME_CLICK", "CHROME_COPY", "CHROME_FORM_SUBMIT",
}
FIELDS = ("url", "window_title", "element_name", "control_type", "text", "input_type", "is_password")


def chrome_payload_to_event(p: dict) -> dict:
    et = str(p.get("event_type") or p.get("type") or "").upper()
    if et not in ALLOWED_TYPES:
        raise ValueError(f"unsupported event_type {et!r}")
    ev = {k: p.get(k) for k in FIELDS if p.get(k) is not None}
    if "title" in p and "window_title" not in ev:
        ev["window_title"] = p.get("title")
    ts = p.get("timestamp")
    try:
        ts = float(ts) / (1000 if ts and float(ts) > 1e11 else 1)  # accept ms from JS
    except (TypeError, ValueError):
        ts = time.time()
    if abs(ts - time.time()) > 3600:
        ts = time.time()
    detail = {k: p[k] for k in ("tab_id", "role", "tag", "form_fields", "transition") if k in p}
    ev.update({
        "timestamp": ts,
        "source": "chrome",
        "event_type": et,
        "app_name": "chrome.exe",
        "detail": detail or None,
    })
    for k in ("url", "window_title", "element_name", "text"):
        if isinstance(ev.get(k), str):
            ev[k] = ev[k][:20_000]
    return ev


class _Handler(BaseHTTPRequestHandler):
    server_version = "FlowMiner/1.0"
    sys_version = ""

    # quiet default stderr logging (no console in --noconsole builds)
    def log_message(self, fmt, *args):  # noqa: N802
        log.debug("http %s", fmt % args)

    @property
    def app(self) -> "IngestServer":
        return self.server.app  # type: ignore[attr-defined]

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or origin.startswith("chrome-extension://")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in {f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}"}

    def _send(self, code: int, body: dict | None = None) -> None:
        data = json.dumps(body or {}).encode()
        self.send_response(code)
        origin = self.headers.get("Origin")
        if origin and origin.startswith("chrome-extension://"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-FlowMiner")
            self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):  # noqa: N802
        if not (self._host_ok() and self._origin_ok()):
            return self._send(403, {"error": "forbidden"})
        self._send(204)

    def do_GET(self):  # noqa: N802
        if not self._host_ok() or not self._origin_ok():
            return self._send(403, {"error": "forbidden"})
        if self.path.rstrip("/") in ("/health", ""):
            return self._send(200, {"ok": True, "app": appconfig.APP_NAME, "paused": self.app.is_paused()})
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if not self._host_ok() or not self._origin_ok():
            return self._send(403, {"error": "forbidden"})
        if self.path.rstrip("/") != "/event":
            return self._send(404, {"error": "not found"})
        if self.headers.get("X-FlowMiner") is None:
            return self._send(403, {"error": "missing X-FlowMiner header"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY:
            return self._send(413, {"error": "body too large or empty"})
        raw = self.rfile.read(length)
        if self.app.is_paused():
            return self._send(202, {"accepted": 0, "paused": True})
        try:
            payload = json.loads(raw.decode("utf-8"))
            items = payload if isinstance(payload, list) else payload.get("events", [payload])
            events = [chrome_payload_to_event(p) for p in items[:200] if isinstance(p, dict)]
        except (ValueError, AttributeError, UnicodeDecodeError) as e:
            return self._send(400, {"error": str(e)})
        for ev in events:
            self.app.sink(ev)
        self._send(200, {"accepted": len(events), "paused": False})


class IngestServer:
    """Runs the HTTP server on a daemon thread."""

    def __init__(self, sink: Callable[[dict], None], is_paused: Callable[[], bool],
                 host: str = appconfig.HTTP_HOST, port: int = appconfig.HTTP_PORT):
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("FlowMiner only binds to the loopback interface")
        self.sink = sink
        self.is_paused = is_paused
        self.host, self.port = host, port
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        self.httpd.daemon_threads = True
        self.httpd.app = self  # type: ignore[attr-defined]
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="fm-http", daemon=True)
        self.thread.start()
        log.info("Chrome ingestion listening on http://%s:%s/event", self.host, self.port)

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
