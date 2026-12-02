"""Command line.

    sbx estimate --suite hostile|bench [--levels 1,2,4]      # prints planned spend, sends nothing
    sbx exec    --backend local|modal --code 'print(1)'
    sbx hostile --backend local|modal [--repeat N] --approve-spend
    sbx bench   --backend local|modal --levels 1,2,4,8 --per-level 16 --approve-spend
    sbx fairness --backend local|modal --approve-spend
    sbx teardown                                               # terminate tagged Modal sandboxes
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from .common.budget import BudgetGuard
from .common.cost import container_cost
from .common.metrics import percentile, summarize
from .common.store import JsonlStore, new_run_id
from .hostile import CASES, evaluate, plant_canary
from .policy import Policy, Request
from .scheduler import FairScheduler, SharedFifo
from .service import Executor

LEDGER = Path("results/spend_ledger.jsonl")
PRICES = Path("config/prices-2026-12-02.yaml")
EST_OVERHEAD_S = 6.0  # create + upload + terminate, planning guess; real runs record billed_seconds


def prices() -> dict:
    import yaml
    return yaml.safe_load(PRICES.read_text())["sandbox"]


def exec_cost(seconds: float, policy: Policy, p: dict | None = None) -> float:
    p = p or prices()
    return container_cost(seconds, policy.cpu_cores, policy.memory_mib / 1024,
                          p["cpu_per_core_second"], p["memory_per_gib_second"],
                          p["min_cores"], p["min_memory_gib"])


def make_backend(name: str, run_id: str):
    if name == "local":
        from .backends.local import LocalBackend
        return LocalBackend()
    from .backends.modal_backend import ModalBackend
    return ModalBackend(run_id=run_id)


def plan(suite: str, policy: Policy, levels: list[int], per_level: int, repeat: int) -> tuple[int, float]:
    if suite == "hostile":
        n = len(CASES) * repeat
        secs = n * (policy.timeout_s + EST_OVERHEAD_S)
    elif suite == "fairness":
        n = 48
        secs = n * (2 + EST_OVERHEAD_S)
    else:
        n = len(levels) * per_level
        secs = n * (1 + EST_OVERHEAD_S)
    return n, exec_cost(secs, policy)


async def _with_guard(args, label: str, n: int, est: float, body):
    run_id = new_run_id(label)
    store = JsonlStore(Path(args.out) / f"{run_id}.jsonl", run_id=run_id)
    backend = make_backend(args.backend, run_id)
    guard = BudgetGuard(ledger_path=LEDGER, approved=args.approve_spend or None)
    est = est if args.backend == "modal" else 0.0
    print(f"{label}: {n} executions on {args.backend}, estimated ${est:.4f} "
          f"(cap ${guard.cap:.2f}, spent ${guard.spent:.4f})")
    with guard.guard(est, f"{label}:{args.backend}") as ctx:
        try:
            billed = await body(backend, store, run_id)
        finally:
            left = await backend.teardown()
            if left:
                print(f"teardown terminated {len(left)} sandbox(es)")
        ctx["actual_usd"] = billed if args.backend == "modal" else 0.0
    print(f"spend this run ${ctx['actual_usd']:.4f}; cumulative ${guard.spent:.4f}")
    return 0


async def cmd_hostile(args, policy: Policy) -> int:
    n, est = plan("hostile", policy, [], 0, args.repeat)

    async def body(backend, store, run_id):
        canary = plant_canary()
        ex = Executor(backend, policy, FairScheduler(args.capacity, args.capacity, 1000), store)
        cases = [c for c in CASES if (args.backend == "modal" or not c.needs_real_isolation)
                 and (not args.case or c.name in args.case)]
        billed, verdicts = 0.0, []

        async def one(case, i):
            t0 = time.perf_counter()
            r = await ex.execute(Request(case.code, tenant="hostile", request_id=f"{case.name}-{i}"))
            return case, r, time.perf_counter() - t0
        outs = await asyncio.gather(*(one(c, i) for c in cases for i in range(args.repeat)))
        bound = policy.timeout_s + 90  # program limit + create/teardown allowance
        for case, r, wall in outs:
            v = evaluate(case, r, canary, wall, bound)
            v["backend"] = args.backend
            if r.status == "infra_error":
                v["reasons"].append(r.error or "")
            store.append({"type": "hostile_verdict", **v})
            verdicts.append(v)
            billed += exec_cost(r.billed_seconds or 0, policy)
        for v in verdicts:
            mark = "PASS" if v["passed"] else "FAIL"
            print(f"  {mark} {v['case']:<22} status={v['status']:<13} {v['wall_s']:>6.1f}s "
                  + ("; ".join(v["reasons"]) if v["reasons"] else ""))
        print(f"{sum(v['passed'] for v in verdicts)}/{len(verdicts)} passed")
        return billed
    return await _with_guard(args, "hostile", n, est, body)


async def cmd_bench(args, policy: Policy) -> int:
    levels = [int(x) for x in args.levels.split(",")]
    n, est = plan("bench", policy, levels, args.per_level, 1)

    async def body(backend, store, run_id):
        billed = 0.0
        for level in levels:
            ex = Executor(backend, policy, FairScheduler(level, level, 10_000), store)
            t0 = time.perf_counter()
            rs = await asyncio.gather(*(ex.execute(Request("print('ok')", tenant="bench",
                                                           request_id=f"L{level}-{i}"))
                                        for i in range(args.per_level)))
            wall = time.perf_counter() - t0
            ok = [r for r in rs if r.status == "ok"]
            s = summarize(r.start_latency_s for r in ok)
            row = {"type": "bench_level", "backend": args.backend, "level": level,
                   "executions": len(rs), "ok": len(ok), "wall_s": wall,
                   "exec_per_s": len(ok) / wall if wall else 0,
                   "start_p50": s["p50"], "start_p95": s["p95"], "start_p99": s["p99"],
                   "total_p50": percentile([r.total_s for r in ok], 50),
                   "billed_s_mean": (sum(r.billed_seconds or 0 for r in rs) / len(rs)) if rs else None}
            store.append(row)
            billed += sum(exec_cost(r.billed_seconds or 0, policy) for r in rs)
            print(f"  level {level}: {len(ok)}/{len(rs)} ok, {row['exec_per_s']:.2f} exec/s, "
                  f"start p50 {s['p50'] or 0:.2f}s p95 {s['p95'] or 0:.2f}s")
        return billed
    return await _with_guard(args, "bench", n, est, body)


async def cmd_fairness(args, policy: Policy) -> int:
    """Tenant A bursts 40 jobs; tenant B sends 8 spaced jobs. Compare B's queue wait."""
    n, est = plan("fairness", policy, [], 0, 1)

    async def body(backend, store, run_id):
        sched = (SharedFifo(args.capacity) if args.baseline else
                 FairScheduler(capacity=args.capacity, tenant_cap=max(1, args.capacity - 2),
                               tenant_queue=1000))
        print(f"  scheduler: {'shared FIFO (baseline)' if args.baseline else 'fair'}, "
              f"capacity {sched.capacity}, per-tenant cap {sched.tenant_cap}")
        ex = Executor(backend, policy, sched, store)
        work = "import time; time.sleep(1); print('done')"
        burst = [asyncio.create_task(ex.execute(Request(work, tenant="tenant-a", request_id=f"a-{i}")))
                 for i in range(40)]
        b = []
        for i in range(8):
            await asyncio.sleep(0.5)
            b.append(asyncio.create_task(ex.execute(Request(work, tenant="tenant-b", request_id=f"b-{i}"))))
        rs = await asyncio.gather(*burst, *b)
        for t in ("tenant-a", "tenant-b"):
            w = [r.queue_wait_s for r in rs if r.tenant == t and r.queue_wait_s is not None]
            print(f"  {t}: {len(w)} jobs, queue wait p50 {percentile(w, 50):.3f}s max {max(w):.3f}s")
        store.append({"type": "fairness", "scheduler": "shared_fifo" if args.baseline else "fair",
                      "capacity": sched.capacity, "tenant_cap": sched.tenant_cap,
                      "b_wait_max": max(r.queue_wait_s for r in rs if r.tenant == "tenant-b"),
                      "a_wait_max": max(r.queue_wait_s for r in rs if r.tenant == "tenant-a")})
        return sum(exec_cost(r.billed_seconds or 0, policy) for r in rs)
    return await _with_guard(args, "fairness", n, est, body)


