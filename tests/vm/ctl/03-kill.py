# SPDX-License-Identifier: LGPL-3.0-or-later
# Forced kill of the controller mid-run, then `cprf cleanup`; and --cprf-keep followed by cleanup. Asserts via the driver.
ENV = "PYTHONPATH=/root/w/pkg/packages/cprf/src:/root/w/pkg/packages/cprf-network/src"
BASE = (
    "pytest -p cprf.plugin -p cprf_network.plugin --pyargs cprf_network.suites.throughput -p no:cacheprovider "
    "--cprf-inventory /root/w/inv.toml --cprf-profile quick --cprf-lock-dir /root/w/locks --cprf-owner T "
    "--cprf-state-dir /run/cprf --net-a a --net-b b --net-nics eth1,eth2 --randomly-seed=2 -q "
)
CLEAN = ENV + " python -m cprf.cli cleanup --inventory /root/w/inv.toml"


def state(m):
    return m.succeed(
        "ip -br link | grep -cE '^cp' || true; ip netns list | wc -l; ip xfrm state | grep -c '^src' || true; ls /run/cprf 2>/dev/null | wc -l"
    ).split()


def pids(m):
    return m.succeed("ps -eo args | grep -cE '[i]perf3 -s|[n]etserver|[s]ockperf server' || true").strip()


ctl.succeed("rm -rf /root/w/locks")
# 1. SIGKILL the controller while candidates are up
ctl.succeed(
    "cd /root/w && ("
    + ENV
    + " nohup "
    + BASE
    + "--cprf-results /root/w/kill.jsonl --cprf-lock site --net-candidates geneve:1:both,kernel-wg:1:both,snat::eth1 >/root/w/kill.log 2>&1 & echo $! > /root/w/kill.pid)"
)
a.wait_until_succeeds("ip -br link | grep -q '^cpe1_1'", timeout=120)
ctl.succeed("kill -9 $(cat /root/w/kill.pid)")
ctl.execute("sleep 2")
st = state(a)
print("R|after kill, a: cp-links/netns/xfrm/journals =", st, "servers", pids(b), flush=True)
assert st[0] != "0" and st[3] != "0", "expected leftovers after a SIGKILL"
print("R|stale lock:", ctl.succeed("cat /root/w/locks/site/owner"), flush=True)
print("R|" + ctl.succeed(CLEAN), flush=True)
for m in (a, b):
    st = state(m)
    print("R|after cleanup", m.name, st, "servers", pids(m), flush=True)
    assert st == ["0", "0", "0", "0"] and pids(m) == "0", f"{m.name} not clean after cprf cleanup: {st}"
ctl.succeed("rm -rf /root/w/locks")  # the stale lock is released by hand (cprf lock release)
# 2. --cprf-keep leaves everything on purpose; cleanup removes it
ctl.succeed(
    "cd /root/w && "
    + ENV
    + " "
    + BASE
    + "--cprf-results /root/w/keep.jsonl --cprf-keep --net-candidates geneve:1:both,ipsec:1:both 2>&1 | tail -3"
)
st = state(a)
print("R|after --cprf-keep, a:", st, flush=True)
assert st[0] != "0" and st[3] != "0"
ctl.succeed(CLEAN)
for m in (a, b):
    st = state(m)
    assert st == ["0", "0", "0", "0"] and pids(m) == "0", f"{m.name}: {st}"
print("R|kill and keep scenarios: PASS", flush=True)
