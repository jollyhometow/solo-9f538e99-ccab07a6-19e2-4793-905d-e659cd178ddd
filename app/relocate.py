"""Origin-verified relocation of one cached tile.

Flow
----
1. Read the tile's current cache entry (value + generation).
2. Probe the origin over real HTTP: the old path must answer 404 and the
   new path must answer 200, both inside one operator-supplied total
   deadline.
3. Compare-and-swap in Redis.  The swap only lands when the entry is still
   exactly the one read in step 1 (same value, same generation).  Expiry,
   invalidation or any rewrite in between — even a rewrite back to the
   original value — voids the relocation.

Only step 3 may write to Redis, and only after every check passed: a failed
verification never changes the cache.  A successful swap keeps the Redis
expiry moment (KEEPTTL) and marks the tile touched, so a later prewarm can
never restore the retired path.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .probe import Probe, run_probe
from .store import TileStore

# Below this remaining budget a probe is not even started: a socket timeout
# of a few milliseconds would be noise, not a real verification.
_MIN_PROBE_BUDGET_SECONDS = 0.05


@dataclass
class RelocateResult:
    tile_id: str
    old_path: str
    new_path: str
    origin_base_url: str
    deadline_seconds: int
    checked_at: int
    swapped: bool
    reason: str
    probes: list[Probe] = field(default_factory=list)
    expires_at: int | None = None


def _fail(
    result_kwargs: dict, reason: str, probes: list[Probe]
) -> RelocateResult:
    return RelocateResult(swapped=False, reason=reason, probes=probes, **result_kwargs)


def relocate_tile(
    store: TileStore,
    *,
    tile_id: str,
    new_path: str,
    deadline_seconds: int,
    origin_base_url: str,
    now: int,
) -> RelocateResult:
    """Verify with the origin, then CAS the cache entry to ``new_path``."""
    state = store.inspect_tile(tile_id, now)
    base = origin_base_url.rstrip("/")
    result_kwargs = {
        "tile_id": tile_id,
        "old_path": state.path or "",
        "new_path": new_path,
        "origin_base_url": origin_base_url,
        "deadline_seconds": deadline_seconds,
        "checked_at": now,
        "expires_at": state.expires_at,
    }

    if not state.cached or not state.path:
        return _fail(
            result_kwargs,
            "该瓦片当前未缓存，没有可换址的条目；未发出任何探测，缓存未改动",
            [],
        )
    old_path = state.path
    if not old_path.startswith("/"):
        return _fail(
            result_kwargs,
            f"缓存值 {old_path!r} 不是源站路径（不以 / 开头），无法构造同源探测 URL；"
            "未发出任何探测，缓存未改动",
            [],
        )
    if new_path == old_path:
        return _fail(
            result_kwargs,
            "新路径与当前缓存路径相同，无需换址；未发出任何探测，缓存未改动",
            [],
        )

    old_probe = Probe(url=f"{base}{old_path}", expect_status=404)
    new_probe = Probe(url=f"{base}{new_path}", expect_status=200)
    probes = [old_probe, new_probe]
    deadline = time.monotonic() + deadline_seconds

    def _over_budget() -> bool:
        return time.monotonic() > deadline

    # -- probe 1: the old address must be gone ------------------------------
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_PROBE_BUDGET_SECONDS:
        old_probe.note = "未发出：核验总时限已耗尽"
    else:
        run_probe(old_probe, remaining)
        if _over_budget() and old_probe.matched:
            old_probe.note = "响应到达时已超出核验总时限，不计入确认"

    if not old_probe.matched:
        if not old_probe.sent:
            reason = "核验总时限已耗尽，旧址探测未发出"
        elif old_probe.error:
            reason = f"旧址探测未在时限内得到响应（{old_probe.error}）"
        elif old_probe.note:
            reason = f"旧址返回 404 但已超出核验总时限（耗时 {old_probe.elapsed_ms} ms）"
        else:
            reason = (
                f"旧址返回 HTTP {old_probe.status}（期望 404），"
                "源站尚未撤下旧文件或路径有误"
            )
        return _fail(result_kwargs, reason + "；缓存未改动", probes)

    # -- probe 2: the new address must be live ------------------------------
    remaining = deadline - time.monotonic()
    if remaining <= _MIN_PROBE_BUDGET_SECONDS:
        new_probe.note = "未发出：核验总时限已耗尽"
        return _fail(
            result_kwargs,
            "旧址已确认 404，但核验总时限已耗尽，新址探测未发出；缓存未改动",
            probes,
        )
    run_probe(new_probe, remaining)
    if _over_budget() and new_probe.matched:
        new_probe.note = "响应到达时已超出核验总时限，不计入确认"

    if not new_probe.matched:
        if new_probe.error:
            reason = f"新址探测未在时限内得到响应（{new_probe.error}）"
        elif new_probe.note:
            reason = f"新址返回 200 但已超出核验总时限（耗时 {new_probe.elapsed_ms} ms）"
        else:
            reason = (
                f"新址返回 HTTP {new_probe.status}（期望 200），新文件未就绪"
            )
        return _fail(result_kwargs, reason + "；缓存未改动", probes)

    # -- both confirmed in time: compare-and-swap ---------------------------
    status, current = store.relocate_tile(
        tile_id,
        expected_path=old_path,
        new_path=new_path,
        expected_generation=state.generation,
        now=now,
    )
    if status == "swapped":
        return RelocateResult(
            swapped=True,
            reason=(
                "旧址 404、新址 200 均在核验总时限内确认；已换址并沿用 Redis 原到期时刻，"
                "后续预热不会回写旧路径"
            ),
            probes=probes,
            **result_kwargs,
        )
    if status == "gone":
        return _fail(
            result_kwargs,
            "探测通过后、换址生效前，条目已过期或被失效，本次换址作废；缓存未改动",
            probes,
        )
    return _fail(
        result_kwargs,
        "探测通过后、换址生效前，条目被改写"
        + (f"（当前值: {current}）" if current else "")
        + "，本次换址作废；缓存未改动",
        probes,
    )
