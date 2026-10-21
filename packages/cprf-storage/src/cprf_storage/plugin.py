# SPDX-License-Identifier: LGPL-3.0-or-later
"""Storage fixtures: 'storage' (every configured target brought up, so the order can be shuffled across them), 'storage_tools',
'link_condition'. Targets come from a TOML file (--sto-config); credentials come from the controller environment only."""

from __future__ import annotations

import contextlib
import os
import tomllib
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from cprf.session import Cprf
from cprf.tools import ToolSpec

from cprf_storage import netem
from cprf_storage.model import Ctx, Refused, Target
from cprf_storage.targets import BUILDERS

DEFAULT_JOBS = "seqread,seqwrite,randread4k,randwrite4k,randrw4k"


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("cprf-storage")
    g.addoption(
        "--sto-config",
        help="TOML file: [targets.NAME] kind = dir|block|s3|juicefs|geesefs|rbd|cephfs, host = <inventory name>, ...",
    )
    g.addoption("--sto-targets", help="only these targets, comma separated (default: all)")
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
    from cprf.validity import PROFILES

    marked = {
        a.strip()
        for m in metafunc.definition.iter_markers("parametrize")
        for a in (m.args[0] if isinstance(m.args[0], str) else ",".join(m.args[0])).split(",")
    }
    if "target_label" in metafunc.fixturenames and "target_label" not in marked:
        metafunc.parametrize("target_label", list(_config(metafunc.config)))
    if "rep" in metafunc.fixturenames and "rep" not in marked:
        with contextlib.suppress(
            pytest.fail.Exception
        ):  # another cprf package's plugin already parametrized 'rep'
            metafunc.parametrize("rep", range(PROFILES[metafunc.config.getoption("cprf_profile")].n_max))


def _config(config: pytest.Config) -> dict[str, dict[str, Any]]:
    path = config.getoption("sto_config")
    if not path:
        return {}
    targets: dict[str, dict[str, Any]] = tomllib.loads(Path(path).read_text()).get("targets", {})
    only = config.getoption("sto_targets")
    return {k: v for k, v in targets.items() if not only or k in only.split(",")}


def tool_specs(ref: str) -> dict[str, ToolSpec]:
    return {
        "fio": ToolSpec("fio", nix=f"{ref}#fio"),
        "warp": ToolSpec("warp", binary="minio-warp", nix=f"{ref}#minio-warp"),
        # 'mc' also names Midnight Commander on many systems: never take the system one by name.
        "mc": ToolSpec("mc", nix=f"{ref}#minio-client", order=["pinned", "nix"]),
        "ior": ToolSpec("ior", nix=f"{ref}#ior", version_cmd="-h"),
        "mdtest": ToolSpec("mdtest", nix=f"{ref}#ior", version_cmd="-h"),
        "mpirun": ToolSpec("mpirun", nix=f"{ref}#openmpi"),
        "juicefs": ToolSpec("juicefs", nix=f"{ref}#juicefs", version_cmd="version"),
        "geesefs": ToolSpec("geesefs", nix=f"{ref}#geesefs"),
        "rbd": ToolSpec("rbd", order=["system"]),
        "tc": ToolSpec("tc", nix=f"{ref}#iproute2", version_cmd="-V", order=["system", "nix"]),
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


@pytest.fixture(scope="session")
def storage(
    cprf: Cprf, storage_tools: Tools, pytestconfig: pytest.Config
) -> Iterator[dict[str, Target | str]]:
    """label -> Target, or the reason it is not available here. Torn down by the journal at session end."""
    out: dict[str, Target | str] = {}
    built: dict[str, Target] = {}
    for name, spec in _config(pytestconfig).items():
        host = spec["host"]
        h = cprf.host(host)
        ctx = Ctx(
            h,
            cprf.journal(host),
            cprf.run_id,
            partial(storage_tools.path, host),
            os.environ,
            built,
            h.cfg.get("mount_root", "/run/cprf-mnt"),
        )
        try:
            built[name] = out[name] = BUILDERS[spec["kind"]](ctx, name, spec)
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
