#!/usr/bin/env bash
# SPDX-License-Identifier: LGPL-3.0-or-later
# Builds the test driver for the shakeout VMs (substitution only: fails if anything would have to be compiled).
# usage: tests/vm/build.sh <nixpkgs flake ref> <source dir> <out link>
set -euo pipefail
ref=${1:?nixpkgs flake ref}; src=${2:?source dir of the cprf checkout}; out=${3:?out link}
exec nix build --impure --no-link --print-out-paths -o "$out" --expr "
  let flake = builtins.getFlake \"$ref\";
      pkgs = flake.legacyPackages.x86_64-linux;
      src = builtins.path { path = $src; name = \"cprf-src\"; filter = p: t: let b = baseNameOf p; in b != \".venv\" && b != \".git\" && b != \"__pycache__\"; };
  in (pkgs.testers.runNixOSTest (import $src/tests/vm/default.nix { inherit src pkgs; })).driver"
