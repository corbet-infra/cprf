# Homebrew formula for a tap (homebrew-core needs notability). NOT PUBLISHED: needs a public source URL.
# Proposed tap repository: corbet-infra/homebrew-tap (Julian names it); users: brew tap <owner>/<tap> && brew install cprf
class Cprf < Formula
  include Language::Python::Virtualenv

  desc "Modular, versioned benchmark runner on pytest"
  homepage "https://git.corbet.ch/corbet-infra/cprf"
  url "https://git.corbet.ch/corbet-infra/cprf/archive/v0.1.0.tar.gz"
  sha256 "0000000000000000000000000000000000000000000000000000000000000000"
  license "LGPL-3.0-or-later"

  depends_on "python@3.12"

  def install
    venv = virtualenv_create(libexec, "python3.12")
    venv.pip_install "pytest>=8", "pytest-testinfra>=10", "pytest-randomly>=3.15"
    venv.pip_install buildpath/"packages/cprf"
    venv.pip_install buildpath/"packages/cprf-network"
    bin.install_symlink libexec/"bin/cprf"
    bin.install_symlink libexec/"bin/pytest" => "cprf-pytest"
  end

  test do
    system bin/"cprf", "--help"
  end
end
