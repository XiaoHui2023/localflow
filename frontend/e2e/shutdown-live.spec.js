import fs from "node:fs";
import net from "node:net";
import path from "node:path";

import { expect, test } from "@playwright/test";

const root = process.env.LOCALFLOW_QA_ROOT;

test("accepted shutdown exits while the real browser page remains open", async ({ page }) => {
  if (!root) throw new Error("LOCALFLOW_QA_ROOT is required");
  const adminKey = fs
    .readFileSync(path.join(root, "secrets", "web-admin-key"), "utf8")
    .trim();
  const afterAcceptance = [];
  let acceptedAt = 0;
  page.on("request", (request) => {
    if (acceptedAt) afterAcceptance.push(request.url());
  });

  await page.goto("/");
  await page.getByRole("tab", { name: "设置" }).click();
  await page.getByLabel("管理员秘钥").fill(adminKey);
  await page.getByRole("button", { name: "登录", exact: true }).click();
  await expect(page.getByRole("button", { name: "退出", exact: true })).toBeVisible();

  // An ordinary login in another tab replaces this browser's shared cookie.
  const other = await page.context().newPage();
  await other.goto("/");
  const loginStatus = await other.evaluate(async (key) => {
    const result = await fetch("/api/v1/auth/local-sessions", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    });
    return result.status;
  }, adminKey);
  expect(loginStatus).toBe(200);

  // Keep the other page's terminal and independent SSE transport alive.
  const terminal = await other.evaluate(async (python) => {
    const session = await (await fetch("/api/v1/auth/session")).json();
    const created = await fetch("/api/v1/tasks", {
      method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf_token },
      body: JSON.stringify({ name: "shutdown connection witness", working_directory: ".",
        command: [python, "-u", "-c", "import time; print('terminal ready'); time.sleep(90)"],
        stop: { actions: [{ type: "signal", signal: "SIGTERM", timeout_seconds: 0.2 }] } }),
    });
    return created.json();
  }, process.env.LOCALFLOW_QA_PYTHON);
  await expect.poll(async () => other.evaluate(async (id) => {
    const task = await (await fetch(`/api/v1/tasks/${id}`)).json();
    return task.state;
  }, terminal.task_id)).toBe("running");
  await other.evaluate(async (id) => {
    const ws = new WebSocket(`${location.origin.replace(/^http/, "ws")}/api/v1/tasks/${id}/terminal`);
    const sse = new EventSource("/api/v1/events");
    window.shutdownWitness = { ws, sse };
    await Promise.all([ws, sse].map((connection) => new Promise((resolve, reject) => {
      connection.addEventListener("open", resolve, { once: true });
      connection.addEventListener("error", reject, { once: true });
    })));
  }, terminal.task_id);

  await page.getByRole("button", { name: "退出", exact: true }).click();
  const response = page.waitForResponse(
    (candidate) =>
      candidate.url().endsWith("/api/v1/system/shutdown") &&
      candidate.status() === 202,
  );
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: "退出", exact: true })
    .click();
  await response;
  acceptedAt = Date.now();

  // Keep the document and browser context alive beyond EventSource's normal
  // reconnect delay. A page refresh or browser close would hide the defect.
  await page.waitForTimeout(500);
  afterAcceptance.length = 0;
  await page.waitForTimeout(6_000);
  expect(page.isClosed()).toBe(false);
  expect(other.isClosed()).toBe(false);
  expect(await other.evaluate(() => window.shutdownWitness.ws.readyState)).toBe(3);
  const endpoint = new URL(page.url());
  await expect.poll(() => new Promise((resolve, reject) => {
    // The server binds IPv4 loopback or all interfaces. Test the host listener
    // directly so LAN firewall drop policies cannot masquerade as an open port.
    const probe = net.createConnection({ host: "127.0.0.1", port: Number(endpoint.port) });
    probe.setTimeout(750, () => { probe.destroy(); resolve("timeout"); });
    probe.once("connect", () => { probe.destroy(); resolve("listening"); });
    probe.once("error", (error) => {
      if (error.code === "ECONNREFUSED") resolve("closed");
      else reject(error);
    });
  })).toBe("closed");
  expect(afterAcceptance, "the stopped page must not poll or reconnect").toEqual([]);
});
