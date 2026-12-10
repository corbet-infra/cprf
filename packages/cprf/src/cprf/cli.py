# SPDX-License-Identifier: LGPL-3.0-or-later
"""cprf command line: run (one suite session), cleanup (replay leftover journals), lock, report."""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path

from cprf.host import Host
from cprf.journal import STATE_DIR, cleanup_many
from cprf.lock import DEFAULT_LOCK_DIR, LockHeld, SiteLock
from cprf.report import render
from cprf.runner import RunSpec, run
from cprf.validity import PROFILES


def _run_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    r = sub.add_parser(
        "run",
        help="one pytest session of a suite, with its log and JUnit XML kept next to the results",
        description="Arguments after a lone -- are passed to pytest unchanged.",
    )
    kinds = r.add_subparsers(dest="kind", required=True)
    n = kinds.add_parser("network", help="the network suite (throughput and latency) between two nodes")
    n.add_argument("a", help="inventory name of the client node")
    n.add_argument("b", help="inventory name of the server node")
    s = kinds.add_parser("storage", help="one storage suite (objects, files, integrity, ...)")
    s.add_argument("suite", help="module name below cprf_storage.suites")
    s.add_argument("--config", required=True, help="storage target file (TOML)")
    for k in (n, s):
        k.add_argument("--inventory", required=True)
        k.add_argument("--profile", choices=list(PROFILES), required=True)
        k.add_argument("--lock", required=True, help="site lock name")
        k.add_argument("--results", required=True, help="JSON Lines file for the samples")
        k.add_argument(
            "--owner",
            default=os.environ.get("CPRF_OWNER"),
            help="owner prefix of the lock (default: CPRF_OWNER)",
        )
        k.add_argument(
            "--lock-dir", help="directory of the site locks (default: CPRF_LOCK_DIR or the user state dir)"
        )
        k.add_argument("--nixpkgs", help="flake reference the tool provider builds from")


def _split_extra(argv: list[str]) -> tuple[list[str], tuple[str, ...]]:
    """Cut the arguments for pytest off at the first lone --."""
    if "--" not in argv:
        return argv, ()
    i = argv.index("--")
    return argv[:i], tuple(argv[i + 1 :])


def main(argv: list[str] | None = None) -> int:
    args, extra = _split_extra(list(sys.argv[1:] if argv is None else argv))
    p = argparse.ArgumentParser(prog="cprf")
    sub = p.add_subparsers(dest="cmd", required=True)
    _run_parser(sub)
    c = sub.add_parser("cleanup", help="replay leftover journals on the targets (after a crash)")
    c.add_argument("--inventory", required=True)
    c.add_argument("--state-dir", default=STATE_DIR)
    lk = sub.add_parser("lock", help="take, release or show a site lock")
    lk.add_argument("action", choices=["take", "release", "status"])
    lk.add_argument("name")
    lk.add_argument("--owner", default="cprf")
    lk.add_argument("--lock-dir", default=DEFAULT_LOCK_DIR)
    r = sub.add_parser("report", help="markdown or CSV from a results JSONL")
    r.add_argument("results")
    r.add_argument("--format", choices=["markdown", "csv"], default="markdown")
    a = p.parse_args(args)
    if extra and a.cmd != "run":
        p.error("arguments after -- are only accepted by 'run'")
    if a.cmd == "run":
        return run(
            RunSpec(
                kind=a.kind,
                inventory=Path(a.inventory),
                profile=a.profile,
                results=Path(a.results),
                lock=a.lock,
                owner=a.owner,
                lock_dir=a.lock_dir,
                nixpkgs=a.nixpkgs,
                a=getattr(a, "a", None),
                b=getattr(a, "b", None),
                suite=getattr(a, "suite", None),
                config=Path(a.config) if getattr(a, "config", None) else None,
                extra=extra,
            )
        )
    if a.cmd == "cleanup":
        hosts = tomllib.loads(Path(a.inventory).read_text()).get("hosts", {})
        items = [
            (Host(name, e["spec"], **e.get("backend_args", {})), e.get("state_dir", a.state_dir))
            for name, e in hosts.items()
        ]
        # clients on all hosts first, then the rest, then the stack daemons
        print(f"replayed {cleanup_many(items)} leftover journal(s) on {len(items)} host(s)")
        return 0
    if a.cmd == "lock":
        lock = SiteLock(Path(a.lock_dir), a.name, a.owner)
        if a.action == "status":
            f = lock.path / "owner"
            print(f"held: {f.read_text().strip()}" if f.exists() else "free")
            return 0
        if a.action == "take":
            try:
                lock.take()
            except LockHeld as e:
                print(e, file=sys.stderr)
                return 1
            print(lock.line)
            return 0
        f = lock.path / "owner"
        if not f.exists() or f.read_text().split()[0] != a.owner:
            print("owner line is not this owner", file=sys.stderr)
            return 1
        f.unlink()
        lock.path.rmdir()
        return 0
    print(render(Path(a.results), a.format))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
