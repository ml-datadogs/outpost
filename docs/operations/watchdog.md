# Watchdog and OutpostBar

The always-on watchdog (`outpost/watchdog_daemon.py` + `outpost/watchdog_core.py`) runs
in `k8s-prod` (`namespace: outpost`) using stdlib Python mounted from GitOps ConfigMaps.
It checks proxy health every 5 minutes, polls Timeweb/HOSTKEY/IPRoyal billing every 15 minutes,
maintains a live pinned status message in Telegram with refresh and payment buttons,
and exposes token-gated HTTP endpoints (`/watchdog/<token>/status`, `/mac-report`, `/refresh`)
on `https://outpost.dirtyinfra.xyz/watchdog/...`.

## Telegram dashboard

Background checks only edit an existing dashboard. Service failures, recoveries
and billing changes never send new messages. Use `/pin` or `/start` to create
the dashboard, including after deletion. Use `/status`, `/check` and `/pay`
for on-demand replies.

## GitOps synchronization

Choose the target with `--k8s-dir`, then `OUTPOST_K8S_DIR` if the flag is
absent. By default the CLI looks for `k8s/cluster/infrastructure/outpost`
beside the main Outpost checkout, including when invoked from a worktree.
Use a checkout with a SOPS policy. The dry run reads credentials and can
contact Telegram. The full command also writes local Mac configuration,
copies the two Python runtime files and encrypts the GitOps secret.
Review changes in that checkout before deploying.

```bash
uv run outpost watchdog sync-k8s --dry-run
uv run outpost watchdog sync-k8s
```

## Mac client

Install from a persistent checkout. OutpostBar checks `OUTPOST_REPO_ROOT`,
the `repo_root` in `~/.config/outpost/watchdog-client.json`, then the path
embedded at build time. Each must point to a checkout containing
`outpost/menubar.py`. If the checkout moves, update the path or reinstall.
Installation writes the app to `/Applications` or `~/Applications` and sets
up a LaunchAgent. Use `make check-macos` for a build without installation.

```bash
uv run outpost menubar install
uv run outpost menubar render --json
```
