// Synthetic UI-only export check. Never connect this harness to a deployed app.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:net";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { setTimeout as sleep } from "node:timers/promises";
const modulePath = process.env.VOXERA_TEST_PLAYWRIGHT;
assert.ok(modulePath?.startsWith("/") && process.env.VOXERA_UI_USAGE_SCOPE === "disposable-loopback");
const { chromium } = createRequire(import.meta.url)(modulePath);
const host = "127.0.0.1";
const reserve = createServer().listen(0, host);
await once(reserve, "listening");
const port = reserve.address().port;
await new Promise((done) => reserve.close(done));
const origin = `http://${host}:${port}`;
const child = spawn(process.execPath, ["node_modules/next/dist/bin/next", "start", "-H", host, "-p", String(port)], {
  env: {
    PATH: process.env.PATH,
    HOME: process.env.HOME,
    VOXERA_API_URL: "http://127.0.0.1:9",
    NEXT_TELEMETRY_DISABLED: "1",
    NODE_USE_ENV_PROXY: "1",
    HTTP_PROXY: "http://127.0.0.1:9",
    HTTPS_PROXY: "http://127.0.0.1:9",
    NO_PROXY: "localhost,127.0.0.1",
  },
  stdio: ["ignore", "ignore", "inherit"],
});
const exit = once(child, "exit");
let browser;
try {
  for (let i = 0; ; i++) {
    if (await fetch(origin + "/flow/app/usage", { redirect: "manual", signal: AbortSignal.timeout(3000) }).then((r) => r.ok).catch(() => false)) break;
    assert.ok(i < 50 && child.exitCode === null, "preview failed to listen");
    await sleep(100);
  }
  browser = await chromium.launch({
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
  });
  const first = { id: "0a011871-8b19-4a36-b36c-4144d4bd26ca", name: "Fixture A" };
  const second = { id: "b47a7560-06ca-4910-b9d7-4ea50bcb2935", name: "Fixture B" };
  const empty = { call_minutes: "0", sms_messages: "0", llm_tokens: "0", tts_characters: "0" };
  const entry = (month, amount, events) => ({
    month, live: { ...empty, call_minutes: amount },
    simulated: { ...empty, call_minutes: events > 0 ? "2.5000" : "0" }, event_count: events,
  });
  let anyWrites = 0;
  const path = "/flow/app/usage";
  for (const scenario of ["owner", "admin-empty", "admin-denied", "owner-unavailable", "owner-invalid-month", "viewer", "anonymous", "workspace-race"]) {
    const context = await browser.newContext({
      viewport: scenario === "owner" ? { width: 390, height: 844 } : { width: 1280, height: 800 },
      serviceWorkers: "block",
    });
    let releaseOld, settleOld;
    const attemptedOld = new Promise((resolve) => { settleOld = resolve; });
    const oldDelay = new Promise((resume) => { releaseOld = resume; });
    const reads = [];
    try {
      await context.route("**/*", async (route) => {
        const request = route.request(), url = new URL(request.url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname.startsWith("/api/") && request.method() !== "GET") {
          anyWrites++;
          return route.fulfill({ status: 405, json: {} });
        }
        if (url.pathname === "/api/session/me") return route.fulfill({ json: { user: scenario === "anonymous"
          ? null : { id: "fixture-actor", email: "meter@example.test", full_name: "Synthetic QA" } } });
        if (url.pathname === "/api/v1/me/organizations") {
          const role = scenario.startsWith("admin") ? "admin" : scenario === "viewer" ? "viewer" : "owner";
          return route.fulfill({ json: [{ organization: first, role }, ...(scenario === "workspace-race"
            ? [{ organization: second, role: "owner" }] : [])] });
        }
        const match = /^\/api\/v1\/orgs\/([^/]+)\/usage\/summary$/.exec(url.pathname);
        if (match) {
          const [, id] = match;
          const month = url.searchParams.get("month");
          assert.match(month ?? "", /^\d{4}-\d{2}$/);
          assert.ok([first.id, second.id].includes(id));
          reads.push(id);
          if (scenario === "admin-denied") return route.fulfill({ status: 403, json: { detail: "DO_NOT_COPY_ERRORS" } });
          if (scenario === "owner-unavailable") return route.fulfill({ status: 503, json: { detail: "DO_NOT_COPY_ERRORS" } });
          if (scenario === "owner-invalid-month") return route.fulfill({ json: entry("2000-01", "884433", 1) });
          if (scenario === "admin-empty") return route.fulfill({ json: entry(month, "0", 0) });
          if (scenario === "workspace-race" && id === first.id) {
            await oldDelay;
            try { await route.fulfill({ json: entry(month, "884433", 1) }); }
            catch { /* an aborted former workspace request cannot supply a panel value */ }
            finally { settleOld(); }
            return;
          }
          return route.fulfill({ json: entry(month, id === second.id ? "7.0000" : "12.3400", 1) });
        }
        if (url.pathname.startsWith("/api/")) return route.fulfill({ status: 404, json: {} });
        return route.continue();
      });
      const page = await context.newPage();
      await page.goto(origin + path);
      await page.getByRole("heading", { name: "Workspace usage" }).waitFor();
      assert.equal(await page.getByRole("button", { name: /record a simulated/i }).count(), 0);
      assert.equal(await page.getByText("Live (billable)", { exact: true }).count(), 0);
      assert.equal(await page.getByText("current", { exact: true }).count(), 0);
      if (scenario === "owner") {
        await page.getByRole("table", { name: "Recorded workspace usage" }).waitFor();
        assert.equal(await page.getByTestId("recorded-call_minutes").textContent(), "12.3400");
        assert.equal(await page.getByTestId("simulated-call_minutes").textContent(), "2.5000");
        assert.deepEqual(reads, [first.id]);
      } else if (scenario === "admin-empty") {
        await page.getByText("No usage events were recorded for this month.").waitFor();
        assert.deepEqual(reads, [first.id]);
      } else if (scenario === "admin-denied") {
        await page.getByText("Access to usage for this workspace was denied.").waitFor();
        assert.deepEqual(reads, [first.id]);
      } else if (scenario === "owner-unavailable" || scenario === "owner-invalid-month") {
        await page.getByText("Usage could not be loaded. No totals are shown.").waitFor();
        assert.deepEqual(reads, [first.id]);
      } else if (scenario === "viewer" || scenario === "anonymous") {
        await page.getByText(scenario === "viewer" ? "Only workspace owners and admins can view recorded usage."
          : "Sign in to view your workspace usage.").waitFor();
        assert.deepEqual(reads, []);
      } else {
        await page.getByText("Loading usage for this workspace…").waitFor();
        for (let i = 0; reads.length === 0 && i < 40; i++) await sleep(25);
        assert.deepEqual(reads, [first.id]);
        await page.getByRole("button", { name: "Workspace menu" }).click();
        await page.getByRole("menuitem", { name: /Fixture B/ }).click();
        await page.getByText("7.0000", { exact: true }).waitFor();
        releaseOld();
        await Promise.race([attemptedOld, sleep(1500).then(() => { throw Error("late fixture did not settle"); })]);
        assert.equal(await page.getByTestId("recorded-call_minutes").textContent(), "7.0000");
        assert.deepEqual(reads, [first.id, second.id]);
      }
      assert.equal(await page.getByText(/884433|DO_NOT_COPY_ERRORS/).count(), 0);
      if (!["owner", "workspace-race"].includes(scenario)) {
        assert.equal(await page.getByRole("table", { name: "Recorded workspace usage" }).count(), 0);
      }
    } finally {
      releaseOld();
      await context.close();
    }
  }
  assert.equal(anyWrites, 0);
  console.log("PASS: read-only workspace usage browser checks: owner, admin empty/denied, unavailable, invalid month, viewer, anonymous and late workspace switch; zero writes.");
} finally {
  if (browser) await browser.close();
  child.kill();
  await exit;
}
