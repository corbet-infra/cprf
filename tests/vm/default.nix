# SPDX-License-Identifier: LGPL-3.0-or-later
# Functional shakeout of cprf-network on three throwaway NixOS test VMs (a, b: two NICs each; ctl: runs the controller).
# No numbers from VMs are ever used; this proves setup, teardown journal, cleanup after a kill and verify-clean.
# Usage: nix build --impure --expr '(import ./tests/vm/driver.nix)' -o driver   (see driver.nix)
{ src, pkgs }:
let
  py = pkgs.python3.withPackages (ps: [ ps.pytest ps.pytest-testinfra ps.pytest-randomly ]);
  tools = with pkgs; [
    iproute2 nftables iptables iperf3 netperf sockperf flent wireguard-tools wireguard-go iputils jq ethtool procps gawk
    util-linux gnugrep coreutils openssh gzip
  ];
  mkNode = ip1: ip2: { lib, ... }: {
    virtualisation = { memorySize = 2048; cores = 2; vlans = [ 1 2 ]; };
    networking = {
      dhcpcd.enable = false;
      firewall.enable = false;
      interfaces.eth1.ipv4.addresses = lib.mkOverride 0 [ { address = ip1; prefixLength = 24; } ];
      interfaces.eth2.ipv4.addresses = lib.mkOverride 0 [ { address = ip2; prefixLength = 24; } ];
    };
    boot.kernel.sysctl = {
      "net.ipv4.conf.all.forwarding" = 1;
      "net.ipv4.conf.default.forwarding" = 1;
      "net.ipv4.conf.eth1.forwarding" = 1;
      "net.ipv4.conf.eth2.forwarding" = 1;
    };
    services.openssh = { enable = true; settings.PermitRootLogin = "yes"; };
    environment.systemPackages = tools;
  };
in
{
  name = "cprf-shakeout";
  nodes = {
    a = mkNode "192.168.1.11" "192.168.2.11";
    b = mkNode "192.168.1.12" "192.168.2.12";
    ctl = { lib, ... }: {
      virtualisation = { memorySize = 2048; cores = 2; vlans = [ 1 ]; };
      networking = { dhcpcd.enable = false; firewall.enable = false; interfaces.eth1.ipv4.addresses = lib.mkOverride 0 [ { address = "192.168.1.10"; prefixLength = 24; } ]; };
      environment.systemPackages = [ py pkgs.openssh pkgs.git ];
      environment.variables.PYTHONPATH = "${src}/packages/cprf/src:${src}/packages/cprf-network/src";
    };
  };
  testScript = ''
    import glob, os, time, traceback
    CTL = os.environ.get("CPRF_CTL", "./.cprf-exp/ctl")
    os.makedirs(CTL, exist_ok=True)
    SRC = "${src}"
    print("CTL-LOOP-READY", flush=True)
    while True:
        fs = sorted(glob.glob(CTL + "/*.py"))
        if not fs:
            time.sleep(2)
            continue
        f = fs[0]
        os.rename(f, f + ".running")
        try:
            exec(compile(open(f + ".running").read(), f, "exec"), globals())
            print("CTL-OK " + os.path.basename(f), flush=True)
        except BaseException as e:
            traceback.print_exc()
            print("CTL-FAIL " + os.path.basename(f) + " " + repr(e), flush=True)
        os.rename(f + ".running", f + ".done")
        if os.path.exists(CTL + "/QUIT"):
            break
  '';
}
