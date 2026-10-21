# Architecture

Principle: the less code we write, the better. Everything below the line is adopted; the table lists the code that is ours and why.

| Own part | Why no existing framework covers it |
|---|---|
| `cprf.lock.SiteLock` | no pytest plugin offers a cross-session, cross-worker site lock; `mkdir` is atomic, the owner line is checked on release, held only while executing |
| `cprf.journal.Journal` | pytest finalizers do not survive a killed controller. Every setup step appends its undo to a journal ON THE TARGET first, then runs. Normal teardown replays it in reverse; `cprf cleanup` replays leftovers after a crash; `--cprf-keep` skips teardown on purpose. "Teardown does not always run, but it must always be defined." |
| `cprf.snapshot` | verify-clean: normalised before/after diff of links, addresses, routes, rules, namespaces, xfrm, nftables, iptables, mounts and tool processes |
| `cprf.validity` | pre-run background sampling with discard and repeat; dynamic repetitions until the relative spread is under a threshold within `[n_min, n_max]` (as the Phoronix Test Suite does) |
| `cprf.tools` | one resolver for a pinned static binary (sha256) / system package / Nix store path; version and checksum go into every sample |
| `cprf.results` | JSON Lines of PerfKit-style samples: `metric`, `value`, `unit`, `metadata` (run_id, test_id, test_version = hash of test source and parameters, commit, tool versions and checksums, host-facts hash, repetition, discarded) |
| `cprf.report` | mean, min-max, n and discarded per cell, markdown or CSV |
| `cprf_network.candidates`, `collect` | the tunnel and NIC setups; CPU-seconds and NIC counters over an exact window |

## Flow

1. Fixture `cprf` (session): takes the site lock, opens hosts from the inventory, snapshots each host the first time it is used.
2. Fixtures `link` and `candidates` (cprf-network): resolve tools, bring ALL requested candidates up (so the order can be shuffled across them), start the servers.
3. `pytest.mark.parametrize` builds the matrix (candidate x test x repetition); pytest-randomly shuffles it with a seed (reproducible with `--randomly-seed=N`; the seed is stored in every sample).
4. A cell skips itself when its valid repetitions have converged; otherwise it runs, records samples (discarded ones too, flagged), and retries up to 3 times when the background was not quiet.
5. Session end: journals replay (unless `--cprf-keep`), snapshots are compared, the lock is released; any leftover fails the session.

## Profiles

`quick` (n=1, 5 s, tcp_nup + rrul, for triage) and `decide` (n 3..5, 10 s, spread 10 %, all tests).

## Not in cprf

Hosts, suites, thresholds and site firewall rules of a deployment live in that deployment's repository (inventory TOML with `fw_open` hooks, suite files); cprf holds no site specifics.

## Inventory keys (per host)

`spec` (any testinfra backend spec), `backend_args` (passed to testinfra, e.g. ssh options), `nic_map` (logical NIC name -> device on this host), `addr` (logical NIC name -> address to use as tunnel endpoint instead of the discovered one), `tool_paths` (tool name -> path, when the inventory delivers a tool itself), `snapshot_ignore` (regexes of lines the verify-clean diff skips, e.g. an overlay network that keeps changing its routes), `state_dir` (journal directory on that host, default `/run/cprf`), `behind_nat` (WireGuard: never an endpoint, persistent keepalive), `labels` (copied into every sample), `fw_open` (list of `[do, undo]` shell templates with `{peer}`, journaled).
