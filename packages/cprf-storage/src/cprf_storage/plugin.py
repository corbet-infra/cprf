# SPDX-License-Identifier: LGPL-3.0-or-later
"""Storage fixtures: 'storage' (every configured target brought up, so the order can be shuffled across them), 'storage_tools',
'link_condition'. Targets come from a TOML file (--sto-config); credentials come from the controller environment only."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from cprf.session import Cprf
from cprf.tools import ToolSpec

from cprf_storage import ceph as _ceph  # noqa: F401  (registers the ceph stack)
from cprf_storage import netem
from cprf_storage.external import KIND, parse_external
from cprf_storage.model import Ctx, Refused, Target
from cprf_storage.stacks import Member, Stack, deploy, env_names
from cprf_storage.targets import BUILDERS

DEFAULT_JOBS = "seqread,seqwrite,randread4k,randwrite4k,randrw4k"


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("cprf-storage")
    g.addoption(
        "--sto-config",
        help="TOML file: [targets.NAME] kind = dir|block|s3|juicefs|geesefs|rbd|cephfs, host = <inventory name>, ...",
    )
    g.addoption(
        "--sto-targets", help="only these targets (and external-s3 stacks), comma separated (default: all)"
    )
    g.addoption("--sto-ext-ops", default="put,get,mixed", help="warp operations of the external-s3 suite")
    g.addoption(
        "--sto-ext-duration",
        type=int,
        default=0,
        help="seconds per external cell (0: the profile's duration, at least 10)",
    )
    g.addoption("--sto-jobs", default=DEFAULT_JOBS, help="fio jobs, comma separated")
    g.addoption("--sto-size", default="1G", help="fio file size (a raw device is written up to this size)")
    g.addoption("--sto-warp-ops", default="put,get", help="warp operations, comma separated")
    g.addoption("--sto-nixpkgs", default="nixpkgs", help="flake reference the tool provider builds from")
    g.addoption("--sto-integrity-count", type=int, default=200, help="writes of the integrity workload")
    g.addoption("--sto-integrity-sync", default="fsync", choices=["fsync", "direct"])
    g.addoption("--sto-ack-log", help="ack log of the integrity workload (default: next to the results file)")
    g.addoption(
        "--sto-kill",
        help="HOST:PID:EXPECTED[:RESTART_COMMAND]: kill this exact PID during the integrity write phase",
    )
    g.addoption("--sto-kill-after", type=int, default=50, help="acknowledged writes before the kill")
    g.addoption(
        "--sto-allow-drop-caches",
        action="store_true",
        help="allow tools that drop the host page cache (juicefs bench)",
    )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:

    marked = {
        a.strip()
        for m in metafunc.definition.iter_markers("parametrize")
        for a in (m.args[0] if isinstance(m.args[0], str) else ",".join(m.args[0])).split(",")
    }
    if "target_label" in metafunc.fixturenames and "target_label" not in marked:
        metafunc.parametrize("target_label", list(_config(metafunc.config)))
    if "stack_label" in metafunc.fixturenames and "stack_label" not in marked:
        metafunc.parametrize("stack_label", list(_toml(metafunc.config).get("stacks", {})))
    if "ext_label" in metafunc.fixturenames:
        metafunc.parametrize("ext_label", list(_externals(metafunc.config)))
    if "ext_cell" in metafunc.fixturenames:
        cells = [
            (label, c)
            for label, spec in _externals(metafunc.config).items()
            for c in parse_external(label, spec).cells
        ]
        metafunc.parametrize("ext_cell", cells, ids=[f"{lb}-{c.label}" for lb, c in cells])


def _toml(config: pytest.Config) -> dict[str, Any]:
    path = config.getoption("sto_config")
    return tomllib.loads(Path(path).read_text()) if path else {}


def _config(config: pytest.Config) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = _toml(config).get("targets", {})
    only = config.getoption("sto_targets")
    return {k: v for k, v in targets.items() if not only or k in only.split(",")}


def _externals(config: pytest.Config) -> dict[str, dict[str, Any]]:
    """The [stacks.NAME] rows of kind external-s3 (selected by --sto-targets when given)."""
    only = config.getoption("sto_targets")
    return {
        k: v
        for k, v in _toml(config).get("stacks", {}).items()
        if v.get("kind") == KIND and (not only or k in only.split(","))
    }


def tool_specs(ref: str) -> dict[str, ToolSpec]:
    return {
        "fio": ToolSpec("fio", nix=f"{ref}#fio"),
        "warp": ToolSpec("warp", binary="minio-warp", nix=f"{ref}#minio-warp"),
        # 'mc' also names Midnight Commander on many systems: never take the system one by name.
        "iperf3": ToolSpec("iperf3", nix=f"{ref}#iperf3"),
        "mc": ToolSpec("mc", nix=f"{ref}#minio-client", order=["pinned", "nix"]),
        "ior": ToolSpec("ior", nix=f"{ref}#ior", version_cmd="-h"),
        "mdtest": ToolSpec("mdtest", nix=f"{ref}#ior", version_cmd="-h"),
        "mpirun": ToolSpec("mpirun", nix=f"{ref}#openmpi"),
        "juicefs": ToolSpec("juicefs", nix=f"{ref}#juicefs", version_cmd="version"),
        "geesefs": ToolSpec("geesefs", nix=f"{ref}#geesefs"),
        "rbd": ToolSpec("rbd", nix=f"{ref}#ceph", order=["system", "nix"]),
        "tc": ToolSpec("tc", nix=f"{ref}#iproute2", version_cmd="-V", order=["system", "nix"]),
        # the stacks (stacks.py, ceph.py)
        "rustfs": ToolSpec("rustfs", nix=f"{ref}#rustfs"),
        "weed": ToolSpec("weed", nix=f"{ref}#seaweedfs", version_cmd="version"),
        "valkey-server": ToolSpec("valkey-server", nix=f"{ref}#valkey"),
        "ceph": ToolSpec("ceph", nix=f"{ref}#ceph"),
        "mount.ceph": ToolSpec("mount.ceph", nix=f"{ref}#ceph", version_cmd="-h", order=["system", "nix"]),
        # filesystems for block targets (NixOS nodes have none of these on the PATH)
        "mkfs.xfs": ToolSpec(
            "mkfs.xfs", nix=f"{ref}#xfsprogs.bin", version_cmd="-V", order=["system", "nix"]
        ),
        "mkfs.ext4": ToolSpec(
            "mkfs.ext4", nix=f"{ref}#e2fsprogs.bin", version_cmd="-V", order=["system", "nix"]
        ),
        "mkfs.btrfs": ToolSpec(
            "mkfs.btrfs", nix=f"{ref}#btrfs-progs", version_cmd="--version", order=["system", "nix"]
        ),
        # VersityGW as at home (v1.9.0: the truncated-PUT fix #2414; nixpkgs has 1.8.0): the upstream release, checked by its sha256
        "versitygw": ToolSpec(
            "versitygw",
            url="https://github.com/versity/versitygw/releases/download/v1.9.0/versitygw_v1.9.0_Linux_x86_64.tar.gz",
            sha256="0c28ccda3452451d7c71a0427f6aa7d0db5cac5e2b98a8e4dd2970967e1aadc1",
            member="versitygw_v1.9.0_Linux_x86_64/versitygw",
            order=["pinned"],
        ),
    }


class Tools:
    """Resolve a tool on a host once: the inventory's tool_paths first, then the providers."""

    def __init__(self, cprf: Cprf, ref: str) -> None:
        self.cprf, self.specs, self.cache = cprf, tool_specs(ref), dict[tuple[str, str], str]()

    def path(self, host: str, name: str) -> str:
        key = (host, name)
        if key not in self.cache:
            pinned = self.cprf.host(host).cfg.get("tool_paths", {})
            self.cache[key] = pinned.get(name) or self.cprf.tool(host, self.specs[name]).path
        return self.cache[key]


