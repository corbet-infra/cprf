# SPDX-License-Identifier: LGPL-3.0-or-later
import datetime as dt
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from cprf.cli import main
from cprf.runner import RunSpec, pytest_args, run, session_stem, stream

NOW = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)


def network(tmp_path: Path, **kw: object) -> RunSpec:
    base: dict[str, object] = {
        "kind": "network",
        "inventory": tmp_path / "inv.toml",
        "profile": "quick",
        "results": tmp_path / "out" / "r.jsonl",
        "lock": "site",
        "a": "n1",
        "b": "n2",
    }
    return RunSpec(**{**base, **kw})  # type: ignore[arg-type]


def recorder(got: list[RunSpec]) -> Callable[[RunSpec], int]:
    def record(spec: RunSpec) -> int:
        got.append(spec)
        return 0

    return record


def test_session_stem_drops_jsonl_and_adds_the_utc_stamp(tmp_path: Path) -> None:
    assert session_stem(tmp_path / "r.jsonl", NOW) == tmp_path / "r.20260102T030405Z"
    assert session_stem(tmp_path / "r", NOW) == tmp_path / "r.20260102T030405Z"


def test_network_args(tmp_path: Path) -> None:
    spec = network(tmp_path, owner="T1", nixpkgs="github:NixOS/nixpkgs/abc", extra=("--net-tests=lat",))
    junit = tmp_path / "j.xml"
    assert pytest_args(spec, junit) == [
        "--pyargs",
        "cprf_network.suites.throughput",
        "-p",
        "no:cacheprovider",
        "--cprf-inventory",
        str(tmp_path / "inv.toml"),
        "--cprf-profile",
        "quick",
        "--cprf-results",
        str(tmp_path / "out" / "r.jsonl"),
        "--cprf-lock",
        "site",
        "--cprf-owner",
        "T1",
        "--net-a",
        "n1",
        "--net-b",
        "n2",
        "--net-nixpkgs",
        "github:NixOS/nixpkgs/abc",
        "--net-tests=lat",
        "-rA",
        "--junitxml",
        str(junit),
    ]


def test_storage_args_use_the_storage_options(tmp_path: Path) -> None:
    spec = RunSpec(
        kind="storage",
        inventory=tmp_path / "inv.toml",
        profile="decide",
        results=tmp_path / "s.jsonl",
        lock="site",
        lock_dir="/locks",
        suite="objects",
        config=tmp_path / "sto.toml",
        nixpkgs="nixpkgs",
    )
    args = pytest_args(spec, tmp_path / "j.xml")
    assert args[:2] == ["--pyargs", "cprf_storage.suites.objects"]
    assert args[args.index("--cprf-lock-dir") : args.index("--cprf-lock-dir") + 2] == [
        "--cprf-lock-dir",
        "/locks",
    ]
    assert ["--sto-config", str(tmp_path / "sto.toml"), "--sto-nixpkgs", "nixpkgs"] == args[
        args.index("--sto-config") : args.index("--sto-config") + 4
    ]
    assert "--cprf-owner" not in args and "--net-a" not in args


def test_a_run_without_its_nodes_or_suite_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="nodes"):
        pytest_args(network(tmp_path, b=None), tmp_path / "j.xml")
    with pytest.raises(ValueError, match="suite"):
        pytest_args(RunSpec("storage", tmp_path, "quick", tmp_path / "r", "l"), tmp_path / "j.xml")


def test_run_names_log_and_junit_beside_the_results_and_makes_the_directory(tmp_path: Path) -> None:
    seen: list[tuple[Sequence[str], Path]] = []

    def fake(argv: Sequence[str], log: Path) -> int:
        seen.append((argv, log))
        return 7

    assert run(network(tmp_path), now=NOW, runner=fake) == 7
    ((argv, log),) = seen
    assert log == tmp_path / "out" / "r.20260102T030405Z.log"
    assert argv[:3] == [sys.executable, "-m", "pytest"]
    assert argv[-1] == str(tmp_path / "out" / "r.20260102T030405Z.junit.xml")
    assert (tmp_path / "out").is_dir()


def test_stream_copies_output_to_the_log_and_returns_the_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "x.log"
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    assert stream([sys.executable, "-c", code], log) == 3
    assert sorted(log.read_text().split()) == ["err", "out"]
    assert sorted(capsys.readouterr().out.split()) == ["err", "out"]


def test_cli_run_passes_everything_after_the_double_dash_to_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got: list[RunSpec] = []
    monkeypatch.setattr("cprf.cli.run", recorder(got))
    monkeypatch.setenv("CPRF_OWNER", "ENV")
    rc = main(
        [
            "run",
            "network",
            "n1",
            "n2",
            "--inventory",
            "i.toml",
            "--profile",
            "fast",
            "--lock",
            "l",
            "--results",
            "r.jsonl",
            "--",
            "--net-tests=rrul",
            "-x",
        ]
    )
    assert rc == 0
    (spec,) = got
    assert (spec.kind, spec.a, spec.b, spec.profile, spec.owner) == ("network", "n1", "n2", "fast", "ENV")
    assert spec.extra == ("--net-tests=rrul", "-x")


def test_cli_run_storage_takes_suite_and_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    got: list[RunSpec] = []
    monkeypatch.setattr("cprf.cli.run", recorder(got))
    main(
        [
            "run",
            "storage",
            "integrity",
            "--config",
            "s.toml",
            "--inventory",
            "i.toml",
            "--profile",
            "decide",
            "--lock",
            "l",
            "--results",
            "r.jsonl",
            "--owner",
            "O",
        ]
    )
    (spec,) = got
    assert (spec.kind, spec.suite, spec.config, spec.owner) == ("storage", "integrity", Path("s.toml"), "O")


def test_double_dash_is_refused_outside_run() -> None:
    with pytest.raises(SystemExit):
        main(["report", "r.jsonl", "--", "x"])


def test_cli_run_reaches_the_real_network_suite(tmp_path: Path) -> None:
    """End to end through pytest itself: collecting the suite proves the command line is accepted by the plugins."""
    inv = tmp_path / "inv.toml"
    inv.write_text('[hosts.n1]\nspec = "local://"\n[hosts.n2]\nspec = "local://"\n')
    out = tmp_path / "res" / "r.jsonl"
    rc = main(
        [
            "run",
            "network",
            "n1",
            "n2",
            "--inventory",
            str(inv),
            "--profile",
            "quick",
            "--lock",
            "t",
            "--results",
            str(out),
            "--",
            "--collect-only",
            "-q",
        ]
    )
    assert rc == 0
    assert len(list(out.parent.glob("r.*.log"))) == 1
    assert len(list(out.parent.glob("r.*.junit.xml"))) == 1
