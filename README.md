# cprf

A modular, versioned benchmark runner on **pytest**. General by design: network, storage and Python-workload packages share one core.

```sh
uv tool install cprf-network                      # or: pip install cprf-network
cat > inv.toml <<'T'
[hosts.a]
spec = "ssh://root@192.0.2.1"
[hosts.b]
spec = "ssh://root@192.0.2.2"
T
pytest --pyargs cprf_network.suites.throughput --cprf-inventory inv.toml --cprf-profile quick \
       --cprf-results out.jsonl --net-a a --net-b b --cprf-lock mysite && cprf report out.jsonl
```

Python is needed on the controller only. Targets need a shell (ssh by default; any pytest-testinfra backend works: paramiko, ansible, local, docker, podman, kubectl).

| Part | Role | Source |
|---|---|---|
| matrix, parametrisation, fixtures | pytest | adopted |
| remote execution | pytest-testinfra backends (pyinfra optional) | adopted |
| shuffled, seeded order | pytest-randomly | adopted |
| engines | iperf3, flent/netperf, sockperf (network); fio, warp, IOR, mdtest, juicefs bench (storage); pyperf (python, planned) | adopted |
| site lock, validity rules, teardown journal, verify-clean, tool providers, JSONL results, report | `cprf` core | own, see [docs/architecture.md](docs/architecture.md) |
| tunnel / NIC candidates | `cprf-network` | own |
| storage targets (dir, block, S3, JuiceFS, GeeseFS, RBD, CephFS), netem link condition, acked-write integrity workload, kill-by-PID helper | `cprf-storage`, see [its README](packages/cprf-storage/README.md) | own |

Packages: `cprf` (core plugin), `cprf-network`, `cprf-storage` and `cprf-python` (skeleton). Licence: LGPL-3.0-or-later (importing as a library is allowed).
Prior art and what was taken from each: [docs/prior-art.md](docs/prior-art.md).

Development: `uv sync && uv run ruff check . && uv run mypy && uv run pytest`.