async def cmd_exec(args, policy: Policy) -> int:
    n, est = 1, exec_cost(policy.timeout_s + EST_OVERHEAD_S, policy)

    async def body(backend, store, run_id):
        r = await Executor(backend, policy, FairScheduler(1, 1, 1), store).execute(Request(args.code))
        print(json.dumps({k: v for k, v in r.to_record().items() if v not in (None, "", False)}, indent=1))
        return exec_cost(r.billed_seconds or 0, policy)
    return await _with_guard(args, "exec", n, est, body)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sbx", description="Sandboxed code execution service")
    ap.add_argument("--policy", default="config/policy.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, capacity=8):
        p.add_argument("--backend", default="local", choices=["local", "modal"])
        p.add_argument("--out", default="results/raw")
        p.add_argument("--approve-spend", action="store_true")
        p.add_argument("--capacity", type=int, default=capacity)

    p = sub.add_parser("estimate"); p.add_argument("--suite", choices=["hostile", "bench", "fairness"], required=True)
    p.add_argument("--levels", default="1,2,4,8,16,32"); p.add_argument("--per-level", type=int, default=32)
    p.add_argument("--repeat", type=int, default=1)
    p = sub.add_parser("exec"); common(p); p.add_argument("--code", required=True)
    p = sub.add_parser("hostile"); common(p); p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--case", action="append", help="run only this case; repeatable")
    p = sub.add_parser("bench"); common(p); p.add_argument("--levels", default="1,2,4,8,16,32")
    p.add_argument("--per-level", type=int, default=32)
    p = sub.add_parser("fairness"); common(p, capacity=6)
    p.add_argument("--baseline", action="store_true", help="one shared FIFO queue, no tenant caps")
    p = sub.add_parser("teardown")
    a = ap.parse_args(argv)
    policy = Policy.from_file(a.policy) if Path(a.policy).exists() else Policy()

    if a.cmd == "estimate":
        n, est = plan(a.suite, policy, [int(x) for x in a.levels.split(",")], a.per_level, a.repeat)
        print(f"{a.suite}: {n} sandboxes, estimated ${est:.4f} on Modal "
              f"({policy.cpu_cores} core, {policy.memory_mib} MiB, {EST_OVERHEAD_S:.0f}s overhead each)")
        return 0
    if a.cmd == "teardown":
        from .backends.modal_backend import ModalBackend
        ids = asyncio.run(ModalBackend().teardown())
        print(f"terminated {len(ids)} sandbox(es)")
        return 0
    fn = {"exec": cmd_exec, "hostile": cmd_hostile, "bench": cmd_bench, "fairness": cmd_fairness}[a.cmd]
    return asyncio.run(fn(a, policy))


if __name__ == "__main__":
    sys.exit(main())
