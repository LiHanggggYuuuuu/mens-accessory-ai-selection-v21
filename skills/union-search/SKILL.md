---
name: union-search
description: 扩平台搜品（淘宝联盟/京东联盟/多多进宝）。当需要补足以淘宝为主的覆盖、拿京东/拼多多平台的候选商品与价格时使用。无需店铺，推广者身份即可；凭证缺失时如实报「未接通」。
---

# Skill: union-search（联盟 API 全网搜品）

> 定位：给候选池补**平台维度**。cn-ecommerce-search 实测全为淘宝，京东/拼多多靠本 Skill。
> **本 Skill 只提供观测事实，不做推荐判断**——评分、价格带、机会排行都在 V2 流程里做。

## 何时使用

- 需要跨平台搜索商品（补足以淘宝为主的覆盖）
- 需要京东 / 拼多多的候选商品、销量、价格观测

## 何时不使用（When NOT to use）

- 需要**商品详情 / SKU 规格**：联盟接口给不出，应由 1688/义乌购详情或人工导入补齐
- 需要**抖音原生数据**：联盟是淘宝/京东/拼多多体系，不是抖音
- 账号/风控受限时**不绕过**：如实返回 `AUTH_REQUIRED` / `ACCESS_BLOCKED`，不尝试规避

## 前置条件与「未接通」判定

凭证走环境变量（三平台均为免费推广者身份，**不自动注册**）：

| 平台 | 环境变量 | 来源 |
|---|---|---|
| 淘宝 | `TAOBAO_APPKEY` / `TAOBAO_SECRET` / `TAOBAO_ADZONE_ID` | pub.alimama.com |
| 京东 | `JD_APPKEY` / `JD_SECRET` | union.jd.com |
| 拼多多 | `PDD_CLIENT_ID` / `PDD_CLIENT_SECRET` / `PDD_PID` | jinbao.pinduoduo.com |

缺凭证 → 返回 `AUTH_REQUIRED`，来源注册表记「未接通（适配器已实现，在线验收待完成）」。
**不得**因为缺凭证就编造商品，也不得让缺凭证阻塞其它阶段。

## 命令

```bash
# 凭证体检（不搜索，只报缺哪些变量）
python skills/union-search/scripts/union_search.py check

# 分页搜索（--page 从 1 开始；接口有下一页时才继续翻）
python skills/union-search/scripts/union_search.py search --platform taobao --keyword 古巴链 --limit 20 --page 1
python skills/union-search/scripts/union_search.py search --platform jd --keyword 古巴链 --page 1 --output data/input/union-search/jd_古巴链.json
python skills/union-search/scripts/union_search.py search --platform pdd --keyword 袖扣

# MediaCrawler 采集结果 → 内容/口碑证据
python skills/union-search/scripts/mediacrawler_import.py --input <导出.json> --out data/input/product-scorecard/quality.json
```

## 输出契约（每条商品）

```json
{
  "platform": "taobao|jd|pdd",
  "platform_product_id": "商品ID（num_iid / skuId / goods_id）",
  "product_name": "标题",
  "product_url": "商品链接",
  "image_url": "主图",
  "price": "价格原文或区间",
  "sales_raw": "销量原文（保留单位，不猜数值）",
  "sales_metric_window": "UNKNOWN|累计|近30天 等口径声明"
}
```

约定：

- **`platform_product_id` 必填**。没有平台 ID 时以规范化链接作为身份，**绝不用标题做身份**
  （同名不同款会被错误合并）。
- **`sales_raw` 原样保留**，不在这里换算成数字。换算由 `v2.normalize.parse_sales` 统一做，
  单位不明 / 占位 0 / NaN 都要能被识别出来。
- **`sales_metric_window` 必须声明**。口径不同的两期数据不能做环比（见竞品监控 T32）。
- `price` 为区间时保留区间，取值由 `v2.normalize.parse_money` 处理；货币未知时**不默认按人民币**。
- 拼多多接口价格单位为分、`sales_tip` 为脏文本——脚本内已转换，但转换结果仍要在
  `sales_raw` 里留原文，便于复核。

## 标准错误语义

| 情形 | 返回 | 含义 |
|---|---|---|
| 正常 | `OK` | 有数据 |
| 无结果 | `EMPTY` | 查得到但确实没有；**不等于失败** |
| 缺凭证 | `AUTH_REQUIRED` | 未接通，需配置环境变量 |
| 403/风控 | `ACCESS_BLOCKED` | 权限受限，不绕过 |
| 429 | `RATE_LIMITED` | 退避重试 |
| 超时/网络 | `NETWORK_ERROR` | 可重试 |
| 结构变了 | `INVALID_RESPONSE` | 字段缺失/格式变化，需修适配器 |

`EMPTY` 与 `INVALID_RESPONSE` **不得混判**：前者是「真的没有」，后者是「我们没看懂」。

## 已知限制（必须向下游披露）

- 联盟是「推广商品」视角：价格/销量字段齐全，但**无评价详情** → 口碑维仍需
  WebSearch 或 MediaCrawler 的内容导出，拿不到就留空走「未知」，不补默认分。
- 淘宝 `volume`、京东 `inOrderCount30Days`、拼多多 `sales_tip` 的**统计窗口互不相同**，
  跨平台比较销量前必须先对齐口径，否则会得出假结论。

## 边界与纪律

- **只读**：不注册账号、不付费订阅、不下单采购、不介入上架。
- **不输出密钥**：凭证只在环境变量里，日志与产物中一律不出现。
- 所有请求记入 V2 `v2_request_ledger`，预算与限流由 `v2/planner.py` 统一核算。

## 只提供观测，不做判断

本 Skill 的产物是「观测事实」。价格带、机会排行、推荐结论分别由
`pricing-analyzer`、`category-opportunity`、`product-scorecard` 负责——
避免同一件事在两处各算一遍、口径漂移。

## V2.1 契约增量（联盟搜品）

共性条款见 `docs/V2.1_Skill契约.md`，本节只写差异：

1. **三态来源分别声明**：`implementation_status` / `auth_status` / `live_verified` 各写各的。
   `taobao_union/jd_union/pdd_union` 当前是 `DECLARED + AUTH_REQUIRED + live_verified=false`，
   **凭证没配就写 AUTH_REQUIRED，不许用样例数据宣称已接通**。
2. **错误语义互斥**：401 → `AUTH_REQUIRED`（停止重试）；429 → `RATE_LIMITED`（按 `retry_after` 等）；
   额度耗尽 → `QUOTA_EXHAUSTED`（**不重置账本**）；空数组 → `EMPTY`（不是 0 供给）。
3. **销量保留原文**：`sales_raw` 原样保留（含「已拼10万+件」这类单位），
   **不猜数值、不写 0**；能解析时另给 `sales_value` 并标 `sales_parse_basis`。
4. **商品身份优先用平台 ID**：`platform_product_id` 缺失时才退化为标题+图哈希，
   并写 `identity_method`，便于下游去重。
5. **推广链接与商品链接分开**：`product_url`（可打开的商品页）与 `promotion_url`（带推广参数）
   不得互相覆盖，两者都要留。
