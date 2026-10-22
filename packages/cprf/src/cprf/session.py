# SPDX-License-Identifier: LGPL-3.0-or-later
"""The session object behind the 'cprf' fixture: lock, hosts, journals, snapshots, results metadata."""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import subprocess
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

import pytest

import cprf
from cprf import snapshot
from cprf.host import Host
from cprf.journal import Journal, replay_all
from cprf.lock import SiteLock
from cprf.results import Sample, Sink
from cprf.tools import Resolved, ToolSpec, resolve
from cprf.validity import PROFILES, Profile


def _git_rev(path: Path, scope: str = ":/") -> str:
    """Short commit of the repository that contains `path`, '+dirty' when `scope` (default: the whole repository) has uncommitted
    changes; 'unknown' outside git."""
    try:
        git = ["git", "-C", str(path)]
        rev = subprocess.run(
            [*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        )
        dirty = subprocess.run(
            [*git, "status", "--porcelain", "--", scope], capture_output=True, text=True, check=True
        )
        return rev.stdout.strip() + ("+dirty" if dirty.stdout.strip() else "")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


class Cprf:
    def __init__(self, config: pytest.Config) -> None:
        o = config.getoption
        self.run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.profile: Profile = PROFILES[o("cprf_profile")]
        if o("cprf_bg_seconds"):
            self.profile = dataclasses.replace(self.profile, bg_seconds=o("cprf_bg_seconds"))
        self.keep: bool = o("cprf_keep")
        self.verify: bool = not o("cprf_no_verify")
        self.state_dir: str = o("cprf_state_dir")
        self.undo_timeout: int = o("cprf_undo_timeout")
        self.sink = Sink(Path(o("cprf_results")) if o("cprf_results") else None)
        self.rootpath = Path(config.rootpath)
        self.inventory: dict[str, Any] = {}
        if o("cprf_inventory"):
            self.inventory = tomllib.loads(Path(o("cprf_inventory")).read_text()).get("hosts", {})
        self.hosts: dict[str, Host] = {}
        self.journals: dict[str, Journal] = {}
        self.before: dict[str, dict[str, str]] = {}
        self.facts_hash: dict[str, str] = {}
        self.tools: dict[str, dict[str, str]] = {}
        self.problems: list[str] = []
        self.lock: SiteLock | None = None
        if o("cprf_lock"):
            owner = o("cprf_owner") or "cprf"
            self.lock = SiteLock(Path(o("cprf_lock_dir")), o("cprf_lock"), owner)
            self.lock.take()
        # what produced the numbers: cprf itself (its version and the commit of its source tree) and the configuration
        # (the repository that holds the inventory); plugins add their own entries
        inv = o("cprf_inventory")
        self.revisions: dict[str, str] = {
            "cprf": f"{cprf.__version__}@{_git_rev(Path(cprf.__file__).parent)}",
            "config": _git_rev(Path(inv).resolve().parent, ".") if inv else "none",
        }
        # host -> facts a plugin reads after its tools exist (offloads ...)
        self.extra_facts: dict[str, dict[str, str]] = {}

    def add_facts(self, host: str, facts: dict[str, str]) -> None:
        self.extra_facts.setdefault(host, {}).update(facts)

    def manifest(self) -> Sample:
        """One row per run with everything needed to reproduce it; the samples carry only hashes and the revisions."""
        return Sample(
            "manifest",
            1.0,
            "row",
            {
                "run_id": self.run_id,
                "revisions": self.revisions,
                "profile": dataclasses.asdict(self.profile),
                "hosts": {
                    n: {**h.facts(), **self.extra_facts.get(n, {}), "spec": h.spec}
                    for n, h in self.hosts.items()
                },
                "host_facts": self.facts_hash,
                "tools": self.tools,
            },
        )

    def host(self, name: str) -> Host:
        if name not in self.hosts:
            entry = self.inventory.get(name)
            if entry is None:
                raise KeyError(f"host {name} is not in the inventory")
            h = Host(name, entry["spec"], **entry.get("backend_args", {}))
            h.cfg = entry
            self.hosts[name] = h
            self.facts_hash[name] = hashlib.sha256(
                json.dumps(h.facts(), sort_keys=True).encode()
            ).hexdigest()[:16]
            self.journals[name] = Journal(
                h, self.run_id, entry.get("state_dir", self.state_dir), self.undo_timeout
            )
            self.before[name] = snapshot.take(h, ignore=h.cfg.get("snapshot_ignore"))
        return self.hosts[name]

    def journal(self, name: str) -> Journal:
        self.host(name)
        return self.journals[name]

    def tool(self, host: str, spec: ToolSpec) -> Resolved:
        r = resolve(self.host(host), spec, self.journals[host])
        self.tools[f"{host}:{spec.name}"] = {
            "version": r.version,
            "path": r.path,
            "sha256": r.sha256,
            "provider": r.provider,
        }
        return r

    def meta(self, request: pytest.FixtureRequest, **extra: Any) -> dict[str, Any]:
        node = request.node
        params = dict(getattr(getattr(node, "callspec", None), "params", {}))
        func = getattr(node, "function", None)
        src = inspect.getsource(func) if func else node.name
        cell_params = {k: v for k, v in params.items() if k != "rep"}
        return {
            "run_id": self.run_id,
            "test_id": node.nodeid,
            "cell": f"{getattr(node, 'originalname', node.name)}[{json.dumps(cell_params, sort_keys=True, default=str)}]",
            "test_version": hashlib.sha256(
                (src + json.dumps(params, sort_keys=True, default=str)).encode()
            ).hexdigest()[:12],
            "revisions": self.revisions,
            "profile": self.profile.name,
            "seed": request.config.getoption("randomly_seed", None),
            "tools": self.tools,
            "host_facts": self.facts_hash,
            "host_labels": {
                n: dict(h.cfg.get("labels", {})) for n, h in self.hosts.items() if h.cfg.get("labels")
            },
            "repetition": params.get("rep", 0),
            "discarded": False,
            **extra,
        }

    def record(
        self, request: pytest.FixtureRequest, metric: str, value: float, unit: str, **extra: Any
    ) -> Sample:
        s = Sample(metric, float(value), unit, self.meta(request, **extra))
        self.sink.add(s)
        return s

    def finish(self) -> None:
        """Teardown (unless --keep), verify-clean, release the lock. Called from the fixture finalizer, whatever happened."""
        try:
            if self.hosts:
                self.sink.add(self.manifest())
            if not self.keep:
                # clients on all hosts first, then the rest, then the stack daemons (O18)
                replay_all(self.journals.values())
                if self.verify:
                    for name, h in self.hosts.items():
                        self.problems += [
                            f"{name}: {p}"
                            for p in snapshot.diff(
                                self.before[name], snapshot.take(h, ignore=h.cfg.get("snapshot_ignore"))
                            )
                        ]
                    self.sink.add(
                        Sample(
                            "verify_clean",
                            0.0 if self.problems else 1.0,
                            "bool",
                            {"run_id": self.run_id, "problems": self.problems},
                        )
                    )
        finally:
            if self.lock:
                self.lock.release()
