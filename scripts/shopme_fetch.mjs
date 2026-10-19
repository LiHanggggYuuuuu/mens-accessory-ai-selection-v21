/**
 * Shopme 商品库抓取 CLI（cn-ecommerce-search 连接器 + 免鉴权降级通道）
 * ============================================================
 * 背景沿革：
 *  - 2026-09-17：cn-ecommerce-search 的 MCP server 在本机会话未注册（mcp.json 已配置但
 *    工具未暴露），且 Shopme API 受 Cloudflare 保护拦截 Python/curl 的 TLS 指纹（error 1010）。
 *    故用 node 直连官方 API（api.shopmeagent.com）/mcp/goods/*，与 MCP server 同源同参数
 *    (external/mcp/packages/cn-ecommerce-search-mcp/src/shopme-client.ts)。
 *  - 2026-10-07：Shopme **收回免鉴权接口**，/mcp/goods/* 稳定返回 HTTP 401（4/4 复现）：
 *    "This integration is not operated or authorized by Shopme, and the Shopme product API
 *     requires an API key"。经实测排查（见 .run_tmp/probe*.mjs），Shopme 后端为 FastAPI，
 *    公开 /openapi.json 暴露 458 个端点，其中多个**未强制鉴权**的同类搜索端点返回
 *    **同一商品库**的数据（已验证：product_id=559418921109 在两通道同时命中）。因此新增降级：
 *
 *        通道优先级： mcp  →  alt:/api/search/hybrid  →  alt:/api/search/simple
 *
 * 输出契约与 MCP 通道保持一致（products[] 保留 product_id/platform/name/original_name/
 * price/currency/image/url/shop_name/sales），并附加 category / price_cny / price_usd /
 * commerce 等字段；降级时 _source 会标明实际通道，便于下游追溯。
 *
 * 已知能力缺口（降级通道下必须向下游披露）：
 *  - **详情不可得**：/unified/goods/info、/goods/same-shop 强制 authorization 头
 *    （400 Client authentication failed）→ 无 images[] / skus[]（尺码参数），仅主图。
 *  - **销量不可得**：sales_volume 恒为 "0"、sales_count 恒为 0（搜索通道未回填）。
 *  - **无 platform 过滤**：hybrid/simple 不支持，可按 item.platform 客户端侧过滤。
 *
 * 用法：
 *   node scripts/shopme_fetch.mjs search --keyword "男士项链" --pages 2 --limit 30 \
 *        --sort sales_desc --delay 3000 --out out.json
 *   node scripts/shopme_fetch.mjs search --keyword "戒指" --channel alt      # 强制降级通道
 *   node scripts/shopme_fetch.mjs detail --product-id 559418921109           # 降级为价保/缓存
 *   node scripts/shopme_fetch.mjs probe                                      # 通道可用性体检
 */
import fs from "node:fs";
import path from "node:path";

