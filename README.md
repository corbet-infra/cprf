# cprf

<!-- ccid:security:begin (rendered by ccid render; do not edit by hand) -->
**Security and dependencies:** watched by Renovate (with OSV vulnerability alerts); an update is merged only when its tests pass. See the [security policy](SECURITY.md).
<!-- ccid:security:end -->

A modular benchmark runner built on **pytest**. Remote targets are reached through
pytest-testinfra backends; every setup step registers its undo in a journal on the target
before it runs, so teardown is defined even when the controller is killed. Repetition-based
cells apply a pre-run background check, retry discarded runs and stop when their spread
converges; every number is written as a JSON Lines sample with the run, host and tool
metadata needed to reproduce it. The repository is a uv workspace of four packages: a core
plugin and network, storage and (skeleton) Python-workload extensions.

## Packages

| Package | Role | pytest entry point |
|---|---|---|
| `cprf` | core: site lock, validity rules, teardown journal, verify-clean, tool providers, results, report, `cprf` command | `cprf.plugin` |
| `cprf-network` | link fixtures (plain, tunnels, NAT, IPv6, MPTCP), `iperf3`/`flent`/`sockperf` workloads, throughput/latency/CPU cells; suite `cprf_network.suites.throughput` | `cprf_network.plugin` |
| `cprf-storage` | storage targets, storage stacks, `tc netem` link condition, `fio`/`warp`/IOR/mdtest/juicefs-bench workloads, acked-write integrity; suites under `cprf_storage.suites` | `cprf_storage.plugin` |
| `cprf-python` | skeleton; planned engines: `pyperf` | none |

`cprf-network`, `cprf-storage` and `cprf-python` also declare a `[project.entry-points.cprf]`
entry (`network`, `storage`, `python`), and the core declares an optional `pyinfra` extra
(`pyinfra>=3`). All suites write the same sample shape, and one `cprf report` aggregates any
of their result files. The core parametrises the shared `rep` fixture once per cell, so the
network and storage plugins can be loaded in one session.

Requirements: Python 3.12 or newer on the controller. A target needs a shell; the tools a
chosen workload uses must exist there or be resolvable by the tool provider (a pinned
static binary, the system package, or a Nix flake reference). `ssh`, `safe-ssh`,
`paramiko`, `ansible`, `local`, `docker` and `kubectl` backend specs are accepted by
`Host`.

## Minimal example

```sh
# in a checkout of the workspace
uv sync

cat > inv.toml <<'T'
[hosts.a]
spec = "ssh://root@192.0.2.10"
[hosts.b]
spec = "ssh://root@192.0.2.11"
T

uv run pytest --pyargs cprf_network.suites.throughput \
    --cprf-inventory inv.toml --cprf-profile quick \
    --cprf-results out.jsonl --cprf-lock example-site \
    --net-a a --net-b b

uv run cprf report out.jsonl
```

`--cprf-profile quick` runs `tcp_nup` and `rrul` only, with one repetition of 5 s. Without
`--net-tests` the default set is `tcp_nup,tcp_ndown,rrul,lat`. The report is markdown; add
`--format csv` for CSV.

A storage run uses a target file instead:

```sh
cat > storage.toml <<'T'
[targets.scratch]
kind = "dir"
host = "a"
path = "/mnt/test"

[targets.bucket]
kind = "s3"
host = "a"
endpoint = "https://s3.example.org"
region = "us-east-1"
T

uv run pytest --pyargs cprf_storage.suites.files \
    --cprf-inventory inv.toml --sto-config storage.toml \
    --cprf-results out.jsonl --cprf-lock example-site \
    --sto-jobs seqread,randread4k
uv run cprf report out.jsonl
```

The S3 target reads credentials from `CPRF_S3_ACCESS_KEY` and `CPRF_S3_SECRET_KEY` in the
controller environment (the variable names are configurable).

## Core interface (`cprf`)

### `cprf` command

