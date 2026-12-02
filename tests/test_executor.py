import asyncio
import os
import time

import pytest

from sandbox_executor.backends.local import LocalBackend
from sandbox_executor.common.store import JsonlStore, read_jsonl
from sandbox_executor.hostile import CASES, evaluate, plant_canary
from sandbox_executor.policy import Policy, RejectedRequest, Request, classify, validate
from sandbox_executor.scheduler import FairScheduler, QueueFull
from sandbox_executor.service import Executor

FAST = Policy(timeout_s=2, memory_mib=256, max_output_bytes=10_000)


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ policy
def test_validate_rejects_unsafe_and_oversized_input():
    p = Policy(max_code_bytes=10, max_files=1, max_file_bytes=5)
    validate(Request("print(1)"), p)
    for bad in [Request("x" * 11), Request("1", files={"a": "1", "b": "2"}),
                Request("1", files={"../etc/passwd": ""}), Request("1", files={"/abs": ""}),
                Request("1", files={"big": "123456"}), Request("1", files={"main.py": ""}),
                Request("1", language="bash")]:
        with pytest.raises(RejectedRequest):
            validate(bad, p)


def test_classify_precedence():
    assert classify(timed_out=True, exit_code=137, stderr="") == "timeout"
    assert classify(timed_out=False, exit_code=137, stderr="") == "memory_limit"
    assert classify(timed_out=False, exit_code=1, stderr="...MemoryError") == "memory_limit"
    assert classify(timed_out=False, exit_code=None, stderr="", infra_error="boom") == "infra_error"
    assert classify(timed_out=False, exit_code=3, stderr="") == "nonzero_exit"
    assert classify(timed_out=False, exit_code=0, stderr="") == "ok"


def test_policy_from_file_rejects_unknown_keys(tmp_path):
    f = tmp_path / "p.json"
    f.write_text('{"timeout_s": 3, "block_network": false}')
    assert Policy.from_file(f).timeout_s == 3
    f.write_text('{"timeout": 3}')
    with pytest.raises(ValueError):
        Policy.from_file(f)


# ------------------------------------------------------------------ local backend
def test_local_backend_runs_code_with_files_and_scrubbed_env(monkeypatch):
    monkeypatch.setenv("MODAL_TOKEN_SECRET", "should-not-leak")
    req = Request("import os\nprint(open('data/in.txt').read(), os.environ.get('MODAL_TOKEN_SECRET'))\n"
                  "raise SystemExit(3)", files={"data/in.txt": "hello"})
    r = run(LocalBackend().run(req, FAST))
    assert r.stdout.strip() == "hello None" and r.exit_code == 3 and r.status == "nonzero_exit"
    assert r.duration_s is not None and r.duration_s < 2


@pytest.mark.parametrize("case", [c for c in CASES if not c.needs_real_isolation], ids=lambda c: c.name)
def test_hostile_case_ends_bounded_and_labeled(case):
    backend = LocalBackend()
    if case.name == "network_egress" and not backend.use_namespaces:
        pytest.skip("local double blocks network only with user namespaces")
    canary = plant_canary()
    t0 = time.perf_counter()
    r = run(backend.run(Request(case.code, tenant="t"), FAST))
    verdict = evaluate(case, r, canary, time.perf_counter() - t0, bound_s=FAST.timeout_s + 5)
    assert verdict["passed"], verdict


def test_fork_heavy_leaves_no_processes_behind():
    case = next(c for c in CASES if c.name == "fork_heavy")
    run(LocalBackend().run(Request(case.code), Policy(timeout_s=1)))
    time.sleep(0.3)
    left = [l for l in os.popen("ps -eo pid,ppid,stat,args").read().splitlines()
            if l.rstrip().endswith(" -I main.py")]  # the local backend's program processes
    assert not left, left


# ------------------------------------------------------------------ scheduler
def test_queue_full_is_backpressure():
    async def go():
        s = FairScheduler(capacity=1, tenant_cap=1, tenant_queue=1)
        blocker = asyncio.Event()

        async def job():
            await blocker.wait()
            return "done"
        t1 = asyncio.create_task(s.submit("a", job))   # runs
        await asyncio.sleep(0)
        t2 = asyncio.create_task(s.submit("a", job))   # queued
        await asyncio.sleep(0)
        with pytest.raises(QueueFull):
            await s.submit("a", job)                    # refused immediately
        blocker.set()
        assert (await t1)[0] == "done" and (await t2)[0] == "done"
        assert s.rejected == {"a": 1}
    run(go())


