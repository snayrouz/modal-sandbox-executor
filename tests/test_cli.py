import math
import os

from sandbox_executor import cli
from sandbox_executor.policy import Policy

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_exec_cost_uses_dated_prices_and_floors(monkeypatch):
    monkeypatch.chdir(ROOT)
    p = cli.prices()
    # 0.25 core, 256 MiB for 10 s
    want = 10 * (0.25 * p["cpu_per_core_second"] + 0.25 * p["memory_per_gib_second"])
    assert math.isclose(cli.exec_cost(10, Policy(cpu_cores=0.25, memory_mib=256)), want)
    # below the floor, the floor is billed
    assert cli.exec_cost(10, Policy(cpu_cores=0.01, memory_mib=16)) == cli.exec_cost(
        10, Policy(cpu_cores=0.125, memory_mib=128))


def test_estimate_and_local_runs_spend_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(ROOT)
    assert cli.main(["estimate", "--suite", "hostile"]) == 0
    assert "estimated $" in capsys.readouterr().out
    out = str(tmp_path)
    assert cli.main(["exec", "--backend", "local", "--out", out, "--code", "print(6*7)"]) == 0
    assert '"stdout": "42\\n"' in capsys.readouterr().out
