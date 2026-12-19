// html-to-pdf.js — تحويل HTML عربي RTL (والأكواد والجداول والرسوم) إلى PDF فعلي عبر Chrome Headless
import { execFile } from "node:child_process";
import { existsSync, statSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { promisify } from "node:util";
import { resolveBrowserExecutable } from "./html-to-video.js";

const execFileAsync = promisify(execFile);

const cliArgs = process.argv.slice(2);
const readArg = (flag, fallback = "") => {
  const idx = cliArgs.indexOf(flag);
  return idx !== -1 && cliArgs[idx + 1] ? cliArgs[idx + 1] : fallback;
};

const inputPath = readArg("--input");
const outputPath = readArg("--output");
const timeoutMs = Math.max(10000, Number(readArg("--timeout", "60000")) || 60000);
const virtualBudgetMs = Math.max(1000, Number(readArg("--budget-ms", "4000")) || 4000);

if (!inputPath || !outputPath) {
  console.error(JSON.stringify({ type: "error", error: "يجب تحديد --input و --output" }));
  process.exit(1);
}

const absInput = resolve(inputPath);
const absOutput = resolve(outputPath);

if (!existsSync(absInput)) {
  console.error(JSON.stringify({ type: "error", error: `ملف الإدخال غير موجود: ${absInput}` }));
  process.exit(1);
}

const browser = resolveBrowserExecutable();
if (!browser) {
  console.error(JSON.stringify({ type: "error", error: "لم يتم العثور على Chrome/Chromium Headless في البيئة" }));
  process.exit(2);
}

await mkdir(dirname(absOutput), { recursive: true });
const fileUrl = pathToFileURL(absInput).href;

const baseFlags = [
  "--no-sandbox",
  "--disable-setuid-sandbox",
  "--disable-dev-shm-usage",
  "--disable-gpu",
  "--no-first-run",
  "--no-default-browser-check",
  "--no-pdf-header-footer",
  "--print-to-pdf-no-header",
  `--virtual-time-budget=${virtualBudgetMs}`,
  `--print-to-pdf=${absOutput}`,
  fileUrl,
];

const tryArgsList = [
  ["--headless=new", ...baseFlags],
  ["--headless", ...baseFlags],
];

let lastErr = "";
for (const args of tryArgsList) {
  try {
    await execFileAsync(browser, args, { timeout: timeoutMs, maxBuffer: 8 * 1024 * 1024 });
    if (existsSync(absOutput) && statSync(absOutput).size > 100) {
      console.log(
        JSON.stringify({
          type: "result",
          success: true,
          outputPath: absOutput,
          fileSize: statSync(absOutput).size,
          browser,
        })
      );
      process.exit(0);
    }
  } catch (err) {
    lastErr = err?.stderr || err?.message || String(err);
  }
}

console.error(JSON.stringify({ type: "error", error: `فشل طباعة PDF عبر Chromium: ${String(lastErr).slice(0, 300)}` }));
process.exit(1);
