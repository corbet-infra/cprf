# SPDX-License-Identifier: LGPL-3.0-or-later
"""Data model shared by the candidates, the workloads and the suites."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from cprf.host import Host
from cprf.journal import Journal


class Infeasible(RuntimeError):
    """The candidate cannot work on this link (the suite skips it and says why)."""


@dataclass
class Node:
    host: Host
    journal: Journal
    role: int  # 1 = client side (A), 2 = server side (B)
    addr: dict[str, str]  # NIC -> IPv4 address
    nics: list[str]
    tools: dict[str, str] = field(default_factory=dict)  # name -> resolved path
    servers: set[str] = field(default_factory=set)
    dev: dict[str, str] = field(default_factory=dict)  # logical NIC name -> real device on this node

    def step(self, do: str, undo: str | None = None) -> str:
        return self.journal.step(do, undo)

    def daemon(self, name: str, cmd: str, marker: str) -> None:
        """Start a background process under setsid; its pid file lives in the journal directory; the undo kills only that pid, after checking its command line."""
        pid = f"{self.journal.dir}/{name}.pid"
        self.step(
            f"setsid sh -c '{cmd} >/dev/null 2>&1 & echo $! > {pid}' </dev/null >/dev/null 2>&1; "
            f'for i in $(seq 1 40); do p=$(cat {pid} 2>/dev/null); [ -n "$p" ] && kill -0 "$p" 2>/dev/null && break; sleep 0.05; done',
            f'p=$(cat {pid} 2>/dev/null); [ -n "$p" ] && grep -q {marker} /proc/$p/cmdline 2>/dev/null && kill $p; true',
        )

    def module(self, name: str) -> None:
        """Load a kernel module; unloaded again at teardown only if this run loaded it."""
        if not self.host.exists(f"/sys/module/{name}"):
            self.step(f"modprobe {name}", f"modprobe -r {name} 2>/dev/null; true")

    def d(self, nic: str) -> str:
        return self.dev.get(nic, nic)

    def tool(self, name: str) -> str:
        return shlex.quote(self.tools.get(name, name))


@dataclass
class Spec:
    """One candidate as the matrix names it: 'kernel-wg:2:both' = name:tunnels-per-NIC:nic."""

    name: str
    tunnels: int = 1
    nic: str = "both"
    balance: str = ""  # ecmp | fanout; empty = the candidate's default

    @classmethod
    def parse(cls, text: str) -> Spec:
        parts = text.split(":")
        return cls(
            parts[0],
            int(parts[1]) if len(parts) > 1 and parts[1] else 1,
            parts[2] if len(parts) > 2 and parts[2] else "both",
            parts[3] if len(parts) > 3 else "",
        )

    @property
    def label(self) -> str:
        return f"{self.name}:{self.tunnels}:{self.nic}"


@dataclass
class Candidate:
    spec: Spec
    idx: int
    targets: list[str]  # addresses on B the client sends to
    client_ns: str = ""
    server_ns: str = ""
    family: int = 4
    mtu: int = 1500
    mptcp: bool = False  # the client speaks MPTCP (iperf3 -m) to the MPTCP server port

    @property
    def label(self) -> str:
        return self.spec.label

    def ns_prefix(self, role: int) -> str:
        ns = self.client_ns if role == 1 else self.server_ns
        return f"ip netns exec {ns} " if ns else ""


@dataclass
class Tunnel:
    t: int  # number inside the group (addresses, ports, if_ids derive from it)
    nic: str
    dev: str


@dataclass
class Group:
    """All tunnels of one technology on a link. They are only ever added (grow) and torn down together at the end."""

    name: str
    idx: int
    balance: str  # ecmp | fanout
    mtu: int
    tunnels: list[Tunnel] = field(default_factory=list)
    routed: bool = False


def nics_of(spec: Spec, nics: list[str]) -> list[str]:
    return nics if spec.nic == "both" else [spec.nic]
