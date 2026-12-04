// Synthetic paired text-only UI smoke. Never connect this harness to a deployed app.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:net";
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { setTimeout as sleep } from "node:timers/promises";
const modulePath = process.env.VOXERA_TEST_PLAYWRIGHT;
assert.ok(modulePath?.startsWith("/") && process.env.VOXERA_STUDIO_COMBINED_SCOPE === "disposable-loopback");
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
    if (await fetch(origin + "/flow/app/workspace", { redirect: "manual", signal: AbortSignal.timeout(3000) }).then((r) => r.ok).catch(() => false)) break;
    assert.ok(i < 50 && child.exitCode === null, "preview failed to listen");
    await sleep(100);
  }
  browser = await chromium.launch({
    args: ["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
  });
  const org = { id: "4be961a1-9b85-4760-b917-c8c19afe6724", name: "Fictional Studio Trial", created_at: "2026-12-01T00:00:00Z" };
  const example = { organization: org, workspace_settings: [], members: [], services: [], audit_logs: [] };
  const empty = { call_minutes: "0", sms_messages: "0", llm_tokens: "0", tts_characters: "0" };
  let writes = 0;
  for (const role of ["owner", "admin"]) {
    const context = await browser.newContext({
      viewport: role === "owner" ? { width: 390, height: 844 } : { width: 1280, height: 800 },
      serviceWorkers: "block",
    });
    const actions = [];
    try {
      await context.route("**/*", async (route) => {
        const request = route.request(), url = new URL(request.url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname.startsWith("/api/") && request.method() !== "GET") {
          writes++;
          return route.fulfill({ status: 405, json: {} });
        }
        if (url.pathname === "/api/session/me") return route.fulfill({ json: { user: { id: "fixture-${role}", email: "fictional@example.test", full_name: "Studio QA" } } });
        if (url.pathname === "/api/v1/me/organizations") return route.fulfill({ json: [{ organization: org, role }] });
        if (url.pathname === `/api/v1/orgs/${org.id}/export`) {
          actions.push("export");
          return route.fulfill({ status: role === "owner" ? 200 : 403, json: example });
        }
        if (url.pathname === `/api/v1/orgs/${org.id}/usage/summary`) {
          actions.push("usage");
          return route.fulfill({ json: { month: url.searchParams.get("month"), live: empty,
            simulated: role === "admin" ? empty : { ...empty, call_minutes: "1.2500" },
            event_count: role === "admin" ? 0 : 1 } });
        }
        if (url.pathname.startsWith("/api/")) return route.fulfill({ status: 404, json: {} });
        return route.continue();
      });
      const page = await context.newPage();
      await page.goto(origin + "/flow/app/workspace");
      await page.getByRole("tab", { name: "Data & privacy" }).click();
      await page.getByText(/Studio drafts, published flow versions, simulation sessions and test scenarios are not included/).waitFor();
      const control = page.getByRole("button", { name: "Export workspace", exact: true });
      if (role === "owner") {
        const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
        assert.deepEqual(JSON.parse(await readFile(await download.path(), "utf8")), example);
      } else {
        assert.ok(await control.isDisabled());
      }
      // Same authenticated test browser context and exact workspace across both pages.
      await page.goto(origin + "/flow/app/usage");
      await page.getByRole("heading", { name: "Workspace usage" }).waitFor();
      await page.getByText(/Usage records are not charges or invoices/).waitFor();
      assert.equal(await page.getByRole("button", { name: /record a simulated/i }).count(), 0);
      if (role === "owner") {
        await page.getByTestId("simulated-call_minutes").filter({ hasText: "1.2500" }).waitFor();
        assert.deepEqual(actions, ["export", "usage"]);
      } else {
        await page.getByText("No usage events were recorded for this month.").waitFor();
        assert.deepEqual(actions, ["usage"]);
      }
    } finally {
      await context.close();
    }
  }
  assert.equal(writes, 0);
  console.log("PASS: one combined Studio build, both screens in the same owner/admin workspace sessions, and no synthetic-browser writes.");
} finally {
  if (browser) await browser.close();
  child.kill();
  await exit;
}
