# SPDX-License-Identifier: LGPL-3.0-or-later
"""``cprf run``: one pytest session of a suite, with its log and JUnit XML kept next to the results.

The suites are plain pytest modules. This module only builds their command line the same way for every
caller and keeps the evidence of a session (console log, JUnit XML) beside the results file, so a failed
or discarded run stays traceable after the fact.
"""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

NETWORK_SUITE = "cprf_network.suites.throughput"
STORAGE_SUITE_PREFIX = "cprf_storage.suites."

Runner = Callable[[Sequence[str], Path], int]


@dataclass(frozen=True)
class RunSpec:
    """What one session runs. ``kind`` is ``network`` (needs ``a`` and ``b``) or ``storage`` (needs ``suite`` and ``config``)."""

    kind: str
    inventory: Path
    profile: str
    results: Path
    lock: str
    owner: str | None = None
    lock_dir: str | None = None
    nixpkgs: str | None = None
    a: str | None = None
    b: str | None = None
    suite: str | None = None
    config: Path | None = None
    extra: tuple[str, ...] = ()


def session_stem(results: Path, now: dt.datetime | None = None) -> Path:
    """The common part of the session's log and JUnit file names: ``<results without .jsonl>.<UTC timestamp>``."""
    moment = (now or dt.datetime.now(dt.UTC)).strftime("%Y%m%dT%H%M%SZ")
    base = results.with_suffix("") if results.suffix == ".jsonl" else results
    return base.with_name(f"{base.name}.{moment}")


def pytest_args(spec: RunSpec, junit: Path) -> list[str]:
    """The pytest command line of the session (without the interpreter and ``-m pytest``)."""
    if spec.kind == "network":
        if not spec.a or not spec.b:
            raise ValueError("a network run needs the two nodes a and b")
        args = ["--pyargs", NETWORK_SUITE]
    elif spec.kind == "storage":
        if not spec.suite or spec.config is None:
            raise ValueError("a storage run needs a suite and a config file")
        args = ["--pyargs", STORAGE_SUITE_PREFIX + spec.suite]
    else:
        raise ValueError(f"unknown run kind {spec.kind!r}")
    args += [
        "-p",
        "no:cacheprovider",
        "--cprf-inventory",
        str(spec.inventory),
        "--cprf-profile",
        spec.profile,
        "--cprf-results",
        str(spec.results),
        "--cprf-lock",
        spec.lock,
    ]
    if spec.owner:
        args += ["--cprf-owner", spec.owner]
    if spec.lock_dir:
        args += ["--cprf-lock-dir", spec.lock_dir]
    if spec.kind == "network":
        args += ["--net-a", str(spec.a), "--net-b", str(spec.b)]
        if spec.nixpkgs:
            args += ["--net-nixpkgs", spec.nixpkgs]
    else:
        args += ["--sto-config", str(spec.config)]
        if spec.nixpkgs:
            args += ["--sto-nixpkgs", spec.nixpkgs]
    return [*args, *spec.extra, "-rA", "--junitxml", str(junit)]


def stream(argv: Sequence[str], log: Path) -> int:
    """Run ``argv``, copying its combined output to this process's stdout and to ``log`` (``2>&1 | tee``); returns its exit code."""
    with (
        log.open("w") as out,
        subprocess.Popen(
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        ) as proc,
    ):
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            out.write(line)
        return proc.wait()


def run(spec: RunSpec, *, now: dt.datetime | None = None, runner: Runner = stream) -> int:
    """Run the session; the log is ``<stem>.log`` and the JUnit XML ``<stem>.junit.xml`` beside the results file."""
    stem = session_stem(spec.results, now)
    spec.results.parent.mkdir(parents=True, exist_ok=True)
    junit = stem.with_name(stem.name + ".junit.xml")
    log = stem.with_name(stem.name + ".log")
    return runner([sys.executable, "-m", "pytest", *pytest_args(spec, junit)], log)
