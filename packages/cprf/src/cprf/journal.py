# SPDX-License-Identifier: LGPL-3.0-or-later
"""Teardown journal. Own part: pytest fixtures cannot survive a killed controller; a journal on the TARGET can.
Every setup step appends its undo command FIRST, then runs; replay runs the undos in reverse. 'cprf cleanup' replays leftovers."""

from __future__ import annotations

import re
import shlex

from cprf.host import Host

STATE_DIR = "/run/cprf"


class Journal:
    def __init__(self, host: Host, run_id: str, state_dir: str = STATE_DIR) -> None:
        self.host = host
        self.dir = f"{state_dir}/{run_id}"
        self.file = f"{self.dir}/journal"
        self.keep = False
        host.run(f"mkdir -p -m 0700 {shlex.quote(self.dir)} && touch {shlex.quote(self.file)}")

    def undo(self, cmd: str) -> None:
        """Register an undo only (for things a tool creates itself). Undo commands must be idempotent."""
        self.host.run(f"printf '%s\n' {shlex.quote(cmd)} >> {shlex.quote(self.file)}")

    def step(self, do: str, undo: str | None = None, check: bool = True) -> str:
        """One round trip: the undo is appended first, and the step runs only if that append succeeded."""
        if undo:
            do = f"printf '%s\n' {shlex.quote(undo)} >> {shlex.quote(self.file)} && {{\n{do}\n}}"
        return self.host.run(do, check=check).out

    def mark(self) -> int:
        """Number of undos registered so far; rollback(mark) undoes only what came after it."""
        return int(self.host.sh(f"wc -l < {shlex.quote(self.file)}") or 0)

    def rollback(self, mark: int) -> None:
        """Run the undos registered after `mark` in reverse order, each independently, and drop them from the journal."""
        f = shlex.quote(self.file)
        self.host.run(
            f'tail -n +{mark + 1} {f} | tac | while IFS= read -r l; do sh -c "$l" >/dev/null 2>&1 || true; done; '
            f"head -n {mark} {f} > {f}.tmp && mv {f}.tmp {f}",
            check=False,
        )

    def replay(self) -> None:
        """Run the undos in reverse order, each independently; a failing undo does not stop the rest."""
        self.host.run(
            f'tac {shlex.quote(self.file)} | while IFS= read -r l; do sh -c "$l" >/dev/null 2>&1 || true; done; '
            f"rm -rf {shlex.quote(self.dir)}",
            check=False,
        )


_STEP = re.compile(r"(printf '%s\n' .*? >> \S+) && \{\n(.*)\n\}", re.S)


def split_step(cmd: str) -> list[str]:
    """[undo registration, step] for a command made by Journal.step, [cmd] otherwise (for fake hosts in tests)."""
    m = _STEP.fullmatch(cmd)
    return [m.group(1), m.group(2)] if m else [cmd]


def leftovers(host: Host, state_dir: str = STATE_DIR) -> list[str]:
    return [
        p for p in host.run(f"ls -d {shlex.quote(state_dir)}/*/ 2>/dev/null", check=False).out.split() if p
    ]


def cleanup_all(host: Host, state_dir: str = STATE_DIR) -> int:
    """cprf cleanup: replay every leftover journal on the target (after a crash)."""
    n = 0
    for d in leftovers(host, state_dir):
        j = Journal.__new__(Journal)
        j.host, j.dir, j.file, j.keep = host, d.rstrip("/"), d.rstrip("/") + "/journal", False
        j.replay()
        n += 1
    return n
