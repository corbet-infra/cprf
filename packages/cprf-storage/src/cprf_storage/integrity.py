# SPDX-License-Identifier: LGPL-3.0-or-later
"""Acked-write integrity. Own part: no ready-made engine logs 'acknowledged' writes on a machine that survives the target.
Write objects/files/block slots; an ack is logged on the CONTROLLER (fsynced) only after the write call returned success
(fsync/O_DIRECT done, or the S3 PUT answered 200), together with the sha256 of what was written. Later, verify presence and content.
Verify after a disruption that empties the caches (power loss, VM kill and restart, remount); a verify through a live page cache proves nothing."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from cprf.host import Host

from cprf_storage.disrupt import Disrupted, Disruption
from cprf_storage.model import Refused, Target, q
from cprf_storage.workloads.common import Result, Row


class WriteFailed(RuntimeError):
    """The write was not acknowledged (the command failed or the target went away): it is NOT logged."""


@dataclass
class Ack:
    n: int
    ref: str  # file path, "offset" of a block slot, or object key
    sha256: str
    size: int
    t: float = field(default_factory=time.time)


@dataclass
class Verdict:
    n: int
    ref: str
    status: str  # ok | missing | truncated | corrupt | unreadable
    detail: str = ""


class AckLog:
    """JSON Lines on the controller; every append is flushed and fsynced before write() returns to the caller."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, a: Ack) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(asdict(a), sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def read(self) -> list[Ack]:
        if not self.path.exists():
            return []
        return [Ack(**json.loads(x)) for x in self.path.read_text().splitlines() if x.strip()]


class Store(Protocol):
    host: Host

    def write(self, n: int) -> Ack: ...
    def check(self, acks: list[Ack]) -> list[Verdict]: ...


def _classify(a: Ack, size: str, sha: str) -> Verdict:
    if size == "MISSING":
        return Verdict(a.n, a.ref, "missing")
    if not size.isdigit() or len(sha) != 64:
        return Verdict(a.n, a.ref, "unreadable", f"size={size!r}")
    if int(size) < a.size:
        return Verdict(a.n, a.ref, "truncated", f"{size} of {a.size} bytes")
    if int(size) != a.size or sha != a.sha256:
        return Verdict(a.n, a.ref, "corrupt", f"size {size}, sha256 differs")
    return Verdict(a.n, a.ref, "ok")


def _payload(pay: str, size: int) -> str:
    """Shell fragment: random payload on the target's tmpfs, its sha256 in $h."""
    return f"head -c {size} /dev/urandom > {q(pay)} && h=$(sha256sum {q(pay)} | cut -d' ' -f1)"


def _ack_from(out: str, n: int, ref: str, size: int) -> Ack:
    sha = out.strip().splitlines()[-1] if out.strip() else ""
    if len(sha) != 64:
        raise WriteFailed(f"no digest in the answer: {out[:100]!r}")
    return Ack(n, ref, sha, size)


def _write(host: Host, cmd: str, n: int, ref: str, size: int) -> Ack:
    r = host.run(cmd, check=False)
    if r.rc != 0:
        raise WriteFailed(f"write {n} not acknowledged (rc={r.rc}): {r.err.strip()[:200]}")
    return _ack_from(r.out, n, ref, size)


@dataclass
class FileStore:
    """One file per write in a directory. sync='direct': O_DIRECT + fsync; 'fsync': buffered + fsync. The directory is fsynced too."""

    host: Host
    directory: str
    payload_dir: str
    size: int = 1 << 20
    sync: str = "fsync"

    def __post_init__(self) -> None:
        if self.sync not in ("direct", "fsync"):
            raise Refused(f"sync must be direct or fsync, not {self.sync}")
        self.host.run(f"mkdir -p {q(self.payload_dir)}")

    def write(self, n: int) -> Ack:
        f = f"{self.directory}/o{n:08d}"
        pay = f"{self.payload_dir}/p{n}"
        flag = "oflag=direct " if self.sync == "direct" else ""
        cmd = (
            f"{_payload(pay, self.size)} && dd if={q(pay)} of={q(f)} bs=1M {flag}conv=fsync status=none "
            f"&& sync {q(self.directory)} && rm -f {q(pay)} && echo $h"
        )
        return _write(self.host, cmd, n, f, self.size)

    def check(self, acks: list[Ack]) -> list[Verdict]:
        out: list[Verdict] = []
        iflag = "iflag=direct " if self.sync == "direct" else ""
        for i in range(0, len(acks), 40):
            chunk = acks[i : i + 40]
            script = "".join(
                f'if [ -f {q(a.ref)} ]; then echo "{a.n} $(stat -c %s {q(a.ref)}) '
                f'$(dd if={q(a.ref)} bs=1M {iflag}status=none 2>/dev/null | sha256sum | cut -d\' \' -f1)"; else echo "{a.n} MISSING x"; fi\n'
                for a in chunk
            )
            res = self.host.run(script, check=False).out.splitlines()
            by_n = {
                int(ln.split()[0]): ln.split() for ln in res if ln.split()[:1] and ln.split()[0].isdigit()
            }
            for a in chunk:
                parts = by_n.get(a.n)
                out.append(
                    _classify(a, parts[1], parts[2])
                    if parts and len(parts) == 3
                    else Verdict(a.n, a.ref, "unreadable")
                )
        return out


