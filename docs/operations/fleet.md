# Fleet operations

For an optional second hop, set `OUTPOST_AI_PROXY_URL` (Static Residential / ISP SOCKS5) so
AI & billing domains exit via a clean residential ASN — see
[ai-clean-network.md](../networking/ai-clean-network.md).

## Protocols

Each node runs **sing-box** (Hy2 + Trojan) and **Xray-core** (Reality for Happ):

| Protocol | Transport | Server | Surge | Happ | Notes |
|---|---|---|---|---|---|
| Hysteria 2 | UDP/QUIC | sing-box :443 | yes | yes | Often blocked on RU UDP paths |
| Trojan | TCP/TLS | sing-box :8443 | yes | yes | Often DPI’d on RU TCP paths |
| VLESS + Reality | TCP | **Xray** :2053 + :443 | no | yes | **Primary for Happ** — see [happ.md](../networking/happ.md) |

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
the emergency tier below that — see [fallbacks.md](../networking/fallbacks.md).

### Parked providers

The registry sets HOSTKEY `policy_ok: false`, excluding new automated
allocations. Existing adopted nodes can still render when eligible.
The separate billing workflow can use HOSTKEY credentials.

To enable new allocations, review the registry policy and configure the local provider credentials.

## Operator setup

Start with the [development setup](../development.md). Copy `.env.example`
to `.env` if the latter does not exist. Install SOPS and age and set
`SOPS_AGE_KEY_FILE` to the authorized private key. The encrypted inventory
requires a key matching an existing recipient. Generating a new key alone
does not grant access.

If needed, generate a new bootstrap SSH key in an unused location.

```bash
ssh-keygen -t ed25519 -f ~/.ssh/outpost_ed25519 -N ""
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
| `OUTPOST_DNS_ZONE` / `CLOUDFLARE_API_TOKEN` | per-node DNS + real certs — see [dns-tls.md](../networking/dns-tls.md) |
| `OUTPOST_TLS_DOMAIN` | legacy single-domain fallback (only one node can use it) |
| `OUTPOST_LAN_GATEWAY` / `OUTPOST_LAN_DNS` | for the route-bypass probe |

## Usage

Run individual commands as needed. Provisioning can incur charges.
Adoption and recertification modify servers. Rotation with `--reap` and
`destroy` can remove instances. Review the target before each operation.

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
uv run outpost adopt --ip 192.0.2.1 --country KZ
uv run outpost adopt --provider iphoster --ip 192.0.2.1 --country DE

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

## Mac agent

`uv run python agent/probe.py` updates inventory health, checks registry
canaries and saves a private report to `state/probe-report.json`. Keep custom
`--report` paths outside the checkout or under an ignored directory.
With `--push` the agent commits only the registry and encrypted inventory
when they change, then pushes the current branch. Run it from a branch
with the intended upstream and review any existing local commits first.

## On-demand Happ pilot

Pilot nodes are ordered manually. Start with one HOSTKEY VM in Amsterdam and
qualify its assigned IP with Happ. MivoCloud in Chisinau is the next independent candidate. See the
[order and measurement notes](../research/happ-pilot.ru.md) and [pilot commands](pilot-operations.md).
The Mac runs probes only on request. The legacy TCP diagnostic remains available as
`uv run outpost probe`.
