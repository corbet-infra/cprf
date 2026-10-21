# SPDX-License-Identifier: LGPL-3.0-or-later
"""Kill/restart a process or VM by its exact PID. Own part: never by name; the PID's command line is checked against an expected
substring in the SAME shell command that sends the signal, so a recycled PID is not hit."""

from __future__ import annotations

import time
from dataclasses import dataclass

from cprf.host import Host

from cprf_storage.model import Refused, q

SIGNALS = {"KILL", "TERM", "INT", "HUP", "STOP", "CONT"}


@dataclass
class Disrupted:
    signal: str
    fired_at: float  # time.time() when the signal was sent
    gone_after_s: float  # seconds until the PID vanished (0 for STOP/CONT)
    restart_rc: int | None
    restart_s: float | None


@dataclass
class Disruption:
    """Signal PID 'pid' on 'host' if its command line contains 'expect'; optionally run 'restart' afterwards (e.g. 'virsh start vm',
    'systemctl start x'). The command is the caller's, from its own config."""

    host: Host
    pid: int
    expect: str
    restart: str = ""
    signal: str = "KILL"
    wait_s: float = 60.0

    def __post_init__(self) -> None:
        if self.pid <= 1:
            raise Refused(f"refusing pid {self.pid}")
        if self.signal not in SIGNALS:
            raise Refused(f"unsupported signal {self.signal}")
        if not self.expect:
            raise Refused("an expected command-line substring is required")

    def cmdline(self) -> str:
        return self.host.run(f"tr '\\0' ' ' < /proc/{int(self.pid)}/cmdline", check=False).out.strip()

    def alive(self) -> bool:
        """Running or stopped; a zombie (exited, not yet reaped) counts as gone."""
        state = self.host.run(
            f"sed 's/.*) //' /proc/{int(self.pid)}/stat 2>/dev/null | cut -c1", check=False
        ).out.strip()
        return bool(state) and state != "Z"

    def fire(self) -> Disrupted:
        cmd = (
            f"tr '\\0' ' ' < /proc/{int(self.pid)}/cmdline | grep -qF -- {q(self.expect)} "
            f"&& kill -{self.signal} {int(self.pid)}"
        )
        t0 = time.time()
        r = self.host.run(cmd, check=False)
        if r.rc != 0:
            raise Refused(
                f"pid {self.pid} on {self.host.name} is gone or does not match '{self.expect}': nothing sent"
            )
        gone = 0.0
        if self.signal not in ("STOP", "CONT"):
            while self.alive():
                if time.time() - t0 > self.wait_s:
                    raise RuntimeError(f"pid {self.pid} still alive {self.wait_s:.0f} s after {self.signal}")
                time.sleep(0.2)
            gone = time.time() - t0
        rc: int | None = None
        took: float | None = None
        if self.restart:
            t1 = time.time()
            rc = self.host.run(self.restart, check=False).rc
            took = time.time() - t1
        return Disrupted(self.signal, t0, gone, rc, took)
