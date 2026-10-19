// 商品链接可打开性核验（真实浏览器打开，不看接口状态码）
//
// 为什么单独做：店主多次因「链接打不开」否决商品，而详情接口 200 / 可售字段齐全
// 都不能证明人在浏览器里能看到这个商品页。
//
// 用法：
//   node scripts/link_probe.mjs --input links.json [--json] [--timeout 45000]
// 输入： [{"product_id":"977737977","title":"泰银吉祥繁花戒指","product_url":"https://..."}]
// 输出：每件 {http_status, title, body_len, title_hit, price_hit, delisted_hint, verdict}
// 只打开公开商品页，不读取/输出任何 cookie 或账号凭证。
import { createRequire } from "module";
import fs from "fs";
import os from "os";
import path from "path";

const require = createRequire(import.meta.url);

function arg(name, def) {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : def;
}

function loadPlaywright() {
  const roots = [
    ...(process.env.NODE_PATH ? process.env.NODE_PATH.split(path.delimiter) : []),
    path.join(os.homedir(), ".workbuddy", "binaries", "node", "workspace", "node_modules"),
    path.join(process.cwd(), "node_modules"),
  ];
  for (const name of ["playwright-core", "playwright"]) {
    try {
      return { mod: require(name), name };
    } catch (e) {
      for (const root of roots) {
        try {
          return { mod: require(path.join(root, name)), name };
        } catch (e2) { /* next */ }
      }
    }
  }
  return { mod: null };
}

function findChromium() {
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE) return process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
  const base = path.join(os.homedir(), "AppData", "Local", "ms-playwright");
  try {
    for (const d of fs.readdirSync(base).filter((x) => x.startsWith("chromium-")).sort().reverse()) {
      for (const rel of ["chrome-win64/chrome.exe", "chrome-win/chrome.exe",
                         "chrome-linux/chrome", "chrome-mac/Chromium.app/Contents/MacOS/Chromium"]) {
        const p = path.join(base, d, rel);
        if (fs.existsSync(p)) return p;
      }
    }
  } catch (e) { /* ignore */ }
  return "";
}

// 下架/失效的页面特征（只做提示，不单凭一句文案判死）
const DELISTED = ["商品已下架", "已下架", "商品不存在", "已删除", "该商品已失效", "页面不存在"];
const BUY_HINTS = ["加入进货单", "立即订购", "起订量", "起批", "采购", "加入购物车"];

function squash(s) {
  return (s || "").replace(/\s+/g, "");
}

async function main() {
  const input = arg("input", "");
  const timeout = Number(arg("timeout", "45000"));
  if (!input) {
    console.error("缺少 --input <json>");
    process.exit(1);
  }
  const items = JSON.parse(fs.readFileSync(input, "utf8"));

  const pw = loadPlaywright();
  if (!pw.mod) {
    console.log(JSON.stringify({ status: "NO_PLAYWRIGHT" }));
    process.exit(2);
  }
  const browser = await pw.mod.chromium.launch({
    headless: true, executablePath: findChromium() || undefined, args: ["--no-sandbox"],
  });
  const ctx = await browser.newContext({
    locale: "zh-CN",
    viewport: { width: 1440, height: 900 },
    userAgent:
      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
  });

  const results = [];
  try {
    for (const it of items) {
      const rec = {
        product_id: it.product_id,
        product_url: it.product_url,
        http_status: null, page_title: "", body_len: 0,
        title_hit: false, price_hit: false, buy_hint: false,
        delisted_hint: [], verdict: "UNKNOWN",
      };
      const page = await ctx.newPage();
      try {
        const resp = await page.goto(it.product_url, { waitUntil: "domcontentloaded", timeout });
        rec.http_status = resp ? resp.status() : null;
        await page.waitForTimeout(3500);
        rec.page_title = await page.title();
        const body = await page.locator("body").innerText().catch(() => "");
        rec.body_len = body.length;
        const flat = squash(body);
        // 标题命中：取商品名前 8 个非空字符，容忍搜索页标题与详情页差异
        const probe = squash(it.title || "").slice(0, 8);
        rec.title_hit = probe.length >= 3 && flat.includes(probe);
        rec.price_hit = /[¥￥]\s?\d/.test(flat);
        rec.buy_hint = BUY_HINTS.some((k) => flat.includes(k));
        rec.delisted_hint = DELISTED.filter((k) => flat.includes(k));
        if (rec.http_status === 200 && rec.body_len > 500 && rec.title_hit && !rec.delisted_hint.length) {
          rec.verdict = "OPENABLE";
        } else if (rec.http_status === 200 && rec.body_len > 500 && !rec.delisted_hint.length) {
          rec.verdict = "OPENABLE_TITLE_UNCONFIRMED";
        } else {
          rec.verdict = "BROKEN";
        }
      } catch (e) {
        rec.error = String(e).slice(0, 160);
        rec.verdict = "BROKEN";
      } finally {
        await page.close();
        results.push(rec);
      }
      console.error(`  [${rec.verdict}] ${rec.product_id} http=${rec.http_status} ` +
                    `title_hit=${rec.title_hit} len=${rec.body_len}`);
    }
  } finally {
    await browser.close();
  }

  const out = {
    checked_at: new Date().toISOString(),
    total: results.length,
    openable: results.filter((r) => r.verdict === "OPENABLE").length,
    unconfirmed: results.filter((r) => r.verdict === "OPENABLE_TITLE_UNCONFIRMED").length,
    broken: results.filter((r) => r.verdict === "BROKEN").length,
    credentials_logged: false,
    results,
  };
  console.log(JSON.stringify(out, null, 2));
}

main().catch((e) => {
  console.log(JSON.stringify({ status: "ERROR", error: String(e).slice(0, 300) }));
  process.exit(1);
});
