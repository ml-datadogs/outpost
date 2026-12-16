# Fallback tiers — when the fleet is not enough

Outpost's own fleet is tier 1. This doc wires in two backup tiers so a full-fleet
blackout (e.g. a protocol-level RKN wave taking out every node at once) still leaves
a way out.

| Tier | What | Trust | Automation |
|------|------|-------|------------|
| 1 | Outpost fleet (Vultr primary) | ours | provision + rotate tooling |
| 2 | Manual VPS on adopt-tier hosts (**iphoster**) | ours | adopt-only, no API |
| 3 | Public tested configs (**igareck/vpn-configs-for-russia**) | **untrusted exits** | none (client-side subscription) |

---

## Tier 2 — iphoster (manual / adopt-tier)

[iphoster.net](https://iphoster.net) — IPhoster OÜ, Estonian jurisdiction, hosting
since 2005. Registered in `state/registry.yaml` as a **manual provider**: it has
**no provisioning API** (panel/WHMCS only), so `outpost provision` refuses it and
rotation never targets it. It exists for hand-ordered boxes brought in via `adopt`.

Why it's on the list:

- **Payment**: RU-friendly — RU card gateway, QIWI/Payeer-style wallets, and crypto
  (BTC/ETH/LTC). Passes the policy gate.
- **Cheap KVM VPS** (from ~128 ₽/mo), NVMe, locations DE/PL/FR/GB/US/CA.
- **Field-proven**: amnezia/xray stacks are known to run stably on their VPS.

Caveats (from reviews): the panel's location picker is unreliable — orders sometimes
land in a different country. **Verify the exit IP geolocation before adopting**; a
mislocated box may fail the non-RU gate or perform badly.

### Adopting an iphoster box

Order in the panel, note IP + root password, then:

```bash
uv run outpost adopt --provider iphoster --ip <ip> --country DE --password <root-pw>
```

The node lands in the inventory tagged `adopted`, gets the full sing-box + Xray
stack, and is rendered into both subscriptions like any managed node. Rotation
monitors it but will never try to destroy or replace it via API.

### If the box already runs amnezia / xray

An existing self-managed install (e.g. AmneziaVPN's xray container) **conflicts with
the outpost bootstrap**: both want 443, and outpost also claims 8443 + 2053. Two
options:

1. **Fresh VPS for outpost** (recommended): keep the amnezia box untouched as an
   out-of-band spare — its configs live in the Amnezia client, independent of our
   subscription pipeline. If outpost's whole pipeline is down, it still works.
2. **Take the box over**: `adopt` it and let bootstrap replace the stack. The old
   amnezia client configs die; the box becomes a normal outpost node.

Do **not** try to merge the two stacks on one box — port juggling around Reality's
dest/SNI handling breaks in non-obvious ways and is impossible to monitor cleanly.

---

## Tier 3 — public configs (igareck/vpn-configs-for-russia)

[github.com/igareck/vpn-configs-for-russia](https://github.com/igareck/vpn-configs-for-russia)
— a continuously maintained pool of **free public configs, auto-tested from inside
RU every ~2 hours**; dead/slow entries are pruned. Protocols: VLESS (primary),
Shadowsocks, Hysteria2, Trojan, VMess, plus Tor bridges (vanilla / obfs4 / webtunnel).

**This is a last-resort tier.** The exits are operated by unknown third parties:
assume the operator can see SNI/metadata and MITM anything not end-to-end encrypted.
Never touch banking, mail, or anything credentialed through tier 3 — use it to reach
messengers/news and to bootstrap repairs of tiers 1–2.

### Cloudflare mirror

CI ([.github/workflows/fallback.yml](../../.github/workflows/fallback.yml)) pulls the
upstream lists on a six-hour schedule and validates and deduplicates them with
`outpost fallback`. As of 2026-11-20 it skips Cloudflare KV writes because
`CF_OK` is unset. With publishing enabled, the same token-gated Worker can serve
the mirror at:

```text
https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/fallback          # normal (blacklist) mode
https://outpost-subs.<you>.workers.dev/<SUB_TOKEN>/fallback-white    # whitelist regime
```

Use the upstream links below while the hosted mirror is unverified. To fetch and
validate locally, run `uv run outpost fallback`. The workflow falls back to
jsDelivr if the GitHub download fails. When publishing is enabled, a failed or
empty fetch leaves the previously published KV values in place.

### Upstream URLs (direct, if the Worker itself is down)

Standard ("blacklist") mode, normal internet with blocked resources:

```text
https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/BLACK_VLESS_RUS_mobile.txt
https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/BLACK_VLESS_RUS.txt
https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/BLACK_SS+All_RUS.txt
```

Whitelist mode (for heavily filtered mobile networks where only allowlisted
IPs/domains pass — slower, but survives "white internet" shutdowns):

```text
https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/WHITE-CIDR-RU-all.txt
https://raw.githubusercontent.com/igareck/vpn-configs-for-russia/main/WHITE-SNI-RU-all.txt
```

Add the mirror as a **second subscription** in Happ next to the outpost one; keep
auto-update at 1–2 h and sort by real delay, not ping. Surge cannot consume these
(share-link format), which is fine — tier 3 is a mobile/emergency path.

If GitHub raw itself is blocked, the repo maintains mirrors (GitLab, Codeberg,
Gitea, SourceHut, Bitbucket) and proxy paths (GitHack, Yandex-translator wrapping) —
see the repo README for the current list. Tor bridges in `TOR-BRIDGES/` are the
floor below that.

## Отложенная идея · Обратный туннель из-за рубежа в РФ

Зарубежный узел первым устанавливает туннель с домашним узлом в России.
Затем домашний трафик может выходить в интернет через зарубежный узел.
По наблюдению автора, на его линии такое направление работало. [Исходное обсуждение на Reddit](https://www.reddit.com/r/AmneziaVPN/comments/1y1f6jn/)

**Статус на 21 ноября 2026 года.** Эксперимент отложен. Домашний роутер
сообщил WAN-адрес из диапазона `100.64.0.0/10` (CGNAT). Входящее
соединение из-за рубежа на нашей линии ещё не проверяли.

**Когда вернуться.** Если провайдер даст публичный IPv4 с входящим UDP
или пробросит UDP-порт, можно сравнить оба направления на тех же двух узлах.
Критерий успеха для обратного туннеля — скачать через него контрольный файл
и подтвердить зарубежный выходной IP.
