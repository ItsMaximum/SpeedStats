"""Pool of cors-anywhere proxies (https://<app>.herokuapp.com/<url>), each with its own speedrun.com budget.

speedrun.com's v2 API allows **500 requests per 20-minute
window per IP**, shared by every endpoint. The window starts at the first accepted request after the previous
window expired (not on clock boundaries); 429s do not consume budget and do not extend the window; it is a
count, not a rate, so concurrency does not matter. The pool therefore gives each proxy a window budget and,
once it is spent, parks the proxy until its window ends. A 429 (e.g. a proxy sharing an IP with something
else) is handled the same way: wait for the window to end, not an exponential backoff.

The list endpoints (GetSeriesList, GetGameList) have a second, much smaller limit of their own: about 10
requests per minute per IP, shared by both (measured 2026-10-04; Cloudflare error 1015 with Retry-After).
Each proxy has a separate list budget for those, and a list 429 only pauses list requests on that proxy.

The v1 API (`/api/v1/runs`) has a limit of its own, separate from v2's: about 1,000 requests per 4-5 minute window
per IP, answered with HTTP 420 (measured 2026-12-09; a repeat block lasts about 5 minutes). Each proxy gets a v1
budget of 900 per 300 s that v2 requests do not touch, and a 420 pauses only that proxy's v1 requests.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger("speedstats.proxies")

WINDOW_MARGIN = 5.0  # seconds added after a window's end before using the proxy again
UNKNOWN_WINDOW_BACKOFF = 60.0  # a 429 before the window start is known (should not happen)
LIST = "list"
V1 = "v1"


@dataclass
class ProxyState:
    app: str  # Heroku app name, or "" for direct
    limit: int  # concurrent requests
    window_requests: int = 500
    window_seconds: float = 1200.0
    label: str = "direct"  # what logs call this proxy; never the app name
    list_requests: int = 9
    list_seconds: float = 60.0
    list_start: float | None = None
    list_used: int = 0
    list_blocked_until: float = 0.0
    v1_requests: int = 900
    v1_seconds: float = 300.0
    v1_start: float | None = None
    v1_used: int = 0
    v1_blocked_until: float = 0.0
    inflight: int = 0
    window_start: float | None = None  # monotonic time of the first request of the current window
    window_used: int = 0
    available_at: float = 0.0  # penalties (transient errors) and exhausted windows
    requests: int = 0
    rate_limited: int = 0
    failures: int = 0
    windows: int = 0

    @property
    def base_url(self) -> str:
        return f"https://{self.app}.herokuapp.com/" if self.app else ""

    def window_end(self) -> float | None:
        return None if self.window_start is None else self.window_start + self.window_seconds + WINDOW_MARGIN

    def used(self, kind: str) -> int:
        """Requests spent in the current window of the budget a request of this kind draws on."""
        return self.v1_used if kind == V1 else self.list_used if kind == LIST else self.window_used

    def list_end(self) -> float | None:
        return None if self.list_start is None else self.list_start + self.list_seconds + 1.0

    def v1_end(self) -> float | None:
        return None if self.v1_start is None else self.v1_start + self.v1_seconds + 1.0

    def refresh(self, now: float) -> None:
        """Start a new window once the current one has expired."""
        end = self.window_end()
        if end is not None and now >= end:
            self.window_start = None
            self.window_used = 0
        end = self.list_end()
        if end is not None and now >= end:
            self.list_start = None
            self.list_used = 0
        end = self.v1_end()
        if end is not None and now >= end:
            self.v1_start = None
            self.v1_used = 0

    def ready(self, now: float, kind: str = "") -> bool:
        self.refresh(now)
        if self.inflight >= self.limit or self.available_at > now:
            return False
        if kind == V1:
            return self.v1_used < self.v1_requests and self.v1_blocked_until <= now
        if kind == LIST and (self.list_used >= self.list_requests or self.list_blocked_until > now):
            return False
        return self.window_used < self.window_requests

    def next_ready_at(self, now: float, kind: str = "") -> float | None:
        """When this proxy could next accept a request, ignoring concurrency."""
        self.refresh(now)
        candidates = [self.available_at]
        if kind == V1:
            candidates.append(self.v1_blocked_until)
            if self.v1_used >= self.v1_requests and (end := self.v1_end()) is not None:
                candidates.append(end)
            return max(candidates)
        if self.window_used >= self.window_requests and (end := self.window_end()) is not None:
            candidates.append(end)
        if kind == LIST:
            candidates.append(self.list_blocked_until)
            if self.list_used >= self.list_requests and (end := self.list_end()) is not None:
                candidates.append(end)
        return max(candidates)

    def take(self, now: float, kind: str = "") -> None:
        if kind == V1:
            if self.v1_start is None:
                self.v1_start = now
            self.v1_used += 1
            self.inflight += 1
            self.requests += 1
            return
        if self.window_start is None:
            self.window_start = now
            self.windows += 1
        self.window_used += 1
        if kind == LIST:
            if self.list_start is None:
                self.list_start = now
            self.list_used += 1
        self.inflight += 1
        self.requests += 1


@dataclass
class ProxyPool:
    proxies: list[ProxyState]
    _cond: asyncio.Condition = field(default_factory=asyncio.Condition)

    @classmethod
    def build(
        cls,
        apps: list[str],
        per_proxy: int,
        window_requests: int = 500,
        window_seconds: float = 1200.0,
        direct_limit: int = 4,
        list_requests: int = 9,
        list_seconds: float = 60.0,
        v1_requests: int = 900,
        v1_seconds: float = 300.0,
    ) -> ProxyPool:
        budgets = {
            "window_requests": window_requests,
            "window_seconds": window_seconds,
            "list_requests": list_requests,
            "list_seconds": list_seconds,
            "v1_requests": v1_requests,
            "v1_seconds": v1_seconds,
        }
        if not apps:
            return cls([ProxyState("", direct_limit, label="direct", **budgets)])
        return cls([ProxyState(app, per_proxy, label=f"proxy-{i}", **budgets) for i, app in enumerate(apps, start=1)])

    def redact(self, text: str) -> str:
        """Replace proxy hostnames in `text` (e.g. from an httpx error) with their labels."""
        for p in self.proxies:
            if p.app:
                text = text.replace(f"{p.app}.herokuapp.com", p.label).replace(p.app, p.label)
        return text

    @property
    def capacity(self) -> int:
        return sum(p.limit for p in self.proxies)

    @property
    def budget_per_window(self) -> int:
        return sum(p.window_requests for p in self.proxies)

    async def acquire(self, kind: str = "") -> ProxyState:
        """A proxy with budget left in its window (and its list budget, for list requests), least loaded first;
        waits until one has."""
        async with self._cond:
            while True:
                now = time.monotonic()
                ready = [p for p in self.proxies if p.ready(now, kind)]
                if ready:
                    chosen = min(ready, key=lambda p: (p.inflight, p.used(kind)))
                    chosen.take(now, kind)
                    return chosen
                waits = [t - now for p in self.proxies if (t := p.next_ready_at(now, kind)) is not None and t > now]
                timeout = max(0.05, min(waits)) if waits else None
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout)
                except TimeoutError:
                    pass

    async def release(self, proxy: ProxyState) -> None:
        async with self._cond:
            proxy.inflight -= 1
            self._cond.notify_all()

    async def success(self, proxy: ProxyState) -> None:
        pass

    async def rate_limited(self, proxy: ProxyState, retry_after: float | None = None, kind: str = "") -> None:
        """The server says the budget is gone: park the proxy until its window ends (rejections cost nothing).
        A list 429 only pauses that proxy's list requests."""
        now = time.monotonic()
        if kind == V1:
            proxy.rate_limited += 1
            if proxy.v1_blocked_until <= now:
                proxy.v1_blocked_until = now + (retry_after or proxy.v1_seconds) + 1.0
                log.info("%s v1 requests paused for %.0fs", proxy.label, proxy.v1_blocked_until - now)
            return
        if kind == LIST:
            proxy.rate_limited += 1
            if proxy.list_blocked_until <= now:
                proxy.list_blocked_until = now + (retry_after or proxy.list_seconds) + 1.0
                log.info("%s list requests paused for %.0fs", proxy.label, proxy.list_blocked_until - now)
            return
        proxy.rate_limited += 1
        proxy.window_used = max(proxy.window_used, proxy.window_requests)
        if proxy.available_at > now:
            return  # already parked; a burst of 429s from requests in flight is one event
        end = proxy.window_end()
        delay = retry_after if retry_after else (end - now if end is not None else UNKNOWN_WINDOW_BACKOFF)
        proxy.available_at = now + max(delay, WINDOW_MARGIN)
        log.warning(
            "%s rate limited after %d requests this window; waiting %.0fs for the window to end",
            proxy.label,
            proxy.window_used,
            proxy.available_at - now,
        )

    async def penalize(self, proxy: ProxyState, seconds: float) -> None:
        proxy.failures += 1
        proxy.available_at = max(proxy.available_at, time.monotonic() + seconds)

    def stats(self) -> str:
        return ", ".join(f"{p.label}:{p.requests}r/{p.windows}w/{p.rate_limited}rl/{p.failures}f" for p in self.proxies)
