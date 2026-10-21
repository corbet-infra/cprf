# SPDX-License-Identifier: LGPL-3.0-or-later
import json
from pathlib import Path

import pytest
from cprf.host import Host
from cprf.journal import Journal, cleanup_all, leftovers
from cprf.lock import LockHeld, SiteLock
from cprf.report import aggregate
from cprf.snapshot import diff
from cprf.validity import DECIDE, background_ok, converged, measure_valid, rel_spread

pytest_plugins = ["pytester"]


def test_lock_refuses_while_held(tmp_path: Path) -> None:
    a = SiteLock(tmp_path, "fra", "T1")
    a.take()
    with pytest.raises(LockHeld):
        SiteLock(tmp_path, "fra", "T2").take()
    SiteLock(tmp_path, "fra", "T2").release()  # not the owner: must not remove it
    assert (tmp_path / "fra" / "owner").exists()
    a.release()
    assert not (tmp_path / "fra").exists()


def test_journal_replays_in_reverse_and_survives_failing_undo(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r1", str(tmp_path))
    out = tmp_path / "order"
    j.step(f"echo do1 >> {out}", f"echo undo1 >> {out}")
    j.step("true", "false")  # a failing undo must not stop the rest
    j.step(f"echo do3 >> {out}", f"echo undo3 >> {out}")
    j.replay()
    assert out.read_text().split() == ["do1", "do3", "undo3", "undo1"]
    assert not leftovers(h, str(tmp_path))


def test_cleanup_all_replays_a_crashed_run(tmp_path: Path) -> None:
    h = Host("l", "local://")
    marker = tmp_path / "m"
    marker.write_text("x")
    Journal(h, "crashed", str(tmp_path)).undo(f"rm {marker}")  # controller dies here: no replay
    assert leftovers(h, str(tmp_path))
    assert cleanup_all(h, str(tmp_path)) == 1
    assert not marker.exists()


def test_validity_rules() -> None:
    assert rel_spread([10, 10.5]) == pytest.approx(0.0488, rel=0.01)
    assert not converged([10.0, 10.1], DECIDE)  # n_min is 3
    assert converged([10.0, 10.1, 10.2], DECIDE)
    assert not converged([10.0, 14.0, 10.1], DECIDE)
    assert converged([10.0, 14.0, 10.1, 12, 11], DECIDE)  # n_max
    assert not background_ok(0.7, 0, 1, DECIDE)[0]
    assert not background_ok(0.1, 0.05, 1.0, DECIDE)[0]
    assert background_ok(0.1, 0.01, 1.0, DECIDE)[0]
    calls = iter([(False, "busy", 0.0), (True, "", 5.0)])
    assert measure_valid(lambda: next(calls)) == (5.0, ["busy"])


def test_snapshot_diff() -> None:
    assert diff({"a": "1"}, {"a": "1"}) == []
    assert "a:" in diff({"a": "1"}, {"a": "2"})[0]


def test_plugin_end_to_end(pytester: pytest.Pytester, tmp_path: Path) -> None:
    pytester.makefile(".toml", inv='[hosts.t]\nspec = "local://"\n')
    pytester.makepyfile(f"""
        import pytest

        @pytest.mark.parametrize("rep", range(3))
        def test_cell(cprf, request, rep, tmp_path):
            j = cprf.journal("t")
            j.step("echo setup", "echo {tmp_path}/undone >> {tmp_path}/log")
            cprf.record(request, "m", 10.0 + rep, "x")
    """)
    res = tmp_path / "res.jsonl"
    r = pytester.runpytest(
        "-p",
        "no:randomly",
        "--cprf-inventory=inv.toml",
        f"--cprf-results={res}",
        "--cprf-lock=site",
        f"--cprf-lock-dir={tmp_path}/locks",
        "--cprf-owner=T",
        f"--cprf-state-dir={tmp_path}/state",
    )
    r.assert_outcomes(passed=3)
    rows = [json.loads(line) for line in res.read_text().splitlines()]
    assert [x["metric"] for x in rows].count("m") == 3
    m = rows[0]["metadata"]
    assert {"run_id", "test_id", "test_version", "revisions", "repetition", "discarded", "host_facts"} <= set(
        m
    )
    assert (tmp_path / "log").exists()  # teardown replayed
    (man,) = [x["metadata"] for x in rows if x["metric"] == "manifest"]
    assert man["hosts"]["t"]["kernel"] and man["revisions"]["cprf"].startswith("0.")
    assert man["run_id"] == m["run_id"] and m["revisions"] == man["revisions"]
    assert not (tmp_path / "locks" / "site").exists()  # lock released
    assert aggregate(res)[0]["n"] == 3


def test_nix_tool_is_pinned_by_a_gc_root_with_undo(tmp_path: Path) -> None:
    from cprf.tools import ToolSpec, resolve

    cmds: list[str] = []

    class Fake(Host):
        def __init__(self) -> None:
            self.name, self.spec, self.cfg = "f", "fake://", {}

        def run(self, cmd: str, check: bool = True):  # type: ignore[no-untyped-def]
            from cprf.host import Result

            cmds.append(cmd)
            return Result(
                0,
                "/nix/store/x-iperf3\n" if "nix build" in cmd else ("" if "command -v" in cmd else "ok\n"),
                "",
            )

    h = Fake()
    j = Journal(h, "r", "/run/cprf")
    r = resolve(h, ToolSpec("iperf3", nix="nixpkgs#iperf3", order=["nix"]), j)
    assert r.provider == "nix"
    build = next(c for c in cmds if "nix build" in c)
    assert "-o /run/cprf/r/gcroot-iperf3" in build and "--max-jobs 0" in build
    assert any("rm -f /run/cprf/r/gcroot-iperf3" in c for c in cmds)


def test_snapshot_ignore_and_normalisation() -> None:
    from cprf.snapshot import take

    class Fake(Host):
        def __init__(self) -> None:
            self.name, self.spec, self.cfg = "f", "fake://", {}

        def run(self, cmd: str, check: bool = True):  # type: ignore[no-untyped-def]
            from cprf.host import Result

            return Result(
                0,
                "default via 10.0.0.1 dev eth0 expires 100sec\n10.9.0.0/16 dev wt0 scope link\n"
                if "route show" in cmd
                else "",
                "",
            )

    snap = take(Fake(), ignore=[r"dev wt0"])
    assert "wt0" not in snap["route4"] and "expires" not in snap["route4"] and "eth0" in snap["route4"]
