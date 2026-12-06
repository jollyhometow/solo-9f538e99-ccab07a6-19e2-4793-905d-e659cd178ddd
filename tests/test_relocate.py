"""Relocate flow: real HTTP probes + Redis compare-and-swap.

Runs against a disposable real Redis (see conftest.py) and a real local
HTTP origin on 127.0.0.1 with controllable status/delay, so the probe
deadline and the CAS void rules are exercised end to end.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from app import create_app
from app.prewarm import run_prewarm
from app.relocate import relocate_tile
from app.store import TileStore

OLD = "/tiles/v2/10/1/1.png"
NEW = "/tiles/v4/10/1/1.webp"


class _OriginState:
    """Mutable behaviour for the fake origin, shared with its handler."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, float]] = {}
        self.default = (404, 0.0)
        self.hooks: dict[str, object] = {}
        self.requests: list[str] = []
        self.url = ""


def _make_handler(state: _OriginState):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib hook
            path = urlsplit(self.path).path
            state.requests.append(path)
            status, delay = state.routes.get(path, state.default)
            hook = state.hooks.get(path)
            if hook is not None:
                hook()
            if delay:
                time.sleep(delay)
            body = b"{}"
            try:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # client gave up waiting (deadline) — nothing to fix

        def log_message(self, *args) -> None:  # keep test output quiet
            pass

    return Handler


@pytest.fixture()
def origin():
    state = _OriginState()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield state
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=2)


@pytest.fixture()
def rapp(redis_server, rclient, snap_factory, origin):
    base = int(time.time())
    snapshot = snap_factory(
        base,
        [
            ("10/1/1", 7200, OLD),
            ("10/1/2", 3600, "/tiles/v2/10/1/2.png"),
        ],
    )
    return create_app(
        {
            "TESTING": True,
            "REDIS_URL": redis_server["url"],
            "ORIGIN_BASE_URL": origin.url,
            "RELOCATE_DEFAULT_DEADLINE_SECONDS": 5,
            "RELOCATE_MAX_DEADLINE_SECONDS": 30,
        },
        snapshot=snapshot,
        redis_client=rclient,
    )


@pytest.fixture()
def web(rapp):
    return rapp.test_client()


@pytest.fixture()
def store(rapp):
    return rapp.extensions["tile_store"]


