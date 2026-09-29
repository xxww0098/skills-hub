---
name: crxhub
description: >
  Install, update, remove, list, and version-check browser extensions (.crx)
  from GitHub Releases. Use when the user mentions crxhub, crx, Chrome or Edge
  extension from GitHub, 安装扩展, 更新 crx, 删除扩展, outdate, or wants a
  GitHub-released browser extension without the Chrome Web Store.
---

# CrxHub CLI

Requires Python 3.8+ and authenticated `gh` (or `GH_TOKEN`). The CLI is one
standard-library script, so there is nothing to install or build.

Resolve the script from this SKILL.md's directory and run the user action in
**one** shell call. Do not run `list` / `outdate` first unless asked.

```bash
CRX="python3 <SKILL_DIR>/scripts/crx.py"   # Windows: py -3 <SKILL_DIR>\scripts\crx.py
```

| Intent | Command |
|--------|---------|
| update all / 更新 crx | `$CRX update` |
| update one / 更新 XX | `$CRX update owner/repo` |
| install / 安装 XX | `$CRX install owner/repo -y` |
| remove / 删除 XX | `$CRX uninstall owner/repo` |
| list / 列出扩展 | `$CRX list` |
| check updates / 检查更新 | `$CRX outdate` |

```bash
$CRX install <owner/repo> -y              # latest, auto-detect asset
$CRX install <owner/repo> --tag 1.5.6 -y  # pin version
$CRX update                               # all installed
$CRX update <owner/repo> [latest|<tag>]
$CRX list
$CRX outdate
$CRX info <owner/repo>
$CRX cleanup [--keep N]                   # default keeps only the active version
$CRX uninstall <owner/repo>
```

Always pass `-y` on install so the shell cannot hang on a prompt.
Install fails when the chosen asset has no sha256 digest; rerun that same
command with `--allow-missing-digest` only for an asset GitHub did not hash.
If install or update stops because the extension ID changed, rerun with
`--force` only after the user confirms the new package. `uninstall` deletes
the repo directory and any owner directory that becomes empty.

The browser loads `~/.crxhub-cli/extensions/<owner>/<repo>/current` once;
installs and updates replace files in that folder. `CRXHUB_HOME` overrides
`~/.crxhub-cli`. Tests: `python3 <SKILL_DIR>/tests/test_crx.py`.
