# SPDX-License-Identifier: LGPL-3.0-or-later
"""cprf command line: cleanup (replay leftover journals), lock, report."""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

from cprf.host import Host
from cprf.journal import STATE_DIR, cleanup_many
from cprf.lock import DEFAULT_LOCK_DIR, LockHeld, SiteLock
from cprf.report import render


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="cprf")
    sub = p.add_subparsers(dest="cmd", required=True)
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
    a = p.parse_args(argv)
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
