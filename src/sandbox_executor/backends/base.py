"""Backend interface: run one request in one fresh, isolated environment."""
from __future__ import annotations

from typing import Protocol

from ..policy import Policy, Request, Result


class Backend(Protocol):
    name: str

    async def run(self, req: Request, policy: Policy) -> Result:
        """Create a fresh environment, run ``req``, tear the environment down.

        Must never raise for program behaviour (crash, timeout, OOM): those
        are results. May raise only for programming errors in the caller.
        """
        ...

    async def teardown(self) -> list[str]:
        """Terminate anything this backend created and still holds. Returns IDs."""
        ...
