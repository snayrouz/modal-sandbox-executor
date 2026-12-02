# modal-sandbox-executor

A small service that runs untrusted Python in a fresh
[Modal Sandbox](https://modal.com/docs/guide/sandboxes) per request. It
enforces resource and output limits, keeps one tenant's burst from starving
the others, labels every way a run can end, and records cost per execution.
Every number below comes from runs in my own Modal account and is rebuilt from
stored records.

An independent personal project. It is not affiliated with or endorsed by
Modal Labs; the name Modal is used only to say what the code works with.

## The problem

Products that run code they didn't write (an LLM's output, a user's
notebook cell, an agent's tool call) need four things at once: isolation from
the host and from each other, hard bounds on time, memory and output, fast
start so the user isn't waiting, and fairness when one customer floods the
queue. Modal's public stories on [Quora's code execution in
Poe](https://modal.com/blog/quora-case-study), [Lovable's app-creation
weekend](https://modal.com/blog/lovable-case-study) and the [Sandboxes
launch post](https://modal.com/blog/sandbox-launch) describe the platform side
of this. This project is the service layer on top: what a team still has to
build, measured end to end.

## What it does

```
request ──▶ validate ──▶ fair scheduler ──▶ backend.run() ──▶ JSONL record
            (policy)      capacity,          Modal: Sandbox.create
                          per-tenant cap,    → upload → exec → terminate
                          per-tenant queue   Local: subprocess double
```

- **One Sandbox per execution.** `modal.Sandbox.create` with an explicit
  image, hard CPU and memory limits, `block_network=True` and a lifetime cap;
  inputs uploaded as a tarball through `exec` stdin; the program runs with
  `exec(timeout=...)`; the sandbox is terminated in a `finally` block.
  Sandboxes are tagged, so `sbx teardown` finds anything a crashed run left.
- **Policy as config** (`config/policy.yaml`): CPU, memory, timeout,
  per-stream output cap with a truncation flag, network on or off, input file
  size and count, safe file names. Bad input is rejected before any sandbox
  exists, so it costs nothing.
- **One status per run:** `ok`, `nonzero_exit`, `timeout`, `memory_limit`,
  `infra_error`, `rejected` or `backpressure`.
- **Tenant fairness:** a round-robin scheduler with a global capacity, a
  per-tenant concurrency cap and a per-tenant queue that refuses immediately
  when full. If the per-tenant cap is below capacity, no tenant can take every
  slot.
- **No credentials cross into the sandbox.** The service authenticates with
  `MODAL_TOKEN_ID` / `MODAL_TOKEN_SECRET`; sandboxes get no `env`, `secrets`
  or volumes. The hostile suite checks this with a canary value.
- **Offline first.** The same scheduler and policy code runs against a local
  subprocess backend (scrubbed env, rlimits, network and PID namespaces), so
  all 44 tests pass with networking cut to loopback.

## Results

Full report: [`results/published/report.md`](results/published/report.md).
Setup for every number: 0.25 physical core and 256 MiB as hard limits,
`debian_slim` with Python 3.12, `modal` 1.7.0, client in an external cloud
workspace (so start latency includes that network path), region not pinned,
measured 2026-12-02.

**Start latency and throughput** (`print('ok')`, 32 executions per level):

| concurrency | start p50 | start p95 | start p99 | exec/s |
|---|---|---|---|---|
| 1 | 0.72 s | 1.66 s | 1.94 s | 0.9 |
| 8 | 0.72 s | 1.81 s | 2.23 s | 5.4 |
| 32 | 0.74 s | 1.08 s | 1.32 s | 16.0 (one wave; lower bound) |

Across 192 executions: start p50 0.73 s, p95 1.66 s, p99 2.33 s, all
successful. Start latency did not grow with concurrency in this range.

![executions per second vs concurrency](results/published/charts/throughput.png)

**Cost:** each sandbox lived about 1 s from create to terminate, which is
about **$0.012 per 1,000 executions** at list sandbox rates. That is an
estimate from client-side timing; the invoice is the authority.

**Hostile inputs**, all 8 ended within the 10 s limit with the expected label:

| case | ended as | how |
|---|---|---|
| infinite loop | `timeout` | exec timeout |
| memory blow-up | `memory_limit` | container killed at the hard limit in under 5 s |
| unbounded stdout | `timeout` | output capped and flagged |
| 13 MB of stdout, then exit | `ok` | output capped and flagged |
| fork storm | `timeout` or `memory_limit` | whichever limit trips first |
| environment dump | `ok` | no credential names, no canary |
| host path reads | `ok` | only Modal container metadata visible; no canary |
| outbound network | `ok` | every connection attempt blocked |

**Tenant isolation:** tenant A submits 40 one-second jobs at once while
tenant B submits 8, one every 0.5 s, with capacity 6.

| scheduler | tenant B median wait | tenant B max wait |
|---|---|---|
| one shared FIFO queue | 11.8 s | 12.5 s |
| fair scheduler (per-tenant cap 4) | 0.83 s | 1.8 s |

B's first two jobs waited 0 s under the fair scheduler. Its remaining wait
came from its own demand (about 5 at once) exceeding the 2 slots it is
guaranteed, not from A.

## Two things the real runs caught

1. **`cpu=` and `memory=` are requests, not limits.** Given a bare number,
   the SDK sends no limit, and the sandbox can burst above it. The first
   memory blow-up kept allocating for the full 10 s, and Modal bills the
   larger of request and use. Passing `(request, limit)` tuples fixed it.
2. **An OOM kill does not look like one.** When the limit kills the
   container, `exec` fails with a transport error. The service now reads the
   sandbox's own exit code (137) and labels the run `memory_limit`.

The local double could not have found either, which is why the hostile suite
runs against real sandboxes.

## Which Modal offering for which workload

Based on these measurements and Modal's documented options:

| Workload | Fit | Why, from this project |
|---|---|---|
| Untrusted code, one run per request (code interpreters, agent tools) | **Sandbox per execution** | Full isolation, hard limits and network blocking per run. ~0.7 s median start and ~$0.012 per 1,000 short runs are small next to model latency. |
| Untrusted, multi-step session (an agent editing files over many turns) | **One Sandbox per session**, many `exec` calls | Pays the ~0.7 s start once; `idle_timeout` and tags bound and find it. Isolation is per session rather than per call. |
| Trusted code, high request rate, warm state (feature extraction, eval scoring) | **Functions** | Warm containers avoid per-call create; sandbox rates are a premium over function rates for CPU and memory. No per-call isolation needed. |
| Per-customer pools with separate autoscaling | **Parameterized Functions** | One pool per customer gives isolation of capacity, not of code. Pair with Sandboxes when the code itself is untrusted. |
| Fairness between tenants sharing one account | **A scheduler in front of any of the above** | Platform capacity is account-wide; the tenant-B result above comes from the service layer, not the platform. |

## Run it

```bash
pip install -e '.[dev]'            # pyyaml, pytest, matplotlib
make test                          # 44 tests on the local backend, no network, no spend
make smoke                         # hostile suite + fairness demo, locally

pip install 'modal[api-proxy-support]'   # proxy extra only needed behind an HTTP proxy
export MODAL_TOKEN_ID=... MODAL_TOKEN_SECRET=...   # or: modal token set
python -m sandbox_executor.cli estimate --suite hostile     # prints planned spend, sends nothing
python -m sandbox_executor.cli hostile  --backend modal --approve-spend
python -m sandbox_executor.cli bench    --backend modal --approve-spend --levels 1,2,4,8,16,32 --per-level 32
python -m sandbox_executor.cli fairness --backend modal --approve-spend [--baseline]
python -m sandbox_executor.cli teardown                     # terminate anything tagged by this project
python -m sandbox_executor.reportgen 'results/raw/*.jsonl' results/published
```

(`PYTHONPATH=src` if not installed.) Paid calls go through a budget guard:
they are refused without `--approve-spend` or `SPEND_APPROVED=1`, and the
cumulative cap is `MAX_SPEND_USD` (default $5), tracked in
`results/spend_ledger.jsonl`. Behind an HTTP proxy, allow `api.modal.com`
and `*.modal.host`: the client talks to each sandbox's own host for `exec`.

**Expected cost:** hostile suite about $0.001, benchmark sweep about $0.003,
fairness demo about $0.001 each. Everything in this README, including failed
attempts, cost $0.0096.

## What I would change at larger scale

- **Pre-warm instead of create per request.** A small pool of idle,
  network-blocked sandboxes that each run one program and are then
  destroyed would take the ~0.7 s create off the critical path. Each
  sandbox is still used once, so isolation is unchanged.
- **Durable queue.** The scheduler is in-process. Across replicas it needs a
  shared store (Redis or Postgres) with per-tenant leases, and the backpressure
  answer becomes HTTP 429 with `Retry-After`.
- **Weighted fairness.** Per-tenant caps are static. Paid tiers want weights,
  and idle capacity should flow to whoever is waiting (deficit round-robin).
- **Bill from the platform, not the client.** Reconcile per-tenant cost from
  Modal's usage data instead of client-side lifetimes.
- **Longer and broader runs.** More executions per level (above 32 the sweep
  was one wave), a pinned region, the client running inside Modal to remove
  network noise, and larger programs where CPU limits matter.
- **Allowlisted egress.** Some workloads need package installs; use the
  domain allowlist rather than turning the network on.

## Layout

```
src/sandbox_executor/
  policy.py            limits, validation, status classification
  scheduler.py         fair scheduler and the shared-FIFO baseline
  service.py           validate → schedule → run → record
  backends/modal_backend.py, backends/local.py
  hostile.py           hostile-input cases and canary checks
  cli.py, reportgen.py
  common/              JSONL store, metrics, cost, budget guard, report helpers
config/                policy and dated prices
results/published/     the report and charts (raw runs are gitignored)
NOTES.md               documentation review, open questions, findings
```

## License

MIT
