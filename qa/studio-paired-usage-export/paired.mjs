/** Exact combined Studio browser, proxy, API and disposable PG 0016; no mocked responses. */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
const BASE = new URL(process.env.BASE_URL ?? "http://localhost:3000");
if (
  process.env.VOXERA_STUDIO_EXPORT_USAGE_SCOPE !== "disposable-pg0016"
  || BASE.protocol !== "http:" || BASE.hostname !== "localhost" || !BASE.port
  || BASE.username || BASE.password || BASE.pathname !== "/" || BASE.search || BASE.hash
) throw new Error("Expected the guarded disposable Studio rehearsal pair.");
const { chromium } = createRequire(import.meta.url)("playwright");
const pw = "Fictional isolated test account 493";
const nonce = randomUUID().slice(0, 8);
const who = (letter) => ({ name: `Synthetic Editor ${letter}`, business: `Synthetic Studio ${nonce} ${letter}`, email: `editor-${nonce}-${letter}@e2e.example` });
const a = who("a"), b = who("b");
async function api(page, method, path, body) {
  return page.evaluate(async ([m, u, payload]) => {
    const r = await fetch(`/api/v1${u}`, {
      method: m, redirect: "error",
      headers: { "content-type": "application/json", "x-voxera-csrf": "1" },
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    });
    return { status: r.status, json: await r.json().catch(() => null) };
  }, [method, path, body]);
}
function need(result, code, checkpoint) {
  const schemaPaths = Array.isArray(result.json?.detail)
    ? result.json.detail.map((x) => x.loc?.join(".")).filter(Boolean).join(",")
    : "";
  assert.equal(result.status, code, schemaPaths ? checkpoint + " (" + schemaPaths + ")" : checkpoint);
  return result.json;
}
async function signup(page, data) {
  await page.goto(new URL("/flow/enter?mode=signup", BASE).href);
  await page.getByLabel("Your name").fill(data.name);
  await page.getByLabel("Business name").fill(data.business);
  await page.getByLabel("Email").fill(data.email);
  await page.getByLabel("Password").fill(pw);
  await page.getByRole("button", { name: "Create workspace" }).click();
  await page.waitForURL("**/flow/app", { timeout: 15000 });
  return need(await api(page, "GET", "/me/organizations"), 200, "account workspace")[0].organization.id;
}
const db = (org, statement) => {
  assert.match(org, /^[0-9a-f-]{36}$/);
  const p = spawnSync("psql", [
    "-X", "--no-password", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", `scope_org=${org}`,
    "-h", "127.0.0.1", "-p", "5432", "-U", "voxera_owner", "-d", "voxera",
  ], {
    input: statement, encoding: "utf8", timeout: 5000,
    env: { PATH: process.env.PATH, HOME: process.env.HOME, PGPASSWORD: "owner-dev-only", PGCONNECT_TIMEOUT: "4" },
  });
  assert.equal(p.status, 0, "fictional sidecar query");
  return p.stdout.trim();
};
const browser = await chromium.launch({ args: ["--disable-background-networking"] });
const accounts = [];
const open = (mobile = false) => browser.newPage({
  viewport: mobile ? { width: 390, height: 844 } : { width: 1280, height: 800 },
  serviceWorkers: "block",
});
const owner = await open(true), admin = await open(), outsider = await open();
const getAudit = (org) => db(org, "SELECT count(*) FROM audit_logs WHERE organization_id = :'scope_org' AND action = 'organization.exported';");
async function privacy(page) {
  await page.goto(new URL("/flow/app/workspace", BASE).href);
  await page.getByRole("tab", { name: "Data & privacy" }).click();
  await page.getByText(/Studio drafts, published flow versions, simulation sessions and test scenarios are not included/).waitFor();
  return page.getByRole("button", { name: "Export workspace", exact: true });
}
async function usage(page) {
  await page.goto(new URL("/flow/app/usage", BASE).href);
  await page.getByRole("heading", { name: "Workspace usage" }).waitFor();
  assert.equal(await page.getByRole("button", { name: /record a simulated/i }).count(), 0);
}
try {
  const org = await signup(owner, a);
  accounts.push(owner);
  await signup(admin, b);
  accounts.push(admin);
  const otherOrg = await signup(outsider, who("c"));
  accounts.push(outsider);
  const path = `/orgs/${org}`;
  const invitation = need(await api(owner, "POST", `${path}/invitations`, { email: b.email, role: "admin" }), 201, "fictional membership");
  assert.ok(invitation.token);
  const invite = new URL("/flow/invite", BASE);
  invite.searchParams.set("token", invitation.token);
  await admin.goto(invite.href);
  await admin.getByRole("button", { name: "Accept invitation" }).click();
  await admin.waitForURL("**/flow/app/workspace", { timeout: 15000 });
  assert.equal(db(org, `
    INSERT INTO usage_events (id, organization_id, kind, source, quantity, occurred_at, idempotency_key)
    VALUES (gen_random_uuid(), :'scope_org', 'call_minutes', 'simulated', 1.2500, clock_timestamp(), 'qa-combined-studio');
    SELECT count(*) FROM usage_events WHERE organization_id = :'scope_org';`), "1");
  assert.equal(getAudit(org), "0");
  for (const page of [owner, admin]) {
    await usage(page);
    await page.getByTestId("simulated-call_minutes").filter({ hasText: "1.2500" }).waitFor();
    assert.equal(await page.getByTestId("recorded-call_minutes").textContent(), "0");
  }
  await usage(outsider);
  await outsider.getByText("No usage events were recorded for this month.").waitFor();
  const month = new Date().toISOString().slice(0, 7);
  need(await api(outsider, "GET", `${path}/usage/summary?month=${month}`), 404, "foreign usage hidden");

  const adminButton = await privacy(admin);
  assert.ok(await adminButton.isDisabled());
  need(await api(admin, "GET", `${path}/export`), 403, "admin export refused");
  need(await api(outsider, "GET", `${path}/export`), 404, "foreign export hidden");
  assert.equal(getAudit(org), "0");
  const ownerButton = await privacy(owner);
  const [download] = await Promise.all([owner.waitForEvent("download"), ownerButton.click()]);
  const payload = JSON.parse(await readFile(await download.path(), "utf8"));
  assert.equal(payload.organization.id, org);
  assert.notEqual(payload.organization.id, otherOrg);
  for (const field of ["members", "services", "workspace_settings", "audit_logs"]) assert.ok(Array.isArray(payload[field]), field);
  for (const field of ["agent_flows", "agent_flow_versions", "flow_sessions", "flow_tests"]) assert.ok(!(field in payload), field);
  assert.equal(payload.audit_logs.filter((row) => row.action === "organization.exported").length, 0);
  assert.equal(getAudit(org), "1");
  assert.equal(getAudit(otherOrg), "0");
  assert.equal(db(org, "SELECT count(*) FROM usage_events WHERE organization_id = :'scope_org';"), "1");
  console.log("PASS: exact combined mobile owner and admin browser, real proxy/API/DB, scoped usage, one audited JSON export, other tenant hidden.");
} finally {
  for (const page of accounts.reverse()) need(await api(page, "DELETE", "/me", { password: pw }), 204, "fixture account removed");
  await browser.close();
}
