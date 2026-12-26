import { existsSync, readFileSync } from "node:fs";
import { createServer } from "node:http";

import worker, { poolTokens } from "./src/index.js";

const secretDirectory = process.env.OUTPOST_SECRET_DIR ?? "/run/outpost";
const poolDirectory = process.env.OUTPOST_POOL_DIR ?? secretDirectory;
function secret(name, directory = secretDirectory) {
  const path = `${directory}/${name}`;
  return existsSync(path) ? readFileSync(path, "utf8").trim() : undefined;
}

const token = secret("token");
const feed = secret("happ");
const rawTokens = secret("pool-tokens.json", poolDirectory);
const tokens = poolTokens(rawTokens, token);
if (!tokens) throw new Error("Invalid or conflicting pool tokens");
// GitOps can roll a pod before the SOPS operator has refreshed the mounted Secret.
// Wait for the matching revision before accepting traffic on the new pod.
const revision = process.env.OUTPOST_POOL_REVISION;
if (revision && (secret("pool-revision", poolDirectory) !== revision || !tokens.size)) {
  throw new Error("Subscription revision is not ready");
}
if ((token !== undefined || feed !== undefined || !tokens.size) && (!/^[a-f0-9]{64}$/.test(token) || !feed)) {
  throw new Error("A 64-character hex token and a nonempty Happ feed are required");
}
const feeds = new Map([["happ", feed], ["happ-tv", secret("happ-tv")]]);
for (const profile of new Set(tokens.values())) {
  for (const kind of ["happ-json", "stash"]) {
    const key = `${kind}-${profile}`;
    const body = secret(key, poolDirectory);
    if (revision && !body) throw new Error("Incomplete subscription revision");
    feeds.set(key, body);
  }
}

const env = {
  HAPP_COLOR_PROFILE: process.env.HAPP_COLOR_PROFILE,
  HAPP_PROVIDER_ID: process.env.HAPP_PROVIDER_ID,
  HAPP_ROUTING_PROFILE: process.env.HAPP_ROUTING_PROFILE,
  HAPP_TV_PACKAGES: process.env.HAPP_TV_PACKAGES,
  HAPP_TV_ROUTING_PROFILE: process.env.HAPP_TV_ROUTING_PROFILE,
  SUB_TOKEN: token,
  POOL_TOKENS: rawTokens,
  OUTPOST_SUB_ORIGIN: process.env.OUTPOST_SUB_ORIGIN,
  SUBS: {
    async get(kind) {
      return feeds.get(kind) || null;
    },
  },
};

const server = createServer(async (request, response) => {
  try {
    const url = new URL(`http://outpost.local${request.url}`);
    if (!/^\/[^/]+\/(?:happ(?:-tv|-json)?|stash)$/.test(url.pathname)) {
      response.writeHead(404).end();
      return;
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      response.writeHead(405, { allow: "GET, HEAD" }).end();
      return;
    }
    const result = await worker.fetch(new Request(url, { method: request.method }), env);
    response.writeHead(result.status, Object.fromEntries(result.headers));
    response.end(request.method === "HEAD" ? undefined : await result.text());
  } catch {
    response.writeHead(500).end();
  }
});

server.listen(Number(process.env.PORT ?? 8080), process.env.OUTPOST_BIND_ADDRESS ?? "0.0.0.0", () => {
  console.log(`Outpost Happ server listening on port ${server.address().port}`);
});

process.on("SIGTERM", () => server.close());
