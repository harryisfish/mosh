# GitHub CI/CD 流程

本仓库分别验证 PR 和发布包。合并前应确认 CI 通过，发布时应在已合并的 `master` 提交上打 `rust-v<版本>` tag。发布 job 下载并校验同一次运行验证过的产物。

## 流程

```text
feature 分支
    │ PR
    ▼
CI（fmt / clippy / test / examples / PTY+网络验证）
    │ 确认 CI 通过后合并
    ▼
master（合并后再次 CI）
    │ git tag rust-vX.Y.Z
    ▼
Rust release：六个平台构建 → 包校验 → 上传 artifact
    │ production environment（按 GitHub 设置执行门禁）
    ▼
GitHub Release（tar.gz、deb、rpm、SHA256SUMS）
    │
    ▼
Homebrew formula PR（手工更新并验证）
```

## 分支和合并规则

- `master` 是唯一集成分支；功能、修复和版本准备均从 `master` 建分支。
- 合并前检查 `quality (ubuntu-latest)` 和 `quality (macos-latest)` 均通过。
- 打 tag 前确认目标是已合并且 CI 通过的 `master` 提交。工作流会检查 tag 名与 `rust/Cargo.toml` 版本一致，例如 `rust-v0.1.6`，但不会查目标提交是否在 `master` 历史中。
- 版本 PR 同时更新 `rust/Cargo.toml`、`Cargo.lock`、`docs/releases/rust-v<VERSION>.md`、README 安装示例和相关文档。

## GitHub 设置

当前 `master` 未配置分支保护规则，`production` 环境也未配置审批规则。如果需要 GitHub 强制执行门禁，由管理员配置：

1. 在 **Settings → Branches** 要求经 PR 合并、至少一名 reviewer、分支已更新，以及上述两个 quality 检查通过。
2. 在 **Settings → Environments → production** 配置 required reviewer。发布使用短期 `GITHUB_TOKEN`，无需长期密钥。
3. 在 **Settings → Actions → General** 允许 Actions 读取仓库内容，第三方 Action 只允许已审核的来源。

`publish` job 绑定 `production`。启用审批后，构建和验证先完成，审批只在写入 GitHub Release 前发生。

## 各阶段职责

### PR 阶段

`.github/workflows/rust.yml` 在 Ubuntu 和 macOS 上运行格式检查、Clippy、单元测试、examples 和真实 PTY/网络 CLI 验证。两套检查保留原有覆盖，CI 的 dev/test 构建不生成调试符号。Preflight 使用同一提交的 Ubuntu 检查结果，无需本地重复构建，并在复核时确认 macOS 结果。

`Rust release` 在 Rust、打包脚本、发布工作流或包内文档等输入变更时验证六个平台。仅更新 Homebrew formula 或发布操作文档不会触发打包。同一 PR 有新运行时，取消旧的打包运行。

`.github/workflows/security.yml` 下载并校验固定版本的 RustSec `cargo-audit`，扫描 `Cargo.lock`。依赖漏洞暂时只报告，基线清除后应移除 `continue-on-error`。仓库管理员启用 GitHub Dependency graph 后，可再将 dependency review 作为 required check。

### 合并后阶段

合并到 `master` 会重新运行 CI 和 Security。Security 也会每周运行，并在 PR 涉及 Rust 源文件、依赖或该工作流时运行。

### 发布阶段

推送 `rust-v*` tag 后，release workflow 为 GNU、musl、macOS Intel 和 Apple Silicon 构建六个目标。每个目标编译两个发布二进制，以及验证所需的 `verify_core` 和 `verify_display`。musl 目标额外生成 deb/rpm，并在 Alpine、Debian、Ubuntu、Fedora、openSUSE 容器中安装验证。所有打包 job 上传 artifact；只有 tag push 会运行 `publish`，生成并校验 `SHA256SUMS` 后创建 Release。

### 回滚

发布错误时先在 GitHub Release 页面撤下错误资产并标记为 draft，不删除已被用户下载的 tag。修复后提升补丁版本（例如 `0.1.5` → `0.1.6`），重新走版本 PR 和新 tag；客户端和服务端始终使用同一版本。若需停止发布，取消当前 Rust release 运行；若需暂停后续自动发布，禁用该 workflow。

## 日常操作

```sh
# 发布 0.1.6（必须是已合并的 master 提交）
git switch master && git pull --ff-only
git tag rust-v0.1.6
git push origin rust-v0.1.6
```

发布完成后，按 `docs/rust-release.md` 下载 Release 的 `SHA256SUMS`，运行 `scripts/update-homebrew-formula.py`，在独立分支提交 Homebrew formula PR。不要使用 PR 构建产生的 checksum。
