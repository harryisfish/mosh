class MoshRs < Formula
  desc "Resumable remote terminal with local input prediction"
  homepage "https://github.com/harryisfish/mosh"
  version "0.1.7"
  license "GPL-3.0-or-later"

  on_macos do
    on_arm do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.7/mosh-rs-0.1.7-aarch64-apple-darwin.tar.gz"
      sha256 "b0cedf42ec26a33256074acce5a1f826157fe8f20458a8ec965005902e0cb804"
    end
    on_intel do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.7/mosh-rs-0.1.7-x86_64-apple-darwin.tar.gz"
      sha256 "89c2bbe7327573131d26a2bf292dc208f65bd770d0b7215634f78040f0261dac"
    end
  end

  on_linux do
    depends_on "openssh"

    on_arm do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.7/mosh-rs-0.1.7-aarch64-unknown-linux-musl.tar.gz"
      sha256 "0f4327d94e9f7e8a9565b3aaea3ebe1a00b05d925600a6dd2b15b59d34ef8f66"
    end
    on_intel do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.7/mosh-rs-0.1.7-x86_64-unknown-linux-musl.tar.gz"
      sha256 "d3a8b04c07809ccd4e563a8e683c69aa10c41a39ae14491e56984a4f5fa1f89e"
    end
  end

  def install
    bin.install "bin/mosh-rs", "bin/mosh-rs-server"
    doc.install(*Dir["README*.md", "COPYING", "AUTHORS", "THANKS"])
    doc.install "docs/rust-usage.md", "docs/rust-protocol.md"
    pkgshare.install "rust/vendor/wezterm-term/LICENSE.md" => "wezterm-LICENSE.md"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/mosh-rs --version")
    assert_match version.to_s, shell_output("#{bin}/mosh-rs-server --version")
  end
end
