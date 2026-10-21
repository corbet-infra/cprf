# SPDX-License-Identifier: LGPL-3.0-or-later
"""Site lock. Own part: no pytest plugin does a cross-session, cross-worker site lock. mkdir is atomic; hold it only while executing."""

from __future__ import annotations

import datetime
import os
from pathlib import Path

DEFAULT_LOCK_DIR = os.environ.get("CPRF_LOCK_DIR", str(Path.home() / ".local" / "state" / "cprf" / "locks"))


class LockHeld(RuntimeError):
    pass


class SiteLock:
    def __init__(self, lock_dir: Path, name: str, owner: str) -> None:
        self.path = Path(lock_dir) / name
        self.owner = owner
        self.line = ""

    def take(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.mkdir()  # no parents=True, no exist_ok: failing here IS the refusal
        except FileExistsError:
            held = (
                (self.path / "owner").read_text().strip()
                if (self.path / "owner").exists()
                else "no owner file"
            )
            raise LockHeld(f"lock {self.path} is held: {held}") from None
        self.line = f"{self.owner} {datetime.datetime.now().astimezone().isoformat(timespec='seconds')} pid={os.getpid()}"
        (self.path / "owner").write_text(self.line + "\n")

    def release(self) -> None:
        owner_file = self.path / "owner"
        if self.line and owner_file.exists() and owner_file.read_text().strip() == self.line:
            owner_file.unlink()
            self.path.rmdir()
            self.line = ""

    def __enter__(self) -> SiteLock:
        self.take()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
