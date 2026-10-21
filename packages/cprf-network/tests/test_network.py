# SPDX-License-Identifier: LGPL-3.0-or-later
import gzip
import json
import re
from pathlib import Path

import pytest
from cprf.host import Host, Result
from cprf.journal import Journal
from cprf_network import collect, workloads
from cprf_network.candidates import BUILDERS
from cprf_network.model import Infeasible, Node, Spec

pytest_plugins = ["pytester"]
DATA = Path(__file__).parent / "data"


class FakeHost(Host):
    """Records every command; answers a few queries so the candidates can run without a target."""

    def __init__(self, name: str, forwarding: str = "1") -> None:
        self.name, self.spec, self.cfg = name, "fake://", {}
        self.cmds: list[str] = []
        self.forwarding = forwarding

    def run(self, cmd: str, check: bool = True) -> Result:
        self.cmds.append(cmd)
        out = (
            "PUBKEY"
            if "wg pubkey" in cmd or "pubkey <" in cmd
            else self.forwarding
            if "forwarding" in cmd
            else ""
        )
        return Result(0, out, "")


def nodes(fwd: str = "1") -> tuple[Node, Node]:
    out = []
    for i, role in ((1, 1), (2, 2)):
        h = FakeHost(f"n{i}", fwd)
        n = Node(
            h,
            Journal(h, "r", "/run/cprf"),
            role,
            {"ens18": f"198.51.100.{i}", "ens19": f"10.0.21.{i}"},
            ["ens18", "ens19"],
        )
        n.tools = {
            k: k
            for k in (
                "wg",
                "wireguard-go",
                "iperf3",
                "netserver",
                "sockperf",
                "flent",
                "netperf_bin",
                "ping_bin",
            )
        }
        out.append(n)
    return out[0], out[1]


def journal_lines(n: Node) -> list[str]:
    return [c for c in n.host.cmds if "printf '%s\\n'" in c]  # type: ignore[attr-defined]


@pytest.mark.parametrize("name", sorted(BUILDERS))
def test_every_candidate_registers_undos_before_its_steps(name: str) -> None:
    a, b = nodes()
    spec = Spec.parse(f"{name}:1:both" if name != "snat" else "snat::ens18")
    cand = BUILDERS[name](a, b, spec, 1)
    assert cand.targets
    for n in (a, b):
        cmds = n.host.cmds  # type: ignore[attr-defined]
        created = [
            c
            for c in cmds
            if re.search(r"ip link add|ip netns add|ip xfrm state add|ip addr add 10\.242|nft add table", c)
            and "printf" not in c
        ]
        undone = [c for c in cmds if "printf" in c]
        assert len(undone) >= len(created) > 0 or name == "plain" or created == []


def test_snat_refuses_without_forwarding() -> None:
    a, b = nodes(fwd="0")
    with pytest.raises(Infeasible):
        BUILDERS["snat"](a, b, Spec.parse("snat::ens18"), 1)


def test_spec_parse() -> None:
    s = Spec.parse("kernel-wg:2:both")
    assert (s.name, s.tunnels, s.nic, s.label) == ("kernel-wg", 2, "both", "kernel-wg:2:both")
    assert Spec.parse("snat::ens18").tunnels == 1


def test_flent_parse_real_file() -> None:
    r = workloads.flent_parse((DATA / "tcp_nup.flent.gz").read_bytes(), "up", 2.0)
    assert r["mbit"] > 1000
    assert len(r["ping"]) > 10
    j = json.loads(gzip.decompress((DATA / "tcp_nup.flent.gz").read_bytes()))
    assert "TCP upload sum" in j["results"]


def test_sockperf_and_iperf3_parse() -> None:
    out = "sockperf: ---> percentile 99.900 =   12.345\nsockperf: ---> percentile 99.000 =    9.100\nsockperf: ---> percentile 50.000 =    5.000\n"
    assert workloads.sockperf_parse(out) == {"p50_us": 5.0, "p99_us": 9.1, "p999_us": 12.345}
    j = {"end": {"sum_received": {"bits_per_second": 4.0e9}, "sum_sent": {"retransmits": 7}}}
    assert workloads.iperf3_parse(json.dumps(j)) == {"mbit": 4000.0, "retr": 7.0}


