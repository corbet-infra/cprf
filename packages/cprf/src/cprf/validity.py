# SPDX-License-Identifier: LGPL-3.0-or-later
"""Validity rules. Own part: no framework has pre-run background sampling with discard+repeat.
Dynamic repetition (stop when the relative spread is small enough, within [n_min, n_max]) follows Phoronix Test Suite."""

from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class Profile:
    name: str
    n_min: int
    n_max: int
    spread: float  # relative (max-min)/mean at which repetitions stop early
    duration: int
    bg_seconds: int
    omit: float = 2  # seconds of load ignored at the start
    bg_max_busy: float = 0.5  # busy cores per vCPU in the pre-run window
    bg_max_rate: float = 0.02  # background traffic as a share of the measured rate


QUICK = Profile("quick", 1, 1, 1.0, 5, 5)
DECIDE = Profile("decide", 3, 5, 0.10, 10, 10)
FAST = Profile("fast", 2, 3, 0.05, 4, 2, omit=0.5)  # 4 s runs leave a 2.5 s CPU window
PROFILES = {"quick": QUICK, "decide": DECIDE, "fast": FAST}


def rel_spread(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = statistics.fmean(values)
    return (max(values) - min(values)) / m if m else float("inf")


def converged(values: list[float], p: Profile) -> bool:
    """True when enough valid repetitions exist: n_min reached and the spread is within the threshold, or n_max reached."""
    n = len(values)
    return n >= p.n_max or (n >= p.n_min and rel_spread(values) <= p.spread)


def background_ok(busy_per_vcpu: float, bg_rate: float, rate: float, p: Profile) -> tuple[bool, str]:
    if busy_per_vcpu > p.bg_max_busy:
        return False, f"host busy {busy_per_vcpu:.2f} per vCPU > {p.bg_max_busy}"
    if rate > 0 and bg_rate > p.bg_max_rate * rate:
        return False, f"background {bg_rate:.3g} > {p.bg_max_rate:.0%} of the rate {rate:.3g}"
    return True, ""


def measure_valid(run: Callable[[], tuple[bool, str, float]], retries: int = 3) -> tuple[float, list[str]]:
    """Run until a run is valid; returns (value, discard reasons). 'run' returns (valid, reason, value)."""
    reasons: list[str] = []
    for _ in range(retries + 1):
        ok, why, value = run()
        if ok:
            return value, reasons
        reasons.append(why)
    raise RuntimeError(f"no valid run after {retries + 1} tries: {reasons}")
