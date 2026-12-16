# SPDX-License-Identifier: LGPL-3.0-or-later
import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
from cprf import report, results
from cprf.host import Host, Result
from cprf.journal import Journal, split_step
from cprf_storage import integrity as integ
from cprf_storage import netem
from cprf_storage.disrupt import Disruption
from cprf_storage.model import Ctx, Refused, Target, bytes_of
from cprf_storage.targets import BUILDERS
from cprf_storage.workloads.fio import JOBS, FioParams, job_text, parse_fio, run_fio
from cprf_storage.workloads.ior import parse_ior, parse_mdtest
from cprf_storage.workloads.jfsbench import parse_jfs_bench
from cprf_storage.workloads.warp import parse_warp

pytest_plugins = ["pytester"]
DATA = Path(__file__).parent / "data"
SECRET = "S3cr3t/Value+1"


class FakeHost(Host):
    """Records every command; 'answers' maps a substring of a command to (rc, stdout)."""

    def __init__(self, answers: dict[str, tuple[int, str]] | None = None) -> None:
        self.name, self.spec, self.cfg = "fake", "fake://", {}
        self.cmds: list[str] = []
        self.answers = {"swapon": (1, ""), "test -e /var/tmp": (1, ""), **(answers or {})}

    def run(self, cmd: str, check: bool = True) -> Result:
        self.cmds += split_step(cmd)
        for key, (rc, out) in self.answers.items():
            if key in cmd:
                return Result(rc, out, "")
        return Result(0, "", "")


def ctx(answers: dict[str, tuple[int, str]] | None = None, built: dict[str, Target] | None = None) -> Ctx:
    h = FakeHost(answers)
    j = Journal(h, "20261021T000000-abc123", "/run/cprf")
    env = {"CPRF_S3_ACCESS_KEY": "AKIA", "CPRF_S3_SECRET_KEY": SECRET, "CEPH_KEY": "cephsecret"}
    return Ctx(
        h, j, "20261021T000000-abc123", lambda n: f"/bin/{n}" if n != "mc" else "/bin/mc", env, built or {}
    )


def cmds(c: Ctx) -> list[str]:
    return c.host.cmds  # type: ignore[attr-defined,no-any-return]


def journal_lines(c: Ctx) -> list[str]:
    return [x for x in cmds(c) if x.startswith("printf '%s")]


def first_index(c: Ctx, needle: str) -> int:
    return next(i for i, x in enumerate(cmds(c)) if needle in x)


# --- parsers on real tool output -------------------------------------------------------------------------------------


def test_fio_json_is_parsed() -> None:
    r = parse_fio("warning: x\n" + (DATA / "fio_randread.json").read_text(), "randread4k")
    m = {x.metric: x for x in r.rows}
    assert m["fio_read_iops"].value > 1000
    assert m["fio_read_lat_p99_us"].unit == "us"
    assert "fio_write_bw" not in m
    assert r.extra["fio_version"].startswith("fio-")


def test_warp_json_is_parsed() -> None:
    r = parse_warp((DATA / "warp_get.json").read_text())
    m = {x.metric: x.value for x in r.rows}
    assert m["warp_get_bw"] > 1 and m["warp_get_ops"] > 1 and m["warp_get_errors"] == 0
    assert 0 < m["warp_get_lat_p50_ms"] <= m["warp_get_lat_p99_ms"]
    assert "warp_get_ttfb_p50_ms" in m


def test_ior_mdtest_and_juicefs_bench_are_parsed() -> None:
    ior = {x.metric: x.value for x in parse_ior((DATA / "ior.json").read_text()).rows}
    assert ior["ior_write_bw"] > 0 and ior["ior_read_bw"] > 0
    md = {x.metric: x.value for x in parse_mdtest((DATA / "mdtest.txt").read_text()).rows}
    assert md["mdtest_file_creation_ops"] == pytest.approx(137789.225)
    assert set(md) >= {"mdtest_file_stat_ops", "mdtest_file_removal_ops", "mdtest_tree_creation_ops"}
    jb = {x.metric: x for x in parse_jfs_bench((DATA / "juicefs_bench.txt").read_text()).rows}
    assert jb["jfsbench_write_big_file"].unit == "MiB/s"
    assert jb["jfsbench_write_small_file"].unit == "files/s"
    assert jb["jfsbench_stat_file_cost"].unit == "ms"


