# SPDX-License-Identifier: LGPL-3.0-or-later
"""Cold data home, per stack (tiering.py): objects go to the home S3 over its (shaped) link; measured: how long the move takes, what a
read of a moved object returns, whether deleting it removes the copy at home, and what happens while home is unreachable.
A target takes part with `tier_home = "<s3 target on the home stack>"`."""

from __future__ import annotations

import time

import pytest
from cprf.session import Cprf

from cprf_storage.model import Target, q
from cprf_storage.stacks import Stack, home_link
from cprf_storage.tiering import TIERS


def _count(t: Target, prefix: str = "") -> tuple[int, int]:
    """(objects, bytes) in the target's bucket below prefix."""
    s3 = t.object_store
    assert s3 is not None
    out = t.host.run(f"{s3.env}{q(s3.mc)} ls --recursive --json cprf/{s3.bucket}/{prefix}", check=False).out
    n = b = 0
    for line in out.splitlines():
        if '"size":' in line:
            n += 1
            b += int(line.split('"size":')[1].split(",")[0].strip())
    return n, b


def _wait_home(home: Target, want_bytes: int, timeout_s: float) -> float | None:
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if _count(home)[1] >= want_bytes:
            return time.time() - t0
        time.sleep(1)
    return None


def test_cold_data_home(
    cprf: Cprf,
    request: pytest.FixtureRequest,
    storage: dict[str, Target | str],
    storage_stacks: dict[str, Stack | str],
    target_label: str,
) -> None:
    cfg = request.config.getoption("sto_config")
    t = storage[target_label]
    if isinstance(t, str):
        pytest.skip(f"{target_label} unavailable: {t}")
    import tomllib
    from pathlib import Path

    spec = tomllib.loads(Path(cfg).read_text())["targets"][target_label]
    home_label = spec.get("tier_home")
    st = storage_stacks.get(t.info.get("stack", ""))
    if not home_label or not isinstance(st, Stack) or st.kind not in TIERS or t.object_store is None:
        pytest.skip("no tier_home, or the stack has no tier mechanism here")
    home = storage[home_label]
    home_st = storage_stacks.get(spec.get("tier_home_stack", "home"))
    assert isinstance(home, Target) and isinstance(home_st, Stack), (home, home_st)
    s3, h = t.object_store, t.host
    n, size = int(spec.get("tier_objects", 20)), int(spec.get("tier_object_mib", 4))
    work = f"{t.journal.dir}/tier-{target_label}"
    t.journal.step(
        f"mkdir -p {q(work)}/obj && for i in $(seq 1 {n}); do head -c {size}M /dev/urandom > {q(work)}/obj/o$i; done"
    )
    sums = h.sh(f"cd {q(work)}/obj && sha256sum o1 o2")
    tier = TIERS[st.kind](st, home_st, home.object_store.bucket)  # type: ignore[union-attr]
    meta = {
        **t.meta(),
        "tier": tier.describe,
        "home_link": home_st.info.get("shaped", "unshaped"),
        "objects": n,
        "object_mib": size,
    }

    def rec(metric: str, value: float, unit: str, **extra: object) -> None:
        cprf.record(request, metric, value, unit, **meta, **extra)

    if tier.rule:
        h.run(
            f"{s3.env}{q(s3.mc)} ilm rule add --transition-days 1 --transition-tier {tier.rule} cprf/{s3.bucket} >/dev/null"
        )
    t0 = time.time()
    h.run(f"{s3.env}{q(s3.mc)} cp --quiet --recursive {q(work)}/obj/ cprf/{s3.bucket}/ >/dev/null")
    rec("tier_put_seconds", time.time() - t0, "s")
    time.sleep(
        11 if tier.rule else 2
    )  # a lifecycle 'day' (rgw_lc_debug_interval 10 s) must pass; volumes must be quiet 1 s
    total = n * size << 20
    t0 = time.time()
    tier.move(s3.bucket)
    took = _wait_home(home, int(total * 0.95), 900)
    rec("tier_move_seconds", took if took is not None else -1.0, "s", moved=took is not None)
    if took:
        rec("tier_move_mbit", total * 8 / 1e6 / took, "Mbit/s")
    hn, hb = _count(home)
    rec("tier_home_bytes_ratio", hb / total, "x", home_objects=hn)

    # a read of a moved object
    t0 = time.time()
    r = h.run(f"{s3.env}{q(s3.mc)} cat cprf/{s3.bucket}/o1 | sha256sum | cut -d' ' -f1", check=False)
    ok = r.rc == 0 and r.out.strip() == sums.splitlines()[0].split()[0]
    err = h.run(f"{s3.env}{q(s3.mc)} stat cprf/{s3.bucket}/o1 2>&1 | tail -3", check=False).out.strip()[-200:]
    rec("tier_cold_read_ok", 1.0 if ok else 0.0, "bool", cold_read_seconds=time.time() - t0, stat=err)

    # delete a moved object: is the copy at home removed?
    h.run(f"{s3.env}{q(s3.mc)} rm cprf/{s3.bucket}/o2 >/dev/null", check=False)
    time.sleep(15)
    hn2, hb2 = _count(home)
    rec("tier_home_bytes_after_delete", hb2 / total, "x", home_objects_after=hn2, removed=hb2 < hb)

    # home unreachable: hot writes and reads go on? a move fails how? after the link is back, how long until it caught up?
    home_link(home_st, up=False)
    try:
        t0 = time.time()
        r = h.run(
            f"for i in 1 2 3; do head -c 1M /dev/urandom | {s3.env}timeout 60 {q(s3.mc)} pipe cprf/{s3.bucket}/hot$i >/dev/null || exit 1; done",
            check=False,
        )
        rec("tier_outage_hot_put_ok", 1.0 if r.rc == 0 else 0.0, "bool", seconds=time.time() - t0)
        r = h.run(f"{s3.env}timeout 30 {q(s3.mc)} cat cprf/{s3.bucket}/hot1 | wc -c", check=False)
        rec("tier_outage_hot_read_ok", 1.0 if r.out.strip() == str(1 << 20) else 0.0, "bool")
        r = h.run(f"{s3.env}timeout 30 {q(s3.mc)} cat cprf/{s3.bucket}/o3 | wc -c", check=False)
        rec("tier_outage_cold_read_ok", 1.0 if r.out.strip() == str(size << 20) else 0.0, "bool")
        h.run(
            f"cd {q(work)} && mkdir -p late && for i in 1 2 3 4 5; do head -c {size}M /dev/urandom > late/l$i; done && "
            f"{s3.env}{q(s3.mc)} cp --quiet --recursive late/ cprf/{s3.bucket}/ >/dev/null"
        )
        time.sleep(11 if tier.rule else 2)
        t1 = time.time()
        try:
            tier.move(s3.bucket)
            rec("tier_outage_move_returned", time.time() - t1, "s")
        except RuntimeError as e:
            rec("tier_outage_move_returned", time.time() - t1, "s", error=str(e)[-200:])
    finally:
        home_link(home_st, up=True)
    before = _count(home)[1]
    t0 = time.time()
    tier.move(s3.bucket)
    caught = _wait_home(home, before + int(5 * (size << 20) * 0.95), 900)
    rec("tier_catchup_seconds", caught if caught is not None else -1.0, "s", caught_up=caught is not None)
