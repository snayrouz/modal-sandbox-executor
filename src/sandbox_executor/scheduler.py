"""Per-tenant fair scheduling with backpressure.

Three limits:

- ``capacity``: executions running at once across all tenants (the account's
  sandbox budget).
- ``tenant_cap``: executions running at once for any one tenant.
- ``tenant_queue``: requests one tenant may have waiting. Past it, ``submit``
  raises ``QueueFull`` at once instead of queueing: that is the backpressure
  a caller sees as HTTP 429.

Dispatch is round-robin over tenants that have work waiting and are under
their cap, so a tenant's turn never depends on how much another tenant has
queued.

Guarantee (what the tests check): if ``tenant_cap <= capacity - 1``, one
tenant's burst can never occupy every slot, so a different tenant's request
is dispatched as soon as it arrives, provided no third tenant is also
saturating. With ``n`` tenants all saturating, a request waits for at most
``n - 1`` other dispatches ahead of it in the rotation.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


class QueueFull(RuntimeError):
    def __init__(self, tenant: str, limit: int) -> None:
        super().__init__(f"tenant {tenant!r} already has {limit} requests waiting")
        self.tenant, self.limit = tenant, limit


@dataclass
class _Job:
    tenant: str
    factory: Callable[[], Awaitable[Any]]
    future: asyncio.Future
    submitted: float = field(default_factory=time.perf_counter)
    dispatched: float | None = None


class FairScheduler:
    def __init__(self, capacity: int, tenant_cap: int, tenant_queue: int,
                 tenant_caps: dict[str, int] | None = None) -> None:
        if capacity < 1 or tenant_cap < 1 or tenant_queue < 0:
            raise ValueError("capacity and tenant_cap must be >= 1, tenant_queue >= 0")
        self.capacity, self.tenant_cap, self.tenant_queue = capacity, tenant_cap, tenant_queue
        self.tenant_caps = tenant_caps or {}
        self._queues: "OrderedDict[str, deque[_Job]]" = OrderedDict()
        self._running: dict[str, int] = {}
        self._total_running = 0
        self._last: str | None = None  # tenant served most recently
        self.rejected: dict[str, int] = {}
        self.dispatch_log: list[tuple[str, float]] = []  # (tenant, queue_wait_s)

    def cap_for(self, tenant: str) -> int:
        return self.tenant_caps.get(tenant, self.tenant_cap)

    def stats(self) -> dict[str, Any]:
        return {"running": dict(self._running), "queued": {t: len(q) for t, q in self._queues.items()},
                "rejected": dict(self.rejected)}

    async def submit(self, tenant: str, factory: Callable[[], Awaitable[Any]]) -> tuple[Any, float]:
        """Run ``factory()`` when the tenant's turn comes. Returns (result, queue_wait_s)."""
        q = self._queues.setdefault(tenant, deque())
        if len(q) >= self.tenant_queue and not self._can_start_now(tenant):
            self.rejected[tenant] = self.rejected.get(tenant, 0) + 1
            raise QueueFull(tenant, self.tenant_queue)
        job = _Job(tenant, factory, asyncio.get_running_loop().create_future())
        q.append(job)
        self._pump()
        return await job.future

    def _can_start_now(self, tenant: str) -> bool:
        return (self._total_running < self.capacity
                and self._running.get(tenant, 0) < self.cap_for(tenant)
                and not self._queues.get(tenant))

    def _pump(self) -> None:
        while self._total_running < self.capacity:
            job = self._next()
            if job is None:
                return
            job.dispatched = time.perf_counter()
            wait = job.dispatched - job.submitted
            self.dispatch_log.append((job.tenant, wait))
            self._running[job.tenant] = self._running.get(job.tenant, 0) + 1
            self._total_running += 1
            asyncio.get_running_loop().create_task(self._execute(job, wait))

    def _next(self) -> _Job | None:
        """Round-robin: scan tenants starting just after the one served last,
        so a newly arrived tenant is never placed behind the one just served."""
        order = list(self._queues)
        if self._last in self._queues:
            i = order.index(self._last) + 1
            order = order[i:] + order[:i]
        for tenant in order:
            q = self._queues[tenant]
            if q and self._running.get(tenant, 0) < self.cap_for(tenant):
                self._last = tenant
                return q.popleft()
        return None

    async def _execute(self, job: _Job, wait: float) -> None:
        try:
            result = await job.factory()
            if not job.future.done():
                job.future.set_result((result, wait))
        except BaseException as exc:  # surfaced to the submitter, never lost
            if not job.future.done():
                job.future.set_exception(exc)
        finally:
            self._running[job.tenant] -= 1
            self._total_running -= 1
            self._pump()


class SharedFifo(FairScheduler):
    """Baseline with no tenant isolation: every request joins one queue in
    arrival order. Used only to show what fairness buys."""

    def __init__(self, capacity: int, queue: int = 10_000) -> None:
        super().__init__(capacity=capacity, tenant_cap=capacity, tenant_queue=queue)

    async def submit(self, tenant: str, factory):
        return await super().submit("shared", factory)
