# SPDX-License-Identifier: LGPL-3.0-or-later
# Boots the three VMs, wires ssh from ctl to a and b, writes the inventory. Executed inside the test driver (globals: a, b, ctl).
start_all()
for m in (a, b, ctl):
    m.wait_for_unit("multi-user.target")
ctl.succeed("mkdir -p /root/.ssh && ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/id_ed25519")
pub = ctl.succeed("cat /root/.ssh/id_ed25519.pub").strip()
for m in (a, b):
    m.succeed(
        f"mkdir -p /root/.ssh && echo '{pub}' > /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys"
    )
    m.wait_for_unit("sshd.service")
inv = """
[hosts.a]
spec = "ssh://root@192.168.1.11"
backend_args = { ssh_identity_file = "/root/.ssh/id_ed25519", ssh_extra_args = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null" }
[hosts.b]
spec = "ssh://root@192.168.1.12"
backend_args = { ssh_identity_file = "/root/.ssh/id_ed25519", ssh_extra_args = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null" }
"""
ctl.succeed("mkdir -p /root/w && cat > /root/w/inv.toml <<'EOT'" + inv + "EOT")
ctl.succeed("ssh -i /root/.ssh/id_ed25519 -o StrictHostKeyChecking=no root@192.168.1.11 hostname")
print("R|boot ok", flush=True)
