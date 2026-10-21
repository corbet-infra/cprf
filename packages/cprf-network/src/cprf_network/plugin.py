# SPDX-License-Identifier: LGPL-3.0-or-later
"""Network fixtures: 'link' (two hosts, tools, addresses, firewall hooks) and 'group'/'candidate' (one build at a time; variants only re-point the traffic)."""

from __future__ import annotations

import shlex
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from cprf.session import Cprf
from cprf.tools import ToolSpec

from cprf_network.candidates import ADDERS, NS_BUILDERS, open_group, plain, select
from cprf_network.measure import Link
from cprf_network.model import Candidate, Group, Infeasible, Node, Spec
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
        "--net-tuning",
        default="",
        help="host tuning for the whole run, comma separated: cc:<algorithm> (cubic, bbr ...), udpgro, espoffload",
    )
    g.addoption(
        "--net-nixpkgs",
        default="nixpkgs",
        help="flake reference the tool provider builds from (nix provider)",
    )


def _specs(config: pytest.Config) -> list[Spec]:
    return [Spec.parse(s) for s in config.getoption("net_candidates").split(",") if s]


def _tools(ref: str) -> dict[str, ToolSpec]:
    return {
        "iperf3": ToolSpec("iperf3", nix=f"{ref}#iperf3"),
        "netserver": ToolSpec("netserver", nix=f"{ref}#netperf", version_cmd="-V"),
        "sockperf": ToolSpec("sockperf", nix=f"{ref}#sockperf"),
        "flent": ToolSpec("flent", nix=f"{ref}#flent"),
        "wg": ToolSpec("wg", nix=f"{ref}#wireguard-tools"),
        "wireguard-go": ToolSpec("wireguard-go", nix=f"{ref}#wireguard-go", version_cmd="--version"),
        "ping": ToolSpec("ping", nix=f"{ref}#iputils", version_cmd="-V"),
        "ethtool": ToolSpec("ethtool", nix=f"{ref}#ethtool"),
        "python3": ToolSpec("python3", nix=f"{ref}#python3"),
        "nginx": ToolSpec("nginx", nix=f"{ref}#nginx", version_cmd="-v"),
        "curl": ToolSpec("curl", nix=f"{ref}#curl"),
        "openssl": ToolSpec("openssl", nix=f"{ref}#openssl.bin", version_cmd="version"),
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
    et = node.tool("ethtool")
    c.add_facts(
        name,
        {
            f"offload.{n}": h.sh(
                f"{et} -k {node.d(n)} | awk -F': ' '/: on/{{gsub(/\\t/, \"\", $1); printf \"%s \", $1}}'"
            )
            for n in nics
        },
    )
    return node


def _firewall(me: Node, peer: Node) -> None:
    """Site-specific rules come from the inventory: fw_open = [[do, undo], ...] with {peer} (an address of the other node)."""
    for do, undo in me.host.cfg.get("fw_open", []):
        for addr in peer.addr.values():
            me.step(do.format(peer=shlex.quote(addr)), undo.format(peer=shlex.quote(addr)))


def _tune(n: Node, name: str) -> None:
    """A host setting for the whole run; the previous value is read first and restored by the journal."""
    if name.startswith(
        "cc:"
    ):  # congestion control, e.g. cc:cubic or cc:bbr (record the host's own value in the manifest)
        cc = shlex.quote(name[3:])
        prev = n.host.sh("sysctl -n net.ipv4.tcp_congestion_control")
        n.step(
            f"modprobe tcp_{cc} 2>/dev/null; sysctl -qw net.ipv4.tcp_congestion_control={cc}",
            f"sysctl -qw net.ipv4.tcp_congestion_control={prev}",
        )
    elif name == "udpgro":
        et = n.tool("ethtool")
        for nic in n.nics:
            prev = n.host.sh(f"{et} -k {n.d(nic)} | awk '/rx-udp-gro-forwarding:/ {{print $2}}'")
            if prev in ("on", "off"):
                n.step(
                    f"{et} -K {n.d(nic)} rx-udp-gro-forwarding on",
                    f"{et} -K {n.d(nic)} rx-udp-gro-forwarding {prev}",
                )
    elif name == "espoffload":  # software GSO/GRO for ESP
        n.module("esp4_offload")
    else:
        raise pytest.UsageError(f"unknown --net-tuning {name!r} (cc:<algorithm>, udpgro, espoffload)")


@pytest.fixture(scope="session")
def link(cprf: Cprf, pytestconfig: pytest.Config) -> Link:
    nics = pytestconfig.getoption("net_nics").split(",")
    ref = pytestconfig.getoption("net_nixpkgs")
    a = _node(cprf, pytestconfig.getoption("net_a"), 1, nics, ref)
    b = _node(cprf, pytestconfig.getoption("net_b"), 2, nics, ref)
    _firewall(a, b)
    _firewall(b, a)
    for name in [x for x in pytestconfig.getoption("net_tuning").split(",") if x]:
        _tune(a, name)
        _tune(b, name)
    start_servers(b, Candidate(Spec("plain"), 0, []))  # host namespace, once: independent of every tunnel
    return Link(a, b, nics, pytestconfig.getoption("net_streams"))


@dataclass
class _GroupRun:
    """One build on the link and the variants measured on it, in order."""

    key: str
    kind: str  # plain | ns (snat, ipv6-node64: one namespace build) | tunnels
    variants: list[Spec]


def _levels(top: int) -> list[int]:
    out, k = [], 1
    while k < top:
        out.append(k)
        k *= 2
    return out + [top]


def _plan(config: pytest.Config) -> list[_GroupRun]:
    """Order of the run: plain first, one group per tunnel technology (ens18 at 1, 2, 4 ... tunnels, then ens19, then both
    NICs, all on the same growing build), snat, and plain again at the end as a drift reference."""
    specs = _specs(config)
    nic_order = {n: i for i, n in enumerate(config.getoption("net_nics").split(",") + ["both"])}
    runs: list[_GroupRun] = []
    plain = [s for s in specs if s.name == "plain"]
    if plain:
        runs.append(_GroupRun("plain", "plain", plain))
    for name in ADDERS:
        mine = [s for s in specs if s.name == name]
        if not mine:
            continue
        seen: dict[str, Spec] = {}
        for s in mine:
            for k in _levels(s.tunnels):
                v = Spec(name, k, s.nic, s.balance)
                seen.setdefault(v.label, v)
        ordered = sorted(seen.values(), key=lambda v: (nic_order.get(v.nic, 99), v.tunnels))
        runs.append(_GroupRun(name, "tunnels", ordered))
    for s in specs:
        if s.name in NS_BUILDERS:
            runs.append(_GroupRun(f"{s.name}:{s.nic}", "ns", [s]))
    if plain:
        runs.append(_GroupRun("plain#end", "plain", plain))
    return runs


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "candidate" in metafunc.fixturenames:
        params = [(r, v) for r in _plan(metafunc.config) for v in r.variants]
        metafunc.parametrize(
            ["group", "variant"],
            params,
            indirect=["group"],
            scope="session",
            ids=[f"{r.key}/{v.label}" for r, v in params],
        )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """One build at a time: every group's cells stay together and its variants run in plan order (1, 2, 4 tunnels ...);
    the order inside one variant stays as other plugins (pytest-randomly) chose it."""
    pos = {
        (r.key, v.label): (gi, vi) for gi, r in enumerate(_plan(config)) for vi, v in enumerate(r.variants)
    }

    def key(item: pytest.Item) -> tuple[int, int]:
        cs = getattr(item, "callspec", None)
        if cs is None or "group" not in cs.params:
            return (-1, -1)
        return pos.get((cs.params["group"].key, cs.params["variant"].label), (-1, -1))

    items.sort(key=key)


class _Live:
    def __init__(self, link: Link, run: _GroupRun, idx: int) -> None:
        self.link, self.run, self.idx = link, run, idx
        self.group: Group | None = None
        self.ns: Candidate | str | None = None
        self.current: tuple[str, Candidate | str] | None = None
        self.broken = ""

    def get(self, v: Spec) -> Candidate | str:
        if self.current and self.current[0] == v.label:
            return self.current[1]
        a, b = self.link.a, self.link.b
        if self.broken:
            return self.broken
        try:
            if self.run.kind == "plain":
                cand: Candidate | str = plain(a, b, v, self.idx)
            elif self.run.kind == "ns":
                if self.ns is None:
                    self.ns = NS_BUILDERS[v.name](a, b, v, self.idx)
                    start_servers(b, self.ns)
                cand = self.ns
            else:
                assert self.group is not None
                cand = select(a, b, self.group, v)
        except Infeasible as e:
            cand = str(e)
        except RuntimeError as e:
            # a build step failed: its partial state stays in the journal (undone at the group's end); every later
            # variant of this build reports the same reason instead of building on top of it
            self.broken = cand = f"build failed: {e}"
        if not isinstance(cand, str):
            # 5 probes: the first ones can be lost while neighbour discovery resolves (IPv6); one reply is enough
            r = a.host.run(f"{cand.ns_prefix(1)}ping -c 5 -W 2 -i 0.2 {cand.targets[0]}", check=False)
            if r.rc != 0:
                cand = f"no reachability to {cand.targets[0]}"
        self.current = (v.label, cand)
        return cand


@pytest.fixture(scope="session")
def group(request: pytest.FixtureRequest, link: Link) -> Iterator[_Live]:
    """ONE build (a tunnel technology, or snat) exists at a time. Its steps are undone exactly, from the journal marks
    taken before it, as soon as its last variant is measured; the next build starts on a clean link (plan order:
    plain, the tunnel technologies, the namespace candidates snat and ipv6-node64, plain again)."""
    run: _GroupRun = request.param
    idx = [r.key for r in _plan(request.config)].index(run.key) + 1
    marks = (link.a.journal.mark(), link.b.journal.mark())
    servers = set(link.b.servers)
    live = _Live(link, run, idx)
    if run.kind == "tunnels":
        live.group = open_group(link.a, link.b, run.key, run.variants[0].balance, idx)
    try:
        yield live
    finally:
        link.a.journal.rollback(marks[0])
        link.b.journal.rollback(marks[1])
        link.b.servers = servers


@pytest.fixture
def candidate(group: _Live, variant: Spec) -> tuple[str, Candidate | str]:
    """(label, the variant ready to measure, or why it is infeasible here)."""
    label = variant.label + ("@end" if group.run.key.endswith("#end") else "")
    return label, group.get(variant)
