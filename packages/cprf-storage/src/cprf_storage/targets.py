# SPDX-License-Identifier: LGPL-3.0-or-later
"""Target builders. Own part: no framework brings these up AND takes them down again from a crash. Each step journals its undo first.
Rules: never reuse or clobber an existing object (names carry the run id); never touch a device that holds data unless
the config names it as scratch; mounts live outside the journal directory."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlparse

from cprf.host import Host
from cprf.journal import CLIENT

from cprf_storage.model import S3, Ctx, Refused, Target, bytes_of, put_secret, q

Builder = Callable[[Ctx, str, dict[str, Any]], Target]


def mount_info(host: Host, path: str) -> dict[str, str]:
    r = host.run(f"findmnt -n -T {q(path)} -o TARGET,FSTYPE,SOURCE,OPTIONS -P", check=False)
    info = dict(re.findall(r'(\w+)="([^"]*)"', r.out))
    return {k.lower(): v for k, v in info.items()}


# --- local directory -------------------------------------------------------------------------------------------------


def build_dir(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """A fresh subdirectory on an existing mount. The root filesystem is refused unless the config allows it."""
    path = spec["path"]
    if not ctx.host.exists(path):
        raise Refused(f"{path} does not exist on {ctx.host.name}")
    info = mount_info(ctx.host, path)
    if info.get("target") == "/" and not spec.get("allow_rootfs"):
        raise Refused(f"{path} is on the root filesystem (set allow_rootfs = true to accept)")
    work = f"{path.rstrip('/')}/cprf-{ctx.run_id}"
    ctx.journal.step(f"mkdir {q(work)}", f"rm -rf --one-file-system {q(work)}")
    return Target(name, "dir", ctx.host, ctx.journal, path=work, info=info)


# --- block device ----------------------------------------------------------------------------------------------------


def _check_device(host: Host, dev: str, scratch: bool) -> None:
    if not re.fullmatch(r"/dev/[A-Za-z0-9/_.-]+", dev) or not host.exists(dev):
        raise Refused(f"{dev} is not a device node on {host.name}")
    mounted = host.run(f"lsblk -n -o MOUNTPOINTS {q(dev)}", check=False).out.split()
    swap = host.run(f"swapon --noheadings --show=NAME | grep -x {q(dev)}", check=False).rc == 0
    if mounted or swap:
        raise Refused(f"{dev} is mounted or used as swap: never touched")
    sigs = host.run(f"wipefs --noheadings --output TYPE {q(dev)}", check=False).out.split()
    parts = host.run(f"lsblk -n -o NAME {q(dev)}", check=False).out.split()
    if (sigs or len(parts) > 1) and not scratch:
        raise Refused(
            f"{dev} holds data (signatures {sigs}, {len(parts) - 1} partitions); only scratch = true allows it"
        )


def _mkfs_mount(ctx: Ctx, name: str, dev: str, fs: str) -> str:
    if fs not in ("xfs", "ext4", "btrfs", "f2fs"):
        raise Refused(f"unsupported filesystem {fs}")
    ctx.host.run(f"{q(ctx.tool('mkfs.' + fs))} {'-f ' if fs in ('xfs', 'btrfs') else ''}{q(dev)} >/dev/null")
    mp = ctx.mountpoint(name)
    ctx.journal.step(
        f"mount {q(dev)} {q(mp)}", f"timeout -k 2 30 umount {q(mp)} || umount -l {q(mp)}", level=CLIENT
    )
    return mp


def build_block(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """A loop file (created here, removed at teardown) or an existing device that is empty or named scratch."""
    h, j = ctx.host, ctx.journal
    fs = spec.get("mkfs", "")
    if "device" not in spec:
        f = spec.get("loop_file", f"/var/tmp/cprf-{ctx.run_id}-{name}.img")
        if h.exists(f):
            raise Refused(f"{f} exists: a loop file is never reused")
        j.step(f"truncate -s {bytes_of(spec['size'])} {q(f)}", f"rm -f {q(f)}")
        j.undo(f'for d in $(losetup -j {q(f)} -O NAME -n); do losetup -d "$d"; done')
        dev = h.sh(f"losetup --find --show {q(f)}")
        scratch_ok = True
    else:
        dev = spec["device"]
        _check_device(h, dev, bool(spec.get("scratch")))
        scratch_ok = (
            bool(spec.get("scratch"))
            or not h.run(f"wipefs --noheadings --output TYPE {q(dev)}", check=False).out.strip()
        )
    info: dict[str, Any] = {
        "device": dev,
        "size_bytes": h.sh(f"blockdev --getsize64 {q(dev)}"),
        "loop": "device" not in spec,
    }
    if fs:
        if not scratch_ok:
            raise Refused(f"mkfs on {dev} needs scratch = true")
        mp = _mkfs_mount(ctx, name, dev, fs)
        info |= {"fstype": fs, "mount": mp}
        return Target(name, "block", h, j, path=mp, device=dev, info=info)
    return Target(name, "block", h, j, device=dev, info=info)


# --- S3 ---------------------------------------------------------------------------------------------------------------


def build_s3(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """Any S3-compatible endpoint. Credentials come from the controller environment; one bucket is created per run and removed again."""
    ak = ctx.secret(spec.get("access_key_env", "CPRF_S3_ACCESS_KEY"))
    sk = ctx.secret(spec.get("secret_key_env", "CPRF_S3_SECRET_KEY"))
    endpoint = spec["endpoint"]
    u = urlparse(endpoint)
    region = spec.get("region", "us-east-1")
    bucket = f"{spec.get('bucket_prefix', 'cprf')}-{ctx.run_id}".lower()
    mc = ctx.tool("mc")
    banner = ctx.host.run(f"{q(mc)} --version", check=False).out
    if not banner.startswith("mc version"):
        raise Refused(
            f"{mc} is not the MinIO client (got '{banner.strip()[:40]}'; Midnight Commander also installs 'mc')"
        )
    envf = f"{ctx.journal.dir}/s3-{name}.env"
    ctx.journal.undo(f"rm -f {q(envf)}")
    put_secret(
        ctx.host,
        envf,
        [
            f"AWS_ACCESS_KEY_ID={q(ak)}",
            f"AWS_SECRET_ACCESS_KEY={q(sk)}",
            f"AWS_DEFAULT_REGION={q(region)}",
            f"WARP_ACCESS_KEY={q(ak)}",
            f"WARP_SECRET_KEY={q(sk)}",
            f"ACCESS_KEY={q(ak)}",
            f"SECRET_KEY={q(sk)}",
            f"MC_HOST_cprf={q(f'{u.scheme}://{quote(ak, safe="")}:{quote(sk, safe="")}@{u.netloc}')}",
        ],
    )
    s3 = S3(endpoint, bucket, region, envf, u.netloc, u.scheme == "https", mc)
    if ctx.host.run(f"{s3.env}{q(mc)} stat cprf/{bucket}", check=False).rc == 0:
        raise Refused(f"bucket {bucket} already exists: never reused")
    ctx.journal.undo(f"{s3.env}{q(mc)} rb --force cprf/{bucket}")
    ctx.host.run(f"{s3.env}{q(mc)} mb --region {q(region)} cprf/{bucket} >/dev/null")
    return Target(
        name,
        "s3",
        ctx.host,
        ctx.journal,
        object_store=s3,
        info={"endpoint": endpoint, "region": region, "bucket": bucket},
    )


def _s3_of(ctx: Ctx, spec: dict[str, Any]) -> S3:
    ref = spec.get("s3")
    t = ctx.built.get(ref or "")
    if t is None or t.object_store is None:
        raise Refused(f"needs the s3 target '{ref}' to be built first (set s3 = \"<target name>\")")
    return t.object_store


# --- JuiceFS / GeeseFS ------------------------------------------------------------------------------------------------


def _umount(mp: str) -> str:
    """Unmount a FUSE mount without ever waiting for it. Every command is bounded; when the polite unmount fails or hangs the FUSE
    connection is aborted (/sys/fs/fuse/connections/<n>/abort, n = the minor of the mount's device), which fails every pending request
    with an error instead of leaving the caller in uninterruptible sleep, and the mount is then detached lazily (O18)."""
    m = q(mp)
    return (
        f"n=$(findmnt -n -o MAJ:MIN,FSTYPE -M {m} 2>/dev/null | sed -n 's/^0:\\([0-9][0-9]*\\) fuse.*/\\1/p' | head -1); "
        f"timeout -k 2 20 fusermount3 -u {m} 2>/dev/null || timeout -k 2 20 fusermount -u {m} 2>/dev/null || "
        f'{{ [ -z "$n" ] || echo 1 > /sys/fs/fuse/connections/$n/abort; '
        f"timeout -k 2 20 fusermount3 -uz {m} 2>/dev/null || timeout -k 2 20 fusermount -uz {m} 2>/dev/null || "
        f"timeout -k 2 20 umount -l {m}; }}"
    )


def build_juicefs(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """Client side only: a fresh volume (the metadata URL must be unformatted; '{run_id}' is expanded) on the S3 bucket of an s3 target."""
    h, j = ctx.host, ctx.journal
    s3 = _s3_of(ctx, spec)
    jfs = ctx.tool("juicefs")
    meta = spec.get("meta_url", "").format(run_id=ctx.run_id)
    if "meta_url_env" in spec:
        meta = ctx.secret(spec["meta_url_env"]).format(run_id=ctx.run_id)
    mp = ctx.mountpoint(name)
    envf = f"{j.dir}/jfs-{name}.env"
    j.undo(f"rm -f {q(envf)}")
    put_secret(h, envf, [f"META_URL={q(meta)}"])
    if h.run(f'. {q(envf)} && {q(jfs)} status "$META_URL"', check=False).rc == 0:
        raise Refused("the metadata URL already holds a formatted volume: never reused")
    if meta.startswith("sqlite3://"):
        db = meta.removeprefix("sqlite3://")
        j.undo(f"rm -f {q(db)} {q(db + '-shm')} {q(db + '-wal')}")
    uuid_of = (
        f'{q(jfs)} status "$META_URL" 2>/dev/null | sed -n \'s/.*"UUID": *"\\([^"]*\\)".*/\\1/p\' | head -1'
    )
    j.undo(f'. {q(envf)} && {s3.env}u=$({uuid_of}) && [ -n "$u" ] && {q(jfs)} destroy --yes "$META_URL" "$u"')
    vol = f"cprf-{ctx.run_id}".lower()
    h.run(
        f". {q(envf)} && {s3.env}{q(jfs)} format --storage s3 --bucket {q(s3.url)} --trash-days 0 "
        f'{" ".join(spec.get("format_opts", []))} "$META_URL" {q(vol)} >/dev/null 2>&1'
    )
    cache = f"{ctx.mount_root}/{ctx.run_id}/{name}-cache"
    j.step(f"mkdir -p {q(cache)}", f"rm -rf --one-file-system {q(cache)}")
    j.undo(_umount(mp), level=CLIENT)
    opts = " ".join(spec.get("mount_opts", []))
    h.run(
        f'. {q(envf)} && {s3.env}{q(jfs)} mount -d --no-usage-report --cache-dir {q(cache)} {opts} "$META_URL" {q(mp)} >/dev/null 2>&1'
    )
    return Target(name, "juicefs", h, j, path=mp, info={**mount_info(h, mp), "volume": vol, "s3": s3.url})


def build_geesefs(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    h, j = ctx.host, ctx.journal
    s3 = _s3_of(ctx, spec)
    gfs = ctx.tool("geesefs")
    mp = ctx.mountpoint(name)
    j.undo(_umount(mp), level=CLIENT)
    opts = " ".join(spec.get("mount_opts", []))
    h.run(
        f"{s3.env}{q(gfs)} --endpoint {q(s3.endpoint)} --region {q(s3.region)} {opts} {q(s3.bucket)} {q(mp)} >/dev/null 2>&1"
    )
    return Target(name, "geesefs", h, j, path=mp, info={**mount_info(h, mp), "s3": s3.url})


# --- Ceph -------------------------------------------------------------------------------------------------------------


def _ceph_conn(spec: dict[str, Any]) -> str:
    parts = []
    if "conf" in spec:
        parts.append(f"--conf {q(spec['conf'])}")
    if "keyring" in spec:
        parts.append(f"--keyring {q(spec['keyring'])}")
    parts.append(f"--id {q(spec.get('id', 'admin'))}")
    return " ".join(parts)


def _kernel_module(ctx: Ctx, name: str) -> None:
    """Load a kernel module now (instead of letting a tool autoload it), so the run unloads it again if it loaded it."""
    if not ctx.host.exists(f"/sys/module/{name}"):
        ctx.journal.step(f"modprobe {name}", f"modprobe -r {name} 2>/dev/null; true")


def build_rbd(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """A fresh RBD image in an existing pool, mapped by the kernel client; raw, or with a filesystem mounted."""
    h, j = ctx.host, ctx.journal
    _kernel_module(ctx, "rbd")
    rbd = ctx.tool("rbd")
    conn = _ceph_conn(spec)
    img = f"{spec['pool']}/cprf-{ctx.run_id}"
    if h.run(f"{q(rbd)} {conn} info {q(img)}", check=False).rc == 0:
        raise Refused(f"image {img} already exists")
    j.undo(f"{q(rbd)} {conn} rm {q(img)}")
    h.run(f"{q(rbd)} {conn} create --size {bytes_of(spec['size']) >> 20} {q(img)}")  # MiB
    j.undo(
        f"timeout -k 5 60 {q(rbd)} {conn} device unmap {q(img)} || timeout -k 5 60 {q(rbd)} {conn} device unmap -o force {q(img)}",
        level=CLIENT,
    )
    mopts = f" -o {q(spec['map_opts'])}" if spec.get("map_opts") else ""
    dev = h.sh(f"{q(rbd)} {conn} device map{mopts} {q(img)}")
    info: dict[str, Any] = {"image": img, "device": dev, "cluster_conf": spec.get("conf", "")}
    if spec.get("mkfs"):
        mp = _mkfs_mount(ctx, name, dev, spec["mkfs"])
        return Target(name, "rbd", h, j, path=mp, device=dev, info=info | {"fstype": spec["mkfs"]})
    return Target(name, "rbd", h, j, device=dev, info=info)


def build_cephfs(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """Kernel CephFS client mount of an existing file system; the work directory is fresh."""
    h, j = ctx.host, ctx.journal
    _kernel_module(ctx, "ceph")
    key = ctx.secret(spec["secret_env"])
    mp = ctx.mountpoint(name)
    secf = f"{j.dir}/cephfs-{name}.secret"
    j.undo(f"rm -f {q(secf)}")
    r = h.run(f"umask 077 && printf '%s' {q(key)} > {q(secf)}", check=False)
    if r.rc != 0:
        raise RuntimeError(f"{h.name}: could not write the CephFS secret file")
    opts = (
        f"name={spec.get('id', 'admin')},secretfile={secf}"
        + (f",mds_namespace={spec['fs']}" if "fs" in spec else "")
        + (f",{spec['opts']}" if spec.get("opts") else "")
    )
    j.undo(f"timeout -k 2 30 umount {q(mp)} || timeout -k 2 30 umount -l {q(mp)}", level=CLIENT)
    # through ceph's mount helper: it reads secretfile and hands the key to the kernel (no key on any command line); a plain
    # `mount -t ceph` without the helper cannot take secretfile (NixOS has no mount.ceph on the PATH)
    h.run(
        f"{q(ctx.tool('mount.ceph'))} {q(','.join(spec['mons']) + ':' + spec.get('subdir', '/'))} {q(mp)} -o {q(opts)}"
    )
    work = f"{mp}/cprf-{ctx.run_id}"
    j.step(
        f"mkdir {q(work)}", f"timeout -k 5 60 rm -rf --one-file-system {q(work)}", level=CLIENT
    )  # needs the mount: before it goes
    return Target(name, "cephfs", h, j, path=work, info=mount_info(h, mp))


# --- SeaweedFS mount --------------------------------------------------------------------------------------------------------


def build_weedmount(ctx: Ctx, name: str, spec: dict[str, Any]) -> Target:
    """`weed mount` of a fresh directory of the filer (FUSE), as a transient unit; the undo stops it and unmounts."""
    h, j = ctx.host, ctx.journal
    mp = ctx.mountpoint(name)
    unit = f"cprf-{ctx.run_id}-{name}-mount"
    j.undo(_umount(mp), level=CLIENT)
    j.step(
        f"systemd-run --quiet --collect --unit={q(unit)} -- {q(ctx.tool('weed'))} mount -filer={q(spec['filer'])} "
        f"-filer.path=/cprf-{ctx.run_id}-{name} -dirAutoCreate -dir={q(mp)} {' '.join(spec.get('mount_opts', []))}",
        f"systemctl stop {q(unit)} 2>/dev/null; true",
        level=CLIENT,
    )
    h.run(f"for i in $(seq 1 100); do findmnt -n {q(mp)} >/dev/null && exit 0; sleep 0.1; done; exit 1")
    return Target(name, "weedmount", h, j, path=mp, info={**mount_info(h, mp), "filer": spec["filer"]})


BUILDERS: dict[str, Builder] = {
    "weedmount": build_weedmount,
    "dir": build_dir,
    "block": build_block,
    "s3": build_s3,
    "juicefs": build_juicefs,
    "geesefs": build_geesefs,
    "rbd": build_rbd,
    "cephfs": build_cephfs,
}
