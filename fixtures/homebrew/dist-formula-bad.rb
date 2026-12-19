# SPDX-License-Identifier: Apache-2.0
class Selftest < Formula
  desc "A cargo-dist shaped formula"
  homepage "https://example.com/selftest"
  version "1.2.3"
  license "Apache-2.0"

  on_arm do
    url "https://github.com/o/selftest/releases/download/v1.2.3/selftest-1.2.3-arm64.tar.gz"
    sha256 "ddf7ff5ebd9d66ce161466c1c0262430fa04de32b0e420ee3f489e2e2112e386"
  end
  on_intel do
    url "https://github.com/o/selftest/releases/download/v1.2.3/selftest-1.2.3.tar.gz"
    sha256 "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"
  end

  def install
    bin.install "selftest"
  end
end
