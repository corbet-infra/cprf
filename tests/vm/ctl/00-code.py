# SPDX-License-Identifier: LGPL-3.0-or-later
# Pushes the current checkout (next to the control directory, ./src) into ctl, so code changes need no VM rebuild. Re-runnable.
import subprocess

_src = os.path.join(os.path.dirname(os.path.abspath(CTL)), "src")
_tar = os.path.join(os.path.dirname(os.path.abspath(CTL)), "code.tar")
subprocess.run(
    [
        "tar",
        "-C",
        _src,
        "--exclude=.venv",
        "--exclude=.git",
        "--exclude=__pycache__",
        "-cf",
        _tar,
        "packages",
    ],
    check=True,
)
ctl.succeed("mkdir -p /root/w")
ctl.copy_from_host(_tar, "/root/w/code.tar")
ctl.succeed("cd /root/w && rm -rf pkg && mkdir pkg && tar -C pkg -xf code.tar")
print("R|code pushed", flush=True)
