# SPDX-License-Identifier: LGPL-3.0-or-later
"""Tool providers. Own part: resolve a benchmark tool on a target as a pinned static binary (sha256), the system package, or a Nix store path."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from cprf.host import Host
from cprf.journal import Journal


@dataclass
class ToolSpec:
    name: str
    binary: str = ""
    alt: list[str] = field(
        default_factory=list
    )  # other names the same program goes by (e.g. warp / minio-warp)
    version_cmd: str = "--version"
    url: str = ""  # pinned static binary (optional), or a .tar.gz release archive holding it (see member)
    sha256: str = ""  # of the file at url (the archive, when member is set)
    member: str = ""  # path of the binary inside the .tar.gz at url
    nix: str = ""  # installable, e.g. "github:NixOS/nixpkgs/<rev>#iperf3"
    order: list[str] = field(default_factory=lambda: ["pinned", "system", "nix"])

    @property
    def exe(self) -> str:
        return self.binary or self.name

    @property
    def names(self) -> list[str]:
        return [self.exe, *self.alt]


@dataclass
class Resolved:
    path: str
    version: str
    sha256: str
    provider: str


CACHE = "/var/cache/cprf/tools"


def resolve(host: Host, spec: ToolSpec, journal: Journal | None = None) -> Resolved:
    """With a journal, every delivered tool is pinned for the whole run: a Nix GC root (nix build -o) or a copy in the run's tool dir; the undo removes it."""
    path, how = "", ""
    for provider in spec.order:
        if provider == "pinned" and spec.url and spec.sha256:
            dest = f"{CACHE}/{spec.sha256}/{spec.exe}"
            if not host.exists(dest):
                get = f"curl -fsSL {shlex.quote(spec.url)} -o {dest}.dl && echo '{spec.sha256}  {dest}.dl' | sha256sum -c - >/dev/null"
                take = (
                    f"tar -xzOf {dest}.dl {shlex.quote(spec.member)} > {dest}.tmp && rm -f {dest}.dl"
                    if spec.member
                    else f"mv {dest}.dl {dest}.tmp"
                )
                host.run(
                    f"mkdir -p {CACHE}/{spec.sha256} && {get} && {take} && chmod +x {dest}.tmp && mv {dest}.tmp {dest}"
                )
            path, how = dest, "pinned"
            if journal:
                run_copy = f"{journal.dir}/tools/{spec.exe}"
                journal.step(f"mkdir -p {journal.dir}/tools && cp {dest} {run_copy}", f"rm -f {run_copy}")
                path = run_copy
        elif provider == "system":
            for name in spec.names:
                r = host.run(f"command -v {shlex.quote(name)}", check=False)
                if r.rc == 0:
                    path, how = r.out.strip(), "system"
                    break
        elif provider == "nix" and spec.nix:
            root = f"{journal.dir}/gcroot-{spec.name}" if journal else ""
            if journal:
                journal.undo(f"rm -f {root}")
            out_opt = f"-o {shlex.quote(root)}" if journal else "--no-link"
            r = host.run(
                f"for o in $(nix build --max-jobs 0 {out_opt} --print-out-paths {shlex.quote(spec.nix)}); do "
                + "; ".join(
                    f"[ -x $o/bin/{shlex.quote(n)} ] && echo $o/bin/{shlex.quote(n)} && break"
                    for n in spec.names
                )
                + "; done",
                check=False,
            )
            if r.rc == 0 and r.out.strip():
                path, how = r.out.strip().splitlines()[0], "nix"
        if path:
            break
    if not path:
        raise RuntimeError(f"{host.name}: tool {spec.name} not available via {spec.order}")
    version = host.run(f"{shlex.quote(path)} {spec.version_cmd} 2>&1 | head -1", check=False).out.strip()
    digest = host.run(f"sha256sum {shlex.quote(path)} | cut -d' ' -f1", check=False).out.strip()
    return Resolved(path, version, digest, how)
