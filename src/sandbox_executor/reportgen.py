"""Rebuild the results report from stored JSONL only (no Modal calls).

    PYTHONPATH=src python -m sandbox_executor.reportgen 'results/raw/*.jsonl' results/published
"""
from __future__ import annotations

import hashlib
import sys
import time
from collections import defaultdict
from pathlib import Path

from .common.metrics import percentile, summarize
from .common.report import fmt, line_chart, markdown_table
from .common.store import _expand, read_jsonl


def _cost_rates() -> dict:
    import yaml
    return yaml.safe_load(Path("config/prices-2026-12-02.yaml").read_text())["sandbox"]


def per_exec_cost(rec: dict, p: dict) -> float:
    pol = rec.get("policy") or {}
    cores = max(pol.get("cpu_cores", 0.25), p["min_cores"])
    gib = max(pol.get("memory_mib", 256) / 1024, p["min_memory_gib"])
    return (rec.get("billed_seconds") or 0) * (cores * p["cpu_per_core_second"] + gib * p["memory_per_gib_second"])


def generate(inputs: str, out_dir: str) -> Path:
    files = _expand(inputs)
    recs = list(read_jsonl(files))
    p = _cost_rates()
    out = Path(out_dir)
    (out / "charts").mkdir(parents=True, exist_ok=True)
    modal_runs = {r["run_id"] for r in recs if r.get("target") == "modal" or r.get("backend") == "modal"}
    ex = [r for r in recs if r.get("type") == "execution" and r["run_id"] in modal_runs and r.get("backend") == "modal"]
    dates = sorted({time.strftime("%Y-%m-%d", time.gmtime(r["ts"])) for r in ex})
    pol = (ex[0].get("policy") if ex else {}) or {}

    lines = ["# Sandboxed execution on Modal: measurements", "",
             f"Generated from stored records only. Measurements of one setup on {', '.join(dates)}; "
             "not general claims about the platform.", "",
             "## Setup", "",
             f"- Policy: {pol.get('cpu_cores')} physical core and {pol.get('memory_mib')} MiB, both as hard limits; "
             f"{pol.get('timeout_s')} s program timeout; network blocked; output capped at "
             f"{pol.get('max_output_bytes')} bytes per stream",
             "- Image: `debian_slim`, Python 3.12; one fresh Sandbox per execution, terminated after",
             "- Client: Python asyncio, `modal` 1.7.0, running outside Modal behind an HTTP proxy "
             "(start latency includes that network path)",
             "- Region: not pinned (sandboxes reported `us-west` and `us-central`)",
             f"- Prices: `config/prices-2026-12-02.yaml` (sandbox CPU ${p['cpu_per_core_second']}/core-s, "
             f"memory ${p['memory_per_gib_second']}/GiB-s)", ""]

    # ---------------------------------------------------------------- throughput
    bench_runs = {r["run_id"] for r in recs if r.get("type") == "bench_level" and r.get("backend") == "modal"}
    levels = sorted([r for r in recs if r.get("type") == "bench_level" and r["run_id"] in bench_runs],
                    key=lambda r: r["level"])
    rows = []
    for lv in levels:
        xs = [r for r in ex if r["run_id"] == lv["run_id"] and r["request_id"].startswith(f"L{lv['level']}-")]
        ok = [r for r in xs if r["status"] == "ok"]
        s = summarize(r["start_latency_s"] for r in ok)
        cost = sum(per_exec_cost(r, p) for r in xs)
        rows.append({"concurrency": lv["level"], "runs": len(xs), "ok": len(ok),
                     "start_p50_s": s["p50"], "start_p95_s": s["p95"], "start_p99_s": s["p99"],
                     "e2e_p50_s": percentile([r["total_s"] for r in ok], 50),
                     "exec_per_s": lv["exec_per_s"],
                     "billed_s_mean": sum(r["billed_seconds"] or 0 for r in xs) / len(xs) if xs else None,
                     "usd_per_1k": cost / len(xs) * 1000 if xs else None})
    if rows:
        allok = [r for r in ex if r["run_id"] in bench_runs and r["status"] == "ok"]
        s = summarize(r["start_latency_s"] for r in allok)
        lines += ["## Start latency and throughput", "",
                  "Each execution runs `print('ok')`. Start latency is `Sandbox.create` until inputs are "
                  "uploaded and the sandbox can run the program. Each level sends 32 executions, so the "
                  "highest level is a single wave and its rate is a lower bound.", "",
                  markdown_table(rows, headers={"usd_per_1k": "$ / 1k exec (est.)", "exec_per_s": "exec/s",
                                                "billed_s_mean": "sandbox s (mean)",
                                                "e2e_p50_s": "submit→result p50 s"}),
                  "`submit→result` includes waiting for a free slot, since all 32 are submitted at "
                  "once. Cost per 1,000 executions multiplies each sandbox's lifetime as measured by the "
                  "client (create to terminate) by the list rates; Modal's invoice is the authority.", "",
                  f"Across all {s['n']} successful executions: start p50 {fmt(s['p50'])} s, "
                  f"p95 {fmt(s['p95'])} s, p99 {fmt(s['p99'])} s.", ""]
        for key, label, fname in [("start_p95_s", "p95 start latency (s)", "start-latency"),
                                  ("exec_per_s", "executions per second", "throughput")]:
            png = line_chart({"modal": [(r["concurrency"], r[key]) for r in rows]},
                             out / "charts" / f"{fname}.png", f"{label} vs concurrency", "concurrency", label, logx=True)
            if png:
                lines.append(f"![{label}](charts/{png.name})")
        lines.append("")

    # ---------------------------------------------------------------- hostile
    verdict_runs = sorted({r["run_id"] for r in recs if r.get("type") == "hostile_verdict" and r.get("backend") == "modal"})
    if verdict_runs:
        last = verdict_runs[-1]
        vs = [r for r in recs if r.get("type") == "hostile_verdict" and r["run_id"] == last]
        lines += ["## Hostile inputs", "",
                  f"Last full pass (`{last}`). Every case must end by the policy limit, with the expected "
                  "status, and without the service's canary secret appearing in output.", "",
                  markdown_table([{"case": v["case"], "status": v["status"], "expected": " or ".join(v["expected"]),
                                   "wall_s": v["wall_s"], "passed": v["passed"]} for v in vs]),
                  f"{sum(v['passed'] for v in vs)}/{len(vs)} passed. Earlier passes found and fixed two "
                  "issues: bare `cpu`/`memory` values are requests, not limits; and an OOM kill surfaces as "
                  "a transport error, so the sandbox exit code (137) is used to label it.", ""]

    # ---------------------------------------------------------------- fairness
    fr = [r for r in recs if r.get("type") == "fairness" and r["run_id"] in modal_runs]
    if fr:
        frows = []
        for f in fr:
            xs = [r for r in ex if r["run_id"] == f["run_id"]]
            for t in ("tenant-a", "tenant-b"):
                w = [r["queue_wait_s"] for r in xs if r["tenant"] == t]
                frows.append({"scheduler": f.get("scheduler", "fair"), "tenant": t, "jobs": len(w),
                              "wait_p50_s": percentile(w, 50), "wait_max_s": max(w) if w else None})
        lines += ["## Tenant isolation", "",
                  "Tenant A submits 40 one-second jobs at once; tenant B submits 8, one every 0.5 s. "
                  "Capacity is 6 concurrent sandboxes. The fair scheduler caps any tenant at 4, so B always "
                  "has 2 slots; the baseline puts everyone in one first-come queue.", "",
                  markdown_table(sorted(frows, key=lambda r: (r["scheduler"], r["tenant"]))),
                  "Under the fair scheduler B's first two jobs start with no wait. Later B jobs wait only "
                  "for B's own earlier jobs, because B asks for about 5 concurrent slots and is "
                  "guaranteed 2.", ""]

    lines += ["## Provenance", ""] + [f"- `{f.name}` sha256:{hashlib.sha256(f.read_bytes()).hexdigest()[:16]}"
                                      for f in files]
    path = out / "report.md"
    path.write_text("\n".join(lines) + "\n")
    return path


if __name__ == "__main__":
    print(generate(sys.argv[1] if len(sys.argv) > 1 else "results/raw/*.jsonl",
                   sys.argv[2] if len(sys.argv) > 2 else "results/published"))
