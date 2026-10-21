# SPDX-License-Identifier: LGPL-3.0-or-later
"""Collectors. Own part: CPU-seconds and per-NIC counters over an exact window, in one remote command (no agent on the target)."""

from __future__ import annotations

import shlex

from cprf_network.model import Node

_SNAP = (
    "snap() { awk '/^cpu[0-9]/{b=$2+$3+$4+$7+$8+$9+$10; printf \"%s=%d \",$1,b}' /proc/stat; "
    "for n in {nics}; do for k in tx_bytes rx_bytes tx_packets rx_packets; do printf '%s.%s=%s ' $n $k $(cat /sys/class/net/$n/statistics/$k); done; done; echo; }; "
)


def sample_cmd(delay: float, dur: float, nics: list[str]) -> str:
    return (
        _SNAP.replace("{nics}", " ".join(shlex.quote(n) for n in nics))
        + f"sleep {delay}; snap; sleep {dur}; snap"
    )


def parse_window(out: str) -> dict[str, int]:
    """Two snapshot lines -> per-key deltas."""
    lines = [ln for ln in out.splitlines() if "=" in ln]
    if len(lines) < 2:
        raise ValueError("sampler returned no two snapshots")
    a = dict(kv.split("=") for kv in lines[-2].split())
    b = dict(kv.split("=") for kv in lines[-1].split())
    return {k: int(b[k]) - int(a[k]) for k in a if k in b}


def sample(node: Node, nics: list[str], delay: float, dur: float) -> dict[str, int]:
    return parse_window(node.host.run(sample_cmd(delay, dur, nics)).out)


def cpu_seconds(d: dict[str, int]) -> float:
    return sum(v for k, v in d.items() if k.startswith("cpu")) / 100.0


def busiest_core(d: dict[str, int], window: float) -> float:
    return max((v for k, v in d.items() if k.startswith("cpu")), default=0) / 100.0 / window


def nic_mbit(d: dict[str, int], dur: float) -> float:
    """Total tx+rx on all sampled NICs in Mbit/s (the background rate when nothing runs)."""
    return sum(v for k, v in d.items() if k.endswith(("tx_bytes", "rx_bytes"))) * 8 / dur / 1e6
