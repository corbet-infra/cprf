# SPDX-License-Identifier: LGPL-3.0-or-later
"""Link candidates. Own part: the tunnel/NIC setups, because no framework knows them. Every step registers its undo first (journal).

One Group per technology: its tunnels are ADDED one at a time per NIC and never rebuilt; a variant (NICs, tunnels per NIC)
only selects which tunnels carry the traffic (the multipath route for ecmp, the target list for fanout). So 1, 2, 4 tunnels
on ens18, ens19 and both NICs are measured from a single, growing build."""

from __future__ import annotations

import ipaddress
import secrets
from collections.abc import Callable

from cprf_network.model import Candidate, Group, Infeasible, Node, Spec, Tunnel, nics_of

IPSEC = ("ipsec", "ipsec-udp", "ipsec-pcrypt", "ipsec-udp-pcrypt")
ROUTE_BALANCE = {
    "geneve": "ecmp",
    "geneve-esp": "ecmp",
    "kernel-wg": "fanout",
    "wireguard-go": "fanout",
    **dict.fromkeys(IPSEC, "ecmp"),
}
# ESP in UDP costs 8 more bytes than ESP: 1420 stays inside 1500 for both
# Geneve over ESP transport: Geneve 50 + ESP (8 + 8 IV + 16 ICV + padding) on 1500
MTU = {
    "geneve": 1450,
    "geneve-esp": 1400,  # Geneve 50 + ESP transport (8 + 8 IV + 16 ICV + padding) on 1500
    "geneve-esp": 1400,
    "kernel-wg": 1420,
    "wireguard-go": 1420,
    **dict.fromkeys(IPSEC, 1420),
}


def _tun_ip(idx: int, t: int, role: int) -> str:
    k = idx * 16 + t  # one /30 per tunnel inside 10.241.0.0/16
    return f"10.241.{k // 64}.{(k % 64) * 4 + role}"


def _inner_up(n: Node, dev: str, idx: int, t: int, mtu: int) -> None:
    n.step(f"ip addr add {_tun_ip(idx, t, n.role)}/30 dev {dev} && ip link set {dev} mtu {mtu} up")


def _add_wg(a: Node, b: Node, g: Group, t: int, nic: str, go: bool) -> str:
    dev = f"cp{'g' if go else 'k'}{g.idx}_{t}"
    pubs: dict[int, str] = {}
    for n in (a, b):
        key = f"{n.journal.dir}/{dev}.key"
        if go:
            n.step(
                f"setsid sh -c '{n.tool('wireguard-go')} -f {dev} >{n.journal.dir}/{dev}.log 2>&1 & echo $! > {n.journal.dir}/{dev}.pid' </dev/null >/dev/null 2>&1; "
                f"for i in $(seq 1 25); do ip link show {dev} >/dev/null 2>&1 && break; sleep 0.2; done; ip link show {dev} >/dev/null",
                f'p=$(cat {n.journal.dir}/{dev}.pid 2>/dev/null); [ -n "$p" ] && grep -q wireguard-go /proc/$p/cmdline 2>/dev/null && kill $p; ip link del {dev} 2>/dev/null',
            )
        else:
            n.step(f"ip link add {dev} type wireguard", f"ip link del {dev}")
        n.step(f"umask 077; {n.tool('wg')} genkey > {key}")
        pubs[n.role] = n.host.sh(f"{n.tool('wg')} pubkey < {key}")
    port = 53000 + g.idx * 16 + t
    for n, peer in ((a, b), (b, a)):
        key = f"{n.journal.dir}/{dev}.key"
        # A node behind NAT (inventory: behind_nat = true) is never an endpoint: the other side only listens and learns it
        # from the first packet; the NAT'd node sends a persistent keepalive so the mapping stays open.
        endpoint = "" if peer.host.cfg.get("behind_nat") else f" endpoint {peer.addr[nic]}:{port}"
        keepalive = " persistent-keepalive 5" if n.host.cfg.get("behind_nat") else ""
        n.step(
            f"{n.tool('wg')} set {dev} listen-port {port} private-key {key} peer {pubs[peer.role]} "
            f"allowed-ips {_tun_ip(g.idx, t, peer.role)}/32{endpoint}{keepalive}"
        )
        _inner_up(n, dev, g.idx, t, g.mtu)
    return dev


