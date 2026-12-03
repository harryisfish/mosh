class MoshRs < Formula
  desc "Resumable remote terminal with local input prediction"
  homepage "https://github.com/harryisfish/mosh"
  version "0.1.8"
  license "GPL-3.0-or-later"

  on_macos do
    on_arm do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.8/mosh-rs-0.1.8-aarch64-apple-darwin.tar.gz"
      sha256 "a12f6a16334f4f30d9d7902ca3a67df862e1c102a020b6e2c6f8b000f499b75a"
    end
    on_intel do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.8/mosh-rs-0.1.8-x86_64-apple-darwin.tar.gz"
      sha256 "95592f3c41a00e96d5d2c487e2b625dc529b65626ad054492f9b94f3e399338c"
    end
  end

  on_linux do
    depends_on "openssh"

    on_arm do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.8/mosh-rs-0.1.8-aarch64-unknown-linux-musl.tar.gz"
      sha256 "1858ce45642d0139b813e36cb1d4480012aae16b408a3a49261cb5d8e60181e4"
    end
    on_intel do
      url "https://github.com/harryisfish/mosh/releases/download/rust-v0.1.8/mosh-rs-0.1.8-x86_64-unknown-linux-musl.tar.gz"
      sha256 "0b5e3b476a853af700b0ea05de74903c34ee49967940c2fba15a7b6e5547800d"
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
