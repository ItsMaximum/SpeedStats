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

WINDOW_MARGIN = 5.0  # seconds added after a v2 window's end before using the proxy again
UNKNOWN_WINDOW_BACKOFF = 60.0  # a 429 before the window start is known (should not happen)
LIST = "list"
V1 = "v1"


@dataclass
class Budget:
    """`requests` per window of `seconds`; the window starts at the first request after the previous one ended."""

    requests: int
    seconds: float
    margin: float = 1.0
    start: float | None = None
    used: int = 0
    blocked_until: float = 0.0  # set by a rate-limit answer

    def end(self) -> float | None:
        return None if self.start is None else self.start + self.seconds + self.margin

    def refresh(self, now: float) -> None:
        end = self.end()
        if end is not None and now >= end:
            self.start, self.used = None, 0

    @property
    def spent(self) -> bool:
        return self.used >= self.requests


@dataclass
class ProxyState:
    app: str  # Heroku app name, or "" for direct
    limit: int  # concurrent requests
    v2: Budget = field(default_factory=lambda: Budget(500, 1200.0, WINDOW_MARGIN))  # every v2 request
    v2_lists: Budget = field(default_factory=lambda: Budget(9, 60.0))  # GetSeriesList/GetGameList, also count on v2
    v1: Budget = field(default_factory=lambda: Budget(900, 300.0))
    label: str = "direct"  # what logs call this proxy; never the app name
    inflight: int = 0
    available_at: float = 0.0  # penalties (transient errors) and v2 429s park the whole proxy
    requests: int = 0
    rate_limited: int = 0
    failures: int = 0
    windows: int = 0  # v2 windows started

    @property
    def base_url(self) -> str:
        return f"https://{self.app}.herokuapp.com/" if self.app else ""

    def budgets(self, kind: str) -> list[Budget]:
        """The budgets a request of this kind draws on; the last one decides which proxy is least used."""
        return [self.v1] if kind == V1 else [self.v2, self.v2_lists] if kind == LIST else [self.v2]

    def ready(self, now: float, kind: str = "") -> bool:
        if self.inflight >= self.limit or self.available_at > now:
            return False
        for budget in self.budgets(kind):
            budget.refresh(now)
            if budget.spent or budget.blocked_until > now:
                return False
        return True

    def next_ready_at(self, now: float, kind: str = "") -> float:
        """When this proxy could next accept a request, ignoring concurrency."""
        candidates = [self.available_at]
        for budget in self.budgets(kind):
            budget.refresh(now)
            candidates.append(budget.blocked_until)
            if budget.spent and (end := budget.end()) is not None:
                candidates.append(end)
        return max(candidates)

    def take(self, now: float, kind: str = "") -> None:
        for budget in self.budgets(kind):
            if budget.start is None:
                budget.start = now
                if budget is self.v2:
                    self.windows += 1
            budget.used += 1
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
        def state(app: str, limit: int, label: str) -> ProxyState:
            return ProxyState(
                app,
                limit,
                v2=Budget(window_requests, window_seconds, WINDOW_MARGIN),
                v2_lists=Budget(list_requests, list_seconds),
                v1=Budget(v1_requests, v1_seconds),
                label=label,
            )

        if not apps:
            return cls([state("", direct_limit, "direct")])
        return cls([state(app, per_proxy, f"proxy-{i}") for i, app in enumerate(apps, start=1)])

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
        return sum(p.v2.requests for p in self.proxies)

    async def acquire(self, kind: str = "") -> ProxyState:
        """A proxy with budget left in its window (and its list budget, for list requests), least loaded first;
        waits until one has."""
        async with self._cond:
            while True:
                now = time.monotonic()
                ready = [p for p in self.proxies if p.ready(now, kind)]
                if ready:
                    chosen = min(ready, key=lambda p: (p.inflight, p.budgets(kind)[-1].used))
                    chosen.take(now, kind)
                    return chosen
                waits = [t - now for p in self.proxies if (t := p.next_ready_at(now, kind)) > now]
                timeout = max(0.05, min(waits)) if waits else None
                try:
                    await asyncio.wait_for(self._cond.wait(), timeout)
                except TimeoutError:
                    pass

    async def release(self, proxy: ProxyState) -> None:
        async with self._cond:
            proxy.inflight -= 1
            self._cond.notify_all()

    async def rate_limited(self, proxy: ProxyState, retry_after: float | None = None, kind: str = "") -> None:
        """The server says the budget is gone: park the proxy until its window ends (rejections cost nothing).
        A list 429 or v1 420 only pauses that kind of request on the proxy."""
        now = time.monotonic()
        proxy.rate_limited += 1
        if kind in (LIST, V1):
            budget = proxy.budgets(kind)[-1]
            if budget.blocked_until <= now:
                budget.blocked_until = now + (retry_after or budget.seconds) + 1.0
                log.info("%s %s requests paused for %.0fs", proxy.label, kind, budget.blocked_until - now)
            return
        proxy.v2.used = max(proxy.v2.used, proxy.v2.requests)
        if proxy.available_at > now:
            return  # already parked; a burst of 429s from requests in flight is one event
        end = proxy.v2.end()
        delay = retry_after if retry_after else (end - now if end is not None else UNKNOWN_WINDOW_BACKOFF)
        proxy.available_at = now + max(delay, WINDOW_MARGIN)
        log.warning(
            "%s rate limited after %d requests this window; waiting %.0fs for the window to end",
            proxy.label,
            proxy.v2.used,
            proxy.available_at - now,
        )

    async def penalize(self, proxy: ProxyState, seconds: float) -> None:
        proxy.failures += 1
        proxy.available_at = max(proxy.available_at, time.monotonic() + seconds)

    def stats(self) -> str:
        return ", ".join(f"{p.label}:{p.requests}r/{p.windows}w/{p.rate_limited}rl/{p.failures}f" for p in self.proxies)
