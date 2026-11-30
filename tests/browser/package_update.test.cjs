const assert = require("node:assert/strict");
const test = require("node:test");
const {chromium} = require("playwright");
const {startAppliance} = require("./appliance_fixture.cjs");

test("package updates require owner sign-in, CSRF and confirmation of the exact offer", async t => {
  const {url, password} = await startAppliance(t, {packageUpdates: true});
  const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH});
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.goto(url + "/owner");
  const update = (csrfToken, offerId) => page.request.post(url + "/system/update", {
    headers: {"X-Requested-With": "fetch"},
    form: {version: "9.0.0", offer_id: offerId, csrf_token: csrfToken},
    maxRedirects: 0,
  });
  const token = () => page.locator('meta[name="chapter-csrf-token"]').getAttribute("content");
  const signInToken = await page.locator('input[name="csrf_token"]').inputValue();
  assert.equal((await update(signInToken, "a".repeat(64))).status(), 401);

  await page.getByLabel("Username").fill("reader");
  await page.getByLabel("Owner password").fill(password);
  await page.getByRole("button", {name: "Log in"}).click();
  await page.waitForURL("**/?tab=overview");
  await page.goto(url + "/?tab=system");
  assert.equal((await update("", "a".repeat(64))).status(), 403);
  assert.equal((await update(await token(), "b".repeat(64))).status(), 409);

  const trigger = page.getByRole("button", {name: "Update to v9.0.0"});
  await trigger.click();
  await page.getByText("Install v9.0.0?", {exact: true}).waitFor();
  await page.getByRole("button", {name: "Install Update"}).click();
  await page.locator("[data-system-update-status]").filter({hasText: "Downloading v9.0.0…"}).waitFor();
  assert.equal(await trigger.isHidden(), true);
  assert.equal((await update(await token(), "a".repeat(64))).status(), 409);
});
