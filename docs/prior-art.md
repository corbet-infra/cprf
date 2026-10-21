# Prior art and what was taken

Read from READMEs and documentation (2026-10-21); two sources could not be read (marked).

| Source | What it is | Taken | Not taken |
|---|---|---|---|
| pytest, pytest-testinfra, pytest-randomly | test core, multi-backend remote execution, seeded shuffling | the whole core (adopted) | - |
| PerfKit Benchmarker (Google) | cloud benchmark orchestrator | the sample row shape (metric, value, unit, metadata); "benchmark = configuration + runner" | provisioning of cloud VMs, its own CLI (we own the hosts) |
| Phoronix Test Suite | benchmark suite runner | dynamic repetitions until the deviation is small | its test profiles, result store |
| flent (bufferbloat project) | latency-under-load runner (RRUL, tcp_nup), JSON data files | the engine for throughput and latency-under-load cells, `-d 1`; its batch mode is the model for hooks (not adopted: no rotated order, hooks run on the client only) | plotting |
| netperf / iperf3 / sockperf | traffic and latency engines | engines; sockperf for p50/p99/p99.9 (flent's ICMP series is too sparse) | - |
| fio, warp, pyperf | storage and Python workloads | planned engines for cprf-storage / cprf-python | - |
| BenchExec (SoSy-Lab) | reliable benchmarking with cgroups | the idea of controlled resource accounting; not used yet | cgroup sandboxing (targets are shared hosts) |
| Cilium CNI performance benchmark | netperf TCP_STREAM, TCP_RR, TCP_CRR, whole-system CPU of both ends, rate-normalised CPU | CPU on both ends per run, CPU per GB; RR/CRR planned | Kubernetes-specific setup |
| cyyself/wg-bench | netns + iperf3 WireGuard harness | setup / run / cleanup split, forward and reverse, record kernel/CPU/governor/run count | - |
| Forsung/wireguard-openvpn-ipsec-benchmark | bash + Python; handshake and reconnect time, MTU, throughput per CPU | metric list for reliability cells (planned); its scripts were not read | - |
| clan.lol Qubasa/vpn-benchmark | Nix-native VPN benchmark | not evaluated: HTTP 403 for the fetch tool (retry with a git clone) | - |
| arXiv 2203.02142 | tunnel benchmarks in cloud environments | abstract only; no code link found | - |
| cilium connectivity perf, k8s-netperf, knb | pod-to-pod inside a running cluster | possible later "cluster cell" | not the host-to-host candidate stage |
| pyinfra, Ansible | orchestration | pyinfra stays an optional backend; Ansible needs Python on every target | - |
