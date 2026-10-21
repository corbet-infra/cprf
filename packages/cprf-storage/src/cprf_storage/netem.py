# SPDX-License-Identifier: LGPL-3.0-or-later
"""Link-condition fixture: tc netem (rate, delay, jitter, loss) on one device of one host, usable by any package.
Own part: a journaled wrapper; the shaping itself is the kernel's netem. The root qdisc is only replaced when it is a default one."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from cprf.host import Host
from cprf.journal import Journal

from cprf_storage.model import Refused, q

REPLACEABLE = {"noqueue", "pfifo_fast", "fq_codel", "fq", "mq", "pfifo", "netem"}
RATE = re.compile(r"\d+(\.\d+)?(bit|kbit|mbit|gbit|tbit|bps|kbps|mbps|gbps|tbps)")


@dataclass(frozen=True)
class Condition:
    rate: str = ""  # tc notation, e.g. "100mbit"
    delay_ms: float = 0.0
    jitter_ms: float = 0.0
    loss_pct: float = 0.0
    limit: int = 0  # packets

    def args(self) -> str:
        if not (self.rate or self.delay_ms or self.loss_pct):
            raise Refused("a link condition needs at least one of rate, delay_ms, loss_pct")
        if self.rate and not RATE.fullmatch(self.rate):
            raise Refused(f"bad rate '{self.rate}' (tc notation, e.g. 100mbit)")
        out = []
        if self.limit:
            out.append(f"limit {int(self.limit)}")
        if self.delay_ms:
            out.append(f"delay {self.delay_ms:g}ms" + (f" {self.jitter_ms:g}ms" if self.jitter_ms else ""))
        if self.loss_pct:
            out.append(f"loss {self.loss_pct:g}%")
        if self.rate:
            out.append(f"rate {self.rate}")
        return " ".join(out)

    def meta(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if v}


def apply(
    host: Host, journal: Journal, dev: str, cond: Condition, tc: str = "tc", force: bool = False
) -> Condition:
    """Shape the egress of 'dev' on 'host'. The undo (delete the root qdisc, which restores the default) is journaled first."""
    if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,15}", dev):
        raise Refused(f"bad device name {dev!r}")
    args = cond.args()
    show = host.run(f"{q(tc)} qdisc show dev {q(dev)} root", check=False).out.split()
    kind = show[1] if len(show) > 1 and show[0] == "qdisc" else ""
    if kind and kind not in REPLACEABLE and not force:
        raise Refused(f"{dev} has a custom root qdisc '{kind}': not replaced (force = true overrides)")
    journal.undo(f"{q(tc)} qdisc del dev {q(dev)} root")
    host.run(f"{q(tc)} qdisc replace dev {q(dev)} root netem {args}")
    return cond


def clear(host: Host, dev: str, tc: str = "tc") -> None:
    host.run(f"{q(tc)} qdisc del dev {q(dev)} root", check=False)