@pytest.fixture(scope="session")
def storage_tools(cprf: Cprf, pytestconfig: pytest.Config) -> Tools:
    return Tools(cprf, pytestconfig.getoption("sto_nixpkgs"))


def _from_stack(st: Stack, ref: str, spec: dict[str, Any]) -> dict[str, Any]:
    """What a target of this kind needs from its stack (the target's own keys win)."""
    p = ref.upper().replace("-", "_")
    ak, sk = env_names(ref)
    first = st.members[0].name
    kind = spec["kind"]
    if (
        kind == "rbd"
    ):  # the cluster's config and admin keyring live on the first member; the kernel client speaks msgr2
        return {
            "host": first,
            "conf": st.endpoints["conf"],
            "keyring": st.endpoints["keyring"],
            "pool": "rbd",
            "map_opts": f"ms_mode={st.info['ms_mode']}",
        }
    if kind == "cephfs":
        return {
            "host": first,
            "mons": st.endpoints["mons"].split(","),
            "secret_env": f"CPRF_{p}_ADMIN_KEY",
            "id": "admin",
            "fs": "cfs",
            "opts": f"ms_mode={st.info['ms_mode']}",
        }
    if kind == "weedmount":
        return {"host": first, "filer": st.endpoints["filer"]}
    return {
        "endpoint": st.endpoints.get("s3", ""),
        "access_key_env": ak,
        "secret_key_env": sk,
        "meta_url_env": f"CPRF_{p}_META",
        "host": first,
    }