# the receiver's encapsulation socket: UDP_ENCAP (100) = UDP_ENCAP_ESPINUDP (2) on a socket bound to the port, so the
# kernel hands the ESP packets in it to xfrm (an IKE daemon holds the same socket on 4500)
_ENCAP_SOCKET = """import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.IPPROTO_UDP, 100, 2)
s.bind(("0.0.0.0", int(sys.argv[1])))
time.sleep(1e9)
"""


# crypto_user (NETLINK_CRYPTO): instantiate or delete pcrypt over the fastest rfc4106 driver. The instance has the driver's
# priority + 100, so every new user of rfc4106(gcm(aes)) (xfrm looks algorithms up by that name only) gets the parallel one.
_PCRYPT = """import socket, struct, sys
op, drv = sys.argv[1], sys.argv[2]
alg = struct.pack("64s64s64sIIII", b"", f"pcrypt({drv})".encode(), b"", 3, 0xF, 0, 0)  # CRYPTO_ALG_TYPE_AEAD
msg = struct.pack("IHHII", 16 + len(alg), {"add": 0x10, "del": 0x11}[op], 1 | 4, 1, 0) + alg
s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 21)
s.send(msg)
err = struct.unpack("i", s.recv(4096)[16:20])[0]
sys.exit(0 if err in (0, -17) or (op == "del" and err == -2) else f"crypto_user {op}: errno {-err}")
"""


def _pcrypt(n: Node) -> None:
    """Once per node: pcrypt over the highest-priority rfc4106(gcm(aes)) driver, deleted at teardown (after the SAs)."""
    drv = n.host.sh(
        "awk '/^name/{n=$3} /^driver/{d=$3} /^priority/{if(n==\"rfc4106(gcm(aes))\" && d !~ /pcrypt/ && $3>p){p=$3; best=d}} END{print best}' /proc/crypto"
    )
    if not drv:
        raise Infeasible("no rfc4106(gcm(aes)) driver")
    if n.host.run(f"grep -q 'pcrypt({drv})' /proc/crypto", check=False).rc == 0:
        return
    n.module("crypto_user")
    n.module("pcrypt")
    script = f"{n.journal.dir}/cprf-pcrypt.py"
    n.step(f"cat > {script} <<'PY'\n{_PCRYPT}PY")
    n.step(f"{n.tool('python3')} {script} add {drv}", f"{n.tool('python3')} {script} del {drv}")


def _add_ipsec(a: Node, b: Node, g: Group, t: int, nic: str, udp: bool = False, pcrypt: bool = False) -> str:
    """Static XFRM, AES-GCM-256, one xfrm interface (if_id) per tunnel: the same data path as IKE-keyed production.
    udp: ESP in UDP (RFC 3948) with one port per tunnel, so receive packet steering spreads the tunnels over the cores
    (plain ESP is hashed by the outer addresses only: every tunnel of a pair lands on one core); the receiver holds an
    encapsulation socket on that port, as an IKE daemon would. pcrypt: the AEAD runs through the parallel crypto template."""
    ifid = 1000 + g.idx * 16 + t
    dev = f"cpx{g.idx}_{t}"
    port = 53000 + g.idx * 16 + t
    alg = "rfc4106(gcm(aes))"  # with pcrypt, the parallel instance answers to this name (see _pcrypt)
    encap = f" encap espinudp {port} {port} 0.0.0.0" if udp else ""
    kf, kr = secrets.token_hex(36), secrets.token_hex(36)
    for n, src, dst, kout, kin in (
        (a, a.addr[nic], b.addr[nic], kf, kr),
        (b, b.addr[nic], a.addr[nic], kr, kf),
    ):
        for m in ("esp4", "xfrm_interface"):
            n.module(m)
        if pcrypt:
            _pcrypt(n)
        n.step(
            f"ip link add {dev} type xfrm dev {n.d(nic)} if_id {ifid}",
            f"ip link del {dev}",
        )
        if udp:
            script = f"{n.journal.dir}/cprf-encap.py"
            n.step(f"cat > {script} <<'PY'\n{_ENCAP_SOCKET}PY")
            n.daemon(f"{dev}-encap", f"{n.tool('python3')} {script} {port}", "cprf-encap.py")
        _inner_up(n, dev, g.idx, t, g.mtu)
        spi_out = 0x4E420000 + ifid * 2 + (0 if n.role == 1 else 1)
        spi_in = 0x4E420000 + ifid * 2 + (1 if n.role == 1 else 0)
        for s, d, spi, key in ((src, dst, spi_out, kout), (dst, src, spi_in, kin)):
            n.step(
                f"ip xfrm state add src {s} dst {d} proto esp spi {spi} reqid {ifid} mode tunnel aead '{alg}' 0x{key} 128{encap} if_id {ifid}",
                f"ip xfrm state delete src {s} dst {d} proto esp spi {spi}",
            )
        for direction, ps, pd in (("out", src, dst), ("in", dst, src), ("fwd", dst, src)):
            n.step(
                f"ip xfrm policy add src 0.0.0.0/0 dst 0.0.0.0/0 dir {direction} tmpl src {ps} dst {pd} proto esp reqid {ifid} mode tunnel if_id {ifid}",
                f"ip xfrm policy delete src 0.0.0.0/0 dst 0.0.0.0/0 dir {direction} if_id {ifid}",
            )
    return dev


