/** Exact combined Studio browser, proxy, API and disposable PG 0016; no mocked responses. */
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
const BASE = new URL(process.env.BASE_URL ?? "http://localhost:3000");
if (
  process.env.VOXERA_DESK_NOTICE_PAIRED_SCOPE !== "disposable-pg0016"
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
const browser = await chromium.launch();
const accounts = [];
const create = async () => (await browser.newContext({ viewport: { width: 1280, height: 800 }, serviceWorkers: "block" })).newPage();
const owner = await create(), former = await create();
try {
  const org = await signup(owner, a);
  accounts.push(owner);
  await signup(former, b);
  accounts.push(former);
  const member = need(await api(former, "GET", "/me"), 200, "fictional former employee").id;
  const path = `/orgs/${org}`;
  const invitation = need(await api(owner, "POST", `${path}/invitations`, { email: b.email, role: "staff" }), 201, "fictional member setup");
  assert.ok(invitation.token);
  const invite = new URL("/flow/invite", BASE);
  invite.searchParams.set("token", invitation.token);
  await former.goto(invite.href);
  await former.getByRole("button", { name: "Accept invitation" }).click();
  await former.waitForURL("**/flow/app/workspace", { timeout: 15000 });
  const title = "Fictional urgent case requiring reassignment";
  const created = need(await api(owner, "POST", `${path}/cases`, { summary: title, urgent: true, assign_to_me: false }), 201, "fictional urgent case");
  const issue = `${path}/cases/${created.id}`;
  need(await api(owner, "POST", `${issue}/assign`, { user_id: member }), 200, "fixture assignment");
  assert.equal(need(await api(owner, "GET", issue), 200, "healthy assignment").needs_reassignment, false);
  need(await api(owner, "DELETE", `${path}/members/${member}`), 204, "fixture member leaves");
  need(await api(former, "POST", `${issue}/acknowledge`), 404, "removed member denied");
  await owner.goto(new URL("/flow/app/desk", BASE).href);
  const warning = owner.getByTestId("desk-reassignment-warning");
  await warning.waitFor();
  const stillAssigned = need(await api(owner, "GET", issue), 200, "warning is an advisory read");
  assert.equal(stillAssigned.assigned_to, member);
  assert.equal(stillAssigned.staff_acknowledged_at, null);
  await owner.getByRole("tab", { name: "Needs reassignment", exact: true }).click();
  await owner.getByTestId("case-list").getByText(title, { exact: true }).click();
  await owner.getByTestId("case-reassignment-warning").waitFor();
  const selector = owner.getByRole("combobox", { name: "Assign case" });
  assert.equal(await selector.inputValue(), member);
  await selector.selectOption({ value: "" });
  await warning.waitFor({ state: "hidden" });
  await owner.getByTestId("case-reassignment-warning").waitFor({ state: "hidden" });
  const after = need(await api(owner, "GET", issue), 200, "manual requeue persisted");
  assert.equal(after.status, "new");
  assert.equal(after.urgent, true);
  assert.equal(after.assigned_to, null);
  assert.equal(after.needs_reassignment, false);
  assert.equal(after.staff_acknowledged_at, null);
  assert.equal(after.notification, null);
  await owner.getByRole("tab", { name: /^Queue/ }).click();
  await owner.getByTestId("case-list").getByText(title, { exact: true }).waitFor();
  assert.equal(db(org, `SELECT
    (SELECT count(*) FROM staff_notification_outbox WHERE organization_id=:'scope_org') || '|' ||
    (SELECT count(*) FROM staff_notification_attempts WHERE organization_id=:'scope_org') || '|' ||
    (SELECT count(*) FROM appointments WHERE organization_id=:'scope_org');`), "0|0|0");
  console.log("PASS: real Desk browser warning, authorized manual requeue, urgency preserved, no acknowledgement or external side-effects.");
} finally {
  for (const page of accounts.reverse()) need(await api(page, "DELETE", "/me", { password: pw }), 204, "fixture account removed");
  await browser.close();
}