def test_every_job_file_exists_and_uses_env_variables() -> None:
    for j in JOBS:
        t = job_text(j)
        assert "${FILENAME}" in t and "${RUNTIME}" in t
    with pytest.raises(Refused):
        job_text("nope")


def test_bytes_of() -> None:
    assert bytes_of("2G") == 2 << 30 and bytes_of("512M") == 512 << 20 and bytes_of(4096) == 4096


# --- builders: the undo comes first, nothing unsafe is touched ----------------------------------------------------------


def test_dir_refuses_rootfs_and_missing_and_makes_a_fresh_subdir() -> None:
    c = ctx({"findmnt": (0, 'TARGET="/" FSTYPE="ext4" SOURCE="/dev/x" OPTIONS="rw"')})
    with pytest.raises(Refused, match="root filesystem"):
        BUILDERS["dir"](c, "d", {"path": "/data"})
    c = ctx({"findmnt": (0, 'TARGET="/data" FSTYPE="xfs" SOURCE="/dev/x" OPTIONS="rw"')})
    t = BUILDERS["dir"](c, "d", {"path": "/data"})
    assert t.path == "/data/cprf-20261021T000000-abc123" and t.info["fstype"] == "xfs"
    assert any("rm -rf" in x for x in journal_lines(c)) and first_index(c, "rm -rf") < first_index(
        c, "mkdir /data"
    )


def test_block_never_touches_a_mounted_device_or_one_with_data() -> None:
    c = ctx({"lsblk -n -o MOUNTPOINTS": (0, "/boot\n")})
    with pytest.raises(Refused, match="mounted"):
        BUILDERS["block"](c, "b", {"device": "/dev/sdb", "scratch": True})
    c = ctx({"wipefs": (0, "xfs\n")})
    with pytest.raises(Refused, match="holds data"):
        BUILDERS["block"](c, "b", {"device": "/dev/sdb"})
    assert not any("mkfs" in x or "dd " in x for x in cmds(c))
    c = ctx({"wipefs": (0, "xfs\n"), "blockdev": (0, "1048576")})
    assert BUILDERS["block"](c, "b", {"device": "/dev/sdb", "scratch": True}).device == "/dev/sdb"
    with pytest.raises(Refused):
        BUILDERS["block"](ctx(), "b", {"device": "../etc/passwd"})


def test_block_loop_file_registers_its_undos_before_the_steps() -> None:
    c = ctx({"losetup --find": (0, "/dev/loop7\n"), "blockdev": (0, "1073741824")})
    t = BUILDERS["block"](c, "b", {"size": "1G", "loop_file": "/var/tmp/x.img", "mkfs": "xfs"})
    assert t.device == "/dev/loop7" and t.path.endswith("/b")
    assert first_index(c, "rm -f /var/tmp/x.img") < first_index(c, "truncate")
    assert first_index(c, "losetup -d") < first_index(c, "losetup --find")
    assert first_index(c, "umount") < first_index(c, "mount /dev/loop7")


def test_s3_secret_never_reaches_a_journal_line_or_the_bucket_is_never_reused() -> None:
    c = ctx({"--version": (0, "mc version RELEASE.2025\n"), "stat cprf/": (1, "")})
    t = BUILDERS["s3"](c, "s", {"endpoint": "https://s3.example:9000", "region": "r1"})
    assert t.object_store and t.object_store.bucket == "cprf-20261021t000000-abc123" and t.object_store.tls
    assert not any(SECRET in x for x in journal_lines(c))
    assert first_index(c, "rb --force") < first_index(c, " mb ")
    c = ctx({"--version": (0, "mc version RELEASE.2025\n"), "stat cprf/": (0, "")})
    with pytest.raises(Refused, match="already exists"):
        BUILDERS["s3"](c, "s", {"endpoint": "http://h:9000"})
    assert not any(" rb " in x for x in cmds(c))


