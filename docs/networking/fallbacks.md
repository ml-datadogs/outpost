# Fallback tiers — when the fleet is not enough

Outpost’s managed fleet is tier 1. Operators can add their own backup servers
or keep a separate local copy of third-party lists.

| Tier | What | Trust | Automation |
|------|------|-------|------------|
| 1 | Outpost fleet (Vultr primary) | ours | provision + rotate tooling |
| 2 | Manual VPS on adopt-tier hosts (**iphoster**) | ours | adopt-only, no API |
| 3 | Public lists (**igareck/vpn-configs-for-russia**) | **untrusted exits** | manual local export only |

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

**Automatic sync is disabled.** The `fallback-sync` workflow was removed,
including both its six-hour schedule and its manual GitHub Actions trigger.
Outpost does not add third-party exits to managed subscriptions. Automatic
selection in Happ and Stash still uses the configured routes in each profile.

The optional local command `uv run outpost fallback` reads public lists from
[igareck/vpn-configs-for-russia](https://github.com/igareck/vpn-configs-for-russia)
and writes files under `dist-subs/`. It filters by link format and removes
duplicates. It cannot establish who runs a proxy or whether it is safe.
Keep these untrusted lists separate from personal and family profiles.

The legacy Cloudflare Worker still recognizes `fallback` and `fallback-white`
for compatibility. Previously stored KV entries may be stale. Retiring the
workflow leaves existing data untouched. The Kubernetes server does not
expose either path.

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
