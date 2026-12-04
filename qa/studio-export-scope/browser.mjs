// Synthetic UI-only export check. Never connect this harness to a deployed app.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:net";
import { spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { setTimeout as sleep } from "node:timers/promises";
const modulePath = process.env.VOXERA_TEST_PLAYWRIGHT;
assert.ok(modulePath?.startsWith("/") && process.env.VOXERA_UI_EXPORT_SCOPE === "disposable-loopback");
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
  const org = { id: "24e68ccc-4d8d-4ab7-9920-0fb44b8e015c", name: "Fictional export workspace", created_at: "2026-12-01T00:00:00Z" };
  const fixture = { organization: org, workspace_settings: [], members: [], services: [], audit_logs: [] };
  for (const role of ["owner", "admin", "viewer"]) {
    let calls = 0;
    const context = await browser.newContext({ viewport: role === "owner" ? { width: 390, height: 844 } : { width: 1280, height: 800 }, serviceWorkers: "block" });
    try {
      await context.route("**/*", async (route) => {
        const url = new URL(route.request().url());
        if (url.origin !== origin) return route.abort();
        if (url.pathname === "/api/session/me") return route.fulfill({ json: { user: { id: "synthetic-user", email: "export@example.test", full_name: "Synthetic QA" } } });
        if (url.pathname === "/api/v1/me/organizations") return route.fulfill({ json: [{ organization: org, role }] });
        if (url.pathname === `/api/v1/orgs/${org.id}/export`) {
          calls++;
          return route.fulfill({ status: role === "owner" ? 200 : 403, json: fixture });
        }
        if (url.pathname.startsWith("/api/")) return route.fulfill({ status: 404, json: { detail: "Outside UI fixture" } });
        return route.continue();
      });
      const page = await context.newPage();
      await page.goto(origin + "/flow/app/workspace");
      await page.getByRole("tab", { name: "Data & privacy" }).click();
      await page.getByText(/Studio drafts, published flow versions, simulation sessions and test scenarios are not included/).waitFor();
      await page.getByText(/Only workspace owners can export. Successful exports are logged/).waitFor();
      assert.equal(await page.getByText(/download everything/i).count(), 0);
      const control = page.getByRole("button", { name: "Export workspace", exact: true });
      if (role !== "owner") {
        assert.ok(await control.isDisabled(), role);
        assert.equal(calls, 0, role);
        continue;
      }
      const [download] = await Promise.all([page.waitForEvent("download"), control.click()]);
      assert.equal(download.suggestedFilename(), `voxera-workspace-${org.id}.json`);
      assert.deepEqual(JSON.parse(await readFile(await download.path(), "utf8")), fixture);
      assert.equal(calls, 1);
    } finally {
      await context.close();
    }
  }
  console.log("PASS: workspace export scope visible on mobile owner and desktop admin/viewer; owner fixture JSON downloaded once; non-owner export disabled.");
} finally {
  if (browser) await browser.close();
  child.kill();
  await exit;
}