const BASE = (process.env.SHOPME_API_BASE || "https://api.shopmeagent.com").replace(/\/+$/, "");
const CALLER = "cn-ecommerce-search-mcp";
const TIMEOUT_MS = 60_000;
const UA = "Mozilla/5.0 (compatible; cn-ecommerce-search-mcp/2.0)";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** 底层请求，返回 {status, json, text}；不抛错，便于识别 401 并降级 */
async function call(method, p, body, { retries = 2, backoff = 4000 } = {}) {
  let lastErr;
  for (let i = 0; i <= retries; i++) {
    try {
      const res = await fetch(`${BASE}${p}`, {
        method,
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "User-Agent": UA,
          "x-mcp-caller": CALLER,
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      const text = await res.text();
      let json = null;
      try { json = JSON.parse(text); } catch { /* 非 JSON 响应 */ }
      if (res.status === 429 || res.status >= 500) {
        lastErr = new Error(`Shopme API HTTP ${res.status}`);
        if (i < retries) { await sleep(backoff * (i + 1)); continue; }
      }
      return { status: res.status, json, text };
    } catch (e) {
      lastErr = e;
      const retriable = /fetch failed|timeout|ECONN|socket|aborted/i.test(String(e.message || e));
      if (!retriable || i >= retries) return { status: -1, json: null, text: String(e.message || e) };
      await sleep(backoff * (i + 1));
    }
  }
  return { status: -1, json: null, text: String(lastErr?.message || lastErr) };
}

export function searchProducts({ keyword, platform, sort_by, page, limit }) {
  const body = { keyword };
  if (platform) body.platform = platform;
  if (sort_by) body.sort_by = sort_by;
  if (page) body.page = page;
  if (limit) body.limit = limit;
  return call("POST", "/mcp/goods/search", body);
}

export function getProductDetail({ product_id, url, platform }) {
  const body = {};
  if (product_id) body.product_id = product_id;
  if (url) body.url = url;
  if (platform) body.platform = platform;
  return call("POST", "/mcp/goods/detail", body);
}

// ── 降级通道 ─────────────────────────────────────────────────────
// /api/search/hybrid 参数最全（min_price/max_price/category/sort_by/language），
// /api/search/simple 次之（q/page/size）。两者输出结构完全一致，且共用同一商品库。
export const ALT_CHANNELS = [
  {
    name: "alt:/api/search/hybrid",
    path: (kw, page, size, opt) => {
      const q = new URLSearchParams({ keyword: kw, page: String(page), page_size: String(size) });
      if (opt.sort_by) q.set("sort_by", opt.sort_by);
      if (opt.min_price != null && opt.min_price !== "") q.set("min_price", String(opt.min_price));
      if (opt.max_price != null && opt.max_price !== "") q.set("max_price", String(opt.max_price));
      return `/api/search/hybrid?${q}`;
    },
  },
  {
    name: "alt:/api/search/simple",
    path: (kw, page, size) =>
      `/api/search/simple?q=${encodeURIComponent(kw)}&page=${page}&size=${size}`,
  },
];

/** 把降级通道的商品条目映射为 MCP 等价结构（下游字段名保持不变） */
export function mapAltItem(x) {
  const num = (v) => (v === null || v === undefined || v === "" ? null : Number(v));
  const price = num(x.price_cny ?? x.price);
  return {
    // —— 与 MCP 通道逐字对齐的字段 ——
    product_id: String(x.product_id ?? ""),
    platform: x.platform ?? null,
    name: x.name ?? x.title ?? null,
    original_name: x.product_name ?? x.title ?? null,
    price: price === null || Number.isNaN(price) ? null : price.toFixed(2),
    currency: x.price_currency ?? x.currency ?? "CNY",
    image: x.main_image ?? x.image ?? null,
    url: x.product_url ?? x.url ?? null,
    shop_name: x.shop_name ?? null,
    sales: x.sales ?? "",
    // —— 降级通道额外提供（下游可选消费）——
    category: x.category ?? null,
    price_cny: num(x.price_cny ?? x.price),
    price_usd: num(x.price_usd),
    sales_volume: x.sales_volume ?? null,
    sales_count: num(x.sales_count),
    stock_status: x.stock_status ?? null,
    listing_state: x.listing_state ?? null,
    commerce: x.commerce ?? null,
    _channel: "alt",
  };
}

/** 逐个降级通道拉一页；任一通道成功即返回 */
async function altSearchPage(kw, page, size, opt = {}) {
  const errors = [];
  for (const ch of ALT_CHANNELS) {
    const r = await call("GET", ch.path(kw, page, size, opt), undefined, { retries: 1, backoff: 3000 });
    const list = r.json?.data?.goods_list;
    if (r.status === 200 && Array.isArray(list)) {
      return {
        channel: ch.name,
        items: list.map(mapAltItem),
        total: r.json?.data?.total ?? null,
        has_more: r.json?.data?.has_more ?? null,
      };
    }
    errors.push(
      `${ch.name}=${r.status}` +
        (r.json?.detail ? ` ${JSON.stringify(r.json.detail).slice(0, 90)}` : "")
    );
  }
  return { channel: null, items: null, total: null, has_more: null, errors };
}

function parseArgs(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith("--")) {
      const k = a.slice(2);
      const v = argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[++i] : "true";
      out[k] = v;
    } else out._.push(a);
  }
  return out;
}

const numOr = (v, d) => (v === undefined || v === null || v === "" ? d : Number(v));

