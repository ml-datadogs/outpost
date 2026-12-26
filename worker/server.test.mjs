import { strict as assert } from "node:assert";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import worker from "./src/index.js";

const entrypoint = fileURLToPath(new URL("./server.mjs", import.meta.url));
const token = "a".repeat(64);
const feed = Buffer.from("socks://test@proxy.example:1080#Test").toString("base64");
const tvFeed = Buffer.from("vless://test@example.com:2053#TV").toString("base64");
const providerId = "Test1234";
const profile = { backgroundColors: ["#101C2CFF", "#14283DFF"], buttonColor: "#54DEC7FF" };
const routing = {
  Name: "Outpost Split — РФ",
  GlobalProxy: "true",
  DirectSites: ["geosite:category-ru"],
  DirectIp: ["geoip:ru"],
  DomainStrategy: "IPIfNonMatch",
};

async function start(t, body = feed, tvBody = undefined, files = {}, origin = "", settings = {}) {
  const directory = await mkdtemp(join(tmpdir(), "outpost-server-"));
  t.after(() => rm(directory, { recursive: true }));
  const writes = body === null ? [] : [
    writeFile(join(directory, "token"), token),
    writeFile(join(directory, "happ"), body),
  ];
  for (const [name, contents] of Object.entries(files)) {
    writes.push(writeFile(join(directory, name), contents));
  }
  if (tvBody !== undefined) {
    writes.push(writeFile(join(directory, "happ-tv"), tvBody));
  }
  await Promise.all(writes);
  const child = spawn(process.execPath, [entrypoint], {
    env: {
      ...process.env,
      OUTPOST_SECRET_DIR: directory,
      OUTPOST_BIND_ADDRESS: "127.0.0.1",
      OUTPOST_POOL_DIR: directory,
      OUTPOST_POOL_REVISION: "",
      PORT: "0",
      HAPP_PROVIDER_ID: providerId,
      HAPP_COLOR_PROFILE: JSON.stringify(profile, null, 2),
      HAPP_ROUTING_PROFILE: JSON.stringify(routing, null, 2),
      OUTPOST_SUB_ORIGIN: origin,
      ...settings,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  const exited = once(child, "close");
  t.after(async () => {
    child.kill();
    await exited;
  });
  const logs = [];
  child.stdout.on("data", (chunk) => logs.push(chunk.toString()));
  child.stderr.on("data", (chunk) => logs.push(chunk.toString()));
  return { child, exited, logs };
}

test("serves only the private Happ feed without logging its URL", async (t) => {
  const { child, exited, logs } = await start(t);
  const port = await Promise.race([
    once(child.stdout, "data").then(([line]) => Number(line.toString().trim().split(" ").at(-1))),
    exited.then(() => assert.fail(logs.join(""))),
  ]);
  const origin = `http://127.0.0.1:${port}`;
  const response = await fetch(`${origin}/${token}/happ`);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("profile-title"), "Outpost");
  assert.equal(response.headers.get("providerid"), providerId);
  assert.equal(response.headers.get("color-profile"), JSON.stringify(profile));
  const routingHeader = response.headers.get("routing");
  assert.match(routingHeader, /^happ:\/\/routing\/onadd\//);
  const encodedProfile = routingHeader.slice("happ://routing/onadd/".length);
  assert.deepEqual(JSON.parse(Buffer.from(encodedProfile, "base64").toString("utf8")), routing);
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(await response.text(), feed);

  const head = await fetch(`${origin}/${token}/happ`, { method: "HEAD" });
  assert.equal(head.headers.get("profile-title"), "Outpost");
  assert.equal(head.headers.get("providerid"), providerId);
  assert.equal(head.headers.get("color-profile"), JSON.stringify(profile));
  assert.equal(head.headers.get("routing"), routingHeader);
  assert.equal(await head.text(), "");
  for (const [path, status, method] of [
    ["/wrong/happ", 403, "GET"],
    [`/${token}/fallback`, 404, "GET"],
    [`/${token}/happ`, 405, "POST"],
  ]) {
    const rejected = await fetch(origin + path, { method });
    assert.equal(rejected.status, status);
    assert.equal(rejected.headers.get("profile-title"), null);
    assert.equal(rejected.headers.get("providerid"), null);
    assert.equal(rejected.headers.get("color-profile"), null);
    assert.equal(rejected.headers.get("routing"), null);
    assert.ok(!(await rejected.text()).includes(feed));
  }
  child.kill();
  await exited;
  assert.ok(!logs.join("").includes(token));
  assert.ok(!logs.join("").includes(feed));
});

test("omits the Provider ID for unconfigured Happ feeds and other clients", async () => {
  const env = { SUB_TOKEN: token, SUBS: { async get() { return feed; } } };
  for (const [route, id] of [["happ", undefined], ["happ", "invalid id"], ["surge", providerId]]) {
    const response = await worker.fetch(new Request(`https://test.local/${token}/${route}`), {
      ...env,
      HAPP_PROVIDER_ID: id,
      HAPP_COLOR_PROFILE: JSON.stringify(profile),
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("providerid"), null);
    assert.equal(response.headers.get("color-profile"), null);
  }
});

test("accepts an explicit theme reset and ignores malformed profiles", async () => {
  const request = new Request(`https://test.local/${token}/happ`);
  const env = {
    SUB_TOKEN: token,
    HAPP_PROVIDER_ID: providerId,
    SUBS: { async get() { return feed; } },
  };
  for (const [color, expected] of [
    ["resetcolors", "resetcolors"],
    ["[", null],
    ["null", null],
    ["[]", null],
    ['{"color":"🧭"}', null],
  ]) {
    const response = await worker.fetch(request, { ...env, HAPP_COLOR_PROFILE: color });
    assert.equal(response.headers.get("color-profile"), expected);
    assert.equal(await response.text(), feed);
  }
});

test("does not start with an empty feed", async (t) => {
  const { exited, logs } = await start(t, "");
  assert.equal((await exited)[0], 1);
  assert.match(logs.join(""), /nonempty Happ feed/);
});

test("keeps the feed usable with absent, invalid, or disabled routing", async () => {
  const env = { SUB_TOKEN: token, SUBS: { async get() { return feed; } } };
  const request = new Request(`https://test.local/${token}/happ`);
  for (const value of [undefined, "[", "null", "{}", '{"Name":"Split","DirectIp":"geoip:ru"}', "happ://routing/off"]) {
    const response = await worker.fetch(request, { ...env, HAPP_ROUTING_PROFILE: value });
    assert.equal(response.headers.get("routing"), value === "happ://routing/off" ? value : null);
    assert.equal(await response.text(), feed);
  }
  const surge = await worker.fetch(new Request(`https://test.local/${token}/surge`), {
    ...env, HAPP_ROUTING_PROFILE: JSON.stringify(routing),
  });
  assert.equal(surge.headers.get("routing"), null);
});

test("serves happ-tv with Android TV per-app split headers and isolates happ", async (t) => {
  const { child, exited, logs } = await start(t, feed, tvFeed);
  const port = await Promise.race([
    once(child.stdout, "data").then(([line]) => Number(line.toString().trim().split(" ").at(-1))),
    exited.then(() => assert.fail(logs.join(""))),
  ]);
  const origin = `http://127.0.0.1:${port}`;

  const tvRes = await fetch(`${origin}/${token}/happ-tv`);
  assert.equal(tvRes.status, 200);
  assert.equal(tvRes.headers.get("profile-title"), "Outpost TV");
  assert.equal(tvRes.headers.get("profile-update-interval"), "1");
  assert.equal(tvRes.headers.get("providerid"), providerId);
  assert.equal(tvRes.headers.get("per-app-proxy-mode"), "on");
  assert.equal(tvRes.headers.get("per-app-proxy-list-set"), "org.smarttube.stable,top.rootu.lampa");
  assert.equal(tvRes.headers.get("app-auto-start"), "1");
  assert.equal(tvRes.headers.get("subscription-autoconnect"), "1");
  assert.equal(tvRes.headers.get("subscription-autoconnect-type"), "lowestdelay");
  assert.equal(tvRes.headers.get("routing"), "happ://routing/off");
  assert.equal(await tvRes.text(), tvFeed);

  const phoneRes = await fetch(`${origin}/${token}/happ`);
  assert.equal(phoneRes.status, 200);
  assert.equal(phoneRes.headers.get("profile-title"), "Outpost");
  assert.equal(phoneRes.headers.get("per-app-proxy-mode"), null);
  assert.equal(phoneRes.headers.get("per-app-proxy-list-set"), null);
  assert.equal(phoneRes.headers.get("app-auto-start"), null);
  assert.match(phoneRes.headers.get("routing"), /^happ:\/\/routing\/onadd\//);
  assert.equal(await phoneRes.text(), feed);

  child.kill();
  await exited;
  assert.ok(!logs.join("").includes(token));
  assert.ok(!logs.join("").includes(tvFeed));
});

test("returns 404 for happ-tv when feed is absent and omits invalid TV packages", async (t) => {
  const { child, exited, logs } = await start(t, feed);
  const port = await Promise.race([
    once(child.stdout, "data").then(([line]) => Number(line.toString().trim().split(" ").at(-1))),
    exited.then(() => assert.fail(logs.join(""))),
  ]);
  const missing = await fetch(`http://127.0.0.1:${port}/${token}/happ-tv`);
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get("per-app-proxy-mode"), null);
  child.kill();
  await exited;

  const invalidPkg = await worker.fetch(new Request(`https://test.local/${token}/happ-tv`), {
    SUB_TOKEN: token,
    HAPP_PROVIDER_ID: providerId,
    HAPP_TV_PACKAGES: "bad package name!",
    SUBS: { async get(kind) { return kind === "happ-tv" ? tvFeed : null; } },
  });
  assert.equal(invalidPkg.status, 200);
  assert.equal(invalidPkg.headers.get("per-app-proxy-mode"), null);
  assert.equal(invalidPkg.headers.get("per-app-proxy-list-set"), null);
  assert.equal(invalidPkg.headers.get("subscription-autoconnect"), "1");
});

const family = "b".repeat(64);
const sibling = "c".repeat(64);
const tv = "d".repeat(64);
const personal = "e".repeat(64);
const debug = "f".repeat(64);
const scoped = JSON.stringify({ family: [family, sibling], tv: [tv], personal: [personal], debug: [debug] });
const requestFor = (key, kind, method = "GET") => new Request(`https://test.invalid/${key}/${kind}`, { method });

test("only scoped credentials authorize their grouped feeds and cannot select another role", async () => {
  const reads = [];
  const env = {
    SUB_TOKEN: token, POOL_TOKENS: scoped, HAPP_ROUTING_PROFILE: JSON.stringify(routing),
    HAPP_PROVIDER_ID: providerId,
    SUBS: { async get(key) { reads.push(key); return "example"; } },
  };
  for (const [key, role] of [[family, "family"], [sibling, "family"], [tv, "tv"],
                            [personal, "personal"], [debug, "debug"]]) {
    for (const kind of ["stash", "happ-json"]) {
      const response = await worker.fetch(requestFor(key, kind), env);
      assert.equal(response.status, 200);
      assert.equal(reads.pop(), `${kind}-${role}`);
      assert.equal(response.headers.get("cache-control"), "no-store");
      assert.equal(response.headers.get("routing"), null);
      assert.equal(response.headers.get("subscription-auto-update-enable"), kind === "happ-json" ? "1" : null);
      const isTV = kind === "happ-json" && role === "tv";
      assert.equal(response.headers.get("app-auto-start"), isTV ? "1" : null);
      assert.equal(response.headers.get("per-app-proxy-mode"), isTV ? "on" : null);
    }
    for (const kind of ["surge", "happ", "happ-tv", "fallback", "stash-personal", "happ-json-debug"]) {
      const denied = await worker.fetch(requestFor(key, kind), env);
      assert.equal(denied.status, 403);
    }
  }
  for (const kind of ["stash", "happ-json"]) {
    for (const key of [token, "unknown"]) {
      assert.equal((await worker.fetch(requestFor(key, kind), env)).status, 403);
    }
    assert.equal((await worker.fetch(requestFor(family, kind, "POST"), env)).status, 405);
  }
  assert.equal(reads.length, 0);
  env.POOL_TOKENS = JSON.stringify({family: [sibling]});
  assert.equal((await worker.fetch(requestFor(family, "stash"), env)).status, 403);
  assert.equal((await worker.fetch(requestFor(sibling, "stash"), env)).status, 200);
});

test("scoped credentials fail closed for bad config, duplicates, collisions and missing files", async () => {
  for (const raw of ["{", "[]", "null", undefined, JSON.stringify({family: [family, "short"]}),
                     JSON.stringify({family: [family,token]}), JSON.stringify({family: family}),
                     JSON.stringify({family: [family], personal: [family]}), JSON.stringify({admin: [family]})]) {
    const response = await worker.fetch(requestFor(family, "stash"), {SUB_TOKEN: token, POOL_TOKENS: raw});
    assert.equal(response.status, 403);
  }
  for (const body of [null, "", "   "]) {
    const response = await worker.fetch(requestFor(family, "stash"), {
      SUB_TOKEN: token, POOL_TOKENS: scoped, SUBS: {async get() {return body;}},
    });
    assert.equal(response.status,404);
  }
});

test("Stash subscription refresh URL uses only a configured HTTPS origin", async () => {
  const env = {POOL_TOKENS: scoped, SUBS: {async get() { return "fixture"; }}};
  const get = origin => worker.fetch(requestFor(family, "stash"), {...env, OUTPOST_SUB_ORIGIN: origin});
  assert.equal(await (await get(undefined)).text(), "fixture");
  for (const origin of ["http://subs.invalid", "https://subs.invalid/path", "not-a-url", "https://user@subs.invalid"]) {
    const response = await get(origin);
    assert.equal(response.status, 503);
    assert.equal(await response.text(), "");
  }
});

test("private Node server serves only mounted files, including standalone grouped deployments", async t => {
  const files = {"pool-tokens.json": scoped, "happ-json-family": "[]", "stash-family": "fixture",
                 "stash-personal": "private"};
  const { child, exited, logs } = await start(t, null, undefined, files, "https://subs.invalid");
  const port = await Promise.race([
    once(child.stdout, "data").then(([line]) => Number(line.toString().trim().split(" ").at(-1))),
    exited.then(() => assert.fail(logs.join(""))),
  ]);
  const get = (kind, method="GET") => fetch(`http://127.0.0.1:${port}/${family}/${kind}`,{method});
  const stash = await get("stash");
  assert.match(stash.headers.get("content-type"), /^application\/yaml/);
  assert.ok((await stash.text()) === `#SUBSCRIBED https://subs.invalid/${family}/stash\nfixture`);
  const happ = await get("happ-json");
  assert.match(happ.headers.get("content-type"), /^application\/json/);
  assert.equal(happ.headers.get("routing"), null);
  assert.equal(happ.headers.get("providerid"), providerId);
  assert.equal(await happ.text(), "[]");
  assert.equal(await (await get("stash","HEAD")).text(), "");
  assert.equal((await get("happ")).status,403);
  assert.equal((await get("stash-personal")).status,404);
  assert.equal((await fetch(`http://127.0.0.1:${port}/${tv}/happ-json`)).status,404);
  child.kill();
  await exited;
  assert.ok(!logs.join("").includes(family));
  assert.ok(!logs.join("").includes("fixture"));
});

test("only serves a complete matching revision alongside the legacy mounts", async (t) => {
  const pools = await mkdtemp(join(tmpdir(), "outpost-roles-"));
  t.after(() => rm(pools, { recursive: true }));
  const settings = { OUTPOST_POOL_DIR: pools, OUTPOST_POOL_REVISION: "v2" };
  const launch = () => start(t, feed, tvFeed, {}, "", settings);
  const write = (key, value) => writeFile(join(pools, key), value);
  await write("pool-tokens.json", JSON.stringify({ family: [family] }));
  await write("pool-revision", "v1");
  const stale = await launch();
  assert.equal((await stale.exited)[0], 1);
  assert.match(stale.logs.join(""), /revision is not ready/);
  await write("pool-revision", "v2");
  await write("happ-json-family", "[]");
  const incomplete = await launch();
  assert.equal((await incomplete.exited)[0], 1);
  assert.match(incomplete.logs.join(""), /Incomplete/);
  await write("stash-family", "fixture");
  const { child, exited, logs } = await launch();
  const port = await Promise.race([
    once(child.stdout, "data").then(([line]) => Number(line.toString().trim().split(" ").at(-1))),
    exited.then(() => assert.fail(logs.join(""))),
  ]);
  const get = (key, kind) => fetch(`http://127.0.0.1:${port}/${key}/${kind}`);
  assert.equal(await (await get(family, "stash")).text(), "fixture");
  assert.equal(await (await get(token, "happ-tv")).text(), tvFeed);
  assert.equal((await get(family, "happ")).status, 403);
  assert.equal((await get(token, "happ-json")).status, 403);
  child.kill();
  await exited;
  for (const lines of [stale.logs, incomplete.logs, logs]) {
    assert.ok(!lines.join("").includes(family));
  }
});
