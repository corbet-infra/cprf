# Packaging (prepared, nothing published)

| Target | File | Status |
|---|---|---|
| PyPI | `packages/*/pyproject.toml` (hatchling, SPDX licence, entry points); build with `uv build --package cprf` | not uploaded; needs Julian's decision on visibility and the PyPI project names |
| AUR | `packaging/aur/PKGBUILD` (`python-cprf`) | not submitted; needs a public source tarball |
| Homebrew | `packaging/homebrew/cprf.rb` for a tap (homebrew-core needs notability); proposed repository `homebrew-tap` under the owner Julian picks | not published; sha256 is a placeholder |
