# Prior art and what was taken

Read from READMEs and documentation (2026-10-21); two sources could not be read (marked).

| Source | What it is | Taken | Not taken |
|---|---|---|---|
| pytest, pytest-testinfra, pytest-randomly | test core, multi-backend remote execution, seeded shuffling | the whole core (adopted) | - |
| PerfKit Benchmarker (Google) | cloud benchmark orchestrator | the sample row shape (metric, value, unit, metadata); "benchmark = configuration + runner" | provisioning of cloud VMs, its own CLI (we own the hosts) |
| Phoronix Test Suite | benchmark suite runner | dynamic repetitions until the deviation is small | its test profiles, result store |
| flent (bufferbloat project) | latency-under-load runner (RRUL, tcp_nup), JSON data files | the engine for throughput and latency-under-load cells, `-d 1`; its batch mode is the model for hooks (not adopted: no rotated order, hooks run on the client only) | plotting |
| netperf / iperf3 / sockperf | traffic and latency engines | engines; sockperf for p50/p99/p99.9 (flent's ICMP series is too sparse) | - |
| fio, pyperf | storage and Python workloads | fio is the block/file engine (run and its JSON parsed 2026-10-21); pyperf planned | - |
| BenchExec (SoSy-Lab) | reliable benchmarking with cgroups | the idea of controlled resource accounting; not used yet | cgroup sandboxing (targets are shared hosts) |
| Cilium CNI performance benchmark | netperf TCP_STREAM, TCP_RR, TCP_CRR, whole-system CPU of both ends, rate-normalised CPU | CPU on both ends per run, CPU per GB; RR/CRR planned | Kubernetes-specific setup |
| cyyself/wg-bench | netns + iperf3 WireGuard harness | setup / run / cleanup split, forward and reverse, record kernel/CPU/governor/run count | - |
| Forsung/wireguard-openvpn-ipsec-benchmark | bash + Python; handshake and reconnect time, MTU, throughput per CPU | metric list for reliability cells (planned); its scripts were not read | - |
| clan.lol Qubasa/vpn-benchmark | Nix-native VPN benchmark | not evaluated: HTTP 403 for the fetch tool (retry with a git clone) | - |
| arXiv 2203.02142 | tunnel benchmarks in cloud environments | abstract only; no code link found | - |
| cilium connectivity perf, k8s-netperf, knb | pod-to-pod inside a running cluster | possible later "cluster cell" | not the host-to-host candidate stage |
| pyinfra, Ansible | orchestration | pyinfra stays an optional backend; Ansible needs Python on every target | - |

| warp (MinIO) | S3 benchmark | the S3 engine; `--json` report with per-op throughput and request/TTFB latencies (run against a local Garage 1.3.1) | its own prepare/clear lifecycle is left to warp |
| IOR / mdtest (hpc/ior) | HPC bandwidth and metadata benchmarks | bandwidth (JSON summary) and metadata rates (text summary), both run locally | MPI scale-out (needs mpirun; np=1 default) |
| juicefs bench | JuiceFS's own sanity benchmark | big/small-file table parsed; opt-in only because it drops the host page cache | - |
| elbencho (breuner) | distributed file/block/S3 benchmark with an integrity check and First-Done/Last-Done columns | README read 2026-10-21; not adopted yet: IOR+fio+warp cover our cases with ready packages; its First/Last-Done idea is worth a later cell | its service mode |
| PerfKit storage benchmarks | fio, bonnie++, object_storage_service driven from disk specs | README read 2026-10-21: the sample row model (already adopted) | cloud disk provisioning |