def test_s3_refuses_midnight_commander_and_missing_credentials() -> None:
    with pytest.raises(Refused, match="Midnight"):
        BUILDERS["s3"](
            ctx({"--version": (0, "GNU Midnight Commander 4.8.33\n")}), "s", {"endpoint": "http://h"}
        )
    c = ctx()
    c.env = {}
    with pytest.raises(Refused, match="CPRF_S3_ACCESS_KEY"):
        BUILDERS["s3"](c, "s", {"endpoint": "http://h"})


def _s3_target(c: Ctx) -> dict[str, Target]:
    c2 = ctx({"--version": (0, "mc version\n"), "stat cprf/": (1, "")})
    return {"s3": BUILDERS["s3"](c2, "s3", {"endpoint": "http://h:9000"})}


def test_juicefs_needs_s3_refuses_formatted_volume_and_orders_undos() -> None:
    with pytest.raises(Refused, match="s3 target"):
        BUILDERS["juicefs"](ctx(), "j", {"meta_url": "sqlite3:///x.db"})
    built = _s3_target(ctx())
    c = ctx({"status": (0, "{}")}, built)
    with pytest.raises(Refused, match="already holds"):
        BUILDERS["juicefs"](c, "j", {"s3": "s3", "meta_url": "sqlite3:///x.db"})
    assert not any(" format " in x for x in cmds(c))
    c = ctx({"status": (1, "")}, built)
    t = BUILDERS["juicefs"](c, "j", {"s3": "s3", "meta_url": "sqlite3:///var/tmp/{run_id}.db"})
    assert t.kind == "juicefs"
    assert first_index(c, "destroy --yes") < first_index(c, " format ") < first_index(c, " mount ")
    assert first_index(c, "fusermount3 -uz") < first_index(c, " mount -d")


def test_geesefs_rbd_cephfs_journal_before_acting_and_keep_secrets_out() -> None:
    built = _s3_target(ctx())
    c = ctx({}, built)
    BUILDERS["geesefs"](c, "g", {"s3": "s3"})
    assert first_index(c, "fusermount3 -uz") < first_index(c, "/bin/geesefs")
    c = ctx({"info": (1, ""), " map ": (0, "/dev/rbd0\n")})
    t = BUILDERS["rbd"](c, "r", {"pool": "bench", "size": "1G", "mkfs": "xfs", "conf": "/etc/ceph/c.conf"})
    assert t.device == "/dev/rbd0"
    assert first_index(c, " rm ") < first_index(c, " create ") and first_index(
        c, "device unmap"
    ) < first_index(c, "device map")
    c = ctx()
    t = BUILDERS["cephfs"](c, "f", {"mons": ["10.0.0.1:6789"], "secret_env": "CEPH_KEY"})
    assert not any("cephsecret" in x for x in journal_lines(c))
    assert first_index(c, "umount") < first_index(c, "mount.ceph ") and t.path.endswith(
        "cprf-20261021T000000-abc123"
    )


# --- link condition ------------------------------------------------------------------------------------------------------


