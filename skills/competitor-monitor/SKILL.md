---
name: competitor-monitor
description: 竞品店铺监控 - 跟踪同赛道店铺的上新与降价，识别选品盲区；竞品同口径销量显著增长时建议触发评分。用于选品工作流第五步。抓取不完整时不判下架，销量口径不同时不报暴涨。
---

# Skill 5: 竞品店铺监控 (competitor-monitor)

## 用途

监控配置的竞品店铺，输出「竞品动态周报」：上新清单、降价清单、销量增长预警、
**本次未覆盖清单**。

## 关键口径修正（V2，务必先读）

原实现有两个会直接导致错误结论的坑：

1. **把「这次没抓到」当成「商品下架」**。抓取抓一半时，上期有、本期没有的商品会被
   默默当成消失。V2 只在**本次覆盖已确认完整**、且该商品被**明确确认不存在**时才判下架；
   否则一律进 `unavailable`，原因写 `NOT_IN_CURRENT_CRAWL`，并注明「需下轮复核」。
2. **销量口径不同也照比**。上期「累计销量」、本期「近30天销量」时环比没有意义，
   会报出假的暴涨/暴跌。V2 要求两期 `sales_metric_window` **都被声明且一致**
   才做增长比较，否则不下结论。

## 输入

```json
{
  "coverage": "COMPLETE",
  "snapshots": [
    {
      "shop_name": "XX男装配饰",
      "sales_metric_window": "近30天",
      "coverage": "COMPLETE",
      "products": [
        {"product_name": "钛钢男士项链", "price": "39.9", "sales_volume": "5000",
         "sales_metric_window": "近30天", "product_url": "https://...", "confirmed_absent": false}
      ]
    }
  ]
}
```

- `coverage`：`COMPLETE`（本店商品已抓全）/ `PARTIAL`（只抓到一部分）。
  **不声明就按 `PARTIAL` 处理**——宁可记为不完整，也不要凭空断言下架
- `sales_metric_window`：本期口径，必填（累计 / 近30天 / 近7天 等）
- `prev_sales_metric_window`：上期口径。旧库快照表未必记录该字段，**两处都拿不到就
  视为口径未知**，脚本不做增长比较（不猜、不默认相同）
- `confirmed_absent`：只有人工或详情页**明确确认**商品不存在时才置 `true`

## 处理流程（Agent 执行）

### 第 1 步：抓取竞品在售商品

对每个竞品店铺查询在售商品，写入：`data/input/competitor-monitor/{job_id}_snapshot.json`

数据源不可用 → **不伪造**，跳过本 Skill，编排层标注。

### 第 2 步：对比识别动态

```bash
python skills/competitor-monitor/scripts/competitor_diff.py \
  --batch-id <BATCH_ID> --db-path data/selection.db
```

脚本与数据库上一期快照对比后输出周报；对比逻辑集中在 `v2/competitors.py`（纯函数，可契约测试）。

## 输出

```json
{
  "status": "OK",
  "batch_id": "W20261011",
  "coverage": "PARTIAL",
  "new_arrivals": [{"shop_name": "XX男装配饰", "product_name": "钛钢男士项链"}],
  "price_drops": [{"shop_name": "YY潮流配饰", "product_name": "...",
                   "from_price": 59.9, "to_price": 39.9, "drop_pct": "33%"}],
  "surge_alerts": [{"product_name": "...", "sales_volume": 12000,
                    "metric_window": "近30天", "action": "建议触发评分"}],
  "unavailable": [{"product_name": "旧款手链", "reason": "NOT_IN_CURRENT_CRAWL",
                   "action": "仅说明本次未抓到，**不得**据此判下架；需下轮复核"}],
  "notes": ["本次抓取未完整：上期有、本期未见的商品不判下架，仅列入 unavailable"]
}
```

## 识别规则（必须严格遵守）

| 动态 | 规则 | 前置条件 |
|---|---|---|
| 上新 | 本期出现、上期未出现 | 无需覆盖完整（见到即存在） |
| 降价 | 同商品价格较上期下降 ≥ 5% | 两期价格都能解析出数值 |
| 销量增长预警 | 同商品销量较上期增长 ≥ 50% | **两期 `sales_metric_window` 都声明且一致**，且销量为有效数值 |
| 下架 | 本期未见 **且** 覆盖 `COMPLETE` **且** `confirmed_absent=true` | 三者缺一不可 |
| 未覆盖 | 上期有、本期未见，但不满足下架三条件 | 一律列入 `unavailable`，原因 `NOT_IN_CURRENT_CRAWL` |

补充纪律：

- **不得**用「本期没抓到」替代「已确认下架」
- **不得**在销量口径不同/未声明时输出任何增长百分比
- 上期销量为 0 或缺失 → 增长率未定义，不输出增长结论
- **快照入库**：每次运行把最新快照写入 `competitor_snapshots`（带毫秒级 `captured_at`
  与 `batch_id`），作为下期基线
- **禁止幻觉**：所有商品信息必须来自真实抓取

## 范围边界与拒绝条件

**做什么**：跟踪配置的跨平台竞品店铺，输出上新/降价/增长周报，识别选品盲区并按规则建议复评。

**不做什么（When NOT to use）**：

- **无法监控抖音竞品店铺**（数据源无抖音店铺接口）——抖音同赛道账号需业务方手动关注
  3–5 个作为补充（输出中带该建议）
- 不适用于海外/跨境竞品监控
- 不适用于竞品广告投放/直播排期等运营级监控（不在数据源能力范围）

**数据源降级**：

- 主数据源不可用 → 可用 WebSearch 的「店铺 上新」文章作弱代理，标注来源、降低置信度
- 全部不可用 → `DATA_MISSING`，编排层跳过并标注，**部分快照也照常输出**（这是 T32 的场景）

**脏数据防御**：价格含 `¥`/区间、销量含 `万`/`k`/`+`/文本标签时由类型化解析器处理；
时间戳用毫秒级避免同秒冲突；坏记录跳过不中断对比，但要在输出里计数。

## V2.1 契约增量（竞品监控）

共性条款见 `docs/V2.1_Skill契约.md`，本节只写差异：

1. **缺失就 `DATA_MISSING`**：某店铺抓取失败 → 该店铺整体标 `DATA_MISSING` 并跳过，
   **不得用 0 / 空数组冒充「没有新品」**；`coverage` 必须写 `COMPLETE/PARTIAL/MISSING`。
2. **销量口径必须带窗口**：`sales_volume` 一律配 `sales_metric_window`（累计/近30天/UNKNOWN），
   不同窗口的销量不可直接比较，也不可加成总数。
3. **`competition_count` 不得来自搜索样本数**：搜索命中条数只能叫 `observed_supply_count`；
   两者混用会被当成「竞品很多」的伪证据。
4. **`confirmed_absent` 才是下架**：抓不到商品页可能是访问受限（`ACCESS_BLOCKED`），
   与「确认没有」是两件事，前者不得写成 `price_drops` 或下架结论。
5. **本 Skill 不改变选款状态**：竞品动态只作为评分卡「竞争」维的输入，
   不得直接改 `selection_status`。
