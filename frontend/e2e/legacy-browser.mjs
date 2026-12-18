import fs from "node:fs";
import path from "node:path";
import { Builder, By, logging, until } from "selenium-webdriver";

const browserName = process.env.LOCALFLOW_LEGACY_BROWSER;
const projectName = process.env.LOCALFLOW_LEGACY_PROJECT;
const server = process.env.LOCALFLOW_SELENIUM_URL || "http://127.0.0.1:4444/wd/hub";
const baseUrl = process.env.LOCALFLOW_QA_URL;
const adminKey = process.env.LOCALFLOW_QA_ADMIN_KEY;
if (!browserName || !projectName || !baseUrl || !adminKey) throw new Error("legacy browser QA environment is incomplete");

const capabilities = { browserName, "goog:loggingPrefs": { browser: "ALL" } };
const driver = await new Builder().usingServer(server).withCapabilities(capabilities).build();
let step = "open root";
async function diagnostics() {
  let bootErrors = [];
  let consoleErrors = [];
  let consoleLogSupported = true;
  try { bootErrors = await driver.executeScript("return window.__localflowBootErrors || []"); } catch { /* page may be unavailable */ }
  try {
    const entries = await driver.manage().logs().get(logging.Type.BROWSER);
    consoleErrors = entries.filter((entry) => entry.level.value >= logging.Level.SEVERE.value).map((entry) => entry.message);
  } catch (error) {
    if (/not implemented|unsupported|unknown command|HTTP method not allowed/i.test(String(error))) consoleLogSupported = false;
    else consoleErrors.push(String(error));
  }
  return { bootErrors, consoleErrors, consoleLogSupported };
}
try {
  await driver.manage().window().setRect({ width: 1000, height: 900 });
  await driver.get(baseUrl);
  await driver.wait(async () => (await driver.findElements(By.css("#root > *"))).length > 0, 30_000);
  step = "open settings";
  await driver.findElement(By.xpath("//*[@role='tab' and normalize-space()='设置']")).click();
  step = "authenticate";
  const keyInput = await driver.wait(until.elementLocated(By.css("input[aria-label='管理员秘钥']")), 10_000);
  await keyInput.sendKeys(adminKey);
  await driver.findElement(By.xpath("//button[normalize-space()='登录']")).click();
  await driver.wait(
    async () =>
      (await driver.findElements(By.css("nav[aria-label='主导航'] > [role='tab']"))).length === 3,
    10_000,
  );
  step = "verify shutdown confirmation";
  await driver.findElement(By.xpath("//button[normalize-space()='退出']")).click();
  await driver.wait(until.elementLocated(By.css("[role='alertdialog']")), 10_000);
  await driver.findElement(By.xpath("//*[@role='alertdialog']//button[normalize-space()='取消']")).click();
  await driver.wait(async () => (await driver.findElements(By.css("[role='alertdialog']"))).length === 0, 10_000);
  step = "open configuration";
  await driver.findElement(By.xpath("//*[@role='tab' and normalize-space()='任务']")).click();
  const configToggle = await driver.findElement(By.xpath("//button[normalize-space()='配置']"));
  if ((await configToggle.getAttribute("aria-expanded")) !== "true") {
    await configToggle.click();
    await driver.wait(
      async () => (await configToggle.getAttribute("aria-expanded")) === "true",
      10_000,
    );
  }
  const config = await driver.wait(until.elementLocated(By.css("[data-file='config/command/hello-world.yaml']")), 20_000);
  await config.click();
  // The shared workspace can contain earlier compatibility fixtures. Wait for
  // the selected file to finish replacing the initially opened configuration.
  await driver.wait(async () => (await driver.findElement(By.css(".workbench-context")).getText()) === "hello-world.yaml", 15_000);
  await driver.findElement(By.xpath("//button[normalize-space()='编辑']")).click();
  await driver.wait(until.elementLocated(By.css(".monaco-editor")), 30_000);
  step = "verify real-time notification";
  const notificationName = `${projectName}-notification.yaml`;
  fs.copyFileSync(
    path.join(process.env.LOCALFLOW_QA_ROOT, "config/command/hello-world.yaml"),
    path.join(process.env.LOCALFLOW_QA_ROOT, "config/command", notificationName),
  );
  await driver.wait(until.elementLocated(By.css(`[data-file='config/command/${notificationName}']`)), 15_000);
  step = "verify adaptive focused panes";
  const editorValue = await driver.executeScript(
    "const model = window.monaco && window.monaco.editor.getModels()[0]; if (!model) return null; model.setValue(model.getValue() + '\\n# unsaved adaptive draft'); return model.getValue()",
  );
  const paneDisplay = async (selector) => driver.executeScript(
    "return getComputedStyle(document.querySelector(arguments[0])).display",
    selector,
  );
  if (await paneDisplay(".task-pane") !== "none") throw new Error("task pane must be hidden while configuration is open at 1000px");
  await configToggle.click();
  await driver.wait(async () => (await configToggle.getAttribute("aria-expanded")) === "false", 10_000);
  if (await paneDisplay(".task-pane") === "none") throw new Error("task pane must be visible after configuration is collapsed");
  await configToggle.click();
  await driver.wait(async () => (await configToggle.getAttribute("aria-expanded")) === "true", 10_000);
  if (await paneDisplay(".task-pane") !== "none") throw new Error("task pane must hide again when configuration reopens");
  const restoredEditorValue = await driver.executeScript(
    "return window.monaco && window.monaco.editor.getModels()[0].getValue()",
  );
  if (restoredEditorValue !== editorValue) throw new Error("unsaved configuration editor state changed across pane switching");
  step = "collect diagnostics";
  const { bootErrors, consoleErrors, consoleLogSupported } = await diagnostics();
  if (bootErrors.length || consoleErrors.length) throw new Error([...bootErrors, ...consoleErrors].join("\n"));
  const evidence = process.env.LOCALFLOW_COMPAT_EVIDENCE;
  const caps = await driver.getCapabilities();
  if (evidence) {
    fs.mkdirSync(evidence, { recursive: true });
    fs.writeFileSync(path.join(evidence, `${projectName}.png`), await driver.takeScreenshot(), "base64");
    fs.writeFileSync(path.join(evidence, `${projectName}.json`), JSON.stringify({
      result: "passed",
      project: projectName,
      browser_name: browserName,
      browser_version: caps.get("browserVersion") || caps.get("version"),
      operating_system: "ubuntu-container",
      base_url: baseUrl,
      source_commit: process.env.GITHUB_SHA || null,
      boot_errors: bootErrors,
      console_errors: consoleErrors,
      console_log_supported: consoleLogSupported,
    }, null, 2));
  }
} catch (error) {
  const observed = await diagnostics();
  observed.editor = await driver.executeScript(`return {
    placeholder: document.querySelector('.editor-loading')?.textContent || null,
    editorStack: Boolean(document.querySelector('.editor-stack')),
    monacoReady: Boolean(window.monaco?.editor),
    requestedAssets: performance.getEntriesByType('resource')
      .map((entry) => new URL(entry.name).pathname)
      .filter((pathname) => pathname.startsWith('/assets/')),
  }`).catch(() => null);
  throw new Error(`legacy browser failed at ${step}: ${error}\n${JSON.stringify(observed, null, 2)}`);
} finally {
  await driver.quit();
}