def _relocate(store, origin, *, new_path=NEW, deadline=5, now=None):
    return relocate_tile(
        store,
        tile_id="10/1/1",
        new_path=new_path,
        deadline_seconds=deadline,
        origin_base_url=origin.url,
        now=now or int(time.time()),
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_relocate_success_keeps_expiry_and_blocks_old_path(
    rapp, web, rclient, origin, store
):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[NEW] = (200, 0.0)  # old path stays 404 by default

    resp = web.post(
        "/tiles/10/1/1/relocate",
        data={"new_path": NEW, "deadline_seconds": "5"},
    )
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "已换址" in page
    # The page lists the probes actually sent, in order, with results.
    assert origin.requests == [OLD, NEW]
    assert f"{origin.url}{OLD}" in page
    assert f"{origin.url}{NEW}" in page
    assert "HTTP 404" in page
    assert "HTTP 200" in page

    key = store.tile_key("10/1/1")
    assert rclient.get(key) == NEW
    assert 0 < rclient.ttl(key) <= 600  # Redis expiry moment kept
    meta = rclient.hgetall(store.meta_key("10/1/1"))
    assert meta["touched"] == "1"
    assert meta["last_action"] == "relocate"
    assert int(meta["expires_at"]) == now + 600  # expiry moment unchanged

    # A later prewarm must not bring the retired path back.
    run_prewarm(store, rapp.extensions["tile_snapshot"])
    assert rclient.get(key) == NEW
    rclient.delete(key)  # even after a miss/eviction
    run_prewarm(store, rapp.extensions["tile_snapshot"])
    assert rclient.exists(key) == 0


def test_index_offers_relocate_only_for_cached_tiles(rapp, web, rclient, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    page = web.get("/").get_data(as_text=True)
    assert page.count("换址（探测源站）") == 1  # only the cached row


# ---------------------------------------------------------------------------
# Verification failures: cache untouched, reason shown
# ---------------------------------------------------------------------------


def test_relocate_aborted_when_old_path_still_live(rapp, web, rclient, origin, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[OLD] = (200, 0.0)  # old file still served
    origin.routes[NEW] = (200, 0.0)

    page = web.post(
        "/tiles/10/1/1/relocate",
        data={"new_path": NEW, "deadline_seconds": "5"},
    ).get_data(as_text=True)
    assert "未换址" in page
    assert "HTTP 200（期望 404）" in page
    assert "本次操作未改动缓存" in page
    assert rclient.get(store.tile_key("10/1/1")) == OLD
    assert origin.requests == [OLD]  # new path never probed


def test_relocate_aborted_when_new_path_missing(rapp, web, rclient, origin, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    # old 404 (default), new also 404 (default)

    page = web.post(
        "/tiles/10/1/1/relocate",
        data={"new_path": NEW, "deadline_seconds": "5"},
    ).get_data(as_text=True)
    assert "未换址" in page
    assert "新址返回 HTTP 404（期望 200）" in page
    assert rclient.get(store.tile_key("10/1/1")) == OLD
    assert origin.requests == [OLD, NEW]


def test_relocate_probe_timeout_leaves_cache_untouched(
    rapp, web, rclient, origin, store
):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[OLD] = (404, 2.0)  # answers, but slower than the deadline
    origin.routes[NEW] = (200, 0.0)

    started = time.monotonic()
    page = web.post(
        "/tiles/10/1/1/relocate",
        data={"new_path": NEW, "deadline_seconds": "1"},
    ).get_data(as_text=True)
    elapsed = time.monotonic() - started

    assert "未换址" in page
    assert "时限" in page
    assert rclient.get(store.tile_key("10/1/1")) == OLD
    assert origin.requests == [OLD]  # budget spent: new path never probed
    assert elapsed < 5


def test_relocate_requires_cached_entry(rapp, web, rclient, origin, store):
    page = web.post(
        "/tiles/10/1/1/relocate",
        data={"new_path": NEW, "deadline_seconds": "5"},
    ).get_data(as_text=True)
    assert "未换址" in page
    assert "未缓存" in page
    assert origin.requests == []  # nothing probed


def test_relocate_rejects_off_origin_targets(rapp, web, rclient, origin, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    for bad in (
        "http://evil.example/x.png",
        "https://evil.example/x.png",
        "//evil.example/x.png",
        "tiles/v4/x.png",  # not an absolute path
    ):
        resp = web.post(
            "/tiles/10/1/1/relocate",
            data={"new_path": bad, "deadline_seconds": "5"},
        )
        assert resp.status_code == 302, bad  # flashed back to the panel
    for bad_deadline in ("0", "abc", "999"):
        resp = web.post(
            "/tiles/10/1/1/relocate",
            data={"new_path": NEW, "deadline_seconds": bad_deadline},
        )
        assert resp.status_code == 302, bad_deadline
    assert origin.requests == []
    assert rclient.get(store.tile_key("10/1/1")) == OLD


# ---------------------------------------------------------------------------
# Void rules: entry expires / invalidated / rewritten between read and swap
# ---------------------------------------------------------------------------


def test_relocate_aborts_when_entry_rewritten_during_probing(
    rapp, rclient, origin, store
):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[NEW] = (200, 0.0)
    # A concurrent actor rewrites the tile while we probe the new address.
    origin.hooks[NEW] = lambda: store.write_tile(
        "10/1/1", "/tiles/v9/10/1/1.avif", 900, now
    )

    result = _relocate(store, origin, now=now)
    assert not result.swapped
    assert "改写" in result.reason
    # The concurrent value wins; the relocation did not clobber it.
    assert rclient.get(store.tile_key("10/1/1")) == "/tiles/v9/10/1/1.avif"


def test_relocate_aborts_when_rewritten_back_to_same_value(
    rapp, rclient, origin, store
):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[NEW] = (200, 0.0)
    # Rewrite with the *same* path: value identical, generation differs.
    origin.hooks[NEW] = lambda: store.write_tile("10/1/1", OLD, 600, now)

    result = _relocate(store, origin, now=now)
    assert not result.swapped
    assert "改写" in result.reason
    assert rclient.get(store.tile_key("10/1/1")) == OLD


def test_relocate_aborts_when_invalidated_during_probing(rapp, rclient, origin, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    origin.routes[NEW] = (200, 0.0)
    origin.hooks[NEW] = lambda: store.invalidate_tile("10/1/1", now)

    result = _relocate(store, origin, now=now)
    assert not result.swapped
    assert "过期或被失效" in result.reason
    assert rclient.exists(store.tile_key("10/1/1")) == 0


# ---------------------------------------------------------------------------
# Store-level compare-and-swap semantics
# ---------------------------------------------------------------------------


def test_store_relocate_cas_success_preserves_redis_ttl(rclient, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    status, current = store.relocate_tile(
        "10/1/1", expected_path=OLD, new_path=NEW, expected_generation=1, now=now
    )
    assert (status, current) == ("swapped", None)
    key = store.tile_key("10/1/1")
    assert rclient.get(key) == NEW
    assert 0 < rclient.ttl(key) <= 600  # KEEPTTL
    meta = rclient.hgetall(store.meta_key("10/1/1"))
    assert meta["generation"] == "2"
    assert meta["touched"] == "1"
    assert meta["last_action"] == "relocate"


def test_store_relocate_cas_reports_gone_after_expiry(rclient, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    rclient.pexpire(store.tile_key("10/1/1"), 1)  # expire almost immediately
    time.sleep(0.02)
    status, _ = store.relocate_tile(
        "10/1/1", expected_path=OLD, new_path=NEW, expected_generation=1, now=now
    )
    assert status == "gone"
    assert rclient.exists(store.tile_key("10/1/1")) == 0


def test_store_relocate_cas_reports_value_mismatch(rclient, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    status, current = store.relocate_tile(
        "10/1/1",
        expected_path="/tiles/v2/other.png",
        new_path=NEW,
        expected_generation=1,
        now=now,
    )
    assert status == "changed"
    assert current == OLD
    assert rclient.get(store.tile_key("10/1/1")) == OLD


def test_store_relocate_cas_catches_same_value_rewrite(rclient, store):
    now = int(time.time())
    store.write_tile("10/1/1", OLD, 600, now)
    store.write_tile("10/1/1", OLD, 600, now)  # same value, generation now 2
    status, current = store.relocate_tile(
        "10/1/1", expected_path=OLD, new_path=NEW, expected_generation=1, now=now
    )
    assert status == "changed"
    assert current == OLD
    assert rclient.get(store.tile_key("10/1/1")) == OLD


def test_prewarm_restore_bumps_generation(rclient, store):
    """A prewarm restore must void a relocation that read the entry before."""
    from app.snapshot import SnapshotTile

    now = int(time.time())
    tile = SnapshotTile("10/9/9", "/tiles/v2/10/9/9.png", now + 3600)
    outcome = store.prewarm_tile(tile, now)
    assert outcome.status == "recovered"
    assert rclient.hget(store.meta_key("10/9/9"), "generation") == "1"
