import assert from "node:assert/strict";
import test from "node:test";
import { chromium } from "playwright";

test("Markdown tables and emphasis render in replies while the original text stays intact", async (t) => {
  const url = new URL(process.env.DEMO_URL || "http://127.0.0.1:5173/");
  assert.ok(["127.0.0.1", "localhost"].includes(url.hostname), "Use a local demo.");
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 375, height: 760 } });
  const markdown = "**Sales**\n\n| Month | Bottles |\n|---|---:|\n| October | 6,038 |\n\n*Example*";
  const run = {
    conversation_id: "sample", run_id: "reply", status: "succeeded", message: "**Sales**",
    output: markdown + "\n\n![Sales](https://example.invalid/chart.png)", decision: null, tool_call_id: null,
  };
  // Isolate this display check from the worker and the user's saved chats.
  await page.route("**/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/v1/conversations") return route.fulfill({ json: [{ ...run, title: "Sales" }] });
    if (path === "/v1/conversations/sample/runs") return route.fulfill({ json: [run] });
    if (path === "/v1/runs/reply/events") return route.fulfill({ contentType: "text/event-stream", body: "" });
    return route.abort();
  });
  url.hash = "sample";
  await page.goto(url.href);
  const table = page.getByRole("table");
  await table.waitFor();
  assert.deepEqual(await table.getByRole("columnheader").allTextContents(), ["Month", "Bottles"]);
  assert.deepEqual(await table.getByRole("cell").allTextContents(), ["October", "6,038"]);
  assert.equal(await table.getByRole("cell").last().evaluate((cell) => getComputedStyle(cell).textAlign), "right");
  assert.equal(await page.locator("[data-role=user]").innerText(), "**Sales**");
  assert.equal(await page.locator(".aui-md strong").innerText(), "Sales");
  assert.equal(await page.locator(".aui-md em").innerText(), "Example");
  assert.equal(await page.locator(".aui-md img").count(), 0);
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 375);
});

// This uses the bundled scripted worker, the real queue and a seeded product table.
test("inspect, follow up, restore, approve, reject and recover from failure", async (t) => {
  const url = new URL(process.env.DEMO_URL || "http://127.0.0.1:5173/");
  assert.ok(["127.0.0.1", "localhost"].includes(url.hostname), "Use a local demo.");
  const config = await (await fetch(new URL("/demo-config", url))).json();
  assert.ok(config.scripted && config.versions.dim_product, "Use the scripted worker and seed the baseline.");
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(20_000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error));
  const button = (name) => page.getByRole("button", { name, exact: true });
  const input = page.getByLabel("Message input");
  const output = page.locator("main [data-role=assistant]").last();
  const text = (label) => output.getByText(label, { exact: true }).waitFor();
  const suggest = async (label) => {
    await page.getByText(label, { exact: true }).click();
    const command = JSON.parse(await input.inputValue());
    await button("Send message").click();
    return command;
  };
  const history = async () => {
    const id = new URL(page.url()).hash.slice(1);
    const response = await page.request.get(new URL(`/v1/conversations/${id}/runs`, url).href);
    assert.ok(response.ok());
    return response.json();
  };

  await page.goto(url.href);
  const inspection = await suggest("Inspect SKU-001 in the product table");
  assert.equal(inspection.version_id, config.versions.dim_product);
  await text("Completed");
  const [first] = await history();
  assert.ok(first.output.endsWith(" (inspected)"));
  const product = first.output.slice(0, -" (inspected)".length);
  await page.locator(".aui-tool-group-trigger").click();
  await page.locator(".aui-tool-fallback-trigger").click();
  await output.getByText("Result", { exact: true }).waitFor();
  assert.ok((await output.locator("pre").last().innerText()).includes(product));
  await suggest("Recall the inspected product");
  await text(product);
  await text("Completed");
  const inspectionUrl = page.url();
  await page.reload();
  await text(product);
  assert.equal((await history()).length, 2);

  // Lose the first decision response after the real server has accepted it.
  const decisions = [];
  await page.route("**/v1/conversations/*/decisions", async (route) => {
    const request = route.request();
    assert.equal(request.headers()["x-reviewer-id"], undefined);
    decisions.push(request.postDataJSON());
    if (decisions.length === 1) {
      assert.equal((await route.fetch()).status(), 202);
      await route.abort("failed");
    } else {
      await route.continue();
    }
  });
  await button("New chat").click();
  const remember = await suggest("Remember a value for an approval");
  await text(remember.value);
  assert.notEqual(page.url(), inspectionUrl);
  for (const [choice, expected] of [["Approve", "approved"], ["Reject", "rejected"]]) {
    await suggest("Request approval for a demo action");
    await button(choice).waitFor();
    assert.equal(await input.isEnabled(), false);
    await page.reload();
    await button(choice).click();
    if (choice === "Approve") await button("Retry submission").click();
    await text(`${expected}:${remember.value}`);
    await text("Completed");
    assert.equal(await button("Approve").count(), 0);
  }
  assert.deepEqual(decisions[0], decisions[1]);
  assert.deepEqual(Object.keys(decisions[0]).sort(), ["decision", "request_id", "tool_call_id"]);
  assert.equal(decisions[2].decision, "reject");
  assert.equal((await history()).length, 5);

  const token = crypto.randomUUID().replaceAll("-", "");
  await input.fill(JSON.stringify({ scenario: "fail", token }));
  await input.press("Enter");
  await text("The run failed. You can continue from the last saved turn.");
  await input.fill(JSON.stringify({ scenario: "recall_after_interruption", token }));
  await input.press("Enter");
  await text(remember.value);
  await text("Completed");
  assert.deepEqual((await history()).slice(-2).map((run) => run.status), ["failed", "succeeded"]);
  assert.deepEqual(errors, []);
});