def test_tenant_cap_and_capacity_are_never_exceeded():
    async def go():
        s = FairScheduler(capacity=4, tenant_cap=2, tenant_queue=100)
        peak = {"total": 0, "a": 0, "b": 0}
        now = {"total": 0, "a": 0, "b": 0}

        def job(t):
            async def f():
                now[t] += 1; now["total"] += 1
                peak[t] = max(peak[t], now[t]); peak["total"] = max(peak["total"], now["total"])
                await asyncio.sleep(0.01)
                now[t] -= 1; now["total"] -= 1
            return f
        await asyncio.gather(*[s.submit(t, job(t)) for t in "ab" * 10])
        assert peak["a"] <= 2 and peak["b"] <= 2 and peak["total"] <= 4
    run(go())


def test_one_tenants_burst_does_not_delay_another():
    """Tenant A floods 200 jobs; tenant B's single job starts at once."""
    async def go():
        s = FairScheduler(capacity=8, tenant_cap=4, tenant_queue=1000)

        async def work():
            await asyncio.sleep(0.05)
        burst = [asyncio.create_task(s.submit("a", work)) for _ in range(200)]
        await asyncio.sleep(0.01)
        _, b_wait = await s.submit("b", work)
        await asyncio.gather(*burst)
        a_waits = [w for t, w in s.dispatch_log if t == "a"]
        assert b_wait < 0.005, b_wait
        assert max(a_waits) > 1.0  # A really was queued behind its own cap
    run(go())


def test_round_robin_bounds_wait_when_all_tenants_saturate():
    """With capacity 1 and three saturating tenants, dispatch alternates a,b,c,a,b,c..."""
    async def go():
        s = FairScheduler(capacity=1, tenant_cap=1, tenant_queue=100)

        async def work():
            await asyncio.sleep(0)
        tasks = [asyncio.create_task(s.submit(t, work)) for t in ["a"] * 6 + ["b"] * 3 + ["c"] * 3]
        await asyncio.gather(*tasks)
        order = "".join(t for t, _ in s.dispatch_log)
        assert order.startswith("abcabcabc"), order
    run(go())


def test_job_errors_reach_the_caller_and_free_the_slot():
    async def go():
        s = FairScheduler(capacity=1, tenant_cap=1, tenant_queue=10)

        async def bad():
            raise RuntimeError("x")

        async def good():
            return 1
        with pytest.raises(RuntimeError):
            await s.submit("a", bad)
        assert (await s.submit("a", good))[0] == 1
    run(go())


# ------------------------------------------------------------------ service
def test_executor_records_every_outcome(tmp_path):
    async def go():
        store = JsonlStore(tmp_path / "r.jsonl")
        ex = Executor(LocalBackend(), FAST, FairScheduler(2, 1, 0), store)
        ok, rej = await asyncio.gather(ex.execute(Request("print('hi')", tenant="a")),
                                       ex.execute(Request("x" * 200_000, tenant="b")))
        slow = asyncio.create_task(ex.execute(Request("import time; time.sleep(0.5)", tenant="c")))
        await asyncio.sleep(0.05)
        bp = await ex.execute(Request("print(1)", tenant="c"))
        await slow
        return ok, rej, bp
    ok, rej, bp = run(go())
    assert ok.status == "ok" and ok.stdout == "hi\n" and ok.queue_wait_s is not None
    assert rej.status == "rejected" and bp.status == "backpressure"
    recs = list(read_jsonl(tmp_path / "r.jsonl"))
    assert sorted(r["status"] for r in recs) == ["backpressure", "ok", "ok", "rejected"]
    assert all(r["policy"]["timeout_s"] == 2 for r in recs)


def test_shared_fifo_baseline_makes_b_wait_behind_a():
    from sandbox_executor.scheduler import SharedFifo

    async def go():
        s = SharedFifo(capacity=2)

        async def work():
            await asyncio.sleep(0.02)
        burst = [asyncio.create_task(s.submit("a", work)) for _ in range(20)]
        await asyncio.sleep(0.005)
        _, b_wait = await s.submit("b", work)
        await asyncio.gather(*burst)
        return b_wait
    assert run(go()) > 0.15  # ~ (20 jobs / 2 slots) * 20 ms behind A