@dataclass
class BlockStore:
    """Fixed-size slots on a block device (the target's scratch device or loop device); slot n at offset n*slot, O_DIRECT + fsync."""

    host: Host
    device: str
    payload_dir: str
    slot: int = 1 << 20

    def __post_init__(self) -> None:
        self.host.run(f"mkdir -p {q(self.payload_dir)}")

    def write(self, n: int) -> Ack:
        pay = f"{self.payload_dir}/p{n}"
        cmd = (
            f"{_payload(pay, self.slot)} && dd if={q(pay)} of={q(self.device)} bs={self.slot} seek={n} "
            f"oflag=direct conv=fsync status=none && rm -f {q(pay)} && echo $h"
        )
        return _write(self.host, cmd, n, f"{self.device}@{n * self.slot}", self.slot)

    def check(self, acks: list[Ack]) -> list[Verdict]:
        out = []
        for a in acks:
            r = self.host.run(
                f"dd if={q(self.device)} bs={self.slot} skip={a.n} count=1 iflag=direct status=none | sha256sum | cut -d' ' -f1",
                check=False,
            )
            sha = r.out.strip()
            out.append(
                Verdict(a.n, a.ref, "ok")
                if sha == a.sha256
                else Verdict(a.n, a.ref, "corrupt", "sha256 differs")
            )
        return out


@dataclass
class S3Store:
    """One object per write in the run's bucket; the ack is the exit status of the PUT (HTTP 200)."""

    host: Host
    target: Target
    payload_dir: str
    size: int = 1 << 20

    def __post_init__(self) -> None:
        if self.target.object_store is None:
            raise Refused("not an S3 target")
        self.s3 = self.target.object_store
        self.host.run(f"mkdir -p {q(self.payload_dir)}")

    def write(self, n: int) -> Ack:
        pay = f"{self.payload_dir}/p{n}"
        key = f"o{n:08d}"
        cmd = (
            f"{_payload(pay, self.size)} && {self.s3.env}{q(self.s3.mc)} --quiet cp {q(pay)} cprf/{self.s3.bucket}/{key} "
            f">/dev/null && rm -f {q(pay)} && echo $h"
        )
        return _write(self.host, cmd, n, key, self.size)

    def check(self, acks: list[Ack]) -> list[Verdict]:
        out = []
        for a in acks:
            pay = f"{self.payload_dir}/v{a.n}"
            key = f"cprf/{self.s3.bucket}/{a.ref}"
            if (
                self.host.run(f"{self.s3.env}{q(self.s3.mc)} stat {q(key)} >/dev/null 2>&1", check=False).rc
                != 0
            ):
                out.append(Verdict(a.n, a.ref, "missing"))
                continue
            r = self.host.run(
                f'{self.s3.env}{q(self.s3.mc)} cat {q(key)} > {q(pay)} && echo "$(stat -c %s {q(pay)}) '
                f"$(sha256sum {q(pay)} | cut -d' ' -f1)\"; rm -f {q(pay)}",
                check=False,
            )
            p = r.out.split()
            out.append(_classify(a, p[0], p[1]) if len(p) == 2 else Verdict(a.n, a.ref, "unreadable"))
        return out


def store_for(t: Target, size: int = 1 << 20, sync: str = "fsync") -> Store:
    pay = f"{t.journal.dir}/payload-{t.name}"
    if t.object_store is not None:
        return S3Store(t.host, t, pay, size)
    if t.path:
        return FileStore(t.host, t.path, pay, size, sync)
    if t.device:
        return BlockStore(t.host, t.device, pay, size)
    raise Refused(f"target {t.name} offers nothing to write to")


@dataclass
class IntegrityRun:
    acked: int
    failed: int
    disruption: Disrupted | None


def write_phase(
    store: Store,
    log: AckLog,
    count: int,
    disruption: Disruption | None = None,
    disrupt_after_acks: int = 0,
    max_consecutive_failures: int = 3,
    start: int = 0,
) -> IntegrityRun:
    """Write up to 'count' items. Every acknowledged write is appended to the log. When 'disruption' is given it fires in a thread
    after 'disrupt_after_acks' acknowledged writes, while the writer keeps going: writes in flight at that moment are simply not acked."""
    acked = failed = consecutive = 0
    fired: dict[str, Disrupted | BaseException] = {}
    thread: threading.Thread | None = None

    def fire() -> None:
        try:
            assert disruption is not None
            fired["r"] = disruption.fire()
        except BaseException as e:  # reported by the caller
            fired["r"] = e

    for n in range(start, start + count):
        try:
            log.append(store.write(n))
            acked += 1
            consecutive = 0
        except WriteFailed:
            failed += 1
            consecutive += 1
            if consecutive >= max_consecutive_failures:
                break
        if disruption and thread is None and acked >= disrupt_after_acks:
            thread = threading.Thread(target=fire)
            thread.start()
    if thread:
        thread.join()
    r = fired.get("r")
    if isinstance(r, BaseException):
        raise r
    return IntegrityRun(acked, failed, r)


def verify_phase(store: Store, log: AckLog) -> list[Verdict]:
    return store.check(log.read())


def rows(acks: int, verdicts: list[Verdict]) -> Result:
    bad = {
        s: sum(1 for v in verdicts if v.status == s)
        for s in ("missing", "truncated", "corrupt", "unreadable")
    }
    rows = [Row("integrity_acked", float(acks), "count")]
    rows += [Row(f"integrity_{s}", float(c), "count") for s, c in bad.items()]
    rows.append(Row("integrity_lost", float(sum(bad.values())), "count"))
    return Result(
        rows,
        {
            "workload": "integrity",
            "integrity_failures": [asdict(v) for v in verdicts if v.status != "ok"][:20],
        },
    )


def wait_for(check: Callable[[], bool], timeout_s: float, every_s: float = 2.0) -> bool:
    """Poll until the target is back after a restart (the caller supplies the check)."""
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if check():
                return True
        except Exception:
            pass
        time.sleep(every_s)
    return False
