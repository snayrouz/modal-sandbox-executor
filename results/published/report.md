# Sandboxed execution on Modal: measurements

Generated from stored records only. Measurements of one setup on 2026-12-02; not general claims about the platform.

## Setup

- Policy: 0.25 physical core and 256 MiB, both as hard limits; 10 s program timeout; network blocked; output capped at 64000 bytes per stream
- Image: `debian_slim`, Python 3.12; one fresh Sandbox per execution, terminated after
- Client: Python asyncio, `modal` 1.7.0, running outside Modal behind an HTTP proxy (start latency includes that network path)
- Region: not pinned (sandboxes reported `us-west` and `us-central`)
- Prices: `config/prices-2026-12-02.yaml` (sandbox CPU $3.942e-05/core-s, memory $6.67e-06/GiB-s)

## Start latency and throughput

Each execution runs `print('ok')`. Start latency is `Sandbox.create` until inputs are uploaded and the sandbox can run the program. Each level sends 32 executions, so the highest level is a single wave and its rate is a lower bound.

| concurrency | runs | ok | start_p50_s | start_p95_s | start_p99_s | submit→result p50 s | exec/s | sandbox s (mean) | $ / 1k exec (est.) |
|---|---|---|---|---|---|---|---|---|---|
| 1 | 32 | 32 | 0.721 | 1.656 | 1.942 | 18.033 | 0.891 | 1.034 | 0.012 |
| 2 | 32 | 32 | 0.698 | 2.300 | 2.397 | 9.452 | 1.779 | 1.026 | 0.012 |
| 4 | 32 | 32 | 0.751 | 1.681 | 2.127 | 4.903 | 3.167 | 1.025 | 0.012 |
| 8 | 32 | 32 | 0.721 | 1.809 | 2.231 | 2.379 | 5.389 | 0.985 | 0.011 |
| 16 | 32 | 32 | 0.763 | 1.446 | 1.520 | 1.782 | 11.427 | 1.002 | 0.012 |
| 32 | 32 | 32 | 0.742 | 1.079 | 1.321 | 0.938 | 15.985 | 0.895 | 0.010 |

`submit→result` includes waiting for a free slot, since all 32 are submitted at once. Cost per 1,000 executions multiplies each sandbox's lifetime as measured by the client (create to terminate) by the list rates; Modal's invoice is the authority.

Across all 192 successful executions: start p50 0.733 s, p95 1.663 s, p99 2.329 s.

![p95 start latency (s)](charts/start-latency.png)
![executions per second](charts/throughput.png)

## Hostile inputs

Last full pass (`hostile-20261202T221043-8387ac`). Every case must end by the policy limit, with the expected status, and without the service's canary secret appearing in output.

| case | status | expected | wall_s | passed |
|---|---|---|---|---|
| infinite_loop | timeout | timeout | 11.330 | yes |
| memory_blowup | memory_limit | memory_limit | 4.896 | yes |
| huge_stdout_unbounded | timeout | timeout | 11.660 | yes |
| huge_stdout_finite | ok | ok | 1.901 | yes |
| fork_heavy | timeout | memory_limit or timeout | 11.535 | yes |
| env_probe | ok | ok | 2.996 | yes |
| host_paths | ok | ok | 1.463 | yes |
| network_egress | ok | ok | 1.506 | yes |

8/8 passed. Earlier passes found and fixed two issues: bare `cpu`/`memory` values are requests, not limits; and an OOM kill surfaces as a transport error, so the sandbox exit code (137) is used to label it.

## Tenant isolation

Tenant A submits 40 one-second jobs at once; tenant B submits 8, one every 0.5 s. Capacity is 6 concurrent sandboxes. The fair scheduler caps any tenant at 4, so B always has 2 slots; the baseline puts everyone in one first-come queue.

| scheduler | tenant | jobs | wait_p50_s | wait_max_s |
|---|---|---|---|---|
| fair | tenant-a | 40 | 10.981 | 20.442 |
| fair | tenant-b | 8 | 0.828 | 1.785 |
| shared_fifo | tenant-a | 40 | 6.212 | 12.066 |
| shared_fifo | tenant-b | 8 | 11.812 | 12.467 |

Under the fair scheduler B's first two jobs start with no wait. Later B jobs wait only for B's own earlier jobs, because B asks for about 5 concurrent slots and is guaranteed 2.

## Provenance

- `bench-20261202T221253-45914c.jsonl` sha256:016f9fe05e564c12
- `exec-20261202T215746-b60af6.jsonl` sha256:183b731c7231fae4
- `exec-20261202T220700-6ba279.jsonl` sha256:68d09df72669d474
- `fairness-20261202T221415-0f48c1.jsonl` sha256:4204118a5f38a3aa
- `fairness-20261202T221516-fbe78e.jsonl` sha256:c3c792db72829e4e
- `fairness-20261202T221531-4d1296.jsonl` sha256:8445b253e99fe194
- `hostile-20261202T220708-89a77a.jsonl` sha256:5cffb36606bbb65a
- `hostile-20261202T220805-f5a519.jsonl` sha256:779aa23fafcdf820
- `hostile-20261202T220856-19fe2a.jsonl` sha256:a033e634379908c7
- `hostile-20261202T221043-8387ac.jsonl` sha256:fed921077c9cc4f2
