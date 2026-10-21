# SPDX-License-Identifier: LGPL-3.0-or-later
"""verify-clean. Own part: a before/after diff of the network and process state a test may have touched."""

from __future__ import annotations

import difflib
import re

from cprf.host import Host

COMMANDS: dict[str, str] = {
    "link": "ip -j link show",
    "addr": "ip -j addr show | jq -c 'map(del(.addr_info[].valid_life_time, .addr_info[].preferred_life_time))' 2>/dev/null || ip addr show",
    "route4": "ip -j route show table all",
    "route6": "ip -j -6 route show table all",
    "rule": "ip -j rule show; ip -j -6 rule show",
    "netns": "ip netns list | sort",
    "xfrm": "ip xfrm state; ip xfrm policy",
    "nft": "nft list ruleset 2>/dev/null",
    "iptables": "iptables-save 2>/dev/null",
    "mounts": "cat /proc/mounts",
    "procs": "ps -eo comm,args | grep -E '^(iperf3|netserver|sockperf|wireguard-go|charon|flent|fio|warp) ' | sort",
}
_NORMALISE = [
    (re.compile(r"counter packets \d+ bytes \d+"), "counter"),
    (re.compile(r"^:\S+ (\S+) \[\d+:\d+\]", re.M), r":chain \1"),
    (re.compile(r"\[\d+:\d+\]"), "[0:0]"),
    (re.compile(r"^#.*$", re.M), ""),
]


def take(host: Host, extra: dict[str, str] | None = None) -> dict[str, str]:
    snap: dict[str, str] = {}
    for key, cmd in {**COMMANDS, **(extra or {})}.items():
        out = host.run(cmd, check=False).out
        for rx, rep in _NORMALISE:
            out = rx.sub(rep, out)
        if key == "mounts":  # the first "ip netns add" mounts /run/netns itself; that is not test state
            out = "\n".join(ln for ln in out.splitlines() if " /run/netns " not in ln)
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
