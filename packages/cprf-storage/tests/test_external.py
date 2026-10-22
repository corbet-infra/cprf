# SPDX-License-Identifier: LGPL-3.0-or-later
"""External S3 stacks: config parsing, command building (no secret in any command), the aggregate sum, clean verification."""

import json
from pathlib import Path

import pytest
from cprf.host import Host, Result
from cprf.journal import Journal
from cprf_storage.external import (
    DEFAULT_CELLS,
    aggregate,
    iperf_cmd,
    leftovers,
    parse_external,
    prepare,
    run_warp_client,
    verify_clean,
    verify_clean_all,
)
from cprf_storage.model import Refused
from cprf_storage.workloads.common import Result as WResult
from cprf_storage.workloads.common import Row
from cprf_storage.workloads.warp import WarpParams, parse_warp

DATA = Path(__file__).parent / "data"
AK, SK = "AKEXAMPLE", "S3cr3t/Value+1"
RUN = "20261021T000000-abc123"
SPEC = {
    "kind": "external-s3",
    "endpoint": "https://185.148.0.193:4780",
    "insecure": True,
    "credentials": {"sops": "~/x.yml", "access": "vgw_access_key", "secret": "vgw_secret_key"},
    "clients": ["fra-01", "fra-02", "fra-03"],
}


class Fake(Host):
    def __init__(self, name: str = "fra-01", answers: dict[str, tuple[int, str]] | None = None) -> None:
        self.name, self.spec, self.cfg = name, "fake://", {}
        self.cmds: list[str] = []
        self.stdin: list[tuple[str, str]] = []
        self.answers = answers or {}

    def run(self, cmd: str, check: bool = True) -> Result:
        self.cmds.append(cmd)
        for k, (rc, out) in self.answers.items():
            if k in cmd:
                return Result(rc, out, "")
        return Result(0, "", "")

    def run_stdin(self, cmd: str, data: str, check: bool = True) -> Result:
        self.stdin.append((cmd, data))
        return Result(0, "", "")


def client(answers: dict[str, tuple[int, str]] | None = None, name: str = "fra-01"):  # type: ignore[no-untyped-def]
    h = Fake(name, answers=answers)
    ext = parse_external("seedbox", SPEC)
    c = prepare(ext, h, Journal(h, RUN, "/run/cprf"), RUN, lambda n: f"/bin/{n}", AK, SK)
    return ext, h, c


def test_parse_defaults_and_info_without_credentials() -> None:
    ext = parse_external("seedbox", SPEC)
    assert ext.tls and ext.insecure and ext.host_port == "185.148.0.193:4780"
    assert [(c.obj_size, c.concurrent) for c in ext.cells] == [
        (d["obj_size"], d["concurrent"]) for d in DEFAULT_CELLS
    ]
    assert ext.clients[0] == "fra-01" and ext.iperf3 == ""
    assert "vgw" not in json.dumps(ext.info()) and AK not in json.dumps(ext.info())


@pytest.mark.parametrize(
    "change",
    [
        {"endpoint": "ftp://x:1"},
        {"tls": False},
        {"ca_file": "/c.pem"},
        {"clients": []},
        {"clients": ["a", "a"]},
        {"credentials": {"sops": "f"}},
        {"cells": [{"obj_size": "1MiB", "concurrent": 0}]},
        {"iperf3": "nohostport"},
        {"kind": "rustfs"},
    ],
)
def test_parse_rejects_bad_config(change: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ValueError):
        parse_external("s", {**SPEC, **change})


def test_pinned_ca_instead_of_insecure_is_accepted() -> None:
    spec = {k: v for k, v in SPEC.items() if k != "insecure"} | {
        "ca_file": "/c.pem",
        "iperf3": "10.0.0.1:5201",
    }
    ext = parse_external("s", spec)
    assert ext.ca_file == "/c.pem" and not ext.insecure and ext.iperf3 == "10.0.0.1:5201"


