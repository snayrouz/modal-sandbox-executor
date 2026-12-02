"""Local subprocess backend: the offline stand-in for Modal Sandboxes.

Each execution gets a fresh temporary directory and a child process with:

- a scrubbed environment (no variables from the service process),
- ``RLIMIT_AS`` for memory, ``RLIMIT_CPU`` and a wall-clock timeout,
  ``RLIMIT_FSIZE`` against disk filling, ``RLIMIT_NPROC`` where it applies,
- on Linux with user namespaces, ``unshare --net --pid --kill-child``: no
  network, and killing the namespace's first process kills every process the
  program forked.

It is a test double for the scheduling and policy logic, not a security
boundary: without namespaces it cannot block the network, and it never hides
the host filesystem. The Modal backend is the real isolation.
"""
from __future__ import annotations

import asyncio
import os
import resource
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path

from ..policy import ENTRYPOINT, Policy, Request, Result, cap, classify


def _namespaces_available() -> bool:
    if not sys.platform.startswith("linux") or not shutil.which("unshare"):
        return False
    try:
        import subprocess
        return subprocess.run(["unshare", "-r", "-n", "-p", "--fork", "--kill-child", "true"],
                              capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


class LocalBackend:
    name = "local"

    def __init__(self, use_namespaces: bool | None = None, python: str = sys.executable) -> None:
        self.use_namespaces = _namespaces_available() if use_namespaces is None else use_namespaces
        self.python = python
        self._live: dict[str, asyncio.subprocess.Process] = {}

    def _limits(self, policy: Policy):
        mem = policy.memory_mib * 1024 * 1024
        cpu = policy.timeout_s + 1
        fsize = max(policy.max_total_input_bytes * 4, 50 * 1024 * 1024)

        def apply() -> None:
            os.setsid()
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
            resource.setrlimit(resource.RLIMIT_NPROC, (policy.max_processes, policy.max_processes))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        return apply

    async def _drain(self, stream: asyncio.StreamReader, limit: int) -> tuple[bytes, int]:
        kept, total = bytearray(), 0
        while chunk := await stream.read(65536):
            total += len(chunk)
            if len(kept) < limit + 1:
                kept += chunk[: limit + 1 - len(kept)]
        return bytes(kept), total

    async def run(self, req: Request, policy: Policy) -> Result:
        rid = req.request_id or uuid.uuid4().hex
        t_create = time.perf_counter()
        work = Path(tempfile.mkdtemp(prefix="exec-"))
        try:
            for name, content in req.files.items():
                p = work / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content)
            (work / ENTRYPOINT).write_text(req.code)
            cmd = [self.python, "-I", ENTRYPOINT]
            if self.use_namespaces:
                cmd = ["unshare", "-r", "-n", "-p", "--fork", "--kill-child", *cmd]
            env = {"PATH": "/usr/bin:/bin", "HOME": str(work), "LANG": "C.UTF-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=work, env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                preexec_fn=self._limits(policy))
            self._live[rid] = proc
            t_start = time.perf_counter()
            readers = asyncio.gather(self._drain(proc.stdout, policy.max_output_bytes),
                                     self._drain(proc.stderr, policy.max_output_bytes))
            timed_out = False
            try:
                await asyncio.wait_for(proc.wait(), policy.timeout_s)
            except TimeoutError:
                timed_out = True
                self._kill(proc)
                await proc.wait()
            (out, _), (err, _) = await asyncio.wait_for(readers, 10)
            duration = time.perf_counter() - t_start
            stdout, out_cut = cap(out, policy.max_output_bytes)
            stderr, err_cut = cap(err, policy.max_output_bytes)
            code = proc.returncode
            return Result(rid, req.tenant, classify(timed_out=timed_out, exit_code=code, stderr=stderr),
                          code, stdout, stderr, out_cut, err_cut, duration, t_start - t_create,
                          None, None, self.name, sandbox_id=f"local-{proc.pid}",
                          billed_seconds=time.perf_counter() - t_create)
        except Exception as exc:
            return Result(rid, req.tenant, "infra_error", None, "", "", False, False, None, None,
                          None, None, self.name, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._live.pop(rid, None)
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # whole session: catches forks
        except ProcessLookupError:
            pass

    async def teardown(self) -> list[str]:
        ids = []
        for rid, proc in list(self._live.items()):
            if proc.returncode is None:
                self._kill(proc)
                ids.append(f"local-{proc.pid}")
        return ids
