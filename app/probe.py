"""Real HTTP probes against the configured origin server.

The relocate flow uses these to prove the old path is gone (404) and the
new path is live (200) before touching the cache.  Probing never writes to
Redis; its only side effect is the outbound HTTP request itself, and every
request actually sent is recorded on a :class:`Probe` for the result page.
"""

from __future__ import annotations

import http.client
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

PROBE_USER_AGENT = "tile-panel-relocate/1.0 (origin verification)"

# Responses are only status checks; drain a small prefix so the connection
# closes cleanly without downloading a whole tile.
_MAX_BODY_BYTES = 4096


@dataclass
class Probe:
    """One planned HTTP probe; filled in once actually sent."""

    url: str
    expect_status: int
    sent: bool = False
    status: int | None = None
    elapsed_ms: int | None = None
    error: str | None = None
    note: str = ""

    @property
    def matched(self) -> bool:
        return self.sent and self.error is None and self.status == self.expect_status


def run_probe(probe: Probe, timeout: float) -> Probe:
    """Send one GET and record the outcome on ``probe``.

    A 4xx/5xx reply is still a valid answer from the origin (404 is exactly
    what we want for the old path), so HTTPError is captured, not raised.
    """
    probe.sent = True
    started = time.monotonic()
    request = urllib.request.Request(
        probe.url, headers={"User-Agent": PROBE_USER_AGENT}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            probe.status = response.status
            response.read(_MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        probe.status = exc.code
        try:
            exc.read(_MAX_BODY_BYTES)
        except OSError:
            pass
    except (
        urllib.error.URLError,
        TimeoutError,
        socket.timeout,
        http.client.HTTPException,
        OSError,
    ) as exc:
        probe.error = f"{exc.__class__.__name__}: {exc}"
    probe.elapsed_ms = int((time.monotonic() - started) * 1000)
    return probe
