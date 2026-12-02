# Engineering notes

Open questions, assumptions and differences between the platform docs and the
original plan. Unconfirmed facts are marked **TODO** and kept as config.

## Platform documentation review (read 2026-12-02)

Sources: [Sandboxes guide](https://modal.com/docs/guide/sandboxes),
[Sandbox reference](https://modal.com/docs/sdk/py/latest/Sandbox),
[pricing](https://modal.com/pricing), [terms](https://modal.com/legal/terms),
and the installed SDK (`modal==1.7.0`), whose signatures are the source of
truth for parameter names.

### Confirmed

| Topic | What the docs / SDK say | Where it lives in code |
|---|---|---|
| Create | `modal.Sandbox.create(*args, app=, image=, timeout=300, idle_timeout=, workdir=, cpu=, memory=, block_network=False, outbound_cidr_allowlist=, outbound_domain_allowlist=, region=, tags=, env=, secrets=, ...)`. `app` is required outside a Modal container; default timeout 5 min, max 24 h | `backends/modal_backend.py` |
| App | `modal.App.lookup(name, create_if_missing=True)` | same |
| Exec | `sb.exec(*args, timeout=, workdir=, env=, text=)` returns a process with `stdout`/`stderr` readers (async-iterable), `stdin` writer, `wait()`, `returncode` | same |
| Terminate | `sb.terminate()` sends SIGKILL; a terminated sandbox reports 137 | `finally` block + `teardown()` |
| Find leftovers | `modal.Sandbox.list(app_id=, tags=)` filters by app and tags; tags can only be set on a running sandbox, at most 10 | `teardown()` lists by `project=sandbox-executor` |
| Network | `block_network=True`, plus CIDR and domain allowlists | `Policy.block_network` |
| Billing | Sandboxes billed at non-preemptible rates: $0.00003942 per physical core-second, $0.00000667 per GiB-second, floors 0.125 core / 128 MiB; billed on max(request, actual) | `config/prices-2026-12-02.yaml`, `cli.exec_cost` |
| Auth | Client reads `MODAL_TOKEN_ID` / `MODAL_TOKEN_SECRET` from the environment; no `modal token set` or `~/.modal.toml` needed | `.env.example` |
| Proxy | Behind an HTTP proxy the client needs `modal[api-proxy-support]` (python-socks) | README setup |
| Benchmark publication | The current terms (SaaS agreement) have no clause on benchmarks that I found; usage is for internal business purposes. Re-check before publishing | README |

### Mismatches with the original plan

- The plan says "parameterized Functions" for tenant pools. For untrusted code
  each execution needs a fresh Sandbox, so the per-tenant pool here is a
  scheduler in front of `Sandbox.create` (capacity, per-tenant cap, per-tenant
  queue). Parameterized Functions fit the trusted, warm-worker case and are
  described in the README as the alternative design.
- The SDK has no documented file API at the version used, so inputs are
  uploaded through `exec` + stdin as a base64 tarball and extracted with
  `tarfile`'s `data` filter (no absolute paths or `..`).
- `exec(timeout=)` expiry: observed exit code `-1` (modal 1.7.0). Classified
  as `timeout`.
- **Resource limits.** `cpu=` and `memory=` given as plain numbers are
  *requests* only; the SDK sends a zero limit ("no limit") and sandboxes can
  burst above them. The first hostile run showed it: the memory blow-up ran
  for the full 10 s instead of being killed. The backend now passes
  `(request, limit)` tuples, which the SDK docstring describes as a hard
  limit for memory and CPU throttling.
- OOM kill with the limit in place: the exec returns 128 (or 137) with stderr
  `containerManager.WaitPID failed: EOF`, and the sandbox itself exits 137.
  Classified as `memory_limit` from the sandbox exit code.
- A fork storm under a 256 MiB limit ends by timeout or by the memory
  limit, whichever trips first; both are accepted as bounded.
- `/proc/1/environ` is readable inside a sandbox. On 2026-12-02 it held only
  Modal container metadata (image, sandbox and task IDs, region); no
  credentials and no service canary.

### Local test double

`backends/local.py` runs each program in a temporary directory with a
scrubbed environment and rlimits, inside `unshare --net --pid --kill-child`
when user namespaces exist. It is for testing the scheduler and policy logic
offline. It does not hide the host filesystem, so the `host_paths` hostile
case runs only on Modal.

## M2 results (2026-12-02)

- Network: the client also connects directly to each sandbox at
  `task-<id>.w.modal.host`; a proxy must allow `*.modal.host`.
- First execution: create to ready 1.3 s, program 0.1 s.
- Hostile suite, one pass: 8/8 bounded and labelled correctly. Every case
  finished within the 10 s program limit plus about 2 s of setup.
- Spend for M2 including two failed attempts: $0.0053.

## M3 results (2026-12-02)

- 192 executions at concurrency 1–32: all succeeded. Start latency p50
  0.73 s, p95 1.66 s, p99 2.33 s; flat across concurrency. 16 exec/s at
  concurrency 32 (one wave of 32, so a lower bound).
- Sandbox lifetime as seen by the client averaged about 1 s per execution,
  about $0.012 per 1,000 executions at 0.25 core / 256 MiB list rates.
  **TODO** compare with the Modal usage dashboard; the estimate uses
  client-measured create-to-terminate time.
- Fairness: with one shared FIFO queue, tenant B's median wait behind
  tenant A's 40-job burst was 11.8 s; with the fair scheduler it was 0.83 s,
  and B's first two jobs waited 0 s. B's remaining wait came from its own
  demand (about 5 concurrent) exceeding its guaranteed 2 slots.
- Total Modal spend through M3: $0.0096.
