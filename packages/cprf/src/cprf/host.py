# SPDX-License-Identifier: LGPL-3.0-or-later
"""Remote execution. Own part: a thin wrapper, because testinfra exposes run() but no check/stdin/timeout contract."""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any

import testinfra

# A 5G path that drops leaves a half-open TCP connection: without keepalives ssh waits for it for 10-70 minutes (runs of 2026-10-21/22).
# Dead peer found after 15 s * 4 = 60 s. Applied to every ssh target, also when the inventory brings its own ssh_extra_args.
SSH_KEEPALIVE = "-o ServerAliveInterval=15 -o ServerAliveCountMax=4"


def ssh_extra_args(user_args: str | None) -> str:
    """The inventory's ssh_extra_args plus the keepalive defaults. ssh takes the FIRST value of an option it meets, so options the
    inventory sets itself (also ServerAlive*) come first and win; the defaults only fill what it leaves out."""
    given = (user_args or "").strip()
    low = given.lower()
    default = " ".join(
        f"-o {o}" for o in SSH_KEEPALIVE.replace("-o ", "").split() if o.split("=")[0].lower() not in low
    )
    return f"{given} {default}".strip()


@dataclass
class Result:
    rc: int
    out: str
    err: str


class Host:
    """A target. 'spec' is any testinfra backend spec (ssh://, paramiko://, ansible://, local://, docker://, kubectl://)."""

    _facts: dict[str, str] | None = None

    def __init__(self, name: str, spec: str, **kwargs: Any) -> None:
        self.name = name
        self.spec = spec
        self.cfg: dict[str, Any] = {}
        if spec.startswith(("ssh://", "safe-ssh://")):
            kwargs["ssh_extra_args"] = ssh_extra_args(kwargs.get("ssh_extra_args"))
        if spec.startswith("ssh://") and "controlpath" not in kwargs:
            # testinfra asks for ControlMaster but sets no ControlPath, so ssh opens a new connection for every command
            # (about 0.4 s each over a slow uplink); one master per target removes that
            kwargs["controlpath"] = (
                f"{os.environ.get('XDG_RUNTIME_DIR') or tempfile.gettempdir()}/cprf-ssh-%%C"  # testinfra %-formats the command line
            )
        self._h = testinfra.get_host(spec, **kwargs)

    def run(self, cmd: str, check: bool = True) -> Result:
        r = self._h.run(cmd)
        res = Result(r.rc, r.stdout, r.stderr)
        if check and res.rc != 0:
            raise RuntimeError(
                f"{self.name}: '{cmd}' failed rc={res.rc}: {(res.err.strip() or res.out.strip())[-600:]}"
            )
        return res

    def run_stdin(self, cmd: str, data: str, check: bool = True) -> Result:
        """Like run(), with `data` on the command's standard input: for secrets, which must not appear in any command line
        (neither here nor on the target). Over ssh the same options as run() apply."""
        be = self._h.backend
        build = getattr(be, "_build_ssh_command", None)
        if build is not None:
            parts, args = build(cmd)
            line = be.get_command(" ".join(parts), *args)
        else:
            line = f"sh -c {shlex.quote(cmd)}"
        p = subprocess.run(line, shell=True, input=data.encode(), capture_output=True, check=False)
        res = Result(p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace"))
        if check and res.rc != 0:
            raise RuntimeError(
                f"{self.name}: '{cmd}' failed rc={res.rc}: {(res.err.strip() or res.out.strip())[-600:]}"
            )
        return res

    def sh(self, cmd: str) -> str:
        return self.run(cmd).out.strip()

    def exists(self, path: str) -> bool:
        return self.run(f"test -e {shlex.quote(path)}", check=False).rc == 0

    def facts(self) -> dict[str, str]:
        """A stable description of the target, read once (one round trip) and cached: the run manifest holds it in full,
        every sample its hash."""
        if self._facts is None:
            out = self.run(_FACTS, check=False).out
            self._facts = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        return dict(self._facts)


# key=value lines; a missing tool leaves its key empty instead of failing the run
_FACTS = r"""
echo kernel=$(uname -r)
echo cmdline=$(cat /proc/cmdline)
echo vcpu=$(nproc)
echo cpu=$(awk -F': ' '/model name/{print $2; exit}' /proc/cpuinfo)
echo cpu_flags_crypto=$(grep -m1 -o -w -E 'aes|vaes|vpclmulqdq|avx2|avx512f|sha_ni' /proc/cpuinfo | sort -u | tr '\n' ' ')
echo virt=$(systemd-detect-virt 2>/dev/null)
echo mem_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo)
echo os=$(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME")
echo toplevel=$(readlink /run/current-system 2>/dev/null)
for k in net.ipv4.tcp_congestion_control net.core.default_qdisc net.core.rmem_max net.core.wmem_max net.ipv4.tcp_rmem \
         net.ipv4.tcp_wmem net.ipv4.fib_multipath_hash_policy net.ipv6.fib_multipath_hash_policy net.mptcp.enabled; do
  echo sysctl.$k=$(sysctl -n $k 2>/dev/null | tr '\t' ' ')
done
for d in /sys/class/net/*; do
  n=${d##*/}; [ -e $d/device ] || continue
  echo nic.$n=driver:$(basename $(readlink $d/device/driver) 2>/dev/null) mtu:$(cat $d/mtu) queues:$(ls -d $d/queues/rx-* | wc -l) rps:$(cat $d/queues/rx-0/rps_cpus 2>/dev/null)
  command -v ethtool >/dev/null && echo offload.$n=$(ethtool -k $n 2>/dev/null | awk -F': ' '/: on/{printf "%s ", $1}')
done
"""


def open_host(name: str, spec: str, **kwargs: Any) -> Host:
    return Host(name, spec, **kwargs)
