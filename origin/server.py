"""Local sample origin for the tile-cache panel.

Simulates a source site after a re-versioning: paths under a "live" prefix
answer 200, everything else answers 404 (retired files).  The response
delay is adjustable so slow-origin / probe-timeout scenarios can be
rehearsed:

* ``ORIGIN_RESPONSE_DELAY_MS``  default delay for every request (0)
* ``?delay_ms=N``               per-request override, capped at 30 s
* ``ORIGIN_LIVE_PREFIXES``      comma-separated 200-prefixes
                                (default ``/tiles/v3/,/tiles/v4/``)
* ``ORIGIN_PORT``               listen port (default 8000)

``GET /healthz`` always answers 200 immediately (compose healthcheck).
"""

from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PORT = int(os.environ.get("ORIGIN_PORT", "8000"))
RESPONSE_DELAY_MS = int(os.environ.get("ORIGIN_RESPONSE_DELAY_MS", "30"))
LIVE_PREFIXES = tuple(
    prefix.strip()
    for prefix in os.environ.get(
        "ORIGIN_LIVE_PREFIXES", "/tiles/v3/,/tiles/v4/"
    ).split(",")
    if prefix.strip()
)
MAX_DELAY_MS = 30_000


class OriginHandler(BaseHTTPRequestHandler):
    server_version = "SampleOrigin/1.0"

    def _delay_ms(self, query: str) -> int:
        for part in query.split("&"):
            if part.startswith("delay_ms="):
                try:
                    return max(0, min(int(part.split("=", 1)[1]), MAX_DELAY_MS))
                except ValueError:
                    return RESPONSE_DELAY_MS
        return RESPONSE_DELAY_MS

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook
        split = urlsplit(self.path)
        if split.path == "/healthz":
            self._reply(200, {"ok": True}, 0)
            return
        delay_ms = self._delay_ms(split.query)
        if delay_ms:
            time.sleep(delay_ms / 1000)
        if LIVE_PREFIXES and split.path.startswith(LIVE_PREFIXES):
            self._reply(200, {"path": split.path, "status": "live"}, delay_ms)
        else:
            self._reply(404, {"path": split.path, "status": "gone"}, delay_ms)

    def _reply(self, status: int, payload: dict, delay_ms: int) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.log_message("served %s -> %s in %dms", self.path, status, delay_ms)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[origin] {self.address_string()} {fmt % args}", flush=True)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), OriginHandler)
    print(
        f"[origin] listening on :{PORT}, live prefixes={LIVE_PREFIXES}, "
        f"default delay={RESPONSE_DELAY_MS}ms",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
