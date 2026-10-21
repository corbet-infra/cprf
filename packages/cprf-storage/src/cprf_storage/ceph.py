# SPDX-License-Identifier: LGPL-3.0-or-later
"""A throw-away Ceph cluster across the stack's hosts, bootstrapped by hand (the steps of Ceph's "manual deployment"): a monitor on
every host (msgr2 only), one manager, one BlueStore OSD per host on a sparse file in the run directory, an MDS per host for CephFS
(one active, the others standby), one RGW for S3. Every daemon is a transient unit of stacks.service (limits, exact PIDs); the
keyrings are made here and live only in the run directories (0600). Pools: size 3 / min_size 2 unless the spec says otherwise."""

from __future__ import annotations

import secrets
import uuid
from typing import Any

from cprf_storage.model import q
from cprf_storage.stacks import DEPLOYERS, Member, Stack, put_file, service, wait_port


def _c(m: Member) -> str:
    return f"-c {q(m.root + '/ceph.conf')}"


def _admin(m: Member, args: str) -> str:
    """A `ceph` command as client.admin against this run's cluster (never the host's default config)."""
    return f"{q(m.tool('ceph'))} --connect-timeout 10 {_c(m)} -k {q(m.root + '/admin.keyring')} {args}"


def _bin(m: Member, name: str) -> str:
    return q(m.tool("ceph").rsplit("/", 1)[0] + "/" + name)


