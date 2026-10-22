# SPDX-License-Identifier: LGPL-3.0-or-later
"""Teardown journal. Own part: pytest fixtures cannot survive a killed controller; a journal on the TARGET can.
Every setup step appends its undo command FIRST, then runs; replay runs the undos in reverse. 'cprf cleanup' replays leftovers."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from cprf.host import Host

STATE_DIR = "/run/cprf"

# Teardown levels. A client (FUSE mount, kernel RBD/CephFS mount) must be gone on EVERY host before any stack daemon on ANY host is
# stopped: a client left on a dead server hangs every later command that touches its mount (2026-10-22: 70 minutes). The journal of
# one host is a single reverse-ordered list, so the level travels in the undo line itself; replay_all() runs level 0 on all hosts,
# then level 1, then level 2. Level 1 (no marker) is the default and what journals written before the levels existed contain.
CLIENT, DEFAULT, STACK = 0, 1, 2
LEVELS = (CLIENT, DEFAULT, STACK)
UNDO_TIMEOUT_S = 180  # every single undo command is bounded by this (then TERM, 5 s later KILL)
_PREFIX = {
    CLIENT: ": cprf-level=0; ",
    STACK: ": cprf-level=2; ",
}  # a valid shell line on its own: old replayers run it unchanged


def _marked(cmd: str, level: int) -> str:
    return _PREFIX.get(level, "") + cmd


def _replay_script(file: str, level: int, timeout_s: int) -> str:
    """Shell that runs the undos of one level in reverse order, each independently (a failing or hanging one does not stop the rest).
    stdin of every undo is /dev/null: it must not eat the journal lines."""
    f = shlex.quote(file)
    return (
        f"t=; command -v timeout >/dev/null 2>&1 && t='timeout -k 5 {int(timeout_s)}'; "
        f"tac {f} | while IFS= read -r l; do "
        'case "$l" in ": cprf-level=0; "*) v=0;; ": cprf-level=2; "*) v=2;; *) v=1;; esac; '
        f'[ "$v" = {int(level)} ] || continue; '
        '$t sh -c "$l" >/dev/null 2>&1 </dev/null || true; done'
    )


class Journal:
    def __init__(
        self, host: Host, run_id: str, state_dir: str = STATE_DIR, timeout_s: int = UNDO_TIMEOUT_S
    ) -> None:
        self.host = host
        self.dir = f"{state_dir}/{run_id}"
        self.file = f"{self.dir}/journal"
        self.keep = False
        self.level = DEFAULT  # what undo()/step() register when they are not given a level
        self.timeout_s = timeout_s
        host.run(f"mkdir -p -m 0700 {shlex.quote(self.dir)} && touch {shlex.quote(self.file)}")

    @classmethod
    def existing(cls, host: Host, directory: str, timeout_s: int = UNDO_TIMEOUT_S) -> Journal:
        """A journal that is already on the target (cprf cleanup after a crash); nothing is created."""
        j = cls.__new__(cls)
        j.host, j.dir, j.file, j.keep = host, directory.rstrip("/"), directory.rstrip("/") + "/journal", False
        j.level, j.timeout_s = DEFAULT, timeout_s
        return j

    @contextmanager
    def at_level(self, level: int) -> Iterator[None]:
        """Everything registered inside the block gets this teardown level (the stack deployer uses STACK)."""
        old, self.level = self.level, level
        try:
            yield
        finally:
            self.level = old

    def undo(self, cmd: str, level: int | None = None) -> None:
        """Register an undo only (for things a tool creates itself). Undo commands must be idempotent."""
        line = _marked(cmd, self.level if level is None else level)
        self.host.run(f"printf '%s\n' {shlex.quote(line)} >> {shlex.quote(self.file)}")

    def step(self, do: str, undo: str | None = None, check: bool = True, level: int | None = None) -> str:
        """One round trip: the undo is appended first, and the step runs only if that append succeeded."""
        if undo:
            line = _marked(undo, self.level if level is None else level)
            do = f"printf '%s\n' {shlex.quote(line)} >> {shlex.quote(self.file)} && {{\n{do}\n}}"
        return self.host.run(do, check=check).out

    def mark(self) -> int:
        """Number of undos registered so far; rollback(mark) undoes only what came after it."""
        return int(self.host.sh(f"wc -l < {shlex.quote(self.file)}") or 0)

    def rollback(self, mark: int) -> None:
        """Run the undos registered after `mark` in reverse order, each independently, and drop them from the journal."""
        f = shlex.quote(self.file)
        self.host.run(
            f"t=; command -v timeout >/dev/null 2>&1 && t='timeout -k 5 {int(self.timeout_s)}'; "
            f'tail -n +{mark + 1} {f} | tac | while IFS= read -r l; do $t sh -c "$l" >/dev/null 2>&1 </dev/null || true; done; '
            f"head -n {mark} {f} > {f}.tmp && mv {f}.tmp {f}",
            check=False,
        )

    def replay_level(self, level: int) -> None:
        """Run only the undos of this level, in reverse order, each bounded by the timeout; the journal stays."""
        self.host.run(_replay_script(self.file, level, self.timeout_s), check=False)

    def remove(self) -> None:
        self.host.run(f"rm -rf {shlex.quote(self.dir)}", check=False)

    def replay(self) -> None:
        """All levels of this one host in turn (client, default, stack). Use replay_all() when several hosts are involved."""
        replay_all([self])


def replay_all(journals: Iterable[Journal]) -> None:
    """Tear down every journal in three barriers: all clients on all hosts, then everything else, then the stack daemons and what
    they stood on. A failing undo does not stop the rest."""
    js = list(journals)
    for level in LEVELS:
        for j in js:
            j.replay_level(level)
    for j in js:
        j.remove()


_STEP = re.compile(r"(printf '%s\n' .*? >> \S+) && \{\n(.*)\n\}", re.S)


def split_step(cmd: str) -> list[str]:
    """[undo registration, step] for a command made by Journal.step, [cmd] otherwise (for fake hosts in tests)."""
    m = _STEP.fullmatch(cmd)
    return [m.group(1), m.group(2)] if m else [cmd]


def leftovers(host: Host, state_dir: str = STATE_DIR) -> list[str]:
    return [
        p for p in host.run(f"ls -d {shlex.quote(state_dir)}/*/ 2>/dev/null", check=False).out.split() if p
    ]


def cleanup_many(items: Iterable[tuple[Host, str]]) -> int:
    """cprf cleanup over several hosts: every leftover journal of every host is replayed level by level (clients first, everywhere)."""
    js = [Journal.existing(h, d) for h, state_dir in items for d in leftovers(h, state_dir)]
    replay_all(js)
    return len(js)


def cleanup_all(host: Host, state_dir: str = STATE_DIR) -> int:
    """cprf cleanup for one host: replay every leftover journal on the target (after a crash)."""
    return cleanup_many([(host, state_dir)])
