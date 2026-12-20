# SPDX-License-Identifier: Apache-2.0
class CiwfSelftest < Formula
  desc "Fixture formula for the ci-workflows Homebrew tap test"
  homepage "https://github.com/sjors-agentic/ci-workflows"
  url "https://github.com/sjors-agentic/ci-workflows/archive/refs/tags/v1.1.0.tar.gz"
  sha256 "d0082de43e56d57f5cc91bb90746433047debe20b254894418b0e7cb86be1581"
  license "Apache-2.0"

  def install
    pkgshare.install "LICENSE"
  end

  test do
    assert_path_exists pkgshare/"LICENSE"
  end
end
