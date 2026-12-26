# Architecture

## From inventory to clients

```text
Operator CLI ── provider APIs and SSH ── VPS
     │
     ├── encrypted inventory ── render ── Surge / Happ / Happ TV / Happ JSON / Stash
     │                            ├── GitHub Actions ── KV ── Worker
     │                            └── operator ── GitOps Secret ── Node server
     └── watchdog sync-k8s ── GitOps checkout ── watchdog ── Telegram
                                  Mac client ──────┘
```

The Python CLI registers commands in [cli.py](../outpost/cli.py). Provider
clients manage machines. [Server code](../outpost/server/) uses the shell
scripts and templates in [server/](../server/). [Pilot](../outpost/pilot/)
stores samples locally and controls which profiles qualify for publication.
The [renderer](../outpost/render.py) reads inventory and optional private inputs.
Grouped feeds reuse its per-link pilot approvals. During migration, an encrypted
GitOps plan may also pin exact active routes already in the legacy feeds.
[Country selection](../outpost/pools.py)
supplies both [Happ JSON](../outpost/happ_json.py) and [Stash](../outpost/stash.py).
The pilot probe and Happ JSON share the [Xray client builder](../outpost/client.py).

The Worker and the Node server share [response handling](../worker/src/index.js).
The Worker reads KV. The Node process reads mounted files at startup and
serves Happ and Happ TV. Both servers also support [grouped subscriptions](operations/country-pools.md)
with separate device tokens. The [GitOps commands](../outpost/subscriptions.py)
prepare an encrypted release, export device URLs to a private directory and
verify the deployed feeds and access rules over HTTPS.
Scheduled publication covers Surge and Happ. Public fallback lists are excluded
from GitHub Actions and the grouped subscriptions. See [delivery](operations/subscriptions.md).

## Monitoring and billing

| Process | Responsibility |
| --- | --- |
| Operator CLI and [Mac agent](../agent/probe.py) | Run on demand. Both use the same node checks. The agent also checks registry canaries and can commit updates with `--push`. |
| [Hourly workflow](../.github/workflows/accounts.yml) | Runs [billing](../outpost/billing/) and archives encrypted history. |
| [Watchdog](../outpost/watchdog_daemon.py) | Runs persistently in Kubernetes, checks services every five minutes and polls billing every fifteen minutes. Maintains its own state and Telegram dashboard. |
| [OutpostBar](../macos/OutpostBar/) | Calls `python -m outpost.menubar --json`, merges remote state and local Surge checks, and can fall back to local polling. |

The [GitOps CLI](../outpost/watchdog/cli.py) copies only `watchdog_core.py`
and `watchdog_daemon.py` into the separate deployment checkout. Both must run
with the Python standard library alone. The billing CLI uses the installed
project dependencies. Shared calculations are checked with the same test data.
[Desktop commands](../outpost/desktop/cli.py) handle app installation and rendering.

## State and credentials

| Path | Storage and owner |
| --- | --- |
| `state/registry.yaml` | Provider selection rules and canary results in the main branch. |
| `state/inventory.enc.yaml` | SOPS inventory in the main branch. Takes precedence over local `inventory.yaml`. |
| `state/billing-tokens.enc.yaml` | SOPS credentials in the main branch. Edit with SOPS. |
| `state/accounts.enc.yaml` | Hourly workflow history on the separate `balance-state` branch. |
| `state/pilot-private/`, `state/probe-report.json`, `dist-subs/` | Local measurements, unencrypted reports and private subscriptions. Ignored by Git. |
| `~/.config/outpost/` | Local client credentials, watchdog fallback config and caches. |

See [billing](operations/billing.md) for historical readings and
[watchdog](operations/watchdog.md) for configuring the running service.
