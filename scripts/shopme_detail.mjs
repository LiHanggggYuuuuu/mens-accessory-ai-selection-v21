#!/usr/bin/env node
/**
 * Shopme 详情补充器（免鉴权通道）
 *
 * 背景：POST /mcp/goods/* 自 2026-10-07 起要求官方 API key（稳定 401）。
 * 但 GET /unified/goods/seo-summary?product_id=X 仍免鉴权可用，能返回：
 *   商品名、真实平台 URL、价格/原价/折扣价、变体数、在库数、多图、店铺、SKU 数。
 *
 * 用法：
 *   node scripts/shopme_detail.mjs --ids 123,456 --out detail.json
 *   node scripts/shopme_detail.mjs --from .run_tmp/url_domain_check.json --limit 50 --out detail.json
 *   node scripts/shopme_detail.mjs --batch-id FULL_20261011 --out data/batches/FULL_20261011/shopme_detail.json
 *
 * 产出的 product_url 视为「真实平台链接」，可用于修正搜索通道给的
 * item.taobao.com / detail.tmall.com 域名错配问题。
 *
 * 不做任何鉴权绕过：只调用公开可用的 GET 端点。
 */
import https from "node:https";
import fs from "node:fs";
import path from "node:path";

const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

function arg(name, def = null) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : def;
}
function flag(name) {
  return process.argv.includes(`--${name}`);
}

function getJson(p, timeoutMs = 9000) {
  return new Promise((resolve) => {
    const req = https.request(
      {
        hostname: "api.shopmeagent.com",
        path: p,
        method: "GET",
        timeout: timeoutMs,
        headers: { "User-Agent": UA, Accept: "application/json" },
      },
      (res) => {
        let b = "";
        res.setEncoding("utf8");
        res.on("data", (d) => (b += d));
        res.on("end", () => {
          let j = null;
          try { j = JSON.parse(b); } catch {}
          resolve({ status: res.statusCode, json: j });
        });
      }
    );
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", () => resolve({ status: -1, json: null }));
    req.end();
  });
}

const hostOf = (u) => String(u || "").match(/\/\/([^/]+)/)?.[1] || "";

/** 从各种输入文件里抽 product_id */
function collectIds() {
  const ids = new Set();
  const direct = arg("ids");
  if (direct) for (const x of direct.split(",")) if (x.trim()) ids.add(x.trim());

  const from = arg("from");
  if (from && fs.existsSync(from)) {
    const d = JSON.parse(fs.readFileSync(from, "utf8"));
    const walk = (o) => {
      if (!o) return;
      if (Array.isArray(o)) return o.forEach(walk);
      if (typeof o === "object") {
        const pid = o.product_id || o.productId || o.id;
        if (pid && /^\d{6,}$/.test(String(pid))) ids.add(String(pid));
        Object.values(o).forEach(walk);
      }
    };
    walk(d);
  }

  const batchId = arg("batch-id");
  if (batchId) {
    const summaryPath = path.join("data", "batches", batchId, "reports", "summary.json");
    if (fs.existsSync(summaryPath)) {
      const s = JSON.parse(fs.readFileSync(summaryPath, "utf8"));
      for (const p of s.products || []) {
        const m = String(p.product_key || "").match(/^(?:taobao|tmall):(\d+)$/);
        if (m) ids.add(m[1]);
      }
    }
  }
  return [...ids];
}

const ids = collectIds();
const limit = parseInt(arg("limit", "0"), 10);
const work = limit > 0 ? ids.slice(0, limit) : ids;
const outPath = arg("out", ".run_tmp/shopme_detail.json");
const concurrency = parseInt(arg("concurrency", "1"), 10);

if (!work.length) {
  console.error("没有可处理的 product_id。用 --ids / --from / --batch-id 指定来源。");
  process.exit(2);
}

console.log(`待查询 ${work.length} 个商品，并发 ${concurrency}，输出 ${outPath}`);

const result = {};
let ok = 0, miss = 0, err = 0, done = 0;

/** 增量落盘：长任务被中断也能保留已抓到的部分，避免整批重跑 */
function save(partial = true) {
  const hosts = {};
  for (const v of Object.values(result)) if (v.true_host) hosts[v.true_host] = (hosts[v.true_host] || 0) + 1;
  const payload = {
    _fetched_at: new Date().toISOString(),
    _source: "shopme GET /unified/goods/seo-summary (免鉴权)",
    _note: "product_url 为详情接口给出的真实平台链接，可用于修正搜索通道的域名错配",
    _partial: partial,
    stats: { total: work.length, done, ok, not_in_library: miss, error: err },
    hosts,
    items: result,
  };
  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  fs.writeFileSync(outPath, JSON.stringify(payload, null, 2));
}

async function one(id, attempt = 0) {
  const r = await getJson(`/unified/goods/seo-summary?product_id=${encodeURIComponent(id)}`);
  if (r.status === 200 && r.json) {
    const pi = r.json.product_info || {};
    const bi = pi.basic_info || {};
    const pr = bi.price_range || {};
    const media = pi.media || {};
    const seller = pi.seller_info || {};
    const url = bi.product_url || "";
    result[id] = {
      ok: true,
      name: bi.product_name || "",
      product_url: url,
      true_host: hostOf(url),
      price: bi.price ?? null,
      price_original: bi.price_original ?? null,
      deal_price: bi.deal_price ?? null,
      sales_volume: bi.sales_volume ?? "",
      sales_count: bi.sales_count ?? 0,
      variant_count: pr.variant_count ?? null,
      in_stock_count: pr.in_stock_count ?? null,
      images: media.images || [],
      image_count: media.image_count ?? (media.images || []).length,
      has_video: !!media.has_video,
      sku_count: seller.skuCount ?? null,
      shop: bi.shop || seller || null,
      platform: bi.platform || r.json.platform || "",
    };
    ok++;
    const hl = result[id].true_host;
    console.log(
      `OK   ${id} | ${hl.padEnd(17)} | ¥${bi.price} 原${bi.price_original ?? "-"} 折${bi.deal_price ?? "-"} ` +
        `| 变体${pr.variant_count ?? "-"} 在库${pr.in_stock_count ?? "-"} | 图${result[id].image_count}`
    );
  } else if (r.status === 404) {
    result[id] = { ok: false, reason: "not_in_library" };
    miss++;
  } else if (attempt < 1) {
    return one(id, attempt + 1); // 网络抖动重试一次，不缓存空结果
  } else {
    result[id] = { ok: false, reason: `error_${r.status}` };
    err++;
  }
  done++;
  if (done % 15 === 0) {
    save(true);
    console.log(`...进度 ${done}/${work.length}（已增量保存）`);
  }
  void 0;
}

let cursor = 0;
async function worker() {
  while (cursor < work.length) {
    const id = work[cursor++];
    try {
      await one(id);
    } catch (e) {
      result[id] = { ok: false, reason: `exception_${e.message}` };
      err++;
    }
    await new Promise((x) => setTimeout(x, 700));
  }
}

await Promise.all(Array.from({ length: Math.max(1, concurrency) }, worker));

save(false);
const hosts = {};
for (const v of Object.values(result)) if (v.true_host) hosts[v.true_host] = (hosts[v.true_host] || 0) + 1;
console.log(`\n完成：可得 ${ok} / 不在库 ${miss} / 异常 ${err}`);
console.log("真实平台域名分布:", hosts);
console.log("输出:", outPath);