@pytest.fixture(scope="session")
def storage_stacks(cprf: Cprf, storage_tools: Tools, pytestconfig: pytest.Config) -> dict[str, Stack | str]:
    """name -> Stack (its daemons running), or the reason it is not available. Torn down by the journal at session end."""
    out: dict[str, Stack | str] = {}
    # only the stacks the selected targets use (all of them without --sto-targets)
    used = {t["stack"] for t in _config(pytestconfig).values() if "stack" in t}
    for name, spec in _toml(pytestconfig).get("stacks", {}).items():
        if pytestconfig.getoption("sto_targets") and name not in used:
            continue
        if spec.get("kind") == KIND:  # nothing of ours runs there: no daemons, no footprint
            out[name] = "external S3: cprf deploys no daemons there, so there is no footprint to measure"
            continue
        members = []
        for host in spec["hosts"]:
            h = cprf.host(host)
            # a stack with `nic` listens on that NIC's address (inventory `addr`), the others on the backbone address
            addr = (
                h.cfg.get("addr", {}).get(spec["nic"], "") if spec.get("nic") else h.cfg.get("backbone", "")
            )
            if not addr:
                out[name] = (
                    f"{host} has no {'`addr.' + spec['nic'] + '`' if spec.get('nic') else '`backbone`'} address in the inventory"
                )
                break
            root = f"{spec.get('data_root', h.cfg.get('data_root', '/var/tmp'))}/cprf-{cprf.run_id}-{name}"
            members.append(Member(host, h, cprf.journal(host), addr, root, partial(storage_tools.path, host)))
        else:
            try:
                out[name] = deploy(name, spec, members)
            except Refused as e:
                out[name] = str(e)
    return out


@pytest.fixture(scope="session")
def storage(
    cprf: Cprf, storage_tools: Tools, pytestconfig: pytest.Config, storage_stacks: dict[str, Stack | str]
) -> Iterator[dict[str, Target | str]]:
    """label -> Target, or the reason it is not available here. Torn down by the journal at session end.
    The stacks of the config ([stacks.NAME]) come up first; a target with `stack = NAME` gets its endpoint and credentials."""
    out: dict[str, Target | str] = {}
    built: dict[str, Target] = {}
    stacks = storage_stacks
    env: dict[str, str] = {**os.environ}
    for st in stacks.values():
        if isinstance(st, Stack):
            env |= st.env
    for name, spec in _config(pytestconfig).items():
        ref = spec.get("stack")
        if ref:
            found = stacks.get(ref, "not in the config")
            if not isinstance(found, Stack):
                out[name] = f"stack {ref} is not available: {found}"
                continue
            spec = {**_from_stack(found, ref, spec), **spec}
        host = spec["host"]
        h = cprf.host(host)
        ctx = Ctx(
            h,
            cprf.journal(host),
            cprf.run_id,
            partial(storage_tools.path, host),
            env,
            built,
            h.cfg.get("mount_root", "/run/cprf-mnt"),
        )
        try:
            built[name] = out[name] = BUILDERS[spec["kind"]](ctx, name, spec)
            if ref:
                out[name].info["stack"] = ref  # type: ignore[union-attr]
                # what the rows must tell apart: the stack's own parameters and the addresses its daemons talk over
                st_ = stacks[ref]
                assert isinstance(st_, Stack)
                out[name].info["stack_info"] = {**st_.info, "addrs": [m.addr for m in st_.members]}  # type: ignore[union-attr]
            if "direct" in spec:  # e.g. false for FUSE mounts that refuse O_DIRECT
                out[name].info["direct"] = bool(spec["direct"])  # type: ignore[union-attr]
        except Refused as e:
            out[name] = str(e)
    yield out


@pytest.fixture(scope="session")
def link_condition(cprf: Cprf, storage_tools: Tools) -> Callable[..., netem.Condition]:
    """link_condition(host, dev, rate='100mbit', delay_ms=20, jitter_ms=0, loss_pct=0.1): shape one device; undone by the journal."""

    def apply(host: str, dev: str, force: bool = False, **cond: Any) -> netem.Condition:
        return netem.apply(
            cprf.host(host),
            cprf.journal(host),
            dev,
            netem.Condition(**cond),
            storage_tools.path(host, "tc"),
            force,
        )

    return apply