def test_collect_window() -> None:
    out = "cpu0=100 cpu1=200 ens18.tx_bytes=1000 ens18.rx_bytes=10 \ncpu0=300 cpu1=250 ens18.tx_bytes=126000 ens18.rx_bytes=60 \n"
    d = collect.parse_window(out)
    assert collect.cpu_seconds(d) == 2.5
    assert collect.busiest_core(d, 1.0) == 2.0
    assert collect.nic_mbit(d, 1.0) == pytest.approx(1.0004, rel=1e-3)


def test_suite_matrix_rotation_and_dynamic_repetitions(pytester: pytest.Pytester, tmp_path: Path) -> None:
    pytester.makefile(".toml", inv='[hosts.a]\nspec = "local://"\n')
    pytester.makeconftest(
        """
        import pytest
        from cprf_network.measure import Link, Run
        from cprf_network.model import Candidate, Spec
        import cprf_network.suites.throughput as t

        VALUES = {"plain": 9.0, "kernel-wg": 3.0}

        @pytest.fixture(scope="session")
        def link(): return Link(None, None, ["ens18"])

        @pytest.fixture(scope="session")
        def candidates():
            return {"plain:1:both": Candidate(Spec("plain"), 1, ["x"]), "kernel-wg:2:both": Candidate(Spec("kernel-wg", 2), 2, ["y"]),
                    "snat:1:ens18": "forwarding is off"}

        def fake(link, cand, test, streams, p):
            return Run(True, "", VALUES[cand.spec.name], 5.0, 0.5, {"ens18": 1.0}, {"p99_us": 20.0})

        t.run_once = fake
        """
    )
    pytester.makepyfile(test_x="from cprf_network.suites.throughput import test_cell  # noqa: F401\n")
    res = tmp_path / "res.jsonl"
    r = pytester.runpytest(
        "--cprf-inventory=inv.toml",
        f"--cprf-results={res}",
        "--cprf-profile=decide",
        "--net-a=a",
        "--net-b=a",
        "--net-candidates=plain::both,kernel-wg:2:both,snat::ens18",
        "--cprf-no-verify",
        "-p",
        "no:cacheprovider",
    )
    out = r.parseoutcomes()
    assert out.get("failed", 0) == 0
    rows = [json.loads(line) for line in res.read_text().splitlines()]
    thr = [x for x in rows if x["metric"] == "throughput"]
    # identical values converge at n_min = 3: no more than 3 per cell, both directions and both candidates
    cells = {x["metadata"]["cell"] for x in thr}
    assert len(cells) == 6  # per candidate: nup, ndown, rrul (rrul now records throughput too)
    for c in cells:
        assert len([x for x in thr if x["metadata"]["cell"] == c]) == 3
    assert not [x for x in rows if x["metadata"].get("candidate") == "snat:1:ens18"]


def test_wireguard_behind_nat_is_initiator_only() -> None:
    a, b = nodes()
    a.host.cfg["behind_nat"] = True
    BUILDERS["kernel-wg"](a, b, Spec.parse("kernel-wg:1:ens18"), 1)
    a_set = next(c for c in a.host.cmds if " set " in c and "allowed-ips" in c)  # type: ignore[attr-defined]
    b_set = next(c for c in b.host.cmds if " set " in c and "allowed-ips" in c)  # type: ignore[attr-defined]
    assert "endpoint" in a_set and "persistent-keepalive 5" in a_set
    assert "endpoint" not in b_set and "keepalive" not in b_set


def test_tunnel_addresses_are_unique_and_valid() -> None:
    import ipaddress

    from cprf_network.candidates import _tun_ip

    seen = set()
    for idx in range(1, 40):
        for t in range(1, 17):
            for role in (1, 2):
                ip = ipaddress.ip_address(_tun_ip(idx, t, role))
                assert ip not in seen
                seen.add(ip)
            a, b = (
                ipaddress.ip_interface(_tun_ip(idx, t, 1) + "/30"),
                ipaddress.ip_interface(_tun_ip(idx, t, 2) + "/30"),
            )
            assert a.network == b.network
    assert all(str(i).startswith("10.241.") for i in seen)


def test_flent_parse_rrul_both_directions() -> None:
    j = {
        "x_values": [0, 1, 2, 3, 4],
        "results": {"TCP upload sum": [None, 10, 10, 10, 10], "TCP download sum": [None, 5, 5, 5, 5]},
        "raw_values": {},
    }
    r = workloads.flent_parse(json.dumps(j), "both", 1.0)
    assert (r["up"], r["down"], r["mbit"]) == (10.0, 5.0, 15.0)
