# SPDX-License-Identifier: LGPL-3.0-or-later
"""The pytest plugin (entry point pytest11)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from cprf.journal import UNDO_TIMEOUT_S
from cprf.lock import DEFAULT_LOCK_DIR
from cprf.session import Cprf
from cprf.validity import PROFILES


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("cprf", "cprf benchmark runner")
    g.addoption(
        "--cprf-inventory",
        help="TOML file: [hosts.NAME] spec = 'ssh://root@host' (any testinfra backend spec)",
    )
    g.addoption("--cprf-results", help="JSON Lines file for the samples")
    g.addoption(
        "--cprf-profile",
        default="decide",
        choices=["quick", "decide", "fast"],
        help="quick: n=1, 5 s; decide: the validity rules",
    )
    g.addoption(
        "--cprf-lock", help="site lock name; taken at session start, released after teardown and verify"
    )
    g.addoption(
        "--cprf-lock-dir",
        default=DEFAULT_LOCK_DIR,
        help="directory of the site locks",
    )
    g.addoption("--cprf-owner", help="owner prefix written to the lock")
    g.addoption("--cprf-state-dir", default="/run/cprf", help="journal directory on the targets")
    g.addoption(
        "--cprf-undo-timeout",
        type=int,
        default=UNDO_TIMEOUT_S,
        help="seconds one teardown command may take on a target (then TERM, 5 s later KILL)",
    )
    g.addoption(
        "--cprf-bg-seconds", type=int, help="length of the pre-run background window (default: the profile's)"
    )
    g.addoption(
        "--cprf-keep",
        action="store_true",
        help="skip teardown on purpose (the journal stays; use 'cprf cleanup')",
    )
    g.addoption("--cprf-no-verify", action="store_true", help="skip the before/after verify-clean diff")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "cprf_cell: marks a benchmark cell")
    config.addinivalue_line(
        "markers",
        "cprf_last: runs after every other test of the session, whatever order pytest-randomly or another plugin chose "
        "(a measurement of what the load left behind: the footprint)",
    )


def last_to_end(items: list[pytest.Item]) -> None:
    """Move the tests marked cprf_last behind all others; both groups keep their relative order. In place."""
    last = [i for i in items if i.get_closest_marker("cprf_last") is not None]
    if last:
        rest = [i for i in items if i.get_closest_marker("cprf_last") is None]
        items[:] = rest + last


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Iterator[None]:
    """A wrapper: it runs after every plain implementation of the hook, so no later shuffle (pytest-randomly) can move a cprf_last test."""
    result = yield
    last_to_end(items)
    return result


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Every cell that asks for a 'rep' fixture gets the repetition slots of the profile; the cell skips itself once the repetitions converged.
    Done once here, so that cprf-network and cprf-storage can be loaded together."""
    explicit = {
        a.strip()
        for m in metafunc.definition.iter_markers("parametrize")
        for a in (m.args[0] if isinstance(m.args[0], str) else ",".join(m.args[0])).split(",")
    }
    if "rep" in metafunc.fixturenames and "rep" not in explicit:
        metafunc.parametrize("rep", range(PROFILES[metafunc.config.getoption("cprf_profile")].n_max))


@pytest.fixture(scope="session")
def cprf(pytestconfig: pytest.Config) -> Iterator[Cprf]:
    c = Cprf(pytestconfig)
    try:
        yield c
    finally:
        c.finish()
    if c.problems:
        pytest.fail("verify-clean found leftovers:\n" + "\n".join(c.problems), pytrace=False)
