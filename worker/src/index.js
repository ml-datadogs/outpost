/**
 * Outpost subscription Worker.
 *
 * Serves token-gated subscriptions for Surge, Happ and Stash:
 *   GET /<SUB_TOKEN>/surge          -> Surge-format proxy list (Hysteria2 + Trojan)
 *   GET /<SUB_TOKEN>/happ           -> base64 share-link bundle (Hysteria2 + Trojan + Reality)
 *   GET /<SUB_TOKEN>/happ-tv        -> base64 share-link bundle for Android TV (no residential SOCKS5)
 *   GET /<SUB_TOKEN>/fallback       -> tier-3 public configs mirror (untrusted exits!)
 *   GET /<SUB_TOKEN>/fallback-white -> same, whitelist-regime variant
 *   GET /<scoped token>/happ-json or /stash -> only the token's assigned profile
 *
 * The legacy KV keys match the path kinds. The operator publishes grouped feeds
 * under <kind>-<profile>. Only POOL_TOKENS determines the profile.
 */
const DEFAULT_TV_PACKAGES = "org.smarttube.stable,top.rootu.lampa";
const PROFILES = ["family", "tv", "personal", "debug"];

// Each device can be revoked independently. Never accept a legacy key as a scoped key.
export function poolTokens(raw, legacy) {
  const tokens = new Map();
  if (raw === undefined) return tokens;
  try {
    const config = JSON.parse(raw);
    if (!config || typeof config !== "object" || Array.isArray(config)) return null;
    for (const [profile, keys] of Object.entries(config)) {
      if (!PROFILES.includes(profile) || !Array.isArray(keys)) return null;
      for (const key of keys) {
        if (typeof key !== "string" || !/^[a-f0-9]{64}$/.test(key) || key === legacy || tokens.has(key)) {
          return null;
        }
        tokens.set(key, profile);
      }
    }
    return tokens;
  } catch {
    return null;
  }
}

function stashPrefix(origin, token) {
  // Never send a bearer token to a host derived from an incoming request header.
  if (!origin) return "";
  const url = new URL(origin);
  if (url.protocol !== "https:" || url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("Invalid subscription origin");
  }
  return `#SUBSCRIBED ${url.origin}/${token}/stash\n`;
}

const PACKAGE_LIST_RE =
  /^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+(?:,[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)*$/;

function tvPackagesHeader(value) {
  if (value === undefined) return DEFAULT_TV_PACKAGES;
  if (typeof value !== "string") return;
  const trimmed = value.trim();
  if (PACKAGE_LIST_RE.test(trimmed)) return trimmed;
}

function colorProfileHeader(value) {
  if (typeof value !== "string") return;
  if (value.trim() === "resetcolors") return "resetcolors";

  try {
    const profile = JSON.parse(value);
    if (!profile || typeof profile !== "object" || Array.isArray(profile)) return;
    const json = JSON.stringify(profile);
    if (/^[\x20-\x7E]+$/.test(json)) return json;
  } catch {
    // A misconfigured theme should not prevent clients from downloading the feed.
  }
}

function routingHeader(value) {
  if (typeof value !== "string") return;
  if (value.trim() === "happ://routing/off") return "happ://routing/off";

  try {
    const profile = JSON.parse(value);
    if (typeof profile?.Name !== "string" || !profile.Name.trim()) return;
    for (const key of ["DirectSites", "DirectIp", "ProxySites", "ProxyIp", "BlockSites", "BlockIp"]) {
      const rules = profile[key];
      if (rules !== undefined && !(Array.isArray(rules) && rules.every(rule => typeof rule === "string"))) return;
    }
    const bytes = new TextEncoder().encode(JSON.stringify(profile));
    const binary = Array.from(bytes, byte => String.fromCharCode(byte)).join("");
    return "happ://routing/onadd/" + btoa(binary);
  } catch {
    // Keep the server list available if the routing configuration is invalid.
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const parts = url.pathname.split("/").filter(Boolean);

    if (parts.length !== 2) {
      return new Response("not found\n", { status: 404 });
    }
    const [token, kind] = parts;

    const grouped = kind === "happ-json" || kind === "stash";
    const tokens = poolTokens(env.POOL_TOKENS, env.SUB_TOKEN);
    const profile = tokens?.get(token);
    if (!tokens || (grouped ? !profile : !env.SUB_TOKEN || token !== env.SUB_TOKEN)) {
      return new Response("forbidden\n", { status: 403 });
    }
    if (!grouped && !["surge", "happ", "happ-tv", "fallback", "fallback-white"].includes(kind)) {
      return new Response("not found\n", { status: 404 });
    }
    if (!["GET", "HEAD"].includes(request.method)) {
      return new Response(null, { status: 405, headers: { allow: "GET, HEAD" } });
    }

    let body = await env.SUBS.get(grouped ? `${kind}-${profile}` : kind);
    if (body === null || (grouped && !body?.trim())) {
      return new Response("no subscription published yet\n", { status: 404 });
    }

    const headers = {
      "content-type": "text/plain; charset=utf-8",
      "cache-control": "no-store",
    };
    if (kind === "surge") {
      headers["content-disposition"] = 'inline; filename="outpost.conf"';
    }
    if (kind === "stash") {
      headers["content-type"] = "application/yaml; charset=utf-8";
      try {
        body = stashPrefix(env.OUTPOST_SUB_ORIGIN, token) + body;
      } catch {
        return new Response(null, { status: 503 });
      }
    }
    if (kind === "happ" || kind === "happ-tv" || kind === "happ-json") {
      const tv = kind === "happ-tv" || profile === "tv";
      headers["profile-title"] = tv ? "Outpost TV" : "Outpost";
      if (kind === "happ-json") {
        headers["content-type"] = "application/json; charset=utf-8";
        headers["profile-title"] = `Outpost ${profile === "tv" ? "TV" : profile}`;
      }
      if (tv || grouped) {
        headers["profile-update-interval"] = "1";
      }
      // Full Xray configurations carry their own rules, independent of the legacy split header.
      if (!grouped) {
        const routing =
          kind === "happ-tv"
            ? env.HAPP_TV_ROUTING_PROFILE !== undefined
              ? routingHeader(env.HAPP_TV_ROUTING_PROFILE)
              : "happ://routing/off"
            : routingHeader(env.HAPP_ROUTING_PROFILE);
        if (routing) headers.routing = routing;
      }
      if (typeof env.HAPP_PROVIDER_ID === "string" && /^[A-Za-z0-9]{8}$/.test(env.HAPP_PROVIDER_ID)) {
        headers.providerid = env.HAPP_PROVIDER_ID;
        const colors = colorProfileHeader(env.HAPP_COLOR_PROFILE);
        if (colors) headers["color-profile"] = colors;
        if (tv || grouped) {
          headers["subscription-auto-update-enable"] = "1";
          headers["subscription-auto-update-open-enable"] = "1";
        }
        if (tv) {
          const tvApps = tvPackagesHeader(env.HAPP_TV_PACKAGES);
          if (tvApps) {
            headers["per-app-proxy-mode"] = "on";
            headers["per-app-proxy-list-set"] = tvApps;
          }
          headers["app-auto-start"] = "1";
          headers["subscription-ping-onopen-enabled"] = "1";
          headers["ping-type"] = "proxy";
          headers["check-url-via-proxy"] = "https://cp.cloudflare.com/generate_204";
          headers["subscriptions-sort-type"] = "ping";
          headers["subscription-autoconnect"] = "1";
          headers["subscription-autoconnect-type"] = "lowestdelay";
        }
      }
    }
    return new Response(request.method === "HEAD" ? null : body, { headers });
  },
};
