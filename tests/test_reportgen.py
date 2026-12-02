import json
import os

from sandbox_executor import reportgen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _rec(**kw):
    base = {"run_id": "r1", "ts": 1796250000.0, "target": "modal", "backend": "modal", "type": "execution",
            "tenant": "bench", "status": "ok", "start_latency_s": 0.5, "total_s": 1.0,
            "billed_seconds": 2.0, "policy": {"cpu_cores": 0.25, "memory_mib": 256, "timeout_s": 10,
                                              "max_output_bytes": 64000}}
    return {**base, **kw}


def test_report_rebuilds_from_records_and_prices(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    raw = tmp_path / "raw.jsonl"
    recs = [_rec(request_id=f"L1-{i}") for i in range(4)]
    recs.append({"run_id": "r1", "ts": 1796250000.0, "type": "bench_level", "backend": "modal",
                 "level": 1, "exec_per_s": 2.0})
    recs.append(_rec(request_id="local-x", backend="local", target="local", run_id="r2"))
    raw.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    text = reportgen.generate(str(raw), str(tmp_path / "out")).read_text()
    assert "| 1 | 4 | 4 |" in text  # local record excluded
    p = reportgen._cost_rates()
    per = 2.0 * (0.25 * p["cpu_per_core_second"] + 0.25 * p["memory_per_gib_second"])
    assert f"{per * 1000:,.3f}" in text
    assert "sha256:" in text