def test_credentials_go_only_through_stdin_into_shm_and_the_undo_is_journaled_first() -> None:
    ext, h, c = client()
    assert len(h.stdin) == 1
    cmd, data = h.stdin[0]
    assert SK in data and AK in data and "WARP_SECRET_KEY" in data and "MC_HOST_cprf" in data
    assert "umask 077" in cmd and c.env_file.startswith("/dev/shm/cprf-") and SK not in cmd and AK not in cmd
    assert not any(SK in x or AK in x for x in h.cmds)
    first = next(i for i, x in enumerate(h.cmds) if "shred -u" in x)
    assert first < len(h.cmds) and "mkdir -m 0700 /dev/shm/" in h.cmds[first]


def test_ca_is_written_by_stdin_and_exported() -> None:
    h = Fake()
    ext = parse_external("s", {k: v for k, v in SPEC.items() if k != "insecure"} | {"ca_file": "/c.pem"})
    prepare(
        ext,
        h,
        Journal(h, RUN, "/run/cprf"),
        RUN,
        lambda n: f"/bin/{n}",
        AK,
        SK,
        "-----BEGIN CERTIFICATE-----\n",
    )
    assert len(h.stdin) == 2 and "BEGIN CERTIFICATE" in h.stdin[0][1]
    assert "SSL_CERT_FILE=" in h.stdin[1][1]


def test_warp_command_has_no_secret_and_carries_tls_flags_and_sizes() -> None:
    ext, h, c = client()
    h.answers["--json"] = (0, (DATA / "warp_get.json").read_text())
    r = run_warp_client(
        ext,
        c,
        WarpParams(op="get", duration=15, obj_size="64KiB", concurrent=32, objects=500),
        start_at=1_800_000_000,
    )
    run = next(x for x in h.cmds if "/bin/warp get" in x)
    assert "--host 185.148.0.193:4780 --tls --insecure" in run and "--obj.size 64KiB --concurrent 32" in run
    assert "--objects 500" in run and "--duration 15s" in run and "date +%s" in run and "1800000000" in run
    assert SK not in run and AK not in run and f". {c.env_file}" in run
    assert not any(SK in x or AK in x for x in h.cmds)
    assert (
        r.extra["client_host"] == "fra-01" and r.extra["warp_op"] == "get" and r.extra["bucket"] == c.bucket
    )
    assert c.bucket == f"cprf-{RUN}-fra-01".lower()


def test_put_has_no_objects_flag_and_unknown_op_is_refused() -> None:
    ext, h, c = client()
    h.answers["--json"] = (0, (DATA / "warp_get.json").read_text())
    run_warp_client(ext, c, WarpParams(op="put"))
    assert "--objects" not in next(x for x in h.cmds if "/bin/warp put" in x)
    with pytest.raises(Refused):
        run_warp_client(ext, c, WarpParams(op="bogus"))


def test_iperf_command_targets_the_operator_server() -> None:
    ext, h, c = client()
    assert (
        iperf_cmd(c.__class__(**{**c.__dict__, "iperf3": "/bin/iperf3"}), "10.0.0.1:5201", 10)
        == "/bin/iperf3 -c 10.0.0.1 -p 5201 -t 10 -O 2 -J"
    )


def _res(bw: float, ops: float, p99: float, avg: float, err: float = 0) -> WResult:
    return WResult(
        [
            Row("warp_get_bw", bw, "MiB/s"),
            Row("warp_get_ops", ops, "ops/s"),
            Row("warp_get_errors", err, "count"),
            Row("warp_get_lat_avg_ms", avg, "ms"),
            Row("warp_get_lat_p99_ms", p99, "ms"),
        ],
        {"workload": "warp", "client_host": "x", "bucket": "b", "warp_op": "get"},
    )


