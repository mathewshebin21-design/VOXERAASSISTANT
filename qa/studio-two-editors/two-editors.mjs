/** Disposable exact Studio 0016-pair browser QA only. No intercepted/fake conflict responses. */
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createRequire } from "node:module";
const BASE = new URL(process.env.BASE_URL ?? "http://localhost:3000");
if (
  process.env.VOXERA_STUDIO_TWO_EDITOR_SCOPE !== "disposable-pg0016"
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
async function openStudio(page) {
  await page.goto(new URL("/flow/app/studio", BASE).href);
  await page.getByTestId("studio-canvas").waitFor();
  await page.getByTestId("node-closed").click();
  return page.getByTestId("inspector").getByLabel("Message");
}
const draftText = (draft) => draft.nodes.find(({ id }) => id === "closed").settings.message;
async function expectPut(page, draftPath, loc, text, status) {
  const pending = page.waitForResponse((r) =>
    new URL(r.url()).origin === BASE.origin && new URL(r.url()).pathname === `/api/v1${draftPath}`
    && r.request().method() === "PUT", { timeout: 15000 });
  await loc.fill(text);
  assert.equal((await pending).status(), status, "expected real draft write status");
}
const browser = await chromium.launch();
const first = await (await browser.newContext({ viewport: { width: 1600, height: 1000 } })).newPage();
const second = await (await browser.newContext({ viewport: { width: 1600, height: 1000 } })).newPage();
const sites = [];
try {
  const org = await signup(first, a);
  sites.push(first);
  await signup(second, b);
  sites.push(second);
  const orgPath = `/orgs/${org}`;
  need(await api(first, "PUT", `${orgPath}/office-hours`, {
    intervals: [0, 1, 2, 3, 4, 5, 6].map((weekday) => ({ weekday, opens_at: "00:00", closes_at: "23:59" })),
  }), 200, "office hours");
  need(await api(first, "PUT", `${orgPath}/business-profile`, {
    display_name: "Synthetic Clinic", address_line1: "12 High Street", city: "Leeds",
  }), 200, "business profile");
  for (const name of ["Skin fade", "Beard trim"]) {
    need(await api(first, "POST", `${orgPath}/services`, { name, duration_min: 30, price_from_pence: 2000 }), 201, "service");
  }
  const agent = need(await api(first, "POST", `${orgPath}/agents`, { name: "Fixture", greeting: "Hello, you are speaking to an AI receptionist in an isolated Studio test." }), 201, "agent");
  const ip = need(await api(first, "POST", `${orgPath}/invitations`, { email: b.email, role: "admin" }), 201, "membership invitation, no delivery");
  assert.ok(ip.token, "local fixture invitation exposure not configured");
  const invite = new URL("/flow/invite", BASE);
  invite.searchParams.set("token", ip.token);
  await second.goto(invite.href);
  await second.getByRole("button", { name: "Accept invitation" }).click();
  await second.waitForURL("**/flow/app/workspace", { timeout: 15000 });

  const editA = await openStudio(first), editB = await openStudio(second);
  const flowPath = `${orgPath}/agents/${agent.id}/flow`;
  async function flow(page) { return need(await api(page, "GET", flowPath), 200, "flow"); }
  const initial = await flow(first), initialB = await flow(second);
  assert.equal(initial.published_version, null);
  assert.equal(initial.revision, initialB.revision);
  assert.equal(await editA.inputValue(), await editB.inputValue());
  const winner = "We're closed right now. Harmless winning fixture.";
  const stale = "We're closed right now. Harmless stale fixture.";
  const reconciled = "We're closed right now. Harmless reconciled fixture.";
  await expectPut(first, `${flowPath}/draft`, editA, winner, 200);
  const winning = await flow(first);
  assert.equal(winning.revision, initial.revision + 1);
  assert.equal(draftText(winning.draft), winner);

  await expectPut(second, `${flowPath}/draft`, editB, stale, 409);
  await second.getByTestId("save-state").filter({ hasText: /edited elsewhere/i }).waitFor();
  assert.ok(await second.getByRole("button", { name: "Publish", exact: true }).isDisabled());
  assert.equal(draftText((await flow(first)).draft), winner);
  need(await api(second, "POST", `${flowPath}/publish`, { base_revision: initial.revision }), 409, "stale publish");
  assert.equal((await flow(first)).published_version, null);

  await second.getByRole("button", { name: "Reload their version" }).click();
  await second.getByRole("button", { name: "Reload their version" }).waitFor({ state: "hidden" });
  if (!(await editB.isVisible())) await second.getByTestId("node-closed").click();
  assert.equal(await editB.inputValue(), winner);
  await expectPut(second, `${flowPath}/draft`, editB, reconciled, 200);
  const newDraft = await flow(second);
  assert.equal(newDraft.revision, winning.revision + 1);
  assert.equal(draftText(newDraft.draft), reconciled);
  await second.getByRole("button", { name: "Publish", exact: true }).click();
  await second.getByRole("button", { name: "Run tests and publish" }).click();
  await second.getByText("published v1", { exact: true }).waitFor();
  const v1 = need(await api(first, "GET", `${flowPath}/versions/1`), 200, "immutable version");
  assert.equal(draftText(v1.graph), reconciled);
  assert.ok(!JSON.stringify(v1.graph).includes(stale));
  assert.equal((await flow(first)).published_version, 1);
  console.log("PASS: concurrent editor conflict, no silent overwrite/publish, reconciled immutable version.");
} finally {
  for (const page of sites.reverse()) need(await api(page, "DELETE", "/me", { password: pw }), 204, "erasable fixture account");
  await browser.close();
}