def _add_geneve(a: Node, b: Node, g: Group, t: int, nic: str) -> str:
    dev = f"cpe{g.idx}_{t}"
    for n, remote in ((a, b.addr[nic]), (b, a.addr[nic])):
        n.step(
            f"modprobe geneve 2>/dev/null; ip link add {dev} type geneve id {7000 + g.idx * 16 + t} remote {remote} dstport {6081 + t - 1}",
            f"ip link del {dev}",
        )
        _inner_up(n, dev, g.idx, t, g.mtu)
        n.step(f"sysctl -qw net.ipv4.conf.{dev}.rp_filter=0")
    return dev


def _add_geneve_esp(a: Node, b: Node, g: Group, t: int, nic: str) -> str:
    """Geneve as _add_geneve, its outer UDP between the node addresses protected by IPsec transport mode (policy on the Geneve port,
    AES-GCM-256): the ESP packets are the node's own (what an xfrm interface fed by Cilium's BPF redirects cannot carry reliably)."""
    dev = _add_geneve(a, b, g, t, nic)
    port = 6081 + t - 1
    reqid = 2000 + g.idx * 16 + t
    kf, kr = secrets.token_hex(36), secrets.token_hex(36)
    for n, src, dst, kout, kin in (
        (a, a.addr[nic], b.addr[nic], kf, kr),
        (b, b.addr[nic], a.addr[nic], kr, kf),
    ):
        n.module("esp4")
        spi_out = 0x4E430000 + reqid * 2 + (0 if n.role == 1 else 1)
        spi_in = 0x4E430000 + reqid * 2 + (1 if n.role == 1 else 0)
        for s, d, spi, key in ((src, dst, spi_out, kout), (dst, src, spi_in, kin)):
            n.step(
                f"ip xfrm state add src {s} dst {d} proto esp spi {spi} reqid {reqid} mode transport aead 'rfc4106(gcm(aes))' 0x{key} 128",
                f"ip xfrm state delete src {s} dst {d} proto esp spi {spi}",
            )
        for direction, ps, pd in (("out", src, dst), ("in", dst, src)):
            n.step(
                f"ip xfrm policy add src {ps} dst {pd} proto udp dport {port} dir {direction} tmpl src {ps} dst {pd} proto esp reqid {reqid} mode transport",
                f"ip xfrm policy delete src {ps} dst {pd} proto udp dport {port} dir {direction}",
            )
    return dev


ADDERS: dict[str, Callable[[Node, Node, Group, int, str], str]] = {
    "kernel-wg": lambda a, b, g, t, nic: _add_wg(a, b, g, t, nic, go=False),
    "wireguard-go": lambda a, b, g, t, nic: _add_wg(a, b, g, t, nic, go=True),
    "ipsec": _add_ipsec,
    "ipsec-udp": lambda a, b, g, t, nic: _add_ipsec(a, b, g, t, nic, udp=True),
    "ipsec-pcrypt": lambda a, b, g, t, nic: _add_ipsec(a, b, g, t, nic, pcrypt=True),
    "ipsec-udp-pcrypt": lambda a, b, g, t, nic: _add_ipsec(a, b, g, t, nic, udp=True, pcrypt=True),
    "geneve": _add_geneve,
    "geneve-esp": _add_geneve_esp,
}