def ceph(st: Stack, spec: dict[str, Any]) -> None:
    fsid = str(uuid.uuid4())
    size, min_size = int(spec.get("size", 3)), int(spec.get("min_size", 2))
    osd_gb = int(spec.get("osd_gb", 40))
    osd_mem = spec.get("osd_memory_target", "1G")
    ms = st.members
    # msgr2 on the wire: "crc" (integrity only) or "secure" (AES-GCM) for every connection, daemons and clients alike
    mode = spec.get("ms_mode", "crc")
    if mode not in ("crc", "secure"):
        raise ValueError(f"ceph: ms_mode {mode!r} is not crc or secure")
    mons = ",".join(f"[v2:{m.addr}:3300]" for m in ms)
    conf = (
        "[global]\n"
        f"fsid = {fsid}\n"
        f"mon_initial_members = {','.join(m.name for m in ms)}\n"
        f"mon_host = {mons}\n"
        "ms_bind_msgr1 = false\nms_bind_msgr2 = true\n"
        f"ms_cluster_mode = {mode}\nms_service_mode = {mode}\nms_client_mode = {mode}\n"
        f"ms_mon_cluster_mode = {mode}\nms_mon_service_mode = {mode}\nms_mon_client_mode = {mode}\n"
        "auth_cluster_required = cephx\nauth_service_required = cephx\nauth_client_required = cephx\n"
        f"osd_pool_default_size = {size}\nosd_pool_default_min_size = {min_size}\n"
        "osd_pool_default_pg_autoscale_mode = on\nmon_allow_pool_delete = true\nmon_allow_pool_size_one = true\n"
        "osd_crush_chooseleaf_type = 1\n"
        f"osd_memory_target = {osd_mem}\n"
        f"mds_cache_memory_limit = {spec.get('mds_cache', '1G')}\n"
        "log_to_stderr = true\nerr_to_stderr = true\nlog_file = /dev/null\nmon_cluster_log_file = /dev/null\n"
        "bluestore_block_create = true\n"
        f"bluestore_block_size = {osd_gb << 30}\n"
        # lifecycle (the cloud tier, tiering.py): one 'day' lasts this many seconds, and the window is the whole day
        + (
            f"rgw_lc_debug_interval = {int(spec['lc_debug_interval'])}\nrgw_lifecycle_work_time = 00:00-23:59\n"
            if spec.get("lc_debug_interval")
            else ""
        )
    )

    # every daemon's own paths inside the run directory (never /var/lib/ceph or /run/ceph of the host)
    def dirs(m: Member) -> str:
        return (
            # (the monitors keep their key in their data directory, where --mkfs put it; every other daemon reads <root>/<name>.keyring)
            f"\n[mon]\nmon_data = {m.root}/mon/$cluster-$id\nkeyring = $mon_data/keyring\n"
            f"[osd]\nosd_data = {m.root}/osd/$cluster-$id\nbluestore_block_path = {m.root}/osd/$cluster-$id.block\n"  # outside the data dir: mkfs links <data>/block to it
            f"[mds]\nmds_data = {m.root}/mds/$cluster-$id\n"
            f"[mgr]\nmgr_data = {m.root}/mgr/$cluster-$id\n"
            f"[global]\nrun_dir = {m.root}/run\nadmin_socket = {m.root}/run/$cluster-$name.asok\n"
            f"keyring = {m.root}/$name.keyring\n"
        )

    # keyrings: mon. (shared by the monitors), client.admin
    mon_key, admin_key = _key(ms[0]), _key(ms[0])
    for m in ms:
        m.journal.step(
            f"mkdir -p {q(m.root)}/run {q(m.root)}/mon {q(m.root)}/osd {q(m.root)}/mds {q(m.root)}/mgr"
        )
        put_file(m.host, f"{m.root}/ceph.conf", conf + dirs(m))
        put_file(
            m.host,
            f"{m.root}/mon.keyring",
            f'[mon.]\n\tkey = {mon_key}\n\tcaps mon = "allow *"\n'
            f'[client.admin]\n\tkey = {admin_key}\n\tcaps mon = "allow *"\n\tcaps osd = "allow *"\n'
            f'\tcaps mds = "allow *"\n\tcaps mgr = "allow *"\n',
        )
        put_file(
            m.host,
            f"{m.root}/admin.keyring",
            f'[client.admin]\n\tkey = {admin_key}\n\tcaps mon = "allow *"\n\tcaps osd = "allow *"\n'
            f'\tcaps mds = "allow *"\n\tcaps mgr = "allow *"\n',
        )
    # the monitor map, the same on every host
    for m in ms:
        adds = " ".join(f"--addv {q(x.name)} {q('[v2:' + x.addr + ':3300]')}" for x in ms)
        m.host.run(
            f"{_bin(m, 'monmaptool')} --create --fsid {fsid} {adds} {q(m.root + '/monmap')} >/dev/null"
        )
        m.host.run(
            f"{_bin(m, 'ceph-mon')} {_c(m)} --mkfs -i {q(m.name)} --monmap {q(m.root + '/monmap')} "
            f"--keyring {q(m.root + '/mon.keyring')} > {q(m.root + '/mkfs.log')} 2>&1 || {{ tail -5 {q(m.root + '/mkfs.log')} >&2; exit 1; }}"
        )
    for m in ms:
        service(
            st,
            m,
            f"mon-{m.name}",
            f"{_bin(m, 'ceph-mon')} -f {_c(m)} -i {q(m.name)} --public-addr {m.addr}",
            spec,
        )
    for m in ms:
        wait_port(m, 3300)
    a = ms[0]
    a.host.run(
        f"for i in $(seq 1 120); do {_admin(a, 'quorum_status')} >/dev/null 2>&1 && exit 0; sleep 0.5; done; exit 1"
    )
    # one manager
    a.host.run(
        f"{_admin(a, 'auth get-or-create mgr.' + a.name + ' mon ' + q('allow profile mgr') + ' osd ' + q('allow *') + ' mds ' + q('allow *'))} -o {q(a.root + '/mgr.' + a.name + '.keyring')}"
    )
    a.journal.step(f"mkdir -p {q(a.root)}/mgr/ceph-{a.name}")
    service(st, a, "mgr", f"{_bin(a, 'ceph-mgr')} -f {_c(a)} -i {q(a.name)}", spec)
    # one OSD per host, BlueStore on a sparse file
    for m in ms:
        ou = str(uuid.uuid4())
        osd_key = _key(a)
        oid = a.host.sh(f"{_admin(a, 'osd new ' + ou)}").strip()
        ring = f"[osd.{oid}]\n\tkey = {osd_key}\n"
        put_file(m.host, f"{m.root}/osd.{oid}.keyring", ring)
        if m is not a:
            put_file(a.host, f"{a.root}/osd.{oid}.keyring", ring)
        caps = f"osd {q('allow *')} mon {q('allow profile osd')} mgr {q('allow profile osd')}"
        a.host.run(
            f"{_admin(a, f'auth add osd.{oid} {caps}')} -i {q(a.root + '/osd.' + oid + '.keyring')} >/dev/null"
        )
        d = f"{m.root}/osd/ceph-{oid}"
        m.journal.step(f"mkdir -p {q(d)}")
        m.host.run(
            f"{_bin(m, 'ceph-osd')} {_c(m)} -i {oid} --mkfs --osd-uuid {ou} --keyring {q(m.root + '/osd.' + oid + '.keyring')} > {q(m.root + '/mkfs.log')} 2>&1 || {{ tail -5 {q(m.root + '/mkfs.log')} >&2; exit 1; }}"
        )
        service(
            st,
            m,
            f"osd-{m.name}",
            f"{_bin(m, 'ceph-osd')} -f {_c(m)} -i {oid} --keyring {q(m.root + '/osd.' + oid + '.keyring')}",
            spec,
        )
        st.info.setdefault("osds", {})[m.name] = int(oid)
    a.host.run(
        f"for i in $(seq 1 240); do [ $({_admin(a, 'osd stat -f json')} | sed -n 's/.*\"num_up_osds\":\\([0-9]*\\).*/\\1/p') -ge {len(ms)} ] && exit 0; sleep 0.5; done; exit 1"
    )
    # RBD pool, CephFS (an MDS per host), RGW with an S3 user
    a.host.run(
        f"{_admin(a, 'osd pool create rbd')} >/dev/null && {_admin(a, 'osd pool application enable rbd rbd')} >/dev/null"
    )
    a.host.run(
        f"{_admin(a, 'osd pool create cephfs_meta')} >/dev/null && {_admin(a, 'osd pool create cephfs_data')} >/dev/null && "
        f"{_admin(a, 'fs new cfs cephfs_meta cephfs_data')} >/dev/null"
    )
    for m in ms:
        a.host.run(
            f"{_admin(a, 'auth get-or-create mds.' + m.name + ' mon ' + q('allow profile mds') + ' osd ' + q('allow rw tag cephfs *=*') + ' mds ' + q('allow') + ' mgr ' + q('allow profile mds'))} -o {q(a.root + '/mds.' + m.name + '.keyring.tmp')}"
        )
        key = a.host.sh(
            f"sed -n 's/.*key = //p' {q(a.root + '/mds.' + m.name + '.keyring.tmp')}; rm -f {q(a.root + '/mds.' + m.name + '.keyring.tmp')}"
        )
        put_file(m.host, f"{m.root}/mds.{m.name}.keyring", f"[mds.{m.name}]\n\tkey = {key}\n")
        m.journal.step(f"mkdir -p {q(m.root)}/mds/ceph-{m.name}")
        service(st, m, f"mds-{m.name}", f"{_bin(m, 'ceph-mds')} -f {_c(m)} -i {q(m.name)}", spec)
    a.host.run(
        f"{_admin(a, 'auth get-or-create client.rgw.' + a.name + ' mon ' + q('allow rw') + ' osd ' + q('allow rwx') + ' mgr ' + q('allow rw'))} -o {q(a.root + '/client.rgw.' + a.name + '.keyring')}"
    )
    service(
        st,
        a,
        "rgw",
        f"{_bin(a, 'radosgw')} -f {_c(a)} -n client.rgw.{a.name} --rgw-frontends={q('beast endpoint=' + a.addr + ':7480')}",
        spec,
    )
    wait_port(a, 7480, 180)
    ak, sk = "cprf" + secrets.token_hex(8), secrets.token_urlsafe(30)
    prefix = st.name.upper().replace("-", "_")
    st.env[f"CPRF_{prefix}_ACCESS_KEY"], st.env[f"CPRF_{prefix}_SECRET_KEY"] = ak, sk
    put_file(
        a.host,
        f"{a.root}/rgw-user.sh",
        f"{_bin(a, 'radosgw-admin')} {_c(a)} -k {q(a.root + '/admin.keyring')} user create --uid=cprf --display-name=cprf "
        f"--access-key={ak} --secret-key={sk} >/dev/null\n",
    )
    a.host.run(f"sh {q(a.root + '/rgw-user.sh')} && rm -f {q(a.root + '/rgw-user.sh')}")
    a.host.run(
        f"for i in $(seq 1 240); do {_admin(a, 'fs status cfs')} 2>/dev/null | grep -q active && exit 0; sleep 0.5; done; exit 1"
    )
    st.endpoints |= {
        "s3": f"http://{a.addr}:7480",
        "conf": f"{a.root}/ceph.conf",
        "keyring": f"{a.root}/admin.keyring",
        "mons": ",".join(f"{m.addr}:3300" for m in ms),
    }
    st.env[f"CPRF_{prefix}_ADMIN_KEY"] = admin_key
    st.info |= {
        "size": size,
        "min_size": min_size,
        "osd_gb": osd_gb,
        "osd_memory_target": osd_mem,
        "ms_mode": mode,
        "fsid": fsid,
    }


def _key(m: Member) -> str:
    """A cephx secret made by Ceph itself (Ceph 20 makes type-2 keys with a 32-byte secret; never our own format)."""
    return m.host.sh(f"{_bin(m, 'ceph-authtool')} --gen-print-key")


DEPLOYERS["ceph"] = ceph
