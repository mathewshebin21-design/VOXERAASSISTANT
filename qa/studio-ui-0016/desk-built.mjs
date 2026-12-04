// Only local ports; verify the built Next app and whether the proxy touched its loopback stub.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { once } from "node:events";
import { setTimeout } from "node:timers/promises";

const requests = [];
const stub = createServer((req, res) => {
  requests.push([req.method, req.url]);
  res.writeHead(200, { "content-type": "application/json" });
  res.end(JSON.stringify({ localStub: true }));
}).listen(0, "127.0.0.1");
await once(stub, "listening");
const slot = createServer().listen(0, "127.0.0.1");
await once(slot, "listening");
const url = `http://127.0.0.1:${slot.address().port}`;
const port = String(slot.address().port);
await new Promise((resolve) => slot.close(resolve));
const next = spawn(process.execPath, ["node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", port], {
  env: { PATH: process.env.PATH, HOME: "/tmp", NEXT_TELEMETRY_DISABLED: "1", VOXERA_API_URL: `http://127.0.0.1:${stub.address().port}` },
});
const exited = once(next, "exit");
let stderr = "";
next.stderr.on("data", (chunk) => { stderr += chunk; });
const get = (path, init = {}) => fetch(url + path, { redirect: "manual", ...init });
const id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const base = `/api/v1/orgs/${id}`;
let cases = 0;

try {
  for (let n = 0; n < 30; n++) {
    if (await get("/start").then((r) => r.ok).catch(() => false)) break;
    await setTimeout(150);
  }
  for (const path of ["/flow/app/voice", "/flow/app/simulate", "/command/simulator", "/atelier/studio/rehearse"]) {
    for (const headers of [{}, { RSC: "1", "Next-Router-Prefetch": "1", cookie: "vx_at=synthetic" }]) {
      for (const qs of ["", "?voice=on&provider=true"]) {
        const res = await get(path + qs, { headers });
        assert.equal(res.status, 404, `${path} ${JSON.stringify(headers)}`);
        assert.equal(res.headers.get("permissions-policy"), "microphone=(), camera=()");
        assert.doesNotMatch(await res.text(), /use-voice-lab|voice-picker|use-simulator|Start microphone/);
        cases++;
      }
    }
    assert.equal((await get(`${path}/`)).status, 308);
    cases++;
  }
  for (const [method, path] of [
    ["POST", `${base}/live/brain`], ["POST", `${base}/l%69ve/tts`],
    ["POST", `${base}/live/setup-assistant`], ["GET", `${base}/live/greeting`],
    ["POST", `${base}/voice-sessions`], ["GET", `${base}/voice-sessions`],
    ["POST", `${base}/appointments`], ["POST", `${base}/cases`],
    ["POST", `${base}/usage-events`], ["POST", "/api/v1/worker/live/brain"],
  ]) {
    const res = await get(path, { method, headers: { "x-voxera-csrf": "1", cookie: "vx_at=synthetic" } });
    assert.equal(res.status, 404, `${method} ${path}`);
    cases++;
  }
  assert.deepEqual(requests, [], "denied proxy requests must not hit even the stub");
  const desk = await get("/flow/app/desk");
  assert.equal(desk.status, 200);
  const deskBody = await desk.text();
  assert.match(deskBody, /Staff Desk is unavailable/);
  assert.doesNotMatch(deskBody, /Customer phone|Acknowledge receipt|Team on the desk/);
  assert.match(deskBody, /href="\/flow\/app\/studio"/);
  const studio = await get("/flow/app/studio");
  assert.equal(studio.status, 200);
  assert.equal(studio.headers.get("permissions-policy"), "microphone=(), camera=()");
  const session = `${base}/agents/${id}/flow/sessions`;
  const allowed = await get(session, { method: "POST", headers: { "x-voxera-csrf": "1" }, body: "{}" });
  assert.deepEqual(await allowed.json(), { localStub: true });
  assert.deepEqual(requests, [["POST", session.replace(/^\/api/, "")]]);
  console.log(`${cases} built Next page/proxy denials plus Studio route and stub forwarding passed.`);
} catch (e) {
  console.error(stderr);
  throw e;
} finally {
  next.kill();
  await exited;
  await new Promise((resolve) => stub.close(resolve));
}
