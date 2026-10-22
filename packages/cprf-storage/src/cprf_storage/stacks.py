# SPDX-License-Identifier: LGPL-3.0-or-later
"""Storage stacks: the servers themselves (RustFS, SeaweedFS, VersityGW, Valkey; Ceph in ceph.py), brought up across several hosts for
one run and taken down again. Own part: no framework starts a throw-away multi-node cluster of these and journals every step.

Every daemon is a transient systemd service (`systemd-run`) with the stack's limits (MemoryMax, CPUQuota), so a stack can run beside
production work without taking more than it was given, and a disruption test can signal its exact main PID. Data lives in a fresh
directory per run and stack (removed at teardown); daemons listen on the hosts' backbone addresses (inventory `backbone`), so the
traffic between them takes the path production traffic takes. Credentials are made here, per run, and reach the hosts only in 0600
files of the run directory; the controller hands them to the targets through `Stack.env`."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any

from cprf.host import Host
from cprf.journal import STACK, Journal

from cprf_storage.model import Refused, q


@dataclass
class Member:
    name: str
    host: Host
    journal: Journal
    addr: str  # the address the daemons listen on and talk to each other over
    root: str  # this run's data directory of the stack on the host
    tool: Callable[[str], str]


@dataclass
class Stack:
    name: str
    kind: str
    members: list[Member]
    endpoints: dict[str, str] = field(default_factory=dict)  # s3, filer, meta ... as the targets need them
    env: dict[str, str] = field(default_factory=dict)  # credentials for the targets (controller side only)
    units: dict[str, tuple[Member, str]] = field(default_factory=dict)  # role -> (member, systemd unit)
    starts: dict[str, str] = field(
        default_factory=dict
    )  # role -> the command that starts it (again, after a kill)
    binaries: dict[str, str] = field(
        default_factory=dict
    )  # role -> the program, as it appears in /proc/<pid>/cmdline
    info: dict[str, Any] = field(default_factory=dict)

    def main_pid(self, role: str) -> tuple[Host, int]:
        m, unit = self.units[role]
        return m.host, int(m.host.sh(f"systemctl show -p MainPID --value {q(unit)}"))


def put_file(host: Host, path: str, body: str) -> None:
    """A 0600 file; the command text carries its content for an instant, so a failure never echoes it."""
    if host.run(f"umask 077 && printf '%s' {q(body)} > {q(path)}", check=False).rc != 0:
        raise RuntimeError(f"{host.name}: could not write {path}")


def limits_of(spec: dict[str, Any]) -> list[str]:
    lim = spec.get("limits", {})
    props = [f"MemoryMax={lim['memory']}"] if "memory" in lim else []
    props += [f"CPUQuota={lim['cpu']}"] if "cpu" in lim else []
    return props


def service(
    st: Stack, m: Member, role: str, cmd: str, spec: dict[str, Any], env_file: str = "", cwd: str = ""
) -> str:
    """Start one daemon as a transient unit; the undo stops it (and only it: the unit name carries the run and the stack)."""
    unit = f"cprf-{m.journal.dir.rsplit('/', 1)[-1]}-{st.name}-{role}"
    props = limits_of(spec) + ["Restart=no"]
    props += [f"EnvironmentFile={env_file}"] if env_file else []
    props += [f"WorkingDirectory={cwd}"] if cwd else []
    props += ["PrivateNetwork=yes"] if spec.get("private_network") else []
    start = f"systemd-run --quiet --collect --unit={q(unit)} {' '.join('-p ' + q(p) for p in props)} -- {cmd}"
    m.journal.step(
        start, f"systemctl stop {q(unit)} 2>/dev/null; systemctl reset-failed {q(unit)} 2>/dev/null; true"
    )
    st.units[role] = (m, unit)
    st.starts[role] = start
    st.binaries[role] = cmd.split()[0].strip("'").rsplit("/", 1)[-1]
    return unit


def wait_port(m: Member, port: int, timeout_s: int = 60, netns: str = "") -> None:
    """Until something listens on the port (no fixed wait: ready as soon as it is), in the host's or a namespace's stack."""
    ns = f"ip netns exec {q(netns)} " if netns else ""
    r = m.host.run(
        f"for i in $(seq 1 {timeout_s * 10}); do {ns}ss -Hltn 'sport = :{port}' | grep -q . && exit 0; sleep 0.1; done; exit 1",
        check=False,
    )
    if r.rc != 0:
        raise RuntimeError(f"{m.name}: nothing listens on {m.addr}:{port} after {timeout_s} s")


def firewall(members: list[Member]) -> None:
    """The inventory's site hooks (`fw_open`, as in cprf-network), with {peer} = every other member's address."""
    for me in members:
        for do, undo in me.host.cfg.get("fw_open", []):
            for peer in members:
                if peer is not me:
                    me.journal.step(do.format(peer=q(peer.addr)), undo.format(peer=q(peer.addr)))


def _keys(st: Stack, prefix: str) -> tuple[str, str]:
    ak, sk = "cprf" + secrets.token_hex(8), secrets.token_urlsafe(30)
    st.env[f"CPRF_{prefix}_ACCESS_KEY"] = ak
    st.env[f"CPRF_{prefix}_SECRET_KEY"] = sk
    return ak, sk


def env_names(stack_name: str) -> tuple[str, str]:
    p = stack_name.upper().replace("-", "_")
    return f"CPRF_{p}_ACCESS_KEY", f"CPRF_{p}_SECRET_KEY"


# --- RustFS: one server per host, one drive each (one disk per node), erasure coded across all of them ------------------------------------


def rustfs(st: Stack, spec: dict[str, Any]) -> None:
    ak, sk = _keys(st, st.name.upper().replace("-", "_"))
    port = int(spec.get("port", 9000))
    drives = int(
        spec.get("drives", 1)
    )  # RustFS refuses two erasure drives on one physical disk; a node has one
    vols = " ".join(f"http://{m.addr}:{port}{m.root}/d{i}" for m in st.members for i in range(1, drives + 1))
    for m in st.members:
        m.journal.step(" && ".join(f"mkdir -p {q(m.root)}/d{i}" for i in range(1, drives + 1)))
        put_file(
            m.host,
            f"{m.root}/env",
            f"RUSTFS_ACCESS_KEY={ak}\nRUSTFS_SECRET_KEY={sk}\nRUSTFS_OBS_LOGGER_LEVEL=warn\n",
        )
        service(
            st,
            m,
            f"server-{m.name}",
            f"{q(m.tool('rustfs'))} server --address {m.addr}:{port} {vols}",
            spec,
            f"{m.root}/env",
        )
    for m in st.members:
        wait_port(m, port, 120)
    st.endpoints["s3"] = f"http://{st.members[0].addr}:{port}"
    st.info |= {"drives_per_host": drives, "hosts": len(st.members)}


# --- SeaweedFS: masters on every host (raft), a volume server per host (its own rack), filer + S3 on the first -----------


def seaweedfs(st: Stack, spec: dict[str, Any]) -> None:
    ak, sk = _keys(st, st.name.upper().replace("-", "_"))

    def weed(m: Member) -> str:
        return q(m.tool("weed"))

    repl = spec.get("replication", "020")  # 2 more copies on other racks: 3 copies, as Ceph size 3
    masters = ",".join(f"{m.addr}:9333" for m in st.members)
    for m in st.members:
        m.journal.step(f"mkdir -p {q(m.root)}/m {q(m.root)}/v {q(m.root)}/f")
    for m in st.members:
        service(
            st,
            m,
            f"master-{m.name}",
            f"{weed(m)} master -ip={m.addr} -ip.bind={m.addr} -port=9333 -mdir={q(m.root + '/m')} -peers={masters} "
            f"-defaultReplication={repl} -volumeSizeLimitMB={int(spec.get('volume_mb', 1024))}",
            spec,
            cwd=f"{m.root}/m",  # a master.toml here (the S3 backend of the cloud tier, tiering.py) is read at start
        )
    for m in st.members:
        wait_port(m, 9333)
    for i, m in enumerate(st.members):
        service(
            st,
            m,
            f"volume-{m.name}",
            f"{weed(m)} volume -ip={m.addr} -ip.bind={m.addr} -port=8080 -dir={q(m.root + '/v')} -max=0 -mserver={masters} "
            f"-dataCenter=dc1 -rack=r{i + 1}",
            spec,
        )
    for m in st.members:
        wait_port(m, 8080)
    f = st.members[0]
    cfg = {
        "identities": [
            {
                "name": "cprf",
                "credentials": [{"accessKey": ak, "secretKey": sk}],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            }
        ]
    }
    put_file(f.host, f"{f.root}/s3.json", json.dumps(cfg))
    service(
        st,
        f,
        "filer",
        f"{weed(f)} filer -ip={f.addr} -ip.bind={f.addr} -port=8888 -master={masters} -defaultReplicaPlacement={repl} "
        f"-s3 -s3.port=8333 -s3.config={q(f.root + '/s3.json')}",
        spec,
        cwd=f"{f.root}/f",
    )
    wait_port(f, 8888)
    wait_port(f, 8333)
    st.endpoints |= {"s3": f"http://{f.addr}:8333", "filer": f"{f.addr}:8888", "masters": masters}
    st.info |= {"replication": repl, "hosts": len(st.members)}


# --- VersityGW (POSIX backend): the S3 gateway at home, here as a stand-in on one host ------------------------------------
# With `shaped = { rate, delay, jitter, loss }` it runs behind a link like the one home has (5G): its own network namespace, a veth pair
# with tc netem in both directions, reached through DNAT of <addr>:<port>. Only the traffic to and from this gateway is shaped; the
# home link can be cut and restored (home_link) to test what a stack does while home is unreachable.

HOME_IN, HOME_GW = "169.254.250.2", "169.254.250.1"


def _netem(shaped: dict[str, Any], loss: str = "") -> str:
    return (
        f"netem rate {shaped.get('rate', '100mbit')} delay {shaped.get('delay', '25ms')} {shaped.get('jitter', '10ms')} "
        f"loss {loss or shaped.get('loss', '0.1%')} limit {int(shaped.get('limit', 10000))}"
    )


def home_link(st: Stack, up: bool) -> None:
    """Cut (100 % loss both ways) or restore the shaped home link of a versitygw stack."""
    m = st.members[0]
    pid, vh, vn = st.info["netns_pid"], st.info["veth_host"], st.info["veth_ns"]
    rule = _netem(st.info["shaped"]) if up else _netem(st.info["shaped"], loss="100%")
    m.host.run(
        f"tc qdisc change dev {vh} root {rule} && nsenter -t {pid} -n tc qdisc change dev {vn} root {rule}"
    )


def versitygw(st: Stack, spec: dict[str, Any]) -> None:
    ak, sk = _keys(st, st.name.upper().replace("-", "_"))
    m = st.members[0]
    port = int(spec.get("port", 7070))
    vgw = q(m.tool("versitygw"))
    m.journal.step(f"mkdir -p {q(m.root)}/data")
    put_file(m.host, f"{m.root}/env", f"ROOT_ACCESS_KEY={ak}\nROOT_SECRET_KEY={sk}\n")
    st.endpoints["s3"] = f"http://{m.addr}:{port}"
    if "shaped" not in spec:
        service(
            st,
            m,
            "gateway",
            f"{vgw} --port {m.addr}:{port} posix {q(m.root + '/data')}",
            spec,
            f"{m.root}/env",
        )
        wait_port(m, port)
        return
    # the gateway's own network namespace is systemd's (PrivateNetwork: lo only, gone with the unit), so nothing is created under
    # /run/netns (`ip netns add` would make it a bind mount of its own on a Kubernetes node, a change that outlives the run)
    short = m.journal.dir.rsplit("-", 1)[-1][:6]
    vh, vn = f"cph{short}", f"cpn{short}"
    shaped = spec["shaped"]
    unit = service(
        st,
        m,
        "gateway",
        f"{vgw} --port :{port} posix {q(m.root + '/data')}",
        {**spec, "private_network": True},
        f"{m.root}/env",
    )
    pid = int(m.host.sh(f"systemctl show -p MainPID --value {q(unit)}"))
    ns = f"nsenter -t {pid} -n"
    j = m.journal
    j.step(f"ip link add {vh} type veth peer name {vn} netns {pid}", f"ip link del {vh} 2>/dev/null; true")
    j.step(
        f"ip addr add {HOME_GW}/30 dev {vh} && ip link set {vh} up && tc qdisc add dev {vh} root {_netem(shaped)}"
    )
    j.step(
        f"{ns} ip addr add {HOME_IN}/30 dev {vn} && {ns} ip link set {vn} up && {ns} ip route add default via {HOME_GW} && "
        f"{ns} tc qdisc add dev {vn} root {_netem(shaped)}"
    )
    for chain in ("PREROUTING", "OUTPUT"):
        rule = f"-d {m.addr} -p tcp --dport {port} -m comment --comment cprf-home -j DNAT --to-destination {HOME_IN}:{port}"
        j.step(
            f"iptables -w -t nat -I {chain} 1 {rule}",
            f"iptables -w -t nat -D {chain} {rule} 2>/dev/null; true",
        )
    r = m.host.run(
        f"for i in $(seq 1 300); do {ns} ss -Hltn 'sport = :{port}' | grep -q . && exit 0; sleep 0.1; done; exit 1",
        check=False,
    )
    if r.rc != 0:
        raise RuntimeError(f"{m.name}: the shaped gateway does not listen on :{port}")
    st.info |= {"netns_pid": pid, "veth_host": vh, "veth_ns": vn, "shaped": shaped}


# --- Valkey: a metadata engine (JuiceFS), AOF fsync every second as the production instances --------------------------


def valkey(st: Stack, spec: dict[str, Any]) -> None:
    m = st.members[0]
    port = int(spec.get("port", 6379))
    pw = secrets.token_urlsafe(24)
    put_file(
        m.host,
        f"{m.root}/valkey.conf",
        f"bind {m.addr}\nport {port}\ndir {m.root}\nappendonly yes\nappendfsync {spec.get('appendfsync', 'everysec')}\n"
        f'requirepass {pw}\nprotected-mode no\nsave ""\n',
    )
    service(st, m, "valkey", f"{q(m.tool('valkey-server'))} {q(m.root + '/valkey.conf')}", spec)
    wait_port(m, port)
    st.env[f"CPRF_{st.name.upper().replace('-', '_')}_META"] = f"redis://:{pw}@{m.addr}:{port}/1"


DEPLOYERS: dict[str, Callable[[Stack, dict[str, Any]], None]] = {
    "rustfs": rustfs,
    "seaweedfs": seaweedfs,
    "versitygw": versitygw,
    "valkey": valkey,
}


def deploy(name: str, spec: dict[str, Any], members: list[Member]) -> Stack:
    """Data directories, the site firewall hooks, then the stack's own daemons."""
    kind = spec["kind"]
    if kind not in DEPLOYERS:
        raise Refused(f"unknown stack kind {kind!r} ({', '.join(DEPLOYERS)})")
    st = Stack(name, kind, members)
    # everything the stack registers is torn down in the last round, after every client on every host is gone (O18)
    with ExitStack() as es:
        for j in {id(m.journal): m.journal for m in members}.values():
            es.enter_context(j.at_level(STACK))
        for m in members:
            m.journal.step(f"mkdir -p -m 0700 {q(m.root)}", f"rm -rf --one-file-system {q(m.root)}")
        firewall(members)
        DEPLOYERS[kind](st, spec)
    st.info |= {"kind": kind, "limits": spec.get("limits", {}), "members": [m.name for m in members]}
    return st
