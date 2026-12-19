# SPDX-License-Identifier: Apache-2.0
cask "selftest" do
  version "1.2.3"
  sha256 "00cbbd0ddbda2762798f7009838ed34ca1f12b93965813c7df22943bc62166d1"

  url "https://example.com/releases/download/v1.2.3/Selftest-1.2.3.dmg"
  name "Selftest"
  desc "Fixture for publish-homebrew"
  homepage "https://example.com/selftest"

  app "Selftest.app"
end
