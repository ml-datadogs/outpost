# Subscription delivery

For **one choice per country** on a phone or one automatic choice on TV,
see [Happ JSON and Stash](country-pools.md). These feeds have separate device
tokens and require manual publication. Existing subscriptions keep their URLs.

## Kubernetes and Android TV

Run `uv run outpost render --happ --happ-tv --out dist-subs` to create
separate private files for the two Happ feeds. Review the output before
updating GitOps. An empty render preserves a previously written Happ file.
The TV feed excludes residential SOCKS5. The Node server returns 404
for a missing TV feed. See [Happ setup](../networking/happ.md#private-kubernetes-feed).

The [image workflow](../../.github/workflows/happ-image.yml) tests the Node
server and publishes an image to GHCR on tags matching `happ-server-v*`.
Deployment is managed separately in GitOps.

## Subscription URL (Cloudflare Worker)

The subscription holds live credentials, so it is served from a **token-gated** Worker.

```bash
cd worker
npm install
npx wrangler kv namespace create SUBS     # paste the id into wrangler.toml
npx wrangler secret put SUB_TOKEN          # use the same value as OUTPOST_SUB_TOKEN
npx wrangler deploy
cd ..
```

URLs (replace host + token):

- Surge: `https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/surge`
- Happ:  `https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/happ`
- Emergency public configs (tier 3, [fallbacks](../networking/fallbacks.md)):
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

## Scheduled publication

[Subscription publishing](../../.github/workflows/monitor.yml) reads the committed
inventory every 15 minutes, on relevant pushes and on manual runs. It skips
uploading empty Happ feeds. [Fallback sync](../../.github/workflows/fallback.yml)
fetches and validates public bundles every six hours. Both workflows require
the repository variable `CF_OK=true` to write to Cloudflare KV.

Configure `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` and `KV_NAMESPACE_ID`
as repository secrets for publishing. Inventory rendering also requires
`AGE_KEY` and optionally uses `OUTPOST_AI_PROXY_URL`. Inventory updates happen
separately through [fleet operations](fleet.md).

## Security

- The subscription contains live credentials → keep `SUB_TOKEN` secret; rotating it
  invalidates all clients.
- `state/inventory.yaml` (plaintext) is gitignored; commit only `inventory.enc.yaml`.
- Never commit `.env`, SSH private keys, or the age key.
