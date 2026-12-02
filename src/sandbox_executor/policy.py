"""Execution policy and result classification.

A ``Policy`` is plain config: resource limits for one execution plus the caps
the service enforces on what goes in and what comes out. ``validate`` rejects
a request before any sandbox is created (no spend on bad input);
``classify`` turns raw backend facts into one status label.

Status labels, in precedence order:

- ``rejected``        request broke an input limit; nothing ran
- ``timeout``         wall-clock limit reached; process killed
- ``memory_limit``    killed for exceeding memory (OOM kill / MemoryError, or
                      the whole sandbox died with 137 while the program ran)
- ``infra_error``     the backend failed to create or talk to the sandbox
- ``nonzero_exit``    program ran and exited non-zero
- ``ok``              exited 0

``stdout_truncated`` / ``stderr_truncated`` are separate flags: a program can
succeed and still have its output capped.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ENTRYPOINT = "main.py"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-/]{1,200}$")


@dataclass(frozen=True)
class Policy:
    cpu_cores: float = 0.25           # Modal bills physical cores; 1 core = 2 vCPU
    memory_mib: int = 256
    timeout_s: int = 10               # wall clock for the user program
    max_output_bytes: int = 64_000    # per stream, after which output is cut
    block_network: bool = True
    max_code_bytes: int = 100_000
    max_file_bytes: int = 1_000_000   # per input file
    max_total_input_bytes: int = 2_000_000
    max_files: int = 20
    max_processes: int = 64           # local backend only (RLIMIT_NPROC)

    @classmethod
    def from_file(cls, path: str | os.PathLike) -> "Policy":
        text = Path(path).read_text()
        if str(path).endswith((".yaml", ".yml")):
            import yaml
            data = yaml.safe_load(text) or {}
        else:
            data = json.loads(text)
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"unknown policy keys: {sorted(unknown)}")
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Request:
    code: str
    files: dict[str, str] = field(default_factory=dict)  # relative path -> text
    tenant: str = "default"
    request_id: str | None = None
    language: str = "python"


@dataclass
class Result:
    request_id: str
    tenant: str
    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    duration_s: float | None          # program run time inside the sandbox
    start_latency_s: float | None     # create call -> sandbox ready to exec
    queue_wait_s: float | None        # submit -> dispatched (set by the scheduler)
    total_s: float | None             # submit -> result
    backend: str
    sandbox_id: str | None = None
    error: str | None = None
    billed_seconds: float | None = None  # sandbox lifetime used for cost
    sandbox_exit: int | None = None      # exit code of the whole sandbox, if it died during the run

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


class RejectedRequest(ValueError):
    pass


def validate(req: Request, policy: Policy) -> None:
    if req.language != "python":
        raise RejectedRequest(f"unsupported language {req.language!r}")
    if len(req.code.encode()) > policy.max_code_bytes:
        raise RejectedRequest(f"code exceeds {policy.max_code_bytes} bytes")
    if len(req.files) > policy.max_files:
        raise RejectedRequest(f"more than {policy.max_files} files")
    total = len(req.code.encode())
    for name, content in req.files.items():
        if not _SAFE_NAME.match(name) or name.startswith("/") or ".." in name.split("/"):
            raise RejectedRequest(f"unsafe file name {name!r}")
        if name == ENTRYPOINT:
            raise RejectedRequest(f"{ENTRYPOINT} is reserved for the code field")
        size = len(content.encode())
        if size > policy.max_file_bytes:
            raise RejectedRequest(f"file {name!r} exceeds {policy.max_file_bytes} bytes")
        total += size
    if total > policy.max_total_input_bytes:
        raise RejectedRequest(f"inputs exceed {policy.max_total_input_bytes} bytes in total")


def cap(data: bytes, limit: int) -> tuple[str, bool]:
    """Decode at most ``limit`` bytes; report whether anything was cut."""
    return data[:limit].decode("utf-8", "replace"), len(data) > limit


MEMORY_MARKERS = ("MemoryError", "Cannot allocate memory", "Killed")


def classify(*, timed_out: bool, exit_code: int | None, stderr: str,
             infra_error: str | None = None, oom_killed: bool = False) -> str:
    if timed_out:
        return "timeout"
    if oom_killed or (exit_code in (137, -9) and not timed_out) or \
            (exit_code not in (0, None) and any(m in stderr[-2000:] for m in MEMORY_MARKERS[:2])):
        return "memory_limit"
    if infra_error:
        return "infra_error"
    if exit_code == 0:
        return "ok"
    return "nonzero_exit"
