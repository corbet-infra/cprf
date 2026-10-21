# SPDX-License-Identifier: LGPL-3.0-or-later
"""Shared types and helpers of the storage package. Every target is built through the teardown journal: the undo is written first."""

from __future__ import annotations

import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from cprf.host import Host
from cprf.journal import Journal


class Refused(Exception):
    """A target or step that is unsafe or unavailable here; the cell is skipped with this reason (nothing was touched)."""


q = shlex.quote


@dataclass
class S3:
    """An S3 bucket created for this run. 'env_file' (on the workload host, mode 0600, in the run directory) exports the
    credentials for the tools (AWS_*, WARP_*, MC_HOST_cprf, ACCESS_KEY/SECRET_KEY for juicefs); no secret is ever put into a journal line."""

    endpoint: str
    bucket: str
    region: str
    env_file: str
    host_port: str
    tls: bool
    mc: str  # path of the MinIO client

    @property
    def url(self) -> str:
        return f"{self.endpoint.rstrip('/')}/{self.bucket}"

    @property
    def env(self) -> str:
        """Shell prefix that loads the credentials."""
        return f". {q(self.env_file)} && "


@dataclass
class Target:
    """What a workload runs against. 'path' is a directory (file workloads), 'device' a block device (raw fio),
    'object_store' an S3 bucket. 'info' describes it (filesystem, mount source, options) and goes into every sample."""

    name: str
    kind: str
    host: Host
    journal: Journal
    path: str = ""
    device: str = ""
    object_store: S3 | None = None
    info: dict[str, Any] = field(default_factory=dict)

    def meta(self) -> dict[str, Any]:
        return {"target": self.name, "target_kind": self.kind, "target_info": self.info}


@dataclass
class Ctx:
    """Everything a builder needs; the plugin builds it from the cprf session, the unit tests from a fake host."""

    host: Host
    journal: Journal
    run_id: str
    tool: Callable[[str], str]  # tool name -> path on the host (resolved on demand)
    env: Mapping[str, str]  # controller environment (credentials come from here)
    built: Mapping[str, Target]  # targets built earlier (juicefs/geesefs name an s3 target)
    mount_root: str = "/run/cprf-mnt"  # mountpoints live OUTSIDE the journal directory: its rm -rf must never reach a mounted fs

    def secret(self, var: str) -> str:
        v = self.env.get(var, "")
        if not v:
            raise Refused(f"environment variable {var} is not set on the controller")
        return v

    def mountpoint(self, name: str) -> str:
        mp = f"{self.mount_root}/{self.run_id}/{name}"
        self.journal.step(f"mkdir -p {q(mp)}", f"rmdir {q(mp)} {q(self.mount_root + '/' + self.run_id)}")
        return mp


def put_secret(host: Host, path: str, lines: list[str]) -> None:
    """Write 'export K=V' lines to a 0600 file. The command text carries the secret for an instant, so a failure never echoes it."""
    body = "".join(f"export {line}\n" for line in lines)
    r = host.run(
        f"umask 077 && printf '%s' {q(body)} > {q(path)}",
        check=False,
    )
    if r.rc != 0:
        raise RuntimeError(f"{host.name}: could not write the credentials file {path} (rc={r.rc})")


def bytes_of(size: str | int) -> int:
    """'512M', '2G', '4k' or a plain number -> bytes (binary units)."""
    if isinstance(size, int):
        return size
    s = size.strip().lower().rstrip("b").rstrip("i")
    mult = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
    if s and s[-1] in mult:
        return int(float(s[:-1]) * mult[s[-1]])
    return int(s)
