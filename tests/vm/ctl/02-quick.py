# SPDX-License-Identifier: LGPL-3.0-or-later
# The quick profile end to end for every v0 candidate; then assert the results and the cleanliness of both targets.
PYT = (
    "PYTHONPATH=/root/w/pkg/packages/cprf/src:/root/w/pkg/packages/cprf-network/src pytest -p cprf.plugin -p cprf_network.plugin --pyargs cprf_network.suites.throughput -p no:cacheprovider "
    "--cprf-inventory /root/w/inv.toml --cprf-profile fast --net-tests rrul,lat --cprf-results /root/w/quick.jsonl --cprf-lock site "
    "--cprf-lock-dir /root/w/locks --cprf-owner T --cprf-state-dir /run/cprf --net-a a --net-b b --net-nics eth1,eth2 "
    "--net-candidates plain::both,geneve:1:both,kernel-wg:2:both,wireguard-go:2:both,ipsec:2:both,snat::eth1 "
    "--randomly-seed=1 -q -rs"
)
rc, out = ctl.execute("cd /root/w && rm -f quick.jsonl && " + PYT + " 2>&1 | tail -40")
print("R|pytest output:\n" + out, flush=True)
print(
    "R|"
    + ctl.succeed(
        "cd /root/w && PYTHONPATH=/root/w/pkg/packages/cprf/src python -m cprf.cli report quick.jsonl 2>&1 | head -40"
    ),
    flush=True,
)
print("R|verify:" + ctl.succeed("grep verify_clean /root/w/quick.jsonl || echo none"), flush=True)
print("R|lock:" + ctl.succeed("ls /root/w/locks 2>&1 | wc -l"), flush=True)
for m in (a, b):
    print(
        "R|"
        + m.name
        + " leftovers: "
        + m.succeed("ip -br link; ip netns list; ip xfrm state | wc -l; ls /run/cprf 2>&1"),
        flush=True,
    )
