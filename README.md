# Outpost

Локальная конфигурация Surge хранится в [surge/](surge/README.md): читаемая версия
без секретов и точный зашифрованный снимок для восстановления.

Outpost contains tooling to provision and rotate VPS proxies, bootstrap a
[`sing-box`](https://sing-box.sagernet.org/) + Xray stack over SSH, manage per-node
DNS, and publish separate token-gated subscriptions for **Surge** and **Happ**.

## Operating status (2026-11-20)

- **Managed fleet:** Zero nodes eligible for either subscription. The Vultr account
  returned zero instances. The inventory contains one Polish IPhoster node marked
  down on November 1. Its TCP ports accepted connections during the review, but
  the Trojan TLS handshake failed. VPS allocation is unverified.
- **Local Surge:** Warsaw Snell, Singapore Snell, and the IPRoyal Netherlands
  residential SOCKS5 exit passed live policy tests. These are configured separately
  from the managed fleet. The [Happ playbook](docs/claude-account-playbook.md)
  documents a direct Happ setup for the same Netherlands endpoint.
- **Subscriptions:** GitHub Actions renders the managed feeds and fetches the
  fallback bundles. Both skip Cloudflare KV writes because `CF_OK` is unset. The
  checked-in Worker config has a placeholder namespace ID. Any earlier Worker
  deployment is unverified.
- **Monitoring:** The Mac probe runs on demand. The CLI remains available
  for local monitoring, provisioning, and rotation.

Optional second hop: set `OUTPOST_AI_PROXY_URL` (Static Residential / ISP SOCKS5) so
AI & billing domains exit via a clean residential ASN — see
[docs/ai-clean-network.md](docs/ai-clean-network.md).

> Goal: a working exit **outside** Russian jurisdiction/RKN, reachable from inside it,
> on providers that accept Russian payment.

## Protocols

Each node runs **sing-box** (Hy2 + Trojan) and **Xray-core** (Reality for Happ):

| Protocol | Transport | Server | Surge | Happ | Notes |
|---|---|---|---|---|---|
| Hysteria 2 | UDP/QUIC | sing-box :443 | yes | yes | Often blocked on RU UDP paths |
| Trojan | TCP/TLS | sing-box :8443 | yes | yes | Often DPI’d on RU TCP paths |
| VLESS + Reality | TCP | **Xray** :2053 + :443 | no | yes | **Primary for Happ** — see [docs/happ.md](docs/happ.md) |

The Surge subscription contains Hysteria2 + Trojan; the Happ subscription contains all
three (two Reality links: ports 2053 and 443). Both render from one source of truth (the inventory).

**Happ 4.11+:** no `allowInsecure` / `insecure` / `vcn`; use Let's Encrypt (`OUTPOST_TLS_DOMAIN`) or `pcs=` hex pin for Hy2/Trojan. Reality uses `pbk` + `sid` only.

## Three-gate provider eligibility

A `(provider, region)` may host an exit only if **all three** hold:

1. **Not Russia** — `region.country != RU` (a RU exit bypasses nothing).
2. **Enabled** — `region.enabled` allows selection. The on-Mac probe can update
   the flag for regions with configured canaries.
3. **Policy OK** — the provider accepts RU users + usable payment (`provider.policy_ok`).

Hetzner is kept in the registry but excluded on gate 3 (it bans/suspends RU/CIS
accounts). DigitalOcean is avoided (range-blocked). See `state/registry.yaml`.

**Manual (adopt-tier) providers:** IPhoster, MivoCloud, ProfitServer, and FreakHosting are registered for
hand-ordered boxes brought in via `outpost adopt`; rotation never auto-provisions
or API-destroys them. Public tested configs (igareck/vpn-configs-for-russia) are
the emergency tier below that — see [docs/fallbacks.md](docs/fallbacks.md).

### Parked providers

**Hostkey** is parked by choice (`policy_ok: false` in `state/registry.yaml`), not
because it fails a gate — its InvAPI flow (panel login + traffic plans + deploy
options) is more moving parts than it currently earns. Consequences:

- `provision` / `rotate` never target it, and CI carries no `HOSTKEY_*` secrets.
- `outpost/providers/hostkey.py` and its tests stay intact and passing.
- An adopted Hostkey node can still render while eligible and can be managed
  with `destroy`.

To bring it back: set `policy_ok: true`, restore the `HOSTKEY_*` credentials in
`.env` and the workflow env.

## Architecture

```
 local CLI (Mac) --provision/rotate-->  Vultr/Zomro/… API  --> VPS (sing-box) via SSH
        |                                                     ^
        v                                                     |
 state/inventory.enc.yaml  --render-->  Surge sub + Happ sub  |
        ^                              |                      |
   Manual Mac probe ------------------+                      |
                                       v                      |
              GitHub Actions: render -> Cloudflare KV (no inventory commits)
                                                          |
                                          Surge / Happ <--+ (token-gated Worker)
```

## Install

Uses [uv](https://docs.astral.sh/uv/). The Python version is pinned in
`.python-version` (3.12) and uv will fetch it automatically.

```bash
uv sync                # creates .venv from uv.lock (incl. dev group)
cp .env.example .env   # then fill it in
```

Run anything through uv (no manual venv activation needed):

```bash
uv run outpost --help
uv run pytest -q
```

Generate the bootstrap SSH key:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/outpost_ed25519 -N ""
```

(Recommended) install `sops` + `age` so the inventory is encrypted at rest:

```bash
brew install sops age
age-keygen -o ~/.config/sops/age/outpost.key      # copy the printed public key
# paste it into .sops.yaml (replace the placeholder age1... recipient)
export SOPS_AGE_KEY_FILE=~/.config/sops/age/outpost.key
```

## Credentials (`.env`)

| Var | What |
|---|---|
| `VULTR_API_KEY` | Vultr API key for discovery, provisioning, and rotation |
| `AEZA_API_KEY` | https://my.aeza.net/settings/apikeys |
| `ZOMRO_AUTH` | Zomro API session token (api.zomro.com) |
| `HOSTKEY_*` | **parked** — see [Parked providers](#parked-providers); not needed while `policy_ok: false` |
| `OUTPOST_SSH_PUBLIC_KEY_FILE` / `..._PRIVATE_KEY_FILE` | bootstrap SSH key |
| `OUTPOST_SUB_TOKEN` | secret path segment for the subscription URL |
| `OUTPOST_DNS_ZONE` / `CLOUDFLARE_API_TOKEN` | per-node DNS + real certs — see [docs/dns-tls.md](docs/dns-tls.md) |
| `OUTPOST_TLS_DOMAIN` | legacy single-domain fallback (only one node can use it) |
| `OUTPOST_LAN_GATEWAY` / `OUTPOST_LAN_DNS` | for the route-bypass probe |

## Usage

```bash
# 1. Discover live regions/products and fill state/registry.yaml product_ref values
uv run outpost discover --provider vultr --what regions
uv run outpost discover --provider vultr --what products

# 2. Bootstrap a manually ordered pilot VPS (use its assigned address)
uv run outpost adopt --pilot --provider hostkey --country NL --ip <IPv4>

# 3. See the fleet
uv run outpost list

# 4. Render subscriptions
uv run outpost render --out dist-subs     # writes outpost.surge.conf + outpost.happ.txt

# 5. Adopt a hand-made server (no provider API)
uv run outpost adopt --ip 1.2.3.4 --country KZ
uv run outpost adopt --provider iphoster --ip 1.2.3.4 --country DE --password <root-pw>

# 6. Give nodes their own DNS name + real cert (after setting OUTPOST_DNS_ZONE)
uv run outpost recert          # all active nodes; or: recert <id>

# Local monitoring / rotation
uv run outpost probe          # reachability from inside the restricted network (needs sudo route)
uv run outpost monitor        # liveness + status transitions
uv run outpost rotate --reap  # replace blocked/down nodes, destroy retired
uv run outpost destroy <id>
```

> Note on provider responses: Aeza/Zomro/Hostkey field shapes are handled defensively but a few
> (product location fields, Zomro instance-list keys) may need minor tweaks against the
> live API. `outpost discover` prints raw payloads to verify, and the provider clients
> centralize these in `outpost/providers/{aeza,zomro,hostkey}.py`.

## Subscription URL (Cloudflare Worker)

The subscription holds live credentials, so it is served from a **token-gated** Worker.

```bash
cd worker
npx wrangler kv namespace create SUBS     # paste the id into wrangler.toml
npx wrangler secret put SUB_TOKEN          # use the same value as OUTPOST_SUB_TOKEN
npx wrangler deploy
```

URLs (replace host + token):

- Surge: `https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/surge`
- Happ:  `https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/happ`
- Emergency public configs (tier 3, [docs/fallbacks.md](docs/fallbacks.md)):
  `…/<SUB_TOKEN>/fallback` and `…/<SUB_TOKEN>/fallback-white`

With `CF_OK=true` and Cloudflare credentials configured, CI publishes the
rendered bodies into KV (`surge` / `happ` keys) after each render.
To publish manually:

```bash
npx wrangler kv key put --namespace-id <ID> surge --path dist-subs/outpost.surge.conf
npx wrangler kv key put --namespace-id <ID> happ  --path dist-subs/outpost.happ.txt
```

### Add it in Surge
Settings → Subscription (or `[Proxy]` provider) → add the `/surge` URL. Surge fetches
the managed proxies and keeps them updated.

### Add it in Happ
Add subscription → paste the `/happ` URL. Happ decodes the base64 share-link bundle
(Hysteria2 + Trojan + Reality). The Worker supplies the **Outpost** title and
Happ uses each node's country flag as its icon. The managed bundle is empty
when there are no eligible nodes.

## On-demand Happ pilot

Pilot nodes are ordered manually. Start with one HOSTKEY VM in Amsterdam and
qualify its assigned IP with Happ. MivoCloud in Chisinau is the next independent candidate. See the
[order and measurement notes](docs/happ-pilot.ru.md) and [pilot commands](docs/pilot-operations.md).
The Mac runs probes only on request. The legacy TCP diagnostic remains available as
`uv run outpost probe`.

## CI (GitHub Actions)

`.github/workflows/monitor.yml` (`publish-subscriptions`) renders from the committed
inventory and can publish to Cloudflare KV. It does **not** mutate or commit
`state/` (no more `monitor: update fleet state` spam). Run monitor/rotate on a
Mac when you want inventory changes:

```bash
uv run outpost monitor
uv run outpost rotate --reap
# then commit state/inventory.enc.yaml yourself if it changed
```

`.github/workflows/fallback.yml` is scheduled every 6 h. It fetches and validates
the tier-3 public configs (igareck/vpn-configs-for-russia) and can mirror them
into KV (`fallback` / `fallback-white` keys). Required repository **secrets**:

`AGE_KEY`, `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`, `KV_NAMESPACE_ID`,
and optionally `OUTPOST_AI_PROXY_URL` (for AI-clean lines in the Surge render).

Repository **variables**: `CF_OK=true` once the Worker + KV exist (enables
publishing).

## Security

- The subscription contains live credentials → keep `SUB_TOKEN` secret; rotating it
  invalidates all clients.
- `state/inventory.yaml` (plaintext) is gitignored; commit only `inventory.enc.yaml`.
- Never commit `.env`, SSH private keys, or the age key.

## Layout

```
outpost/            Python package (models, providers, render, orchestrator, monitor, rotate, cli)
server/             singbox.json.tpl + bootstrap.sh
worker/             Cloudflare Worker (token-gated subscription)
agent/              on-demand Mac reachability probe
state/              registry.yaml + inventory.enc.yaml (manual commits only)
.github/workflows/  publish-subscriptions + fallback mirror
tests/              pytest suite
```

## Code quality

Lint/format with [ruff](https://docs.astral.sh/ruff/) and type-check with
[ty](https://github.com/astral-sh/ty). Install the git hooks once:

```bash
uv run pre-commit install
```

Run everything the way CI does:

```bash
uv run ruff format --check .   # formatting
uv run ruff check .            # lint
uv run ty check                # types
uv run pytest -q               # tests
```

`.github/workflows/ci.yml` runs all four on every push / PR.

## Tests

```bash
uv run pytest -q
```

## Fleet accounts and balance alerts

Import an IPRoyal HTTP export with `uv run outpost proxies import-iproyal "<csv-path>"`.
The importer updates endpoints in the SOPS inventory by provider, IPv4 address and port.
These entries are available to the account audit and are excluded from subscription rendering.

The **fleet-balances** Actions workflow checks inventoried HOSTKEY, Timeweb and IPRoyal
accounts hourly. For Timeweb and IPRoyal, edit the encrypted token file locally
from the repository root:

```bash
sops edit state/billing-tokens.enc.yaml
```

Set `TIMEWEB_API_TOKEN` and `IPROYAL_API_TOKEN` in the editor, save, then commit
and push the encrypted file. The next hourly check reads the tokens. A nonempty
environment variable with the same name takes precedence. SOPS uses the operator’s existing personal age key for editing this file. Actions
uses its own `AGE_KEY` secret. Only their public recipients belong in Git.

HOSTKEY uses `HOSTKEY_BILLING_API_KEY` and `HOSTKEY_BILLING_BASE_URL` from Actions
secrets. The job uses the existing `AGE_KEY` to update the encrypted
`state/accounts.enc.yaml` on the dedicated `balance-state` branch. The public
workflow summary displays aggregate account and alert counts.

Run `uv run outpost accounts report` locally with the inventory age key to read
the latest account access, resource matches, wallet readings and notifications.
The first insufficient reading opens an alert. Funding the next renewal, or seven
days of Timeweb charges, records a recovery. A failed poll retains the last
successful reading and its timestamp. Missing renewal data leaves an open alert in place.
For an independent first local check, run
`uv run outpost accounts check --initialize --state-file state/pilot-private/accounts.enc.yaml`.
Use the same path with `accounts report --state-file` to inspect that local history.

### Telegram balance alerts

In `sops edit state/billing-tokens.enc.yaml`, set `TELEGRAM_BOT_TOKEN` to the
BotFather token and `TELEGRAM_CHAT_ID` to the destination chat ID. Start a private
chat with the bot, or add it to the destination group with permission to post.
Commit and push the encrypted file. The hourly **fleet-balances** workflow sends
pending low-balance and recovery events, including the existing alert history.
To deliver immediately, run `gh workflow run accounts.yml --ref main`.

Each acknowledged message gets a receipt in the encrypted balance history.
A failed send leaves that event pending for the next run. If Telegram accepts a
message and the receipt is lost before it can be persisted, a retry can deliver
the message again.

## 24/7 Watchdog (`k8s-prod`) & macOS Menubar (`OutpostBar.app`)

The always-on watchdog (`outpost/watchdog_daemon.py` + `outpost/watchdog_core.py`) runs
in `k8s-prod` (`namespace: outpost`) using stdlib Python mounted from GitOps ConfigMaps.
It checks proxy health every 5 minutes, polls Timeweb/HOSTKEY/IPRoyal billing every 15 minutes,
maintains a live pinned status message in Telegram with interactive payment/snooze buttons,
and exposes token-gated HTTP endpoints (`/watchdog/<token>/status`, `/mac-report`, `/refresh`)
on `https://outpost.dirtyinfra.xyz/watchdog/...`.

Sync credentials and watchdog code to the local `k8s` GitOps checkout and Mac client config:

```bash
uv run outpost watchdog sync-k8s
```

Legacy GitHub Actions Telegram delivery in `.github/workflows/accounts.yml` is gated behind
repository variable `OUTPOST_GHA_TELEGRAM == 'true'` so the `k8s-prod` bot does not duplicate alerts
while the `balance-state` branch keeps archiving hourly encrypted readings.

Build and install the native SwiftUI menu bar app (`/Applications/OutpostBar.app`), which merges
`k8s-prod` status with live `surge-cli` RU checks and falls back locally before k8s deployment:

```bash
uv run outpost menubar install
uv run outpost menubar render --json
```