def open_group(a: Node, b: Node, name: str, balance: str, idx: int) -> Group:
    """An empty group for a tunnel technology; tunnels are added by grow()."""
    if name not in ADDERS:
        raise ValueError(f"{name} has no tunnels; use plain() or snat()")
    return Group(name, idx, balance or ROUTE_BALANCE[name], MTU[name])


def grow(a: Node, b: Node, g: Group, nic: str, per_nic: int) -> None:
    """Add tunnels on `nic` until it has `per_nic` of them. Existing tunnels are kept as they are."""
    have = [x for x in g.tunnels if x.nic == nic]
    for _ in range(len(have), per_nic):
        t = len(g.tunnels) + 1
        g.tunnels.append(Tunnel(t, nic, ADDERS[g.name](a, b, g, t, nic)))


def select(a: Node, b: Node, g: Group, spec: Spec) -> Candidate:
    """The variant `spec` (its NICs, its tunnels per NIC) on an existing group: grows it if needed, then points the traffic
    at exactly those tunnels. Nothing is torn down between variants."""
    nics = nics_of(spec, a.nics)
    for nic in nics:
        grow(a, b, g, nic, spec.tunnels)
    active = [x for nic in nics for x in [y for y in g.tunnels if y.nic == nic][: spec.tunnels]]
    if g.balance != "ecmp":
        targets = [_tun_ip(g.idx, x.t, 2) for x in active]
    else:
        # one loopback /32 per node, a multipath route over the active tunnels (flows are spread by the kernel hash)
        for n, peer in ((a, 2), (b, 1)):
            if not g.routed:
                n.step(
                    f"ip addr add 10.242.{g.idx}.{n.role}/32 dev lo",
                    f"ip addr del 10.242.{g.idx}.{n.role}/32 dev lo",
                )
            nh = " ".join(f"nexthop via {_tun_ip(g.idx, x.t, peer)} dev {x.dev} weight 1" for x in active)
            undo = None if g.routed else f"ip route del 10.242.{g.idx}.{peer}/32"
            n.step(f"ip route replace 10.242.{g.idx}.{peer}/32 {nh}", undo)
        g.routed = True
        targets = [f"10.242.{g.idx}.2"]
    s = Spec(spec.name, spec.tunnels, spec.nic, g.balance)
    return Candidate(s, g.idx, targets, mtu=g.mtu)