def test_netem_journals_the_undo_first_and_refuses_custom_qdiscs_and_bad_input() -> None:
    c = ctx({"qdisc show": (0, "qdisc fq_codel 0: root refcnt 2\n")})
    netem.apply(
        c.host, c.journal, "eth0", netem.Condition(rate="100mbit", delay_ms=20, jitter_ms=2, loss_pct=0.1)
    )
    assert first_index(c, "qdisc del") < first_index(c, "qdisc replace")
    assert "netem delay 20ms 2ms loss 0.1% rate 100mbit" in cmds(c)[-1]
    with pytest.raises(Refused, match="custom root qdisc"):
        netem.apply(
            ctx({"qdisc show": (0, "qdisc cake 8001: root\n")}).host,
            c.journal,
            "eth0",
            netem.Condition(delay_ms=1),
        )
    for bad in (netem.Condition(), netem.Condition(rate="fast")):
        with pytest.raises(Refused):
            bad.args()
    with pytest.raises(Refused):
        netem.apply(c.host, c.journal, "eth0; reboot", netem.Condition(delay_ms=1))


# --- integrity and disruption on a real local directory -------------------------------------------------------------------


@pytest.fixture
def local(tmp_path: Path) -> tuple[Host, Journal, Path]:
    h = Host("local", "local://")
    j = Journal(h, "t1", str(tmp_path / "state"))
    d = tmp_path / "data"
    d.mkdir()
    return h, j, d


def test_integrity_detects_missing_truncated_and_corrupt_acked_writes(
    local: tuple[Host, Journal, Path], tmp_path: Path
) -> None:
    h, j, d = local
    store = integ.FileStore(h, str(d), f"{j.dir}/pay", size=8192)
    log = integ.AckLog(tmp_path / "acks.jsonl")
    run = integ.write_phase(store, log, 6)
    assert run.acked == 6 and run.failed == 0 and len(log.read()) == 6
    first = log.read()[0]
    assert first.sha256 == hashlib.sha256(Path(first.ref).read_bytes()).hexdigest()
    assert {v.status for v in integ.verify_phase(store, log)} == {"ok"}
    acks = log.read()
    os.remove(acks[0].ref)
    os.truncate(acks[1].ref, 100)
    with open(acks[2].ref, "r+b") as f:
        f.write(b"\xff")
    assert [v.status for v in integ.verify_phase(store, log)] == [
        "missing",
        "truncated",
        "corrupt",
        "ok",
        "ok",
        "ok",
    ]
    res = integ.rows(len(acks), integ.verify_phase(store, log))
    assert {r.metric: r.value for r in res.rows}["integrity_lost"] == 3
    j.replay()


def test_a_failed_write_is_not_acked(local: tuple[Host, Journal, Path], tmp_path: Path) -> None:
    h, j, d = local
    store = integ.FileStore(h, str(d / "missing-dir"), f"{j.dir}/pay", size=4096)
    log = integ.AckLog(tmp_path / "acks.jsonl")
    run = integ.write_phase(store, log, 10, max_consecutive_failures=2)
    assert run.acked == 0 and run.failed == 2 and log.read() == []


def test_block_slots_roundtrip_on_a_plain_file(local: tuple[Host, Journal, Path], tmp_path: Path) -> None:
    h, j, d = local
    dev = d / "dev.img"
    dev.write_bytes(b"\0" * (8 * 4096))
    store = integ.BlockStore(h, str(dev), f"{j.dir}/pay", slot=4096)
    log = integ.AckLog(tmp_path / "acks.jsonl")
    try:
        run = integ.write_phase(store, log, 4)
    except Exception:
        pytest.skip("filesystem without O_DIRECT")
    if run.acked < 4:
        pytest.skip("filesystem without O_DIRECT")
    assert {v.status for v in integ.verify_phase(store, log)} == {"ok"}
    with open(dev, "r+b") as f:
        f.seek(4096)
        f.write(b"\xff")
    assert [v.status for v in integ.verify_phase(store, log)] == ["ok", "corrupt", "ok", "ok"]


def test_disruption_kills_only_the_exact_pid_with_the_expected_command_line(
    local: tuple[Host, Journal, Path],
) -> None:
    h = local[0]
    victim = subprocess.Popen(["sleep", "300"])
    try:
        with pytest.raises(Refused, match="does not match"):
            Disruption(h, victim.pid, "something-else").fire()
        assert victim.poll() is None
        with pytest.raises(Refused):
            Disruption(h, 1, "init")
        r = Disruption(h, victim.pid, "sleep 300", restart="true").fire()
        victim.wait(timeout=5)
        assert r.signal == "KILL" and r.restart_rc == 0 and victim.returncode == -9
    finally:
        victim.kill()
        victim.wait()


