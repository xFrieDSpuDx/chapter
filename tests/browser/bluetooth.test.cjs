const assert = require("node:assert/strict");
const test = require("node:test");
const {chromium} = require("playwright");
const {startAppliance} = require("./appliance_fixture.cjs");

test("owner can control phone audio from idle and connect a speaker from Connections", async t => {
  const {url, password} = await startAppliance(t, {bluetooth: true});
  const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH});
  t.after(() => browser.close());
  const page = await browser.newPage({baseURL: url, viewport: {width: 320, height: 800}});
  const headers = {"X-Requested-With": "fetch"};
  const post = (token, action, address = "") => page.request.post("/settings/bluetooth", {
    form: {csrf_token: token, action, address}, headers, maxRedirects: 0
  });

  await page.goto("/owner");
  const token = await page.locator('input[name="csrf_token"]').inputValue();
  assert.equal((await page.request.get("/settings/bluetooth/status", {headers})).status(), 401);
  assert.equal((await post(token, "receiver_start")).status(), 401);
  await page.getByLabel("Username").fill("reader");
  await page.getByLabel("Owner password").fill(password);
  await page.getByRole("button", {name: "Log in"}).click();
  await page.waitForURL("**/?tab=overview");
  await page.goto("/?tab=connections");
  await page.getByRole("link", {name: "Bluetooth Play phone audio or connect a speaker"}).click();
  await page.getByRole("heading", {name: "Bluetooth", exact: true}).waitFor();
  const pageToken = await page.locator('meta[name="chapter-csrf-token"]').getAttribute("content");
  assert.equal((await post("", "receiver_start")).status(), 403);
  assert.equal((await post(pageToken, "speaker_connect", "unrecognised")).status(), 400);
  assert.equal((await page.request.get("/player/status").then(response => response.json())).hasSession, false);

  await page.getByRole("button", {name: "Start phone audio"}).click();
  await page.getByText("Test phone · Confirm 123456").waitFor();
  assert.equal(await page.locator("[data-receiver-help]").isVisible(), true);
  assert.equal(await page.getByRole("button", {name: "Find speakers"}).isDisabled(), true);
  await page.getByRole("button", {name: "Confirm pairing"}).click();
  await page.getByText("Test phone · Allow phone audio").waitFor();
  await page.getByRole("button", {name: "Allow phone audio"}).click();
  await page.getByText("A <quiet> night · Test artist").waitFor();
  assert.equal(await page.locator("[data-receiver-help]").isVisible(), false);
  await page.getByRole("button", {name: "Stop phone audio"}).click();
  await page.getByText("Phone audio is off").waitFor();

  await page.getByRole("button", {name: "Find speakers"}).click();
  await page.getByRole("button", {name: "Pair and connect Test speaker"}).click();
  await page.getByText("Connected to Test speaker").waitFor();
  await page.getByRole("button", {name: "Disconnect Test speaker", exact: true}).click();
  await page.getByText("Disconnected from Test speaker").waitFor();
  assert.equal(await page.locator("[data-speaker-list]").getByRole("button", {name: "Connect Test speaker", exact: true}).count(), 1);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
});
