# SPDX-License-Identifier: LGPL-3.0-or-later
"""Tool providers. Own part: resolve a benchmark tool on a target as a pinned static binary (sha256), the system package, or a Nix store path."""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from cprf.host import Host


@dataclass
class ToolSpec:
    name: str
    binary: str = ""
    version_cmd: str = "--version"
    url: str = ""  # pinned static binary (optional)
    sha256: str = ""
    nix: str = ""  # installable, e.g. "github:NixOS/nixpkgs/<rev>#iperf3"
    order: list[str] = field(default_factory=lambda: ["pinned", "system", "nix"])

    @property
    def exe(self) -> str:
        return self.binary or self.name


@dataclass
class Resolved:
    path: str
    version: str
    sha256: str
    provider: str


CACHE = "/var/cache/cprf/tools"


def resolve(host: Host, spec: ToolSpec) -> Resolved:
    path, how = "", ""
    for provider in spec.order:
        if provider == "pinned" and spec.url and spec.sha256:
            dest = f"{CACHE}/{spec.sha256}/{spec.exe}"
            if not host.exists(dest):
                host.run(
                    f"mkdir -p {CACHE}/{spec.sha256} && curl -fsSL {shlex.quote(spec.url)} -o {dest}.tmp && "
                    f"echo '{spec.sha256}  {dest}.tmp' | sha256sum -c - >/dev/null && chmod +x {dest}.tmp && mv {dest}.tmp {dest}"
                )
            path, how = dest, "pinned"
        elif provider == "system":
            r = host.run(f"command -v {shlex.quote(spec.exe)}", check=False)
            if r.rc == 0:
                path, how = r.out.strip(), "system"
        elif provider == "nix" and spec.nix:
            r = host.run(
                f"nix build --no-link --print-out-paths {shlex.quote(spec.nix)} | head -1", check=False
            )
            if r.rc == 0 and r.out.strip():
                path, how = f"{r.out.strip()}/bin/{spec.exe}", "nix"
        if path:
            break
    if not path:
        raise RuntimeError(f"{host.name}: tool {spec.name} not available via {spec.order}")
    version = host.run(f"{shlex.quote(path)} {spec.version_cmd} 2>&1 | head -1", check=False).out.strip()
    digest = host.run(f"sha256sum {shlex.quote(path)} | cut -d' ' -f1", check=False).out.strip()
    return Resolved(path, version, digest, how)
