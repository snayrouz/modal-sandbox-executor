"""Modal backend: one fresh ``modal.Sandbox`` per execution.

Lifecycle per request (SDK calls checked against modal 1.7.0):

1. ``modal.Sandbox.create(app=..., image=..., cpu=(req, limit), memory=(req, limit),
   block_network=..., timeout=..., workdir="/work", tags=...)``
2. upload inputs: ``sb.exec("python3", "-c", UNPACK)`` reading a base64 tar
   from stdin (no reliance on a filesystem API that varies by SDK version)
3. run: ``sb.exec("python3", "-I", "main.py", timeout=policy.timeout_s)``,
   reading stdout and stderr concurrently and keeping at most
   ``max_output_bytes`` of each
4. ``sb.terminate()`` in a ``finally`` block

Credentials: the Modal client in *this* process authenticates with
``MODAL_TOKEN_ID`` / ``MODAL_TOKEN_SECRET``. Nothing is passed to the sandbox:
no ``env``, no ``secrets``, no volumes. The hostile suite checks this.

Every sandbox is tagged ``project=sandbox-executor`` and ``run=<run id>`` so
``teardown`` can find and terminate anything a crashed run left behind.
"""
from __future__ import annotations

import asyncio
import base64
import io
import tarfile
import time
import uuid

from ..policy import ENTRYPOINT, Policy, Request, Result, cap, classify

APP_NAME = "sandbox-executor"
PROJECT_TAG = {"project": "sandbox-executor"}
UNPACK = ("import base64,io,sys,tarfile;"
          "tarfile.open(fileobj=io.BytesIO(base64.b64decode(sys.stdin.read())))"
          ".extractall('/work', filter='data')")
LIFETIME_SLACK_S = 60  # sandbox outlives the program by this much at most
SETUP_DEADLINE_S = 45  # create + upload must finish within this, or the sandbox is killed


def _pack(req: Request) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in {**req.files, ENTRYPOINT: req.code}.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


class ModalBackend:
    name = "modal"

    def __init__(self, run_id: str | None = None, python_version: str = "3.12",
                 region: str | None = None) -> None:
        import modal  # imported here so offline tests never need the SDK
        self.modal = modal
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.region = region
        self.image = modal.Image.debian_slim(python_version=python_version)
        self._app = None
        self._live: dict[str, object] = {}

    async def _get_app(self):
        if self._app is None:
            self._app = await self.modal.App.lookup.aio(APP_NAME, create_if_missing=True)
        return self._app

    @staticmethod
    async def _read_capped(stream, limit: int) -> bytes:
        kept = bytearray()
        async for chunk in stream:
            data = chunk.encode() if isinstance(chunk, str) else chunk
            if len(kept) <= limit:
                kept += data[: limit + 1 - len(kept)]
        return bytes(kept)

    async def _upload(self, sb, req: Request) -> None:
        up = await sb.exec.aio("python3", "-c", UNPACK, timeout=30)
        up.stdin.write(_pack(req).encode())
        up.stdin.write_eof()
        await up.stdin.drain.aio()
        if await up.wait.aio() != 0:
            err = (await up.stderr.read.aio())[-500:]
            raise RuntimeError(f"input upload failed: {err}")

    async def run(self, req: Request, policy: Policy) -> Result:
        rid = req.request_id or uuid.uuid4().hex
        sb = None
        t_create = time.perf_counter()
        start_latency = None
        try:
            app = await self._get_app()
            sb = await self.modal.Sandbox.create.aio(
                app=app, image=self.image,
                # (request, limit): a bare number is only a request and lets the
                # sandbox burst without bound, which a hostile program will use
                cpu=(policy.cpu_cores, policy.cpu_cores),
                memory=(policy.memory_mib, policy.memory_mib),
                block_network=policy.block_network, timeout=policy.timeout_s + LIFETIME_SLACK_S,
                workdir="/work", region=self.region,
                tags={**PROJECT_TAG, "run": self.run_id, "tenant": req.tenant[:60]})
            self._live[rid] = sb
            await asyncio.wait_for(self._upload(sb, req), SETUP_DEADLINE_S)
            start_latency = time.perf_counter() - t_create

            t_run = time.perf_counter()
            proc = await sb.exec.aio("python3", "-I", ENTRYPOINT, timeout=policy.timeout_s,
                                     workdir="/work", text=False)
            out, err, code = await asyncio.wait_for(asyncio.gather(
                self._read_capped(proc.stdout, policy.max_output_bytes),
                self._read_capped(proc.stderr, policy.max_output_bytes),
                proc.wait.aio()), policy.timeout_s + SETUP_DEADLINE_S)
            duration = time.perf_counter() - t_run
            # exec(timeout=) expiry returns -1 (observed 2026-12-02, modal 1.7.0)
            timed_out = code == -1 or (duration >= policy.timeout_s - 0.05 and code != 0)
            stdout, out_cut = cap(out, policy.max_output_bytes)
            stderr, err_cut = cap(err, policy.max_output_bytes)
            # When a hard limit kills the container, exec ends with a transport
            # error ("WaitPID failed: EOF"); the sandbox's own exit code says why.
            container_died = "containerManager.WaitPID" in stderr
            sandbox_exit = None
            if container_died:
                try:
                    sandbox_exit = await asyncio.wait_for(sb.wait.aio(raise_on_termination=False), 15)
                    sandbox_exit = sb.returncode
                except Exception:
                    sandbox_exit = None
            status = classify(timed_out=timed_out, exit_code=code, stderr=stderr,
                              oom_killed=container_died and sandbox_exit in (137, None) and not timed_out)
            return Result(rid, req.tenant, status, code, stdout, stderr, out_cut, err_cut, duration,
                          start_latency, None, None, self.name, sandbox_id=sb.object_id,
                          billed_seconds=time.perf_counter() - t_create, sandbox_exit=sandbox_exit)
        except Exception as exc:
            return Result(rid, req.tenant, "infra_error", None, "", "", False, False, None,
                          start_latency, None, None, self.name,
                          sandbox_id=getattr(sb, "object_id", None),
                          error=f"{type(exc).__name__}: {str(exc)[:300]}",
                          billed_seconds=time.perf_counter() - t_create if sb else 0.0)
        finally:
            self._live.pop(rid, None)
            if sb is not None:
                try:
                    await sb.terminate.aio()
                except Exception:
                    pass  # teardown() sweeps by tag

    async def teardown(self) -> list[str]:
        """Terminate every running sandbox this project tagged, from any run."""
        app = await self._get_app()
        ids = []
        async for sb in self.modal.Sandbox.list.aio(app_id=app.app_id, tags=PROJECT_TAG):
            try:
                await sb.terminate.aio()
                ids.append(sb.object_id)
            except Exception:
                pass
        return ids
