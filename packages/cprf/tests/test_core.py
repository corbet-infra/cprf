# SPDX-License-Identifier: LGPL-3.0-or-later
import json
import time
from pathlib import Path

import pytest
from cprf.host import Host
from cprf.journal import CLIENT, DEFAULT, STACK, Journal, cleanup_all, cleanup_many, leftovers, replay_all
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


# --- O18: clients before daemons, on every host; every teardown command bounded -----------------------------------------


def _two_journals(tmp_path: Path) -> tuple[Journal, Journal, Path]:
    h = Host("l", "local://")
    out = tmp_path / "order"
    return Journal(h, "a", str(tmp_path / "sa")), Journal(h, "b", str(tmp_path / "sb")), out


def test_replay_all_runs_every_client_before_any_default_and_any_stack_undo(tmp_path: Path) -> None:
    a, b, out = _two_journals(tmp_path)

    def reg(j: Journal, tag: str, level: int) -> None:
        j.step("true", f"echo {tag} >> {out}", level=level)

    # host A carries the stack and a client; host B carries a client and something that needs the stack alive
    reg(a, "a-stack", STACK)
    reg(a, "a-default", DEFAULT)
    reg(a, "a-client", CLIENT)
    reg(b, "b-default", DEFAULT)
    reg(b, "b-client1", CLIENT)
    reg(b, "b-client2", CLIENT)
    replay_all([a, b])
    got = out.read_text().split()
    assert got.index("b-client1") > got.index("b-client2")  # reverse order within a level
    assert set(got[:3]) == {"a-client", "b-client1", "b-client2"}
    assert set(got[3:5]) == {"a-default", "b-default"}
    assert got[5] == "a-stack"
    assert not (tmp_path / "sa" / "a").exists() and not (tmp_path / "sb" / "b").exists()


def test_a_single_host_journal_replays_client_then_default_then_stack(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path))
    out = tmp_path / "o"
    j.undo(f"echo default-old >> {out}", level=DEFAULT)
    with j.at_level(STACK):
        j.step("true", f"echo stack >> {out}")
    assert j.level == DEFAULT  # the context manager restored it
    j.undo(f"echo client >> {out}", level=CLIENT)
    j.step("true", f"echo default >> {out}")
    j.replay()
    assert out.read_text().split() == ["client", "default", "default-old", "stack"]


def test_an_old_journal_without_level_markers_replays_as_default(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path))
    out = tmp_path / "o"
    Path(j.file).write_text(f"echo one >> {out}\necho two >> {out}\n")
    j.replay()
    assert out.read_text().split() == ["two", "one"]


def test_marked_undo_lines_still_run_on_their_own(tmp_path: Path) -> None:
    """The marker is a no-op shell prefix: an older replayer, or a human, can run the line unchanged."""
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path))
    out = tmp_path / "o"
    j.undo(f"echo ran >> {out}", level=CLIENT)
    line = Path(j.file).read_text().strip()
    assert line.startswith(": cprf-level=0; ")
    assert h.run(line).rc == 0 and out.read_text().split() == ["ran"]


def test_a_hanging_undo_is_killed_and_the_rest_still_runs(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path), timeout_s=1)
    out = tmp_path / "o"
    j.undo(f"echo last >> {out}")
    j.undo("sleep 60")
    j.undo(f"echo first >> {out}")
    t0 = time.monotonic()
    j.replay()
    assert time.monotonic() - t0 < 20
    assert out.read_text().split() == ["first", "last"]


def test_an_undo_that_reads_stdin_does_not_eat_the_journal(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path))
    out = tmp_path / "o"
    j.undo(f"echo second >> {out}")
    j.undo("cat > /dev/null")
    j.undo(f"echo first >> {out}")
    j.replay()
    assert out.read_text().split() == ["first", "second"]


def test_rollback_bounds_and_isolates_its_undos(tmp_path: Path) -> None:
    h = Host("l", "local://")
    j = Journal(h, "r", str(tmp_path), timeout_s=1)
    out = tmp_path / "o"
    j.undo(f"echo kept >> {out}")
    m = j.mark()
    j.undo(f"echo b >> {out}")
    j.undo("sleep 60")
    j.rollback(m)
    assert out.read_text().split() == ["b"] and j.mark() == m


