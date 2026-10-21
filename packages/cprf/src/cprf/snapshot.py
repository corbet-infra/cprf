# SPDX-License-Identifier: LGPL-3.0-or-later
"""verify-clean. Own part: a before/after diff of the network and process state a test may have touched."""

from __future__ import annotations

import difflib
import re

from cprf.host import Host

COMMANDS: dict[str, str] = {
    "link": "ip -o link show",
    "addr": "ip -o addr show | sed 's/valid_lft [^ ]* preferred_lft [^ ]*//'",
    "route4": "ip route show table all",
    "route6": "ip -6 route show table all",
    "rule": "ip rule show; ip -6 rule show",
    "netns": "ip netns list | sort",
    "xfrm": "ip xfrm state; ip xfrm policy",
    "nft": "nft list ruleset 2>/dev/null",
    "iptables": "iptables-save 2>/dev/null",
    "qdisc": "tc qdisc show",
    "mptcp": "ip mptcp limits show 2>/dev/null; ip mptcp endpoint show 2>/dev/null",
    "sysctl": "sysctl net.ipv4.tcp_congestion_control net.ipv4.ip_forward 2>/dev/null",
    "modules": "for m in pcrypt esp4_offload tls tcp_bbr; do [ -d /sys/module/$m ] && echo $m; done",
    "mounts": "cat /proc/mounts",
    "procs": "ps -eo comm,args | grep -E '^(iperf3|netserver|sockperf|wireguard-go|charon|flent|fio|warp) ' | sort; pgrep -af 'cprf-[a-z]*\\.py' | sed 's/^[0-9]* //'",
}
_NORMALISE = [
    (re.compile(r"counter packets \d+ bytes \d+"), "counter"),
    (re.compile(r"^:\S+ (\S+) \[\d+:\d+\]", re.M), r":chain \1"),
    (re.compile(r"\[\d+:\d+\]"), "[0:0]"),
    (re.compile(r"^#.*$", re.M), ""),
    (re.compile(r" expires \d+sec"), ""),
    (re.compile(r" (?:age|used|lastuse) \d+\S*"), ""),
]


def take(host: Host, extra: dict[str, str] | None = None, ignore: list[str] | None = None) -> dict[str, str]:
    """ignore: regexes of lines that belong to someone else's state (e.g. an overlay network that keeps changing its routes)."""
    skip = [re.compile(x) for x in ignore or []]
    snap: dict[str, str] = {}
    for key, cmd in {**COMMANDS, **(extra or {})}.items():
        out = host.run(cmd, check=False).out
        for rx, rep in _NORMALISE:
            out = rx.sub(rep, out)
        if key == "mounts":  # the first "ip netns add" mounts /run/netns itself; that is not test state
            out = "\n".join(ln for ln in out.splitlines() if " /run/netns " not in ln)
        if skip:
            out = "\n".join(ln for ln in out.splitlines() if not any(r.search(ln) for r in skip))
        snap[key] = out.strip()
    return snap


def diff(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Empty list means clean."""
    problems: list[str] = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            d = difflib.unified_diff(
                before.get(key, "").splitlines(),
                after.get(key, "").splitlines(),
                "before",
                "after",
                lineterm="",
                n=0,
            )
            problems.append(f"{key}:\n" + "\n".join(list(d)[:30]))
    return problems
