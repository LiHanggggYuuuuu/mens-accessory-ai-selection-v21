// 浏览器能力体检（Playwright + Chromium）
// 只输出能力结论，不输出 cookie/凭证内容。
//
// 用法：node scripts/browser_probe.mjs [--url <url>] [--timeout 45000] [--json]
import { createRequire } from "module";
import os from "os";
import path from "path";

const require = createRequire(import.meta.url);

function arg(name, def) {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : def;
}

function loadPlaywright() {
  const roots = [];
  if (process.env.NODE_PATH) roots.push(...process.env.NODE_PATH.split(path.delimiter));
  roots.push(path.join(os.homedir(), ".workbuddy", "binaries", "node", "workspace", "node_modules"));
  roots.push(path.join(process.cwd(), "node_modules"));
  const tried = [];
  for (const name of ["playwright-core", "playwright"]) {
    try {
      return { mod: require(name), name, path: name };
    } catch (e) {
      tried.push(`${name}: ${e.code || e.message}`);
    }
    for (const root of roots) {
      try {
        const p = path.join(root, name);
        return { mod: require(p), name, path: p };
      } catch (e) {
        tried.push(`${p}: ${e.code || e.message}`);
      }
    }
  }
  return { mod: null, tried };
}

function findChromium(mod) {
  const env = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
  if (env) return env;
  const base = path.join(os.homedir(), "AppData", "Local", "ms-playwright");
  const fs = require("fs");
  try {
    const dirs = fs.readdirSync(base).filter((d) => d.startsWith("chromium-")).sort().reverse();
    for (const d of dirs) {
      for (const rel of ["chrome-win64/chrome.exe", "chrome-win/chrome.exe",
                         "chrome-linux/chrome", "chrome-mac/Chromium.app/Contents/MacOS/Chromium"]) {
        const p = path.join(base, d, rel);
        if (fs.existsSync(p)) return p;
      }
    }
  } catch (e) {
    return "";
  }
  return "";
}

async function main() {
  const url = arg("url", "https://www.yiwugo.com/search?q=" + encodeURIComponent("耳夹"));
  const timeout = Number(arg("timeout", "45000"));
  const out = {
    checked_at: new Date().toISOString(),
    url,
    playwright: { available: false, package: "", path: "" },
    chromium: { available: false, path: "" },
    page: { loaded: false, http_status: null, title: "", results_rendered: 0 },
    login: { required_for_this_page: null, state: "UNKNOWN" },
    verdict: "UNSUPPORTED",
    notes: [],
    credentials_logged: false,
  };

  const pw = loadPlaywright();
  if (!pw.mod) {
    out.notes.push("未找到 playwright/playwright-core：" + (pw.tried || []).slice(0, 3).join(" | "));
    console.log(JSON.stringify(out, null, 2));
    process.exit(2);
  }
  out.playwright = { available: true, package: pw.name, path: pw.path };

  const exe = findChromium(pw.mod);
  out.chromium.path = exe;
  let browser;
  try {
    browser = await pw.mod.chromium.launch({
      headless: true,
      executablePath: exe || undefined,
      args: ["--no-sandbox"],
    });
  } catch (e) {
    out.notes.push("Chromium 启动失败: " + String(e).slice(0, 200));
    console.log(JSON.stringify(out, null, 2));
    process.exit(3);
  }
  out.chromium.available = true;

  try {
    const ctx = await browser.newContext({
      locale: "zh-CN",
      viewport: { width: 1440, height: 900 },
      userAgent:
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    });
    const page = await ctx.newPage();
    const apiStatuses = [];
    page.on("response", (res) => {
      if (res.url().includes("/api/search/")) apiStatuses.push(res.status());
    });
    const resp = await page.goto(url, { waitUntil: "domcontentloaded", timeout });
    out.page.http_status = resp ? resp.status() : null;
    await page.waitForTimeout(6000);
    out.page.title = await page.title();
    // 义乌购搜索结果卡片（实测 .tile-item）；失败时为 0，不推断「无商品」
    out.page.results_rendered = await page.locator(".shop-list .tile-item").count();
    if (!out.page.results_rendered) {
      out.page.product_links = await page.locator('a[href*="/product/detail/"]').count();
    }
    const body = (await page.locator("body").innerText()).slice(0, 3000);
    out.page.loaded = Boolean(out.page.title) && body.length > 200;
    const loginHints = ["请登录", "登录后查看", "验证码", "安全验证", "滑动验证"];
    out.login.required_for_this_page = loginHints.some((k) => body.includes(k));
    out.login.state = out.login.required_for_this_page ? "LOGIN_OR_CAPTCHA" : "NOT_REQUIRED_FOR_THIS_PAGE";
    out.page.search_api_statuses = apiStatuses.slice(0, 10);
    if (out.page.results_rendered > 0 && apiStatuses.some((s) => s === 200)) {
      out.verdict = "BROWSER_OK";
    } else if (out.page.loaded) {
      out.verdict = "BROWSER_PARTIAL";
      out.notes.push("页面可加载但未确认搜索结果渲染（可能选择器变更或需要登录）");
    } else {
      out.verdict = "BROWSER_PARTIAL";
      out.notes.push("页面未正常渲染");
    }
    out.notes.push("本次仅打开公开页面，未读取/输出任何 cookie 或账号凭证");
  } catch (e) {
    out.notes.push("页面访问失败: " + String(e).slice(0, 200));
    out.verdict = "BROWSER_PARTIAL";
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(out, null, 2));
}

main().catch((e) => {
  console.error(String(e));
  process.exit(1);
});