| Command | Argument / option | Default | Meaning |
|---|---|---|---|
| `cprf run network` | `A B` | required | inventory names of the client and the server node |
| `cprf run storage` | `SUITE` | required | module below `cprf_storage.suites`, for example `objects`, `files` or `integrity` |
| `cprf run storage` | `--config FILE` | required | storage target file |
| `cprf run` | `--inventory FILE` | required | inventory TOML |
| `cprf run` | `--profile NAME` | required | `quick`, `decide` or `fast` |
| `cprf run` | `--lock NAME` | required | site lock name |
| `cprf run` | `--results FILE` | required | JSON Lines file for the samples |
| `cprf run` | `--owner OWNER` | `CPRF_OWNER` | owner prefix written to the lock (without either, the plugin's own fallback `cprf`) |
| `cprf run` | `--lock-dir DIR` | the plugin's default | directory of the site locks |
| `cprf run` | `--nixpkgs REF` | the suite's default | flake reference the tool provider builds from; pin a revision for reproducible tool versions |
| `cprf cleanup` | `--inventory FILE` | required | inventory TOML; every leftover journal on every listed host is replayed |
| `cprf cleanup` | `--state-dir DIR` | `/run/cprf` | journal directory to scan on the targets (a host entry's `state_dir` wins) |
| `cprf lock` | `ACTION` | required | `take`, `release` or `status` |
| `cprf lock` | `NAME` | required | site lock name |
| `cprf lock` | `--owner OWNER` | `cprf` | owner prefix written to the lock line |
| `cprf lock` | `--lock-dir DIR` | `CPRF_LOCK_DIR` or `~/.local/state/cprf/locks` | directory of the site locks |
| `cprf report` | `RESULTS` | required | results JSONL file |
| `cprf report` | `--format FORMAT` | `markdown` | `markdown` or `csv` |

`cprf run` is the pytest command line of a suite, built the same way every time: it runs
`python -m pytest --pyargs cprf_network.suites.throughput` (or `cprf_storage.suites.<SUITE>`)
with the matching `--cprf-*` and `--net-*` or `--sto-*` options, and keeps the console log
(`<results>.<UTC timestamp>.log`) and the JUnit XML (`<results>.<UTC timestamp>.junit.xml`) next to
the results file. Everything after a lone `--` is passed to pytest unchanged, and the exit code is
pytest's. The results directory is created when missing. The suite packages (`cprf-network`,
`cprf-storage`) must be installed in the same environment.

```sh
uv run cprf run network a b --inventory inv.toml --profile quick --lock example-site \
    --results out/net.jsonl -- --net-tests=lat
uv run cprf run storage files --config storage.toml --inventory inv.toml --profile quick \
    --lock example-site --results out/files.jsonl -- --sto-jobs seqread
```

`cprf lock take` prints the owner line and exits 1 when the lock is held. `release` only
removes a lock whose owner line belongs to `--owner`. `status` prints `held: <line>` or
`free`.

### pytest options

| Option | Default | Meaning |
|---|---|---|
| `--cprf-inventory FILE` | none | TOML file with `[hosts.NAME]` entries |
| `--cprf-results FILE` | none | JSON Lines file for the samples |
| `--cprf-profile NAME` | `decide` | `quick`, `decide` or `fast` |
| `--cprf-lock NAME` | none | site lock taken at session start, released after teardown and verify |
| `--cprf-lock-dir DIR` | `CPRF_LOCK_DIR` or `~/.local/state/cprf/locks` | directory of the site locks |
| `--cprf-owner OWNER` | none | owner prefix written to the lock (falls back to `cprf`) |
| `--cprf-state-dir DIR` | `/run/cprf` | journal directory on the targets |
| `--cprf-undo-timeout N` | `180` | seconds one teardown command may take (then TERM, 5 s later KILL) |
| `--cprf-bg-seconds N` | the profile's | length of the pre-run background window |
| `--cprf-keep` | off | skip teardown on purpose; the journal stays for `cprf cleanup` |
| `--cprf-no-verify` | off | skip the before/after verify-clean diff |

### Profiles

| Name | `n_min` | `n_max` | spread | duration (s) | background (s) | omit (s) | max busy/vCPU | max background share |
|---|---|---|---|---|---|---|---|---|
| `quick` | 1 | 1 | 1.00 | 5 | 5 | 2 | 0.5 | 2 % |
| `decide` | 3 | 5 | 0.10 | 10 | 10 | 2 | 0.5 | 2 % |
| `fast` | 2 | 3 | 0.05 | 4 | 2 | 0.5 | 0.5 | 2 % |

Repetitions stop when `n_min` is reached and the relative spread (max-min)/mean is within
the threshold, or at `n_max`. A run is discarded and retried when the host is busier than
`max busy/vCPU` or when background traffic exceeds the share of the measured rate.

### Markers and fixtures

| Name | Kind | Meaning |
|---|---|---|
| `cprf_cell` | marker | marks a benchmark cell |
| `cprf_last` | marker | the test runs after every other test of the session, whatever order pytest-randomly chose |
| `cprf` | session fixture | yields the `Cprf` session; on finish replays the journals, runs verify-clean and releases the lock, then fails the session if leftovers remain |

The `Cprf` object provides `host(name)`, `journal(name)`, `tool(host, ToolSpec)`,
`meta(request)`, `record(request, metric, value, unit, **extra)`, `add_facts(host, facts)`,
`manifest()`, `finish()`, plus `run_id`, `profile`, `sink`, `hosts`, `inventory` and
`problems`.

### Inventory file

`[hosts.NAME]` tables. Keys read by the core and the packages:

| Key | Type | Meaning |
|---|---|---|
| `spec` | string, required | any testinfra backend spec, e.g. `ssh://root@192.0.2.10` |
| `backend_args` | table | keyword arguments passed to `testinfra.get_host` (e.g. ssh options) |
| `state_dir` | string | journal directory on that host; default `/run/cprf` |
| `snapshot_ignore` | list of regex | lines the verify-clean diff skips |
| `labels` | table | copied into every sample's metadata |
| `nic_map` | table | logical NIC name to device name on this host |
| `addr` | table | logical NIC name to address; used instead of the discovered address |
| `tool_paths` | table | tool name to path, when the inventory delivers a tool itself |
| `fw_open` | list of `[do, undo]` | site firewall templates with `{peer}`, journaled |
| `behind_nat` | bool | WireGuard: never an endpoint; persistent keepalive |
| `backbone` | string | address a storage stack's daemons listen on |
| `data_root` | string | base directory for a storage stack's run data |
| `mount_root` | string | base directory for storage mountpoints; default `/run/cprf-mnt` |

Every `ssh://` and `safe-ssh://` target gets `ServerAliveInterval=15` and
`ServerAliveCountMax=4` unless the inventory's `ssh_extra_args` sets them itself; a
ControlMaster path is added for `ssh://` targets.

### Results and report

A sample is one JSON line with `metric`, `value`, `unit`, `metadata` and `timestamp`. Its
metadata carries `run_id`, `test_id`, `cell`, `test_version` (hash of test source and
parameters), `revisions`, `profile`, `seed`, `tools`, `host_facts`, `host_labels`,
`repetition` and `discarded`, plus any extra keys a cell supplies.

The session writes one `manifest` sample (run id, revisions, profile, full host facts and
resolved tools) and, unless `--cprf-no-verify` is set, one `verify_clean` sample
(`1.0` clean, `0.0` with problems listed). `cprf report` aggregates every other metric per
cell: `cell`, `metric`, `unit`, `mean`, `min`, `max`, `n`, `discarded`.

### Environment variables

| Variable | Meaning |
|---|---|
| `CPRF_LOCK_DIR` | default directory of the site locks |
| `CPRF_OWNER` | default `--owner` of `cprf run` |
| `CPRF_S3_ACCESS_KEY` | default access key for an `s3` target |
| `CPRF_S3_SECRET_KEY` | default secret key for an `s3` target |
| `CPRF_<STACK>_ACCESS_KEY` | access key a stack generates for its targets |
| `CPRF_<STACK>_SECRET_KEY` | secret key a stack generates for its targets |
| `CPRF_<STACK>_META` | metadata URL a stack generates (Valkey / JuiceFS) |
| `CPRF_<STACK>_ADMIN_KEY` | Ceph admin key a Ceph stack generates |

`<STACK>` is the stack name uppercased with `-` replaced by `_`.

### Public library items

| Module | Items |
|---|---|
| `cprf` | `Host`, `open_host`, `Journal`, `Sample`, `Sink` |
| `cprf.host` | `Host.run`, `Host.run_stdin`, `Host.sh`, `Host.exists`, `Host.facts`, `ssh_extra_args`, `Result`, `SSH_KEEPALIVE` |
| `cprf.journal` | `Journal` (`undo`, `step`, `mark`, `rollback`, `replay`, `replay_level`, `at_level`), `replay_all`, `cleanup_many`, `cleanup_all`, `leftovers`, `CLIENT`, `DEFAULT`, `STACK` |
| `cprf.lock` | `SiteLock`, `LockHeld`, `DEFAULT_LOCK_DIR` |
| `cprf.results` | `Sample`, `Sink`, `read` |
| `cprf.report` | `aggregate`, `render` |
| `cprf.runner` | `RunSpec`, `run`, `pytest_args`, `session_stem`, `stream` |
| `cprf.validity` | `Profile`, `PROFILES`, `converged`, `rel_spread`, `background_ok`, `measure_valid` |
| `cprf.tools` | `ToolSpec`, `Resolved`, `resolve` |
| `cprf.snapshot` | `take`, `diff` |
| `cprf.session` | `Cprf` |

## `cprf-network`

### Options

| Option | Default | Meaning |
|---|---|---|
| `--net-a NAME` | none | inventory name of the client node (A) |
| `--net-b NAME` | none | inventory name of the server node (B) |
| `--net-nics LIST` | `ens18,ens19` | NICs of the link, comma separated |
| `--net-candidates LIST` | `plain::both,geneve:1:both,kernel-wg:2:both,wireguard-go:2:both,ipsec:2:both,snat::ens18` | candidates as `name:tunnels-per-nic:nic[:balance]` |
| `--net-streams N` | `8` | traffic streams per target |
| `--net-tests LIST` | `tcp_nup,tcp_ndown,rrul,lat` | cells to run, comma separated |
| `--net-tuning LIST` | empty | host tuning for the whole run: `cc:<algorithm>`, `udpgro`, `espoffload` |
| `--net-nixpkgs REF` | `nixpkgs` | flake reference the tool provider builds from |

NIC addresses come from the inventory's `addr.<nic>` or are discovered from `ip -4 -o addr
show` on `nic_map.<nic>` (or the NIC name itself). `--net-tuning` changes
`net.ipv4.tcp_congestion_control` (`cc:`), `rx-udp-gro-forwarding` (`udpgro`) or loads
`esp4_offload` (`espoffload`) and journals the previous value.

### Candidates

A candidate spec is `name:tunnels:nic[:balance]`; `balance` is `ecmp` or `fanout` and
defaults to the technology's own. One build of a tunnel technology exists at a time and is
grown as needed; variants re-point the traffic without rebuilding.

| Name | What is set up | MTU | Balance |
|---|---|---|---|
| `plain` | no tunnel; traffic to the peer NIC addresses | 1500 | - |
| `geneve` | Geneve devices, one per tunnel | 1450 | ecmp |
| `geneve-esp` | Geneve whose outer UDP is protected by XFRM transport mode | 1400 | ecmp |
| `kernel-wg` | in-kernel WireGuard interfaces | 1420 | fanout |
| `wireguard-go` | userspace `wireguard-go` interfaces | 1420 | fanout |
| `ipsec` | static XFRM, AES-GCM-256, one xfrm interface per tunnel | 1420 | ecmp |
| `ipsec-udp` | `ipsec` with ESP in UDP and one port per tunnel | 1420 | ecmp |
| `ipsec-pcrypt` | `ipsec` with the AEAD through the pcrypt template | 1420 | ecmp |
| `ipsec-udp-pcrypt` | `ipsec-udp` plus pcrypt | 1420 | ecmp |
| `snat` | a network namespace behind each host, masqueraded by A | 1500 | - |
| `ipv6-node64` | an ipvlan namespace per node with an address from its own global /64 | 1500 | - |
| `mptcp` | one TCP connection over both NICs (kernel path manager) | 1500 | - |

`snat` refuses when forwarding is off on a NIC; `ipv6-node64` refuses without a global IPv6
address and default route; `mptcp` refuses without two NICs or with `net.mptcp.enabled`
not set to 1.

### Cells

| Test | Measured |
|---|---|
| `tcp_nup` | upload throughput (`throughput` Gbit/s) and CPU per GB |
| `tcp_ndown` | download throughput and CPU per GB |
| `rrul` | upload plus download together (`throughput`, `throughput_up`, `throughput_down`) and CPU per GB |
| `lat` | idle latency under load with sockperf (`latency_p50_us`, `latency_p99_us`, `latency_p999_us`) |
| `single` | one iperf3 connection, for `plain` and `mptcp` |
| `pmtu` | `pmtu_ok` (1 or 0): the largest unfragmented packet with DF set |
| `tls` | HTTPS downloads through user-space TLS in nginx (`throughput`) |
| `ktls` | HTTPS downloads through kernel TLS (`throughput`) |

The quick profile runs only `tcp_nup` and `rrul`. `cpu_per_gb` (CPU-s/GB) is recorded with
each throughput measurement; `lat` and the TLS tests are measured at one tunnel per NIC;
`single` runs only for `plain` and `mptcp`.

### Fixtures

| Fixture | Scope | Meaning |
|---|---|---|
| `link` | session | both nodes, resolved tools, addresses, firewall hooks, tuning, servers |
| `group` | session | one build at a time; its steps are rolled back when its last variant is done |
| `candidate` | function | `(label, Candidate)` or `(label, reason)` when infeasible |

## `cprf-storage`

### Options

| Option | Default | Meaning |
|---|---|---|
| `--sto-config FILE` | none | TOML file with `[targets.NAME]` and `[stacks.NAME]` |
| `--sto-targets LIST` | all | only these targets and external-s3 stacks |
| `--sto-ext-ops LIST` | `put,get,mixed` | warp operations of the external-s3 suite |
| `--sto-ext-duration N` | `0` | seconds per external cell; 0 uses the profile duration, at least 10 |
| `--sto-jobs LIST` | `seqread,seqwrite,randread4k,randwrite4k,randrw4k` | workloads of the files suite (fio jobs and `ior`, `mdtest`, `juicefs-bench`) |
| `--sto-size SIZE` | `1G` | fio `size` parameter |
| `--sto-warp-ops LIST` | `put,get` | warp operations of the objects suite |
| `--sto-nixpkgs REF` | `nixpkgs` | flake reference the tool provider builds from |
| `--sto-integrity-count N` | `200` | writes of the integrity workload |
| `--sto-integrity-sync MODE` | `fsync` | `fsync` or `direct` |
| `--sto-ack-log FILE` | a temporary directory | ack log of the integrity workload |
| `--sto-kill SPEC` | none | `HOST:PID:EXPECTED[:RESTART_COMMAND]` or `stack:NAME:ROLE`; kills that exact PID during the write phase |
| `--sto-kill-after N` | `50` | acknowledged writes before the kill |
| `--sto-allow-drop-caches` | off | allow `juicefs bench`, which drops the host page cache |

### Target kinds

`[targets.NAME]` needs `kind` and `host`. Common keys: `stack` (take the endpoint and
credentials from a stack of that name) and `direct` (recorded in every sample; `false`
turns fio's O_DIRECT off).

| `kind` | Keys | What is built |
|---|---|---|
| `dir` | `path`, `allow_rootfs` | a fresh `cprf-<run>` subdirectory on an existing mount; the root filesystem is refused unless `allow_rootfs = true` |
| `block` | `device` or (`loop_file`, `size`), `scratch`, `mkfs` | a loop file (created and removed here) or an existing device; optional `mkfs` (`xfs`, `ext4`, `btrfs`, `f2fs`) and mount |
| `s3` | `endpoint`, `access_key_env`, `secret_key_env`, `region`, `bucket_prefix` | one bucket per run through the MinIO client, removed at teardown |
| `juicefs` | `s3`, `meta_url` or `meta_url_env`, `format_opts`, `mount_opts` | a fresh JuiceFS volume on an `s3` target's bucket, mounted |
| `geesefs` | `s3`, `mount_opts` | a GeeseFS mount of an `s3` target's bucket |
| `rbd` | `pool`, `size`, `conf`, `keyring`, `id`, `map_opts`, `mkfs` | a fresh RBD image mapped by the kernel client; optional filesystem |
| `cephfs` | `mons`, `secret_env`, `id`, `fs`, `subdir`, `opts` | a kernel CephFS mount and a fresh work directory |
| `weedmount` | `filer`, `mount_opts` | `weed mount` of a fresh filer directory as a transient unit |

Defaults inside a kind: `access_key_env` `CPRF_S3_ACCESS_KEY`, `secret_key_env`
`CPRF_S3_SECRET_KEY`, `region` `us-east-1`, `bucket_prefix` `cprf`, `loop_file`
`/var/tmp/cprf-<run>-<name>.img`, `id` `admin`, `subdir` `/`. Mountpoints live under the
host's `mount_root` (`/run/cprf-mnt` by default), outside the journal directory. A mounted
or swap device is always refused; a device carrying signatures or partitions is refused
unless `scratch = true`; an existing loop file, bucket, volume or image is never reused.
Credentials are written only to 0600 files in the run directory.

### Stack kinds

A deployed `[stacks.NAME]` needs `kind` and `hosts` (a list of inventory names); an
`external-s3` stack uses `clients` instead. Common keys: `nic` (listen on that NIC's `addr`
instead of the host's `backbone`), `data_root` (default the host's `data_root`, else
`/var/tmp`), `limits = { memory, cpu }` (systemd `MemoryMax` and `CPUQuota`) and
`private_network` (bool; systemd `PrivateNetwork=yes`). Every daemon is a transient systemd
unit carrying the stack's limits.

| `kind` | Keys | What is built |
|---|---|---|
| `rustfs` | `port`, `drives` | one RustFS server per host, erasure coded across them; default port 9000, one drive per host |
| `seaweedfs` | `replication`, `volume_mb` | masters on every host plus a volume server per host, filer and S3 on the first; default replication `020`, volume limit 1024 MB |
| `versitygw` | `port`, `shaped` | a POSIX-backed S3 gateway on the first host; `shaped = { rate, delay, jitter, loss, limit }` puts it behind a netem link in its own namespace; default port 7070, rate `100mbit`, delay `25ms`, jitter `10ms`, loss `0.1%`, limit 10000 |
| `valkey` | `port`, `appendfsync` | a metadata engine on the first host; default port 6379, `appendfsync` `everysec` |
| `ceph` | `size`, `min_size`, `osd_gb`, `osd_memory_target`, `ms_mode`, `mds_cache`, `lc_debug_interval` | a throw-away cluster: a monitor per host, one manager, one BlueStore OSD per host, an MDS per host, one RGW; defaults size 3, min_size 2, osd_gb 40, osd_memory_target `1G`, ms_mode `crc`, mds_cache `1G` |
| `external-s3` | see below | an endpoint cprf does not deploy: no daemons, no footprint |

Ceph `ms_mode` is `crc` or `secure` and applies to every connection. `external-s3` keys:
`endpoint` (required), `credentials = { sops, access, secret }` (required), `clients`
(required, non-empty, no duplicates), `tls` (default from the endpoint scheme; must agree
with it), `insecure` (default false), `ca_file` (pinned CA; excludes `insecure`),
`region` (default `us-east-1`), `cells` (default `{ obj_size = "4MiB", concurrent = 16 }`
and `{ obj_size = "64KiB", concurrent = 32 }`), `iperf3` (`host:port`, optional),
`objects` (default 500) and `bucket_prefix` (default `cprf`). Credentials are read from the
sops file on the controller and reach a client only through stdin into a 0600 file under
`/dev/shm`; the journal shreds it at teardown.

### Tiering keys

A target takes part in the cold-data-home suite with `tier_home` (name of an S3 target on
the home stack), `tier_home_stack` (default `home`), `tier_objects` (default 20) and
`tier_object_mib` (default 4). The target's stack must be `ceph` or `seaweedfs`.

### Suites

| Suite | Cells |
|---|---|
| `cprf_storage.suites.files` | `seqread`, `seqwrite`, `randread4k`, `randwrite4k`, `randrw4k`, `fsync4k`, `ior`, `mdtest`, `juicefs-bench` |
| `cprf_storage.suites.objects` | warp `put`, `get`, `mixed`, `delete`, `list`, `stat` |
| `cprf_storage.suites.integrity` | acked-write integrity, with an optional PID kill in the write phase |
| `cprf_storage.suites.external` | `single`, `aggregate` and `iperf3` against an external S3 endpoint |
| `cprf_storage.suites.tiering` | cold-data home: move, cold read, delete, outage and catch-up |
| `cprf_storage.suites.footprint` | per-stack memory peak, current memory and CPU seconds; marked `cprf_last` |

### Fixtures

| Fixture | Scope | Meaning |
|---|---|---|
| `storage_tools` | session | tool resolver with `path(host, name)` |
| `storage_stacks` | session | stack name to a running `Stack`, or the reason it is unavailable |
| `storage` | session | target label to a built `Target`, or the reason it is unavailable |
| `link_condition` | session | `link_condition(host, dev, force=False, **cond)` applies a journaled `tc netem` condition |
| `externals` | session (external suite) | label to `(External, clients)`, or the reason it is unavailable |

### Workloads

| Workload | Operations | Sample metrics |
|---|---|---|
| fio | `seqread`, `seqwrite`, `randread4k`, `randwrite4k`, `randrw4k`, `fsync4k` | `fio_<read\|write>_bw` MiB/s, `_iops`, `_lat_mean_us`, `_lat_p50_us`/`_p99_us`/`_p999_us`, `fio_fsync_lat_*`, `fio_cpu_pct` |
| warp | `put`, `get`, `mixed`, `delete`, `list`, `stat` | `warp_<op>_bw` MiB/s, `_ops` ops/s, `_errors`, `_lat_*_ms`, `_ttfb_*_ms` |
| IOR | write then read, POSIX | `ior_<op>_bw` MiB/s, `ior_<op>_iops` |
| mdtest | metadata operations | `mdtest_<op>_ops` ops/s |
| juicefs bench | big/small files and operation costs | `jfsbench_<item>`, `jfsbench_<item>_cost` |
| integrity | file, block-slot or S3 writes | `integrity_acked`, `integrity_missing`, `integrity_truncated`, `integrity_corrupt`, `integrity_unreadable`, `integrity_lost` |

fio job files live in `cprf_storage/jobs/` and read `FILENAME`, `SIZE`, `RUNTIME`, `RAMP`,
`IOENGINE`, `DIRECT` and `IODEPTH` from the environment. warp credentials reach it through
`WARP_ACCESS_KEY` / `WARP_SECRET_KEY` in the run's env file, never through argv.

## Build and test

The workspace root `pyproject.toml` defines a uv workspace (`cprf-workspace`) with members
`packages/*`; each package builds a wheel with hatchling. Development tooling:

| Tool | Configuration |
|---|---|
| ruff | line length 110, target py312, rules `E F I B UP SIM`, `E501` ignored, `tests/vm/ctl` excluded |
| mypy | strict, files `packages`, Python 3.12 |
| pytest | `testpaths = ["packages"]`, `-p no:cacheprovider` |

Local commands:

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

`.ci/ccid.toml` declares the same checks and ccid renders them into `.forgejo/workflows/ci.yml`: it runs on
every push to `main`, on pull requests and on demand. It runs inside `nix shell` with a pinned `uv` and
`python312` and executes `uv sync --frozen`, `uv run ruff check .`, `uv run ruff format --check .`,
`uv run mypy` and `uv run pytest -q`.
No target hosts are touched: the unit tests use `local://` and fake backends, and the
end-to-end tests use pytest's `pytester`.

The unit tests live in `packages/*/tests` and cover the lock, journal ordering and
bounding, cleanup after a crash, validity rules, verify-clean normalisation, tool
resolution, the network candidates and parsers, the storage target safety rules, secrets
staying out of commands and journals, the stack teardown ordering, the integrity stores
and the report. A separate shakeout under `tests/vm` boots three NixOS VMs (`a`, `b`,
`ctl`) with `tests/vm/default.nix`, builds the driver with `tests/vm/build.sh`, and runs
the controller scripts in `tests/vm/ctl/`: push the code, write an inventory, run the
quick profile, then kill the controller mid-run and check `cprf cleanup` and verify-clean.
No numbers from the VMs are used.

Packaging files are prepared but not published: the PyPI metadata is in each
`packages/*/pyproject.toml` (build with `uv build --package cprf`), `packaging/aur/PKGBUILD`
builds `python-cprf`, and `packaging/homebrew/cprf.rb` is a formula for a tap.

## See also

- [docs/architecture.md](docs/architecture.md): what is adopted from other frameworks and what is own code.
- [docs/prior-art.md](docs/prior-art.md): prior art and what was taken from each source.
- [packages/cprf-storage/README.md](packages/cprf-storage/README.md): storage targets and workloads.

## Licence

LGPL-3.0-or-later (importing as a library is allowed).
