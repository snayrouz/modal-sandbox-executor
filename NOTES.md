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
- `exec(timeout=)` behaviour on expiry (exit code returned) is not
  documented. **TODO** confirm in M2; meanwhile `timeout` is inferred from
  elapsed time ≥ the limit with a non-zero exit.
- How a sandbox reports an OOM kill is not documented. **TODO** confirm in M2
  (expect exit 137 or a terminated sandbox).

### Local test double

`backends/local.py` runs each program in a temporary directory with a
scrubbed environment and rlimits, inside `unshare --net --pid --kill-child`
when user namespaces exist. It is for testing the scheduler and policy logic
offline. It does not hide the host filesystem, so the `host_paths` hostile
case runs only on Modal.
