# SPDX-License-Identifier: LGPL-3.0-or-later
"""Cold data home: each stack's own mechanism to move objects to the home S3 (a versitygw stack, usually `shaped` like the 5G line).
Own part: no tool sets these up for a test. One function per stack kind configures its tier against the home stack and returns how to
make it move now (Ceph: `radosgw-admin lc process`; SeaweedFS: `volume.tier.upload`), so the suite measures the transfer, not a
schedule. Credentials of both sides are this run's own (made by the stacks); they reach the hosts only in 0600 files."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from cprf_storage.model import q
from cprf_storage.stacks import Member, Stack, put_file


@dataclass
class Tier:
    move: Callable[
        [str], None
    ]  # bucket -> start (and, where the tool waits, finish) moving its cold objects home
    remote_prefix: str  # where the moved objects land at home, below the home bucket
    describe: str
    rule: str = ""  # a lifecycle transition to this storage class must be on the bucket first (empty: the mechanism needs none)


def _home(home: Stack) -> tuple[str, str, str]:
    p = home.name.upper().replace("-", "_")
    return home.endpoints["s3"], home.env[f"CPRF_{p}_ACCESS_KEY"], home.env[f"CPRF_{p}_SECRET_KEY"]


def _restart(st: Stack, role: str, port_check: Callable[[], None]) -> None:
    """Stop one daemon of the stack and start it again with its own start command (a config file it reads at start changed)."""
    m, unit = st.units[role]
    m.host.run(f"systemctl stop {q(unit)}; systemctl reset-failed {q(unit)} 2>/dev/null; {st.starts[role]}")
    port_check()


# --- Ceph RGW: a cloud-s3 storage class on the default placement; the lifecycle rule moves objects there -------------------


def ceph_tier(st: Stack, home: Stack, home_bucket: str) -> Tier:
    from cprf_storage.ceph import _bin  # the cluster's own tools
    from cprf_storage.stacks import wait_port

    a = st.members[0]
    ep, ak, sk = _home(home)
    rgwadm = f"{_bin(a, 'radosgw-admin')} -c {q(a.root + '/ceph.conf')} -k {q(a.root + '/admin.keyring')}"
    cfg = (
        f"endpoint={ep},access_key={ak},secret={sk},target_path={home_bucket},target_storage_class=STANDARD,"
        "host_style=path,retain_head_object=true,multipart_sync_threshold=33554432,multipart_min_part_size=33554432"
    )
    # the tier's credentials go through a 0600 script, not through the controller's command line
    put_file(
        a.host,
        f"{a.root}/tier.sh",
        f"{rgwadm} zonegroup placement add --rgw-zonegroup default --placement-id default-placement "
        f"--storage-class CLOUDTIER --tier-type cloud-s3 >/dev/null\n"
        f"{rgwadm} zonegroup placement modify --rgw-zonegroup default --placement-id default-placement "
        f"--storage-class CLOUDTIER --tier-config={cfg} >/dev/null\n",
    )
    a.host.run(f"sh {q(a.root + '/tier.sh')} && rm -f {q(a.root + '/tier.sh')}")
    _restart(st, "rgw", lambda: wait_port(a, 7480, 180))

    def move(bucket: str) -> None:
        a.host.run(
            f"{rgwadm} lc process --bucket {q(bucket)} >/dev/null 2>&1 || {rgwadm} lc process >/dev/null"
        )

    return Tier(
        move,
        "",
        "RGW cloud-s3 tier (retain_head_object), lifecycle Days=1 with rgw_lc_debug_interval, forced by lc process",
        rule="CLOUDTIER",
    )


# --- SeaweedFS: the S3 backend in master.toml; whole volumes of the bucket's collection go to it ----------------------------


def seaweedfs_tier(st: Stack, home: Stack, home_bucket: str) -> Tier:
    from cprf_storage.stacks import wait_port

    ep, ak, sk = _home(home)
    toml = (
        "[storage.backend]\n"
        "  [storage.backend.s3.default]\n"
        "  enabled = true\n"
        f'  aws_access_key_id = "{ak}"\n'
        f'  aws_secret_access_key = "{sk}"\n'
        '  region = "us-east-1"\n'
        f'  bucket = "{home_bucket}"\n'
        f'  endpoint = "{ep}"\n'
        "  force_path_style = true\n"
        '  storage_class = "STANDARD"\n'
    )
    for m in st.members:
        put_file(m.host, f"{m.root}/m/master.toml", toml)
    for m in st.members:  # one master at a time: the raft quorum stays
        _restart(st, f"master-{m.name}", partial(wait_port, m, 9333))
        _wait_leader(st, m)
    f: Member = st.members[0]
    weed = q(f.tool("weed"))

    def move(bucket: str) -> None:
        # every volume of the bucket's collection, as soon as it is quiet for a second; the shell waits for the uploads
        f.host.run(
            f"echo 'lock; volume.tier.upload -dest=s3.default -collection={bucket} -fullPercent=0.01 -quietFor=1s; unlock' | "
            f"{weed} shell -master={st.endpoints['masters'].split(',')[0]} 2>&1 | tail -5"
        )

    return Tier(
        move,
        "",
        "volume.tier.upload of the bucket's collection to the S3 backend (whole volume files)",
        rule="",
    )


def _wait_leader(st: Stack, m: Member, timeout_s: int = 60) -> None:
    weed = q(m.tool("weed"))
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        r = m.host.run(f"curl -fsS http://{m.addr}:9333/cluster/status", check=False)
        if r.rc == 0 and '"Leader"' in r.out and '""' not in r.out.split('"Leader"')[1][:4]:
            return
        time.sleep(0.5)
    raise RuntimeError(f"{m.name}: no SeaweedFS master leader after {timeout_s} s ({weed})")


TIERS: dict[str, Callable[[Stack, Stack, str], Tier]] = {"ceph": ceph_tier, "seaweedfs": seaweedfs_tier}