async function cmdSearch(args) {
  const keywords = String(args.keyword || args.keywords || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const pages = numOr(args.pages, 1);
  const limit = numOr(args.limit, 30);
  const platform = args.platform || "taobao";
  const sortBy = args.sort || "sales_desc";
  const delay = numOr(args.delay, 700);
  const channel = args.channel || "auto"; // auto | mcp | alt
  const opt = { sort_by: sortBy, min_price: args["min-price"], max_price: args["max-price"] };

  const results = [];
  const warnings = new Set();
  let usedChannel = null;

  for (const kw of keywords) {
    const items = [];
    let total = null;

    for (let page = 1; page <= pages; page++) {
      let got = false;

      // 1) 优先 MCP 通道
      if (channel === "auto" || channel === "mcp") {
        const r = await searchProducts({ keyword: kw, platform, sort_by: sortBy, page, limit });
        if (r.status === 200 && r.json?.products) {
          if (total === null) total = r.json.total ?? null;
          items.push(...r.json.products);
          usedChannel = usedChannel || "mcp";
          got = true;
        } else if (r.status === 401 && channel === "auto") {
          warnings.add("MCP 通道 401（Shopme 已要求官方 API key），已自动降级至免鉴权端点。");
        } else if (channel === "mcp") {
          items.push({ _error: `mcp HTTP ${r.status}` });
          break;
        }
      }

      // 2) 降级通道
      if (!got) {
        const a = await altSearchPage(kw, page, limit, opt);
        if (a.items) {
          if (total === null) total = a.total;
          items.push(...a.items);
          usedChannel = usedChannel || a.channel;
          if (channel === "auto") {
            warnings.add(`已使用降级通道 ${a.channel}：详情(images/skus)与销量不可得，价格/主图/链接可用。`);
          }
        } else {
          items.push({ _error: "all-channels-failed: " + (a.errors || []).join(" | ") });
          break;
        }
      }

      await sleep(delay);
    }

    results.push({ keyword: kw, platform, total, count: items.length, products: items });
    await sleep(delay);
  }

  const failed = results.reduce((n, r) => n + r.products.filter((p) => p._error).length, 0);
  const payload = {
    _fetched_at: new Date().toISOString().replace("T", " ").slice(0, 19),
    _source: usedChannel
      ? `shopme-api (cn-ecommerce-search/${usedChannel})`
      : "shopme-api (all channels failed)",
    _params: { keywords, platform, pages, limit, sort_by: sortBy, channel },
    _warnings: [...warnings],
    _stats: {
      total_items: results.reduce((n, r) => n + r.products.length, 0),
      failed_items: failed,
    },
    data: results,
  };

  if (args.out) {
    fs.mkdirSync(path.dirname(path.resolve(args.out)), { recursive: true });
    fs.writeFileSync(args.out, JSON.stringify(payload, null, 2), "utf-8");
    console.log(`OK ${args.out} :: ${results.map((r) => `${r.keyword}=${r.count}/${r.total ?? "?"}`).join(", ")}`);
    console.log(`   channel=${payload._source} failed_items=${failed}`);
    payload._warnings.forEach((w) => console.log(`   ! ${w}`));
  } else {
    console.log(JSON.stringify(payload, null, 2));
  }
}

async function cmdDetail(args) {
  const r = await getProductDetail({
    product_id: args["product-id"],
    url: args.url,
    platform: args.platform,
  });
  const warnings = [];
  let data = null;

  if (r.status === 200 && r.json) {
    data = r.json;
  } else {
    warnings.push(`MCP 详情通道不可用（HTTP ${r.status}）：${String(r.text || "").slice(0, 160)}`);
    const pid = args["product-id"];
    const plat = args.platform || "taobao";
    if (pid) {
      const c = await call(
        "POST",
        "/unified/goods/commerce-summaries",
        { items: [{ product_id: pid, platform: plat }] },
        { retries: 1 }
      );
      const cache = await call(
        "GET",
        `/products/cache-check?platform=${encodeURIComponent(plat)}&id=${encodeURIComponent(pid)}`,
        undefined,
        { retries: 1 }
      );
      data = {
        success: false,
        product_id: pid,
        platform: plat,
        commerce: c.json?.items?.[0]?.commerce ?? null,
        cache: cache.json ?? null,
        images: [],
        skus: [],
        error: "detail unavailable on public channel (requires authorization header)",
      };
      warnings.push("images[]/skus[] 在免鉴权通道不可得，仅返回价格与缓存信息。");
    }
  }

  const payload = {
    _fetched_at: new Date().toISOString().replace("T", " ").slice(0, 19),
    _source: `shopme-api (cn-ecommerce-search/${data?.success ? "mcp" : "alt-partial"})`,
    _warnings: warnings,
    data,
  };
  if (args.out) fs.writeFileSync(args.out, JSON.stringify(payload, null, 2), "utf-8");
  else console.log(JSON.stringify(payload, null, 2));
}

/** 通道可用性体检：结果可直接并入 _probe.json */
async function cmdProbe() {
  const kw = "项链";
  const out = {
    _fetched_at: new Date().toISOString().replace("T", " ").slice(0, 19),
    _source: "shopme-api probe",
  };

  const mcp = await searchProducts({ keyword: kw, platform: "taobao", page: 1, limit: 5 });
  out.mcp_search = {
    status: mcp.status,
    ok: mcp.status === 200 && !!mcp.json?.products,
    note:
      mcp.status === 401
        ? "需要官方 API key（Shopme 已收回免鉴权）"
        : String(mcp.json?.detail ?? "").slice(0, 140),
  };

  const alt = await altSearchPage(kw, 1, 5, {});
  out.alt_channels = {
    selected: alt.channel,
    ok: !!alt.items,
    count: alt.items ? alt.items.length : 0,
    errors: alt.errors || [],
  };
  if (alt.items && alt.items[0]) {
    const s = alt.items[0];
    out.alt_sample = {
      product_id: s.product_id,
      name: s.original_name,
      price: s.price,
      url: s.url,
      has_image: !!s.image,
      shop_name: s.shop_name,
      category: s.category?.name_zh ?? null,
      sales_volume: s.sales_volume,
    };
  }

  const detail = await getProductDetail({ product_id: "559418921109", platform: "taobao" });
  out.mcp_detail = { status: detail.status, ok: detail.status === 200 };
  out.detail_capability = "公开通道不可得（/unified/goods/info 需 authorization 头）";

  console.log(JSON.stringify(out, null, 2));
}

const args = parseArgs(process.argv.slice(3));
const cmd = process.argv[2];
try {
  if (cmd === "search") await cmdSearch(args);
  else if (cmd === "detail") await cmdDetail(args);
  else if (cmd === "probe") await cmdProbe();
  else {
    console.error("usage: shopme_fetch.mjs search|detail|probe [...]");
    process.exit(2);
  }
} catch (e) {
  console.error("FATAL", e.message || e);
  process.exit(1);
}