def plain(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    return Candidate(spec, idx, [b.addr[n] for n in nics_of(spec, b.nics)])


def snat(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    """A network namespace behind each host: A's masquerades to its NIC address, B's receives a foreign destination and forwards into its namespace."""
    nics = nics_of(spec, a.nics)
    tbl = 2400 + idx
    ns, vh, vn = f"cps{idx}", f"cpv{idx}h", f"cpv{idx}n"
    targets: list[str] = []
    for n in (a, b):
        for nic in nics:
            if n.host.sh(f"cat /proc/sys/net/ipv4/conf/{n.d(nic)}/forwarding") != "1":
                raise Infeasible(
                    f"{n.host.name}: forwarding is off on {nic}; snat needs it (not changed by cprf)"
                )
        n.step(f"ip netns add {ns}", f"ip netns del {ns}")
        n.step(f"ip link add {vh} type veth peer name {vn} netns {ns}", f"ip link del {vh}")
        n.step(
            f"ip addr add 10.243.{idx}.1/30 dev {vh} && ip link set {vh} up && ip -n {ns} addr add 10.243.{idx}.2/30 dev {vn} && "
            f"ip -n {ns} link set {vn} up && ip -n {ns} link set lo up && ip -n {ns} route add default via 10.243.{idx}.1 && "
            f"sysctl -qw net.ipv4.conf.{vh}.rp_filter=0 net.ipv4.conf.{vh}.forwarding=1"
        )
        n.step(
            f"ip rule add to 10.243.{idx}.0/24 lookup {tbl} pref {8000 + idx}",
            f"ip rule del pref {8000 + idx}; ip route flush table {tbl}",
        )
    a.step(
        "nft add table ip cprfnat && nft 'add chain ip cprfnat post { type nat hook postrouting priority 100 ; }'",
        "nft delete table ip cprfnat",
    )
    for i, nic in enumerate(nics, start=1):
        for n, peer in ((a, b), (b, a)):
            mine, theirs = 10 * n.role + i, 10 * peer.role + i
            n.step(f"ip -n {ns} addr add 10.243.{idx}.{mine}/32 dev lo")
            n.step(f"ip route replace 10.243.{idx}.{mine}/32 via 10.243.{idx}.2 dev {vh} table {tbl}")
            n.step(
                f"ip route replace 10.243.{idx}.{theirs}/32 via {peer.addr[nic]} dev {n.d(nic)} table {tbl}"
            )
            if n is a:
                a.step(
                    f"nft add rule ip cprfnat post ip saddr 10.243.{idx}.0/24 oifname {a.d(nic)} masquerade"
                )
        targets.append(f"10.243.{idx}.{20 + i}")
    return Candidate(spec, idx, targets, client_ns=ns, server_ns=ns)


def ipv6_node64(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    """No tunnel, no NAT: a namespace per node with an ipvlan (l2) interface on the NIC and an address from the node's own
    global /64. ipvlan shares the NIC's MAC, so the namespace answers neighbour discovery for its address itself (the
    provider ignores proxy NDP). Traffic goes namespace to namespace over the provider's IPv6 routing."""
    nic = nics_of(spec, a.nics)[0]
    ns, dev = f"cp6n{idx}", f"cp6v{idx}"
    addrs: dict[int, str] = {}
    for n in (a, b):
        cidr = n.host.sh(f"ip -6 -o addr show dev {n.d(nic)} scope global | awk '{{print $4}}' | head -1")
        gw = n.host.sh(f"ip -6 route show default dev {n.d(nic)} | awk '{{print $3}}' | head -1")
        if not cidr or not gw:
            raise Infeasible(f"{n.host.name}: no global IPv6 address or default route on {nic}")
        net = ipaddress.ip_interface(cidr).network
        if net.prefixlen > 64:
            raise Infeasible(f"{n.host.name}: {net} is smaller than a /64")
        addr = str(net.network_address + 0xC0DE0000 + idx)
        addrs[n.role] = addr
        n.step(f"ip netns add {ns}", f"ip netns del {ns}")
        n.step(
            f"ip link add {dev} link {n.d(nic)} type ipvlan mode l2 && ip link set {dev} netns {ns}",
            f"ip link del {dev} 2>/dev/null",
        )
        n.step(
            f"ip -n {ns} link set lo up && ip -n {ns} link set {dev} up && "
            f"ip -n {ns} -6 addr add {addr}/64 dev {dev} nodad && ip -n {ns} -6 route add default via {gw} dev {dev}"
        )
    return Candidate(spec, idx, [addrs[2]], client_ns=ns, server_ns=ns, family=6)


MPTCP_PORT = 5301


def mptcp(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    """One TCP connection over both NICs: the in-kernel path manager; B signals its second address, A opens a subflow from
    its second address. The connection starts on the first NIC; MPTCP spreads it over both."""
    if len(a.nics) < 2:
        raise Infeasible("mptcp needs two NICs on the link")
    first, second = a.nics[0], a.nics[1]
    for n in (a, b):
        if n.host.sh("sysctl -n net.mptcp.enabled 2>/dev/null") != "1":
            raise Infeasible(f"{n.host.name}: net.mptcp.enabled is not 1")
        prev = n.host.sh("ip mptcp limits show").replace("subflows", "subflow")
        n.step("ip mptcp limits set subflow 4 add_addr_accepted 4", f"ip mptcp limits set {prev}")
    eid = 200 + idx
    b.step(
        f"ip mptcp endpoint add {b.addr[second]} dev {b.d(second)} signal id {eid}",
        f"ip mptcp endpoint delete id {eid}",
    )
    a.step(
        f"ip mptcp endpoint add {a.addr[second]} dev {a.d(second)} subflow id {eid}",
        f"ip mptcp endpoint delete id {eid}",
    )
    b.daemon("iperf3-mptcp", f"{b.tool('iperf3')} -s -p {MPTCP_PORT} -m", "iperf3")
    return Candidate(spec, idx, [b.addr[first]], mptcp=True)


NS_BUILDERS: dict[str, Callable[[Node, Node, Spec, int], Candidate]] = {
    "snat": snat,
    "ipv6-node64": ipv6_node64,
    "mptcp": mptcp,
}