def test_write_phase_fires_the_disruption_after_n_acks(
    local: tuple[Host, Journal, Path], tmp_path: Path
) -> None:
    h, j, d = local
    victim = subprocess.Popen(["sleep", "300"])
    try:
        store = integ.FileStore(h, str(d), f"{j.dir}/pay", size=4096)
        log = integ.AckLog(tmp_path / "acks.jsonl")
        run = integ.write_phase(store, log, 8, Disruption(h, victim.pid, "sleep 300"), disrupt_after_acks=3)
        assert run.disruption is not None and run.acked == 8
        victim.wait(timeout=5)
    finally:
        victim.kill()
        victim.wait()


# --- plugin: a cell through pytest, JSONL rows, cprf report ---------------------------------------------------------------


def test_cell_runs_through_pytest_and_the_report_renders(
    pytester: pytest.Pytester, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the subject is the path through pytest, the rows and the report, not the quiet-host gate (test_core covers it): on a busy CI
    # runner the real gate refuses to record ("no quiet host in 4 attempts"), so here the host always counts as quiet
    monkeypatch.setattr(
        "cprf_storage.cell.background_ok", lambda *_: (True, "the host load is not this test's subject")
    )
    pytester.makefile(".toml", inv='[hosts.a]\nspec = "local://"\n')
    pytester.makefile(
        ".toml",
        sto=f'[targets.scratch]\nkind = "dir"\nhost = "a"\npath = "{tmp_path}"\nallow_rootfs = true\n',
    )
    pytester.makepyfile(
        test_cells="""
        import pytest
        from cprf_storage.cell import execute
        from cprf_storage.workloads.common import Result, Row

        def test_cell(cprf, request, storage, target_label, rep):
            t = storage[target_label]
            assert not isinstance(t, str), t
            execute(cprf, request, t, lambda: Result([Row("fake_bw", 100.0 + rep, "MiB/s")], {"workload": "fake"}))
        """
    )
    out = tmp_path / "out.jsonl"
    r = pytester.runpytest(
        "-p", "no:randomly", "-p", "no:cprf_network", "--cprf-inventory", "inv.toml", "--sto-config", "sto.toml",
        "--cprf-results", str(out), "--cprf-profile", "quick", "--cprf-bg-seconds", "1",
        "--cprf-state-dir", str(tmp_path / "state"), "--cprf-no-verify",
    )  # fmt: skip
    r.assert_outcomes(passed=1)
    rows = [x for x in results.read(out) if x.metric == "fake_bw"]
    assert (
        len(rows) == 1 and rows[0].metadata["target_kind"] == "dir" and rows[0].metadata["workload"] == "fake"
    )
    assert rows[0].metadata["test_version"] and "fake_bw" in report.render(out)
    assert not list((tmp_path / "state").glob("*/"))  # the journal was replayed
    assert not list(tmp_path.glob("cprf-*"))  # the work directory is gone


def test_run_fio_builds_the_command_from_the_job_file_and_refuses_a_target_without_storage() -> None:
    c = ctx({"fio --output-format": (0, (DATA / "fio_randread.json").read_text())})
    t = Target("d", "dir", c.host, c.journal, path="/data/cprf-x")
    r = run_fio(t, "/bin/fio", "randread4k", FioParams(size="2G", runtime=7, ramp=1, direct=False))
    run = next(x for x in cmds(c) if "fio --output-format" in x)
    assert (
        "FILENAME=/data/cprf-x/fio-randread4k.dat" in run
        and "RUNTIME=7" in run
        and "DIRECT=0" in run
        and "SIZE=2G" in run
    )
    assert first_index(c, "rm -f /data/cprf-x/fio-randread4k.dat") < first_index(c, "fio --output-format")
    assert r.extra["fio_direct"] is False and r.extra["job"] == "randread4k"
    with pytest.raises(Refused):
        run_fio(Target("n", "s3", c.host, c.journal), "/bin/fio", "seqread", FioParams())


@pytest.mark.parametrize("kind", ["rustfs", "seaweedfs", "versitygw", "valkey"])
def test_stack_journals_every_daemon_before_it_starts_and_keeps_secrets_out_of_commands(kind: str) -> None:
    from cprf_storage.stacks import Member, deploy

    hosts = [FakeHost({"ss -Hltn": (0, "LISTEN")}) for _ in range(3)]
    members = [
        Member(
            f"n{i}",
            h,
            Journal(h, "20261021T000000-abc123", "/run/cprf"),
            f"10.0.32.{i + 1}",
            f"/var/tmp/cprf-x-{kind}",
            lambda n: f"/bin/{n}",
        )
        for i, h in enumerate(hosts)
    ]
    st = deploy(
        kind, {"kind": kind, "hosts": ["n0", "n1", "n2"], "limits": {"memory": "1G", "cpu": "100%"}}, members
    )
    secrets_made = [v for v in st.env.values()]
    assert secrets_made
    for h in hosts:
        c = h.cmds
        starts = [i for i, x in enumerate(c) if x.startswith("systemd-run")]
        for i in starts:
            unit = re.search(r"--unit=(\S+)", c[i]).group(1).strip("'")  # type: ignore[union-attr]
            assert any(unit in x and "systemctl stop" in x for x in c[:i]), f"no undo before {unit}"
            assert "MemoryMax=1G" in c[i] and "CPUQuota=100%" in c[i]
        for x in c:
            if x.startswith("printf '%s\n'") or x.startswith("systemd-run"):
                assert not any(s in x for s in secrets_made), x
    assert st.units and all(u.startswith("cprf-") for _, u in st.units.values())


# --- O18: client undos are level 0, stack undos level 2, every unmount bounded -----------------------------------------------

CLIENT_MARK, STACK_MARK = ": cprf-level=0; ", ": cprf-level=2; "


def _level_of(line: str) -> int:
    return 0 if CLIENT_MARK in line else 2 if STACK_MARK in line else 1


def _undo_lines(c: Ctx, needle: str) -> list[str]:
    return [x for x in journal_lines(c) if needle in x]


def test_every_mount_and_map_undo_is_a_client_undo() -> None:
    built = _s3_target(ctx())
    c = ctx({}, built)
    BUILDERS["geesefs"](c, "g", {"s3": "s3"})
    assert [_level_of(x) for x in _undo_lines(c, "fusermount3")] == [0]
    c = ctx({"status": (1, "")}, built)
    BUILDERS["juicefs"](c, "j", {"s3": "s3", "meta_url": "sqlite3:///var/tmp/{run_id}.db"})
    assert [_level_of(x) for x in _undo_lines(c, "fusermount3")] == [0]
    assert (
        _level_of(_undo_lines(c, "destroy --yes")[0]) == 1
    )  # needs the server alive: after the clients, before the stack
    c = ctx({"info": (1, ""), " map ": (0, "/dev/rbd0\n")})
    BUILDERS["rbd"](c, "r", {"pool": "bench", "size": "1G", "mkfs": "xfs", "conf": "/etc/ceph/c.conf"})
    assert [_level_of(x) for x in _undo_lines(c, "device unmap")] == [0]
    assert [_level_of(x) for x in _undo_lines(c, "umount")] == [0]
    assert _level_of(_undo_lines(c, " rm ")[0]) == 1
    c = ctx()
    BUILDERS["cephfs"](c, "f", {"mons": ["10.0.0.1:6789"], "secret_env": "CEPH_KEY"})
    assert [_level_of(x) for x in _undo_lines(c, "umount")] == [0]
    assert [_level_of(x) for x in _undo_lines(c, "rm -rf --one-file-system")] == [
        0
    ]  # it needs the mount, so it goes before it
    c = ctx({"findmnt": (0, "")})
    BUILDERS["weedmount"](c, "w", {"filer": "10.0.0.1:8888"})
    assert [_level_of(x) for x in _undo_lines(c, "fusermount3")] == [0]
    assert [_level_of(x) for x in _undo_lines(c, "systemctl stop")] == [0]


@pytest.mark.parametrize("kind", ["rustfs", "seaweedfs", "versitygw", "valkey"])
def test_everything_a_stack_registers_is_a_stack_undo(kind: str) -> None:
    from cprf_storage.stacks import Member, deploy

    hosts = [FakeHost({"ss -Hltn": (0, "LISTEN")}) for _ in range(2)]
    js = [Journal(h, "20261021T000000-abc123", "/run/cprf") for h in hosts]
    members = [
        Member(f"n{i}", h, js[i], f"10.0.32.{i + 1}", f"/var/tmp/cprf-x-{kind}", lambda n: f"/bin/{n}")
        for i, h in enumerate(hosts)
    ]
    deploy(kind, {"kind": kind, "hosts": ["n0", "n1"]}, members)
    lines = [x for h in hosts for x in h.cmds if x.startswith("printf '%s")]
    assert lines and all(_level_of(x) == 2 for x in lines)
    # afterwards a target on the same journal is a default one again
    js[0].undo("echo later")
    assert _level_of(hosts[0].cmds[-1]) == 1


def test_umount_is_bounded_and_aborts_the_fuse_connection_when_the_polite_way_fails(tmp_path: Path) -> None:
    from cprf_storage.targets import _umount

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "log"

    def tool(name: str, body: str) -> None:
        f = bin_ / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)

    tool("findmnt", 'echo "0:112 fuse.geesefs"')
    for t in ("fusermount3", "fusermount"):
        tool(t, f'echo "{t} $*" >> {log}; case "$*" in *-uz*) exit 0;; *) exit 1;; esac')
    tool("umount", f'echo "umount $*" >> {log}; exit 1')
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
    r = subprocess.run(["sh", "-c", _umount("/mnt/x")], env=env, capture_output=True, text=True, timeout=30)
    calls = log.read_text().splitlines()
    assert (
        calls[0].startswith("fusermount3 -u /mnt/x") and "-uz" not in calls[0]
    )  # the polite unmount comes first
    assert any("-uz" in x for x in calls)  # then the lazy detach
    assert (
        "/sys/fs/fuse/connections/112/abort" in r.stderr
    )  # the abort was attempted for this exact connection
    assert "timeout -k" in _umount("/mnt/x")


def test_umount_of_something_that_is_not_mounted_never_aborts_and_never_hangs() -> None:
    from cprf_storage.targets import _umount

    r = subprocess.run(
        ["sh", "-c", _umount("/nonexistent/cprf-x")], capture_output=True, text=True, timeout=60
    )
    assert "abort" not in r.stderr


def test_umount_does_not_abort_a_non_fuse_mount(tmp_path: Path) -> None:
    from cprf_storage.targets import _umount

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    f = bin_ / "findmnt"
    f.write_text('#!/bin/sh\necho "0:55 ceph"\n')
    f.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}
    r = subprocess.run(
        ["sh", "-c", _umount("/nonexistent/cprf-x")], env=env, capture_output=True, text=True, timeout=60
    )
    assert "abort" not in r.stderr


# --- O19 -----------------------------------------------------------------------------------------------------------------------


def test_the_footprint_cell_is_marked_to_run_last() -> None:
    from cprf_storage.suites.footprint import test_footprint

    assert any(m.name == "cprf_last" for m in test_footprint.pytestmark)  # type: ignore[attr-defined]
