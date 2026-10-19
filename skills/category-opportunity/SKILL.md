---
name: category-opportunity
description: 品类机会分析 - 基于趋势词，用数据说明各细分品类的样本供给、同口径增长与内容证据，输出可解释的机会分组。用于选品工作流第二步。不给「统一蓝海分」，未知增长就说不确定。
---

# Skill 2: 品类机会分析 (category-opportunity)

## 用途

基于 Skill 1 的趋势词，对比**样本供给**与**需求侧证据**，给出可解释的机会分组，
供下游决定先做哪些细分品类。

## 关键口径修正（V2，务必先读）

旧公式是 `(growth + 0.5) / ln(supply + 1) × content_potential × 1000`。它在增长未知时
把公式变成纯供给倒数，结果是**供给 5 / 12 / 30 / 50 全部得 100 分**——机会分饱和，
「样本少」被误读成「蓝海」。V2 取消该公式，改为：

1. 商品搜索返回数量只叫 **`observed_supply_count`（观测样本数）**，
   **不得**改名为「市场供给总数」，也不用其倒数代表竞争优势
2. 「供给越少机会越大」不再是结论，只能作为**待研究线索**呈现
3. 不给统一的百分制机会分。分组排序，各自说明排序依据：
   - **A 组**：有同口径增长 → 按 `growth` 降序
   - **B 组**：无增长但有同口径内容证据 → 按样本关注度降序
   - **C 组**：两者都没有 → **待研究**，不给蓝海结论

## 输入

```json
{
  "trends": [{"keyword": "钛钢项链", "heat_score": 85, "trend_direction": "UP"}],
  "records": [
    {"subcategory_id": "项链", "source_id": "shopme", "plan_version": "plan-v2",
     "metric": "supply", "window_days": 7, "coverage": 0.8, "observed_supply_count": 120}
  ]
}
```

## 处理流程

### 第 1 步：获取品类观测（Agent 调用数据源）

对每个趋势关键词查询：搜索匹配数（`observed_supply_count`）。**若要做增长，必须同时
记录 `source_id / plan_version / metric / window_days / coverage`**——缺任何一项，
两期就不可比，增长只能记未知。

落盘：`data/input/category-opportunity/{job_id}_stats.json`

数据源不可用 → **不伪造**，跳过本 Skill，编排层标注数据缺失。

### 第 2 步：计算与分组

```bash
python skills/category-opportunity/scripts/opportunity_calc.py \
  --batch-id <BATCH_ID> --db-path data/selection.db
```

### 第 3 步：入库并输出（脚本自动完成）

## 输出

```json
{
  "groups": {
    "A_GROWTH_RANKED": [{"subcategory_id": "项链", "growth": 0.42,
                          "ranking_basis": "同口径观测供给变化（growth，降序）"}],
    "B_ATTENTION_RANKED": [{"subcategory_id": "耳夹",
                             "sample_attention": {"unique_documents": 12}}],
    "C_TO_RESEARCH": [{"subcategory_id": "袖扣", "ranking_basis": "无同口径增长/内容证据 → 待研究"}]
  },
  "ranking_basis": "A 组按同口径增长降序；B 组按同口径内容证据的样本关注度降序；C 组待研究。",
  "metrics": {
    "observed_supply_count": "商品搜索返回数量（样本），非市场供给总数",
    "sample_attention": "标题/摘要词频（唯一证据文档去重），非市场热度",
    "growth": "仅同来源/同计划版本/同指标/同窗口长度且覆盖相近的两期可比"
  }
}
```

**输出全部候选，不静默截断。** 若因展示需要限制条数，必须写明被省略的条数。

## 增长可比性规则（必须严格遵守）

只有同时满足下列条件的**两期**才能算变化，否则 `growth = null`：

| 要求 | 说明 |
|---|---|
| 同 `source_id` | 不同来源的搜索计数不可比 |
| 同 `plan_version` | 查询计划变了，计数口径就变了 |
| 同 `metric` | `supply` 与 `sales` 是两种指标 |
| 同 `window_days` | 7 天口径 vs 30 天口径不能环比 |
| 有效覆盖相近 | 相差 > 20% 视为不可比 |

另有两种必须区分的情形：

- `NOT_COMPARABLE`：口径不一致 → 不下结论
- `NO_BASELINE`：上期为 0 → 显示「**新增**」，**不除以 0、不默认无限增长**

## 硬门槛与过滤

- `observed_supply_count < 5`（`--min-supply` 可配）→ 剔除该品类
  （几乎无货可卖，属于供给不足而非机会）
- 黑名单品类（`data/category_pool.json` 的 `blocked`，如香水）→ 剔除
- **不得**因「供给数少」就把品类自动升级为推荐；样本少只意味着证据少

## 数据源降级

- 主数据源不可用 → 可用 WebSearch 的品类文章作为**弱代理**，并标注来源为 WebSearch、
  相应降低置信度
- 全部不可用 → `DATA_MISSING`，跳过并在清单标注，**绝不伪造**

## 与定价/评分的分工

本 Skill 不产出价格带与利润结论（那是 `pricing-analyzer` 与 `product-scorecard` 的职责）。
跨 Skill 复用同一个数字时，必须沿用同一个口径定义，禁止各自重算。

## V2.1 契约增量（品类机会）

共性条款见 `docs/V2.1_Skill契约.md`，本节只写差异：

1. **供给门槛按「唯一商品身份」算**：`min_supply=5` 指的是 5 件不同商品，
   同款多链接、多颜色、多 SKU 只算 1 件。字段一律叫 `observed_supply_count`（样本量），
   **不得写成市场规模或竞品数**。
2. **样本少 ≠ 市场没供给**：已确认小类不因本轮只搜到 2 件而移出分母，
   只记 `shortfall` 与下一动作；移出分母必须由店主确认（豁免需 `reason/confirmed_by/confirmed_at`）。
3. **新小类只进 `candidate` 池**：达到 5 件门槛也只是「可提交确认」，
   未确认前 `affects_scope=false`，本批分母保持 52 个槽位不变。
4. **分组结论必须给排序依据**：A（增长）/B（内容证据）/C（待研究）三组各带 `ranking_basis`，
   C 组存在的意义就是「不许把没证据的排进前两组」。
5. **机会分不等于可下单**：本 Skill 输出 `opportunity_score`，不产出 `purchase_ready`。
