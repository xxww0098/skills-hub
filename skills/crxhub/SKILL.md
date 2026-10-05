---
name: crxhub
description: >
  Install, update, remove, list, and version-check browser extensions (.crx)
  from GitHub Releases. Use when the user mentions crxhub, crx, Chrome or Edge
  extension from GitHub, 安装扩展, 更新 crx, 删除扩展, outdate, or wants a
  GitHub-released browser extension without the Chrome Web Store.
---

# CrxHub CLI

Python 3.8+ and authenticated `gh` (or `GH_TOKEN`). One stdlib script; nothing to build.

Resolve the script from this file's directory and run the action in one shell call. Do not run `list` or `outdate` first unless asked.

```bash
CRX="python3 <SKILL_DIR>/scripts/crx.py"   # Windows: py -3 <SKILL_DIR>\scripts\crx.py
$CRX install <owner/repo> -y               # latest; add --tag 1.5.6 to pin
$CRX update [<owner/repo> [latest|<tag>]]
$CRX list
$CRX outdate
$CRX info <owner/repo>
$CRX cleanup [--keep N]                    # default: active version only
$CRX uninstall <owner/repo>
```

Pass `-y` on install. If the asset has no sha256, rerun with `--allow-missing-digest`. If the extension ID changed, rerun with `--force` only after the user confirms. `uninstall` removes the repo directory and any owner directory that becomes empty.

Browser load path: `~/.crxhub/extensions/<owner>/<repo>/current` (`CRXHUB_HOME` overrides `~/.crxhub`). Updates replace files in that folder.
