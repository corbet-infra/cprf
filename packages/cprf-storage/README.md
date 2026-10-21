# cprf-storage

Storage targets, a link-condition fixture, ready-made workloads and an acked-write integrity workload for [cprf](../../README.md).

```sh
cat > storage.toml <<'T'
[targets.scratch]            # an existing mount; a fresh cprf-<run> subdirectory is used and removed
kind = "dir"
host = "a"
path = "/mnt/test"

[targets.bucket]             # any S3 endpoint; credentials from CPRF_S3_ACCESS_KEY / CPRF_S3_SECRET_KEY (names configurable)
kind = "s3"
host = "a"
endpoint = "https://s3.example.org"
region = "us-east-1"

[targets.jfs]                # JuiceFS client on the bucket above; the metadata URL must be unformatted
kind = "juicefs"
host = "a"
s3 = "bucket"
meta_url = "sqlite3:///var/tmp/cprf-{run_id}.db"
T
pytest --pyargs cprf_storage.suites.files --cprf-inventory inv.toml --sto-config storage.toml \
       --cprf-results out.jsonl --sto-jobs seqread,randread4k,fsync4k --cprf-lock mysite && cprf report out.jsonl
```

| Target `kind` | What is built (every step journals its undo first) | Refuses |
|---|---|---|
| `dir` | `cprf-<run>` subdirectory on an existing mount | missing path; root filesystem (unless `allow_rootfs`) |
| `block` | loop file (`size`, created and removed here) or an existing `device`; optional `mkfs` + mount | mounted/swap device; device with data unless `scratch = true`; existing loop file |
| `s3` | one bucket `cprf-<run>` per run via the MinIO client, removed with its objects at teardown | existing bucket; a non-MinIO `mc` (Midnight Commander) |
| `juicefs` | `juicefs format` + `mount` (client side) on an `s3` target; destroy + unmount at teardown | an already formatted metadata URL |
| `geesefs` | GeeseFS mount of an `s3` target's bucket | - |
| `rbd` | fresh image in `pool`, kernel map, optional `mkfs` + mount; cluster by `conf`, `keyring`, `id` | existing image |
| `cephfs` | kernel mount (`mons`, `id`, `secret_env`, `fs`, `subdir`) and a fresh work directory | - |

Link condition (`cprf_storage.netem`, fixture `link_condition`): `tc netem` rate, delay, jitter, loss on one device; the undo is journaled first and a non-default root qdisc is not replaced.

Workloads: fio (jobs `seqread seqwrite randread4k randwrite4k randrw4k fsync4k`, standard job files in `jobs/`, parametrised through the environment, O_DIRECT by default), warp (`put get mixed delete list stat`), IOR and mdtest, `juicefs bench` (opt-in: the tool drops the host page cache). Integrity: `cprf_storage.integrity` (file, block-slot and S3 stores; the ack log lives on the controller and is fsynced) with `cprf_storage.disrupt.Disruption` (signal one exact PID after checking its command line; optional restart command).

Suites: `cprf_storage.suites.files` (fio, IOR, mdtest, juicefs bench), `.objects` (warp), `.integrity` (`--sto-integrity-count`, `--sto-kill HOST:PID:EXPECTED[:RESTART]`, `--sto-kill-after`). Rows are the usual cprf samples; metadata adds `target`, `target_kind`, `target_info`, the tool version and job parameters.

Tool versions in nixpkgs (2026-10-21): fio 3.42, minio-warp 1.8.2 (binary `minio-warp`), minio-client 2025-08-13 (binary `mc`), ior/mdtest 4.0.0, juicefs 1.4.1, geesefs 0.43.9, ceph 20.2.4. Never resolve `mc` from the system PATH: it is Midnight Commander on many hosts (the provider order is pinned/nix only).