def test_cleanup_many_tears_clients_down_on_all_hosts_first(tmp_path: Path) -> None:
    out = tmp_path / "o"
    ha, hb = Host("a", "local://"), Host("b", "local://")
    ja = Journal(ha, "crash1", str(tmp_path / "sa"))
    jb = Journal(hb, "crash2", str(tmp_path / "sb"))
    ja.undo(f"echo a-stack >> {out}", level=STACK)
    jb.undo(f"echo b-client >> {out}", level=CLIENT)
    ja.undo(f"echo a-client >> {out}", level=CLIENT)
    assert cleanup_many([(ha, str(tmp_path / "sa")), (hb, str(tmp_path / "sb"))]) == 2
    got = out.read_text().split()
    assert got[-1] == "a-stack" and set(got[:2]) == {"a-client", "b-client"}


def test_the_undo_timeout_is_an_option_and_reaches_the_journal(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    pytester.makefile(".toml", inv='[hosts.t]\nspec = "local://"\n')
    pytester.makepyfile("""
        def test_x(cprf):
            assert cprf.journal("t").timeout_s == 77
    """)
    r = pytester.runpytest(
        "-p",
        "no:randomly",
        "--cprf-inventory=inv.toml",
        "--cprf-undo-timeout=77",
        f"--cprf-state-dir={tmp_path}/s",
    )
    r.assert_outcomes(passed=1)


# --- ssh keepalive ------------------------------------------------------------------------------------------------------


def _ssh_line(h: Host) -> str:
    cmd, args = h._h.backend._build_ssh_command("true")
    return h._h.backend.get_command(" ".join(cmd), *args)  # type: ignore[no-any-return]


def test_ssh_has_keepalive_by_default() -> None:
    line = _ssh_line(Host("x", "ssh://root@192.0.2.1"))
    assert "-o ServerAliveInterval=15" in line and "-o ServerAliveCountMax=4" in line


def test_ssh_keepalive_stays_when_the_inventory_brings_its_own_extra_args() -> None:
    h = Host("x", "ssh://root@192.0.2.1", ssh_extra_args="-o StrictHostKeyChecking=no -J jump")
    line = _ssh_line(h)
    assert "-o StrictHostKeyChecking=no -J jump" in line
    assert line.count("ServerAliveInterval") == 1 and "ServerAliveInterval=15" in line
    assert "ServerAliveCountMax=4" in line


def test_an_explicit_server_alive_setting_of_the_inventory_wins_and_is_not_duplicated() -> None:
    line = _ssh_line(Host("x", "ssh://root@192.0.2.1", ssh_extra_args="-o ServerAliveInterval=5"))
    assert line.count("ServerAliveInterval") == 1 and "ServerAliveInterval=5" in line
    assert "ServerAliveCountMax=4" in line


def test_run_stdin_uses_the_same_ssh_options(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess as sp

    seen: list[str] = []

    def fake_run(line: str, **kw: object) -> sp.CompletedProcess[bytes]:
        seen.append(line)
        assert kw.get("input") == b"secret"
        return sp.CompletedProcess(line, 0, b"", b"")

    monkeypatch.setattr("cprf.host.subprocess.run", fake_run)
    Host("x", "ssh://root@192.0.2.1", ssh_extra_args="-o X=1").run_stdin("cat > /dev/null", "secret")
    assert "ServerAliveInterval=15" in seen[0] and "ServerAliveCountMax=4" in seen[0] and "-o X=1" in seen[0]


def test_local_hosts_get_no_ssh_options() -> None:
    assert Host("l", "local://").spec == "local://"  # must not raise on an unknown ssh_extra_args keyword


# --- O19: cprf_last ------------------------------------------------------------------------------------------------------


def test_cprf_last_stays_last_under_pytest_randomly(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("""
        import pytest

        @pytest.mark.cprf_last
        def test_zz_last():
            pass

        def test_a(): pass
        def test_b(): pass
        def test_c(): pass
        def test_d(): pass
        def test_e(): pass
    """)
    orders = set()
    for seed in range(1, 12):
        r = pytester.runpytest("--collect-only", "-q", f"--randomly-seed={seed}")
        names = [x for x in r.outlines if "::" in x]
        assert len(names) == 6 and names[-1].endswith("test_zz_last"), (seed, names)
        orders.add(tuple(names))
    assert len(orders) > 1  # the shuffle really moves the others, so the check above proves something


def test_cprf_last_keeps_the_relative_order_of_both_groups() -> None:
    class It:
        def __init__(self, name: str, last: bool) -> None:
            self.name, self.last = name, last

        def get_closest_marker(self, m: str) -> object | None:
            return object() if self.last and m == "cprf_last" else None

    from cprf.plugin import last_to_end

    items = [It("l1", True), It("a", False), It("l2", True), It("b", False)]
    last_to_end(items)  # type: ignore[arg-type]
    assert [i.name for i in items] == ["a", "b", "l1", "l2"]
