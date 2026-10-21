# SPDX-License-Identifier: LGPL-3.0-or-later
"""Link candidates. Own part: the tunnel/NIC setups, because no framework knows them. Every step registers its undo first (journal)."""

from __future__ import annotations

import secrets
from collections.abc import Callable

from cprf_network.model import Candidate, Infeasible, Node, Spec, nics_of


def _tun_ip(idx: int, t: int, role: int) -> str:
    k = idx * 16 + t  # one /30 per tunnel inside 10.241.0.0/16
    return f"10.241.{k // 64}.{(k % 64) * 4 + role}"


def _nic_for(t: int, nics: list[str]) -> str:
    return nics[(t - 1) % len(nics)]


def _pair(a: Node, b: Node, spec: Spec) -> list[tuple[int, str, str, str]]:
    """Tunnels as (number, nic, A address on that NIC, B address on that NIC)."""
    nics = nics_of(spec, a.nics)
    total = spec.tunnels * len(nics)
    return [
        (t, _nic_for(t, nics), a.addr[_nic_for(t, nics)], b.addr[_nic_for(t, nics)])
        for t in range(1, total + 1)
    ]


def _inner_up(n: Node, dev: str, idx: int, t: int, mtu: int = 1420) -> None:
    n.step(f"ip addr add {_tun_ip(idx, t, n.role)}/30 dev {dev} && ip link set {dev} mtu {mtu} up")


def _targets(
    spec: Spec, idx: int, total: int, devs_b: list[str], default: str, nodes: tuple[Node, Node]
) -> list[str]:
    balance = spec.balance or default
    if balance != "ecmp":
        return [_tun_ip(idx, t, 2) for t in range(1, total + 1)]
    # one loopback /32 per node, a multipath route over the tunnel devices (flows are spread by the kernel hash)
    for n, peer in ((nodes[0], 2), (nodes[1], 1)):
        n.step(f"ip addr add 10.242.{idx}.{n.role}/32 dev lo", f"ip addr del 10.242.{idx}.{n.role}/32 dev lo")
        nh = " ".join(
            f"nexthop via {_tun_ip(idx, t, peer)} dev {devs_b[t - 1]} weight 1" for t in range(1, total + 1)
        )
        n.step(f"ip route replace 10.242.{idx}.{peer}/32 {nh}", f"ip route del 10.242.{idx}.{peer}/32")
    return [f"10.242.{idx}.2"]


def plain(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    return Candidate(spec, idx, [b.addr[n] for n in nics_of(spec, b.nics)])


def kernel_wg(a: Node, b: Node, spec: Spec, idx: int, go: bool = False) -> Candidate:
    devs: list[str] = []
    pairs = _pair(a, b, spec)
    for t, _nic, _addr_a, _addr_b in pairs:
        dev = f"cp{'g' if go else 'k'}{idx}_{t}"
        devs.append(dev)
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
        for n, peer in ((a, b), (b, a)):
            nic = pairs[t - 1][1]
            port = 53000 + idx * 16 + t
            key = f"{n.journal.dir}/{dev}.key"
            # A node behind NAT (inventory: behind_nat = true) is never an endpoint: the other side only listens and learns it
            # from the first packet; the NAT'd node sends a persistent keepalive so the mapping stays open.
            endpoint = "" if peer.host.cfg.get("behind_nat") else f" endpoint {peer.addr[nic]}:{port}"
            keepalive = " persistent-keepalive 5" if n.host.cfg.get("behind_nat") else ""
            n.step(
                f"{n.tool('wg')} set {dev} listen-port {port} private-key {key} peer {pubs[peer.role]} "
                f"allowed-ips {_tun_ip(idx, t, peer.role)}/32{endpoint}{keepalive}"
            )
            _inner_up(n, dev, idx, t)
    return Candidate(spec, idx, _targets(spec, idx, len(pairs), devs, "fanout", (a, b)), mtu=1420)


def wireguard_go(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    return kernel_wg(a, b, spec, idx, go=True)


def ipsec(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    """Static XFRM, AES-GCM-256, one xfrm interface (if_id) per tunnel: the same data path as IKE-keyed production."""
    devs: list[str] = []
    pairs = _pair(a, b, spec)
    for t, nic, addr_a, addr_b in pairs:
        ifid = 1000 + idx * 16 + t
        dev = f"cpx{idx}_{t}"
        devs.append(dev)
        kf, kr = secrets.token_hex(36), secrets.token_hex(36)
        for n, src, dst, kout, kin in ((a, addr_a, addr_b, kf, kr), (b, addr_b, addr_a, kr, kf)):
            n.step(
                f"modprobe esp4 2>/dev/null; modprobe xfrm_interface 2>/dev/null; ip link add {dev} type xfrm dev {n.d(nic)} if_id {ifid}",
                f"ip link del {dev}",
            )
            _inner_up(n, dev, idx, t)
            spi_out, spi_in = (
                0x4E420000 + ifid * 2 + (0 if n.role == 1 else 1),
                0x4E420000 + ifid * 2 + (1 if n.role == 1 else 0),
            )
            for s, d, spi, key in ((src, dst, spi_out, kout), (dst, src, spi_in, kin)):
                n.step(
                    f"ip xfrm state add src {s} dst {d} proto esp spi {spi} reqid {ifid} mode tunnel aead 'rfc4106(gcm(aes))' 0x{key} 128 if_id {ifid}",
                    f"ip xfrm state delete src {s} dst {d} proto esp spi {spi}",
                )
            for direction, ps, pd in (("out", src, dst), ("in", dst, src), ("fwd", dst, src)):
                n.step(
                    f"ip xfrm policy add src 0.0.0.0/0 dst 0.0.0.0/0 dir {direction} tmpl src {ps} dst {pd} proto esp reqid {ifid} mode tunnel if_id {ifid}",
                    f"ip xfrm policy delete src 0.0.0.0/0 dst 0.0.0.0/0 dir {direction} if_id {ifid}",
                )
    return Candidate(spec, idx, _targets(spec, idx, len(pairs), devs, "ecmp", (a, b)), mtu=1420)


def geneve(a: Node, b: Node, spec: Spec, idx: int) -> Candidate:
    devs: list[str] = []
    pairs = _pair(a, b, spec)
    for t, _nic, addr_a, addr_b in pairs:
        dev = f"cpe{idx}_{t}"
        devs.append(dev)
        for n, remote in ((a, addr_b), (b, addr_a)):
            n.step(
                f"modprobe geneve 2>/dev/null; ip link add {dev} type geneve id {7000 + idx * 16 + t} remote {remote} dstport {6081 + t - 1}",
                f"ip link del {dev}",
            )
            _inner_up(n, dev, idx, t, mtu=1450)
            n.step(f"sysctl -qw net.ipv4.conf.{dev}.rp_filter=0")
    return Candidate(spec, idx, _targets(spec, idx, len(pairs), devs, "ecmp", (a, b)), mtu=1450)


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


BUILDERS: dict[str, Callable[[Node, Node, Spec, int], Candidate]] = {
    "plain": plain,
    "kernel-wg": kernel_wg,
    "wireguard-go": wireguard_go,
    "ipsec": ipsec,
    "geneve": geneve,
    "snat": snat,
}
