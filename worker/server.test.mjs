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

async function start(t, body = feed, tvBody = undefined) {
  const directory = await mkdtemp(join(tmpdir(), "outpost-server-"));
  t.after(() => rm(directory, { recursive: true }));
  const writes = [
    writeFile(join(directory, "token"), token),
    writeFile(join(directory, "happ"), body),
  ];
  if (tvBody !== undefined) {
    writes.push(writeFile(join(directory, "happ-tv"), tvBody));
  }
  await Promise.all(writes);
  const child = spawn(process.execPath, [entrypoint], {
    env: {
      ...process.env,
      OUTPOST_SECRET_DIR: directory,
      PORT: "0",
      HAPP_PROVIDER_ID: providerId,
      HAPP_COLOR_PROFILE: JSON.stringify(profile, null, 2),
      HAPP_ROUTING_PROFILE: JSON.stringify(routing, null, 2),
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
