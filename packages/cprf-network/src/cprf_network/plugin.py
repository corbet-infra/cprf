# SPDX-License-Identifier: LGPL-3.0-or-later
"""Network fixtures: 'link' (two hosts, tools, addresses, firewall hooks) and 'candidates' (the requested tunnels, all up at once so the order can be shuffled)."""

from __future__ import annotations

import shlex
from collections.abc import Iterator

import pytest
from cprf.session import Cprf
from cprf.tools import ToolSpec

from cprf_network.candidates import BUILDERS
from cprf_network.measure import Link
from cprf_network.model import Candidate, Infeasible, Node, Spec
from cprf_network.workloads import start_servers

DEFAULT = "plain::both,geneve:1:both,kernel-wg:2:both,wireguard-go:2:both,ipsec:2:both,snat::ens18"


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("cprf-network")
    g.addoption("--net-a", help="inventory name of the client node (A)")
    g.addoption("--net-b", help="inventory name of the server node (B)")
    g.addoption("--net-nics", default="ens18,ens19", help="NICs of the link, comma separated")
    g.addoption(
        "--net-candidates", default=DEFAULT, help="name:tunnels-per-nic:nic[:balance], comma separated"
    )
    g.addoption("--net-streams", type=int, default=8)
    g.addoption("--net-tests", default="tcp_nup,tcp_ndown,rrul,lat", help="cells to run, comma separated")
    g.addoption(
        "--net-nixpkgs",
        default="nixpkgs",
        help="flake reference the tool provider builds from (nix provider)",
    )


def _specs(config: pytest.Config) -> list[Spec]:
    return [Spec.parse(s) for s in config.getoption("net_candidates").split(",") if s]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    from cprf.validity import PROFILES

    marked = {
        a.strip()
        for m in metafunc.definition.iter_markers("parametrize")
        for a in (m.args[0] if isinstance(m.args[0], str) else ",".join(m.args[0])).split(",")
    }
    if "candidate_label" in metafunc.fixturenames and "candidate_label" not in marked:
        metafunc.parametrize("candidate_label", [s.label for s in _specs(metafunc.config)])
    if "rep" in metafunc.fixturenames and "rep" not in marked:
        metafunc.parametrize("rep", range(PROFILES[metafunc.config.getoption("cprf_profile")].n_max))


def _tools(ref: str) -> dict[str, ToolSpec]:
    return {
        "iperf3": ToolSpec("iperf3", nix=f"{ref}#iperf3"),
        "netserver": ToolSpec("netserver", nix=f"{ref}#netperf"),
        "sockperf": ToolSpec("sockperf", nix=f"{ref}#sockperf"),
        "flent": ToolSpec("flent", nix=f"{ref}#flent"),
        "wg": ToolSpec("wg", nix=f"{ref}#wireguard-tools"),
        "wireguard-go": ToolSpec("wireguard-go", nix=f"{ref}#wireguard-go", version_cmd="--version"),
        "ping": ToolSpec("ping", nix=f"{ref}#iputils", version_cmd="-V"),
    }


def _node(c: Cprf, name: str, role: int, nics: list[str], ref: str) -> Node:
    h = c.host(name)
    dev = dict(h.cfg.get("nic_map", {}))
    fixed = dict(h.cfg.get("addr", {}))
    addr = {
        n: fixed.get(n)
        or h.sh(
            f"ip -4 -o addr show dev {dev.get(n, n)} scope global | awk '{{print $4}}' | head -1 | cut -d/ -f1"
        )
        for n in nics
    }
    node = Node(h, c.journal(name), role, addr, nics, dev=dev)
    pinned = h.cfg.get(
        "tool_paths", {}
    )  # inventory may deliver tools itself (e.g. where Nix builds must not run as this user)
    for key, spec in _tools(ref).items():
        node.tools[key] = pinned.get(key) or c.tool(name, spec).path
    node.tools["netperf_bin"] = node.tools["netserver"].rsplit("/", 1)[0]
    node.tools["ping_bin"] = node.tools["ping"].rsplit("/", 1)[0]
    return node


def _firewall(me: Node, peer: Node) -> None:
    """Site-specific rules come from the inventory: fw_open = [[do, undo], ...] with {peer} (an address of the other node)."""
    for do, undo in me.host.cfg.get("fw_open", []):
        for addr in peer.addr.values():
            me.step(do.format(peer=shlex.quote(addr)), undo.format(peer=shlex.quote(addr)))


@pytest.fixture(scope="session")
def link(cprf: Cprf, pytestconfig: pytest.Config) -> Link:
    nics = pytestconfig.getoption("net_nics").split(",")
    ref = pytestconfig.getoption("net_nixpkgs")
    a = _node(cprf, pytestconfig.getoption("net_a"), 1, nics, ref)
    b = _node(cprf, pytestconfig.getoption("net_b"), 2, nics, ref)
    _firewall(a, b)
    _firewall(b, a)
    return Link(a, b, nics, pytestconfig.getoption("net_streams"))


@pytest.fixture(scope="session")
def candidates(link: Link, pytestconfig: pytest.Config) -> Iterator[dict[str, Candidate | str]]:
    """label -> Candidate, or the reason it is infeasible here. All candidates are set up concurrently on both nodes
    (each has its own indices, devices and ports) before the first cell. Torn down by the journal at session end."""
    from concurrent.futures import ThreadPoolExecutor

    specs = _specs(pytestconfig)

    def build(item: tuple[int, Spec]) -> tuple[str, Candidate | str]:
        idx, spec = item
        try:
            return spec.label, BUILDERS[spec.name](link.a, link.b, spec, idx)
        except Infeasible as e:
            return spec.label, str(e)

    with ThreadPoolExecutor(max_workers=8) as ex:
        built = dict(ex.map(build, list(enumerate(specs, start=1))))
    out: dict[str, Candidate | str] = {}
    for spec in specs:  # servers and reachability, in the order of the matrix
        cand = built[spec.label]
        if isinstance(cand, str):
            out[spec.label] = cand
            continue
        start_servers(link.b, cand)

    def probe(label: str) -> tuple[str, Candidate | str]:
        cand = built[label]
        assert not isinstance(cand, str)
        r = link.a.host.run(f"{cand.ns_prefix(1)}ping -c 3 -W 2 -i 0.3 {cand.targets[0]}", check=False)
        return label, cand if r.rc == 0 else f"no reachability to {cand.targets[0]}"

    with ThreadPoolExecutor(max_workers=8) as ex:
        out.update(dict(ex.map(probe, [s.label for s in specs if s.label not in out])))
    yield {s.label: out[s.label] for s in specs}