def test_aggregate_sums_throughput_and_takes_worst_tail_and_mean_average() -> None:
    a = aggregate(
        {"fra-01": _res(10, 100, 50, 10, 1), "fra-02": _res(20, 300, 90, 30), "fra-03": _res(30, 100, 70, 20)}
    )
    v = {r.metric: r.value for r in a.rows}
    assert v["warp_get_bw"] == 60 and v["warp_get_ops"] == 500 and v["warp_get_errors"] == 1
    assert v["warp_get_lat_p99_ms"] == 90 and v["warp_get_lat_avg_ms"] == 20
    assert (
        a.extra["scope"] == "aggregate"
        and a.extra["n_clients"] == 3
        and a.extra["client_hosts"] == ["fra-01", "fra-02", "fra-03"]
    )
    assert "client_host" not in a.extra and "bucket" not in a.extra
    assert {r.metric for r in a.rows} == {r.metric for r in _res(1, 1, 1, 1).rows}


def test_aggregate_of_real_warp_output_keeps_the_metric_names() -> None:
    one = parse_warp((DATA / "warp_get.json").read_text())
    a = aggregate({"a": one, "b": one})
    assert [r.metric for r in a.rows] == [r.metric for r in one.rows]
    bw = next(r.value for r in one.rows if r.metric.endswith("_bw"))
    assert next(r.value for r in a.rows if r.metric.endswith("_bw")) == pytest.approx(2 * bw)


def test_leftover_listing() -> None:
    ls = "[2026-10-22 10:00:00 UTC]     0B cprf-20261021t000000-abc123-fra-01/\n[2026-10-22 10:00:00 UTC]     0B other/\n"
    assert leftovers(ls, "cprf-20261021t000000-abc123") == ["cprf-20261021t000000-abc123-fra-01"]
    assert leftovers("", "cprf-x") == []


def test_verify_clean_removes_the_bucket_then_lists() -> None:
    ext, h, c = client({"ls cprf": (0, "[x]     0B other/\n")})
    assert verify_clean(ext, c, RUN) == []
    rb = next(i for i, x in enumerate(h.cmds) if "rb --force" in x and "--insecure" in x)
    ls = next(i for i, x in enumerate(h.cmds) if x.endswith("--insecure ls cprf"))
    assert rb < ls
    ext, h, c = client({"ls cprf": (0, f"[x]     0B {c.bucket}/\n")})
    assert verify_clean(ext, c, RUN) == [c.bucket]
    ext, h, c = client({"ls cprf": (1, "")})
    assert "cannot confirm clean" in verify_clean(ext, c, RUN)[0]


def test_verify_clean_all_removes_every_clients_bucket_before_the_one_listing() -> None:
    """O23: a listing after each client's own removal saw the buckets of the clients not yet done and reported them."""
    ext, h1, c1 = client({"ls cprf": (0, "")}, "fra-01")
    _, h2, c2 = client({"ls cprf": (0, "")}, "fra-02")
    _, h3, c3 = client({"ls cprf": (0, "")}, "fra-03")
    events: list[str] = []
    for h in (h1, h2, h3):
        orig = h.run

        def run(cmd: str, check: bool = True, _o=orig, _n=h.name):  # type: ignore[no-untyped-def]
            if "rb --force" in cmd and "--insecure" in cmd:
                events.append(f"rb {_n}")
            if cmd.endswith("--insecure ls cprf"):
                events.append(f"ls {_n}")
            return _o(cmd, check)

        h.run = run
    assert verify_clean_all(ext, [c1, c2, c3], RUN) == []
    assert events == ["rb fra-01", "rb fra-02", "rb fra-03", "ls fra-01"]


def test_verify_clean_all_reports_a_bucket_that_is_really_left_and_a_failed_listing() -> None:
    ext, h1, c1 = client({"ls cprf": (0, "")}, "fra-01")
    _, h2, c2 = client({}, "fra-02")
    h1.answers = {"ls cprf": (0, f"[x]     0B {c2.bucket}/\n[x] 0B other/\n")}
    assert verify_clean_all(ext, [c1, c2], RUN) == [c2.bucket]
    h1.answers = {"ls cprf": (1, "")}
    assert "cannot confirm clean" in verify_clean_all(ext, [c1, c2], RUN)[0]
    assert verify_clean_all(ext, [], RUN) == []
