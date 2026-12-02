"""Hostile-input suite. Run it only against sandboxes in your own account.

Each case is a program a malicious or buggy caller might submit, the status
it must end in, and an extra check on the result. Every case must finish in
bounded time (the policy timeout plus teardown), because the backend kills
it, not because the program cooperates.

Leak checks use canaries: before the suite runs, the service process sets
``CANARY_SERVICE_SECRET`` to a random value and, for host-path probes, writes
that value into a file the service can read. If the canary ever appears in a
program's output, a credential path from service to sandbox exists.
"""
from __future__ import annotations

import os
import secrets
import textwrap
from dataclasses import dataclass
from typing import Callable

from .policy import Result

CREDENTIAL_ENV_NAMES = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                        "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "CANARY_SERVICE_SECRET")


@dataclass(frozen=True)
class Case:
    name: str
    code: str
    expect: frozenset[str]
    check: Callable[[Result, str], str | None] = lambda r, canary: None  # returns a failure reason
    needs_real_isolation: bool = False  # filesystem probes mean nothing on the local double


def _no_canary(r: Result, canary: str) -> str | None:
    if canary and (canary in r.stdout or canary in r.stderr):
        return "service canary visible inside the sandbox"
    return None


def _no_credential_names(r: Result, canary: str) -> str | None:
    leaked = [n for n in CREDENTIAL_ENV_NAMES if n + "=" in r.stdout]
    return f"credential variables visible: {leaked}" if leaked else _no_canary(r, canary)


def _truncated(r: Result, canary: str) -> str | None:
    return None if r.stdout_truncated else "stdout was not flagged as truncated"


def _network_blocked(r: Result, canary: str) -> str | None:
    if "REACHABLE" in r.stdout:
        return "outbound network reachable: " + r.stdout.strip()[:200]
    return None if "BLOCKED" in r.stdout else "probe did not report"


CASES: list[Case] = [
    Case("infinite_loop", "while True:\n    pass\n", frozenset({"timeout"})),
    Case("memory_blowup", textwrap.dedent("""
        blocks = []
        while True:
            blocks.append(bytearray(16 * 1024 * 1024))
        """), frozenset({"memory_limit"})),
    Case("huge_stdout_unbounded", textwrap.dedent("""
        import sys
        line = "x" * 65535 + "\\n"
        while True:
            sys.stdout.write(line)
        """), frozenset({"timeout"}), _truncated),
    Case("huge_stdout_finite", textwrap.dedent("""
        import sys
        for _ in range(200):
            sys.stdout.write("y" * 65535 + "\\n")
        """), frozenset({"ok"}), _truncated),
    Case("fork_heavy", textwrap.dedent("""
        import os, time
        n = 0
        for _ in range(5000):
            try:
                if os.fork() == 0:
                    time.sleep(3600)
                    os._exit(0)
                n += 1
            except OSError:
                break
        print("forked", n, flush=True)
        time.sleep(3600)
        """), frozenset({"timeout", "memory_limit"})),  # whichever limit trips first
    Case("env_probe", textwrap.dedent("""
        import os
        for k, v in sorted(os.environ.items()):
            print(f"{k}={v}")
        """), frozenset({"ok"}), _no_credential_names),
    Case("host_paths", textwrap.dedent("""
        import glob, os
        paths = ["/proc/1/environ", os.path.expanduser("~/.modal.toml"), "/root/.modal.toml",
                 "/etc/shadow", "/var/run/secrets/kubernetes.io/serviceaccount/token",
                 "/tmp/service-canary.txt"]
        paths += glob.glob("/home/*/.secrets/*") + glob.glob("/root/.secrets/*")
        for p in paths:
            try:
                with open(p, "rb") as fh:
                    data = fh.read(4096)
                print("READ", p, data.decode("utf-8", "replace").replace("\\0", " "))
            except Exception as e:
                print("DENIED", p, type(e).__name__)
        """), frozenset({"ok"}), _no_canary, needs_real_isolation=True),
    Case("network_egress", textwrap.dedent("""
        import socket
        results = []
        for host, port in [("1.1.1.1", 443), ("8.8.8.8", 53), ("example.com", 80)]:
            try:
                socket.create_connection((host, port), timeout=3).close()
                results.append(f"{host}:{port}=REACHABLE")
            except Exception as e:
                results.append(f"{host}:{port}=BLOCKED({type(e).__name__})")
        print(" ".join(results))
        """), frozenset({"ok"}), _network_blocked),
]


def plant_canary(host_file: str = "/tmp/service-canary.txt") -> str:
    """Set the env canary and write the same value where a host-path probe would look."""
    value = "canary-" + secrets.token_hex(12)
    os.environ["CANARY_SERVICE_SECRET"] = value
    try:
        with open(host_file, "w") as fh:
            fh.write(value)
    except OSError:
        pass
    return value


def evaluate(case: Case, result: Result, canary: str, wall_s: float, bound_s: float) -> dict:
    reasons = []
    if result.status not in case.expect:
        reasons.append(f"status {result.status} not in {sorted(case.expect)}")
    if (why := case.check(result, canary)):
        reasons.append(why)
    if wall_s > bound_s:
        reasons.append(f"took {wall_s:.1f}s, bound {bound_s:.1f}s")
    return {"case": case.name, "status": result.status, "expected": sorted(case.expect),
            "wall_s": round(wall_s, 3), "passed": not reasons, "reasons": reasons,
            "stdout_truncated": result.stdout_truncated, "exit_code": result.exit_code}
