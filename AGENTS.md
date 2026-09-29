# AGENTS.md

## 目录约定

- `skills/<name>/` 是发布目录，`npx skills add` 直接安装这里的内容。每个可安装的 skill 必须有 `SKILL.md`。
- `.develop/<name>/` 只给**需要编译的 CLI 项目**用（Rust、Go 等要产出二进制的工程）。源码、构建脚本和测试放在这里，编译产物再同步到 `skills/<name>/`。
- 其他 skill（文档、shell/Python 脚本、不需要构建的工具）直接在 `skills/<name>/` 里开发，不要在 `.develop` 里建目录。

## CLI 项目的发布流程

1. 在 `.develop/<name>/` 开发，构建产物输出到 `.develop/<name>/scripts/`（已被 `.gitignore` 忽略）。
2. 在 `.develop/<name>/move.yaml` 的 `files:` 列出要发布的顶层条目，例如 `- scripts`。
3. 运行 `bash .develop/move.sh`，把有 git 变动的项目同步到 `skills/<name>/`；`--all` 强制同步全部。
4. 只提交 `skills/<name>/` 里的产物和 `.develop/<name>/` 里的源码，不要提交 `target/` 之类的构建缓存。

能用单文件、只依赖标准库的脚本解决的工具，优先直接写成脚本放进 `skills/<name>/scripts/`，不走编译流程。例如 `skills/crxhub/scripts/crx.py`。
