"""Executor service: validate -> schedule fairly -> run on a backend -> record.

Every request produces exactly one JSONL record, including rejections and
backpressure refusals, so reports can count them.
"""
from __future__ import annotations

import time
import uuid

from .backends.base import Backend
from .common.store import JsonlStore
from .policy import Policy, RejectedRequest, Request, Result, validate
from .scheduler import FairScheduler, QueueFull


def _refusal(req: Request, status: str, error: str, backend: str, t0: float) -> Result:
    return Result(req.request_id or "", req.tenant, status, None, "", "", False, False, None, None,
                  None, time.perf_counter() - t0, backend, error=error)


class Executor:
    def __init__(self, backend: Backend, policy: Policy, scheduler: FairScheduler,
                 store: JsonlStore | None = None) -> None:
        self.backend, self.policy, self.scheduler, self.store = backend, policy, scheduler, store

    async def execute(self, req: Request) -> Result:
        req.request_id = req.request_id or uuid.uuid4().hex
        t0 = time.perf_counter()
        try:
            validate(req, self.policy)
        except RejectedRequest as exc:
            res = _refusal(req, "rejected", str(exc), self.backend.name, t0)
        else:
            try:
                res, wait = await self.scheduler.submit(req.tenant, lambda: self.backend.run(req, self.policy))
                res.queue_wait_s = wait
                res.total_s = time.perf_counter() - t0
            except QueueFull as exc:
                res = _refusal(req, "backpressure", str(exc), self.backend.name, t0)
        if self.store:
            rec = res.to_record()
            rec["policy"] = self.policy.to_dict()
            self.store.append({"type": "execution", **rec}, target=self.backend.name)
        return res
