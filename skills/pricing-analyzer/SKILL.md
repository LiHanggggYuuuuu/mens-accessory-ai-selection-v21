---
name: pricing-analyzer
description: 价格带分析 - 分析品类价格分布并测算贡献率（利润）。用于选品工作流第三步。区分「品类参考成本」与「单品已验证成本」，后者才可支撑商品级利润结论。
---

# Skill 3: 价格带分析 (pricing-analyzer)

## 用途

为品类找到**样本最集中的价格带**，并用货源报价测算贡献率，保证推品「有得赚」。

## 关键口径修正（V2，务必先读）

| 旧做法 | 为什么不成立 | V2 做法 |
|---|---|---|
| 同品类**最低批发价**直接当商品成本 | 不同规格/起订量/品质混用，成本偏低 → 利润虚高 | 该价格只作 **`CATEGORY_REFERENCE`（品类参考）**；商品级利润必须等 `EXACT_SKU` / `VERIFIED_EQUIVALENT` 报价 |
| 「毛利率」只减 5% 扣点 + 3 元运费 | 漏掉包装、采购运费分摊、营销、退货损耗 | 基础贡献额减「采购价 + 平台费 + 单件履约（运费/包装/采购运费分摊）」；情景贡献率再减营销/退货/其他 |
| 用「销量加权」找最好卖的桶 | 数据源销量可能是**二值代理或恒 0**，加权无意义 | 销量不可用时退化为「样本数最多的桶」，并在输出 `degradations` 里**明确标注退化** |
| 多个桶接近时优先选某个固定区间 | 把未经证实的平台偏好当规则 | 并列时按配置决定；未配置时不偏向，输出并列桶让人复核 |

## 输入

```json
{
  "categories": [{"category": "项链", "opportunity_score": 80}],
  "prices": [{"category": "项链", "price": "39.9-49.9", "sales_volume": "已拼10万+件",
              "sales_metric_window": "累计", "currency": "CNY"}],
  "sourcing": [{"category": "项链", "sourcing_cost": 8.5, "source_shop": "义乌XX饰品",
                "match_level": "CATEGORY_REFERENCE", "moq": 2}]
}
```

- 数值一律保留**原文**（`"1.2万"` / `"已拼10万+件"` / `"45%"`），由
  `v2.normalize.parse_money` / `parse_sales` 统一解析；解析不出就记缺失，**不猜**
- `sales_metric_window` 必须声明（累计 / 近30天 等）；口径不同的两期不可环比
- 币种未知时**不默认按人民币换算**

## 处理流程（Agent 执行）

### 第 1 步：拉取价格观测

对每个品类拉取商品售价（含区间）与实际可得的销量字段，写入：
`data/input/pricing-analyzer/{job_id}_prices.json`

### 第 2 步：拉取货源报价

```bash
# 数据源 A：1688 官方适配器（需 AK，7 天失效需重配）
python skills/pricing-analyzer/scripts/source_1688.py \
  --categories "戒指,手链,项链" \
  --output data/input/pricing-analyzer/{job_id}_1688_sourcing.json

# 数据源 B：义乌购（无需 key，走官方站内 API）
python skills/pricing-analyzer/scripts/source_yiwugo.py \
  --categories "戒指,手链,项链" \
  --output data/input/pricing-analyzer/{job_id}_yiwugo_sourcing.json
```

- 1688 依赖 `external/1688-shopkeeper/` 与已配置的 AK；AK 失效会报「签名无效/401」
  → **如实记为未接通**，不伪造成本
- 1688 连续请求会被静默降级为空结果 → 适配器已内置品类间隔；仍返回 0 商品时等 30–60s 重试
- 义乌购连续请求会触发风控（`code=-1`）→ 适配器已内置品类间隔
- 两个适配器都继承调用方的代理设置（不硬编码代理地址）

### 第 3 步：计算价格带与贡献率

```bash
python skills/pricing-analyzer/scripts/pricing_calc.py \
  --batch-id <BATCH_ID> --db-path data/selection.db
```

## 输出

```json
{
  "category": "项链",
  "best_pricing_band": {"min": 29.9, "max": 49.9},
  "suggested_price": 39.9,
  "estimated_cost": 8.5,
  "cost_match_level": "CATEGORY_REFERENCE",
  "expected_margin": "65%",
  "degradations": [
    "数据源未提供可用销量：最佳价格带退化为「样本数最多的桶」，不代表最好卖",
    "成本为品类最低批发价（CATEGORY_REFERENCE），不得作为单品的已验证成本用于利润率结论"
  ]
}
```

品类级输出里，`cost_match_level` **必须出现**。下游只要看到
`CATEGORY_REFERENCE` / `POSSIBLE_MATCH`，就不得给出商品级利润分。

## 匹配级别（决定能不能算商品级利润）

| 级别 | 含义 | 可否用于商品级利润 |
|---|---|---|
| `EXACT_SKU` | 有平台商品身份 + SKU | ✅ |
| `VERIFIED_EQUIVALENT` | 有平台商品身份 + 规格对得上 | ✅ |
| `POSSIBLE_MATCH` | 只对得上位置/品类，规格不明 | ❌ 仅类目参考 |
| `CATEGORY_REFERENCE` | 只有品类，没有单品身份 | ❌ 仅类目参考 |

报价还有**有效期**（默认 7 天）：过期的报价不可用于商品级利润，需刷新或人工确认。

## 贡献率定义（金额用 Decimal，禁止二进制浮点累计）

```
基础贡献额 = 拟售单价 − 采购单价 − 平台费用 − 单件履约成本
基础贡献率 = 基础贡献额 / 拟售单价
情景贡献率 = (基础贡献额 − 营销成本 − 退货损耗 − 其他逐件费用) / 拟售单价
平台费用   = 拟售单价 × 已配置费率
单件履约   = 发货运费 + 包装 + 采购运费分摊（分列，防重复计算）
```

- 售价/成本为**区间**时，同时算**保守**（最高采购价 + 最低售价）与**乐观**情景；
  **推荐门槛一律按保守基础贡献率**执行
- `基础贡献率 < 10%` → 一票否决（`HARD_REJECT`）；`10%–30%` → 谨慎；`≥ 30%` → 通过
- **未知 ≠ 低利润**：成本拿不到时，利润维记「未知」，绝不按 0 分或默认保守分处理
- 5% 费率与 3 元运费是**待店主核实的默认估计**，不是全平台实际费率

## 数据源降级

- 价格数据不可用 → 可用 WebSearch 比价页作弱代理，并标注来源与置信度下降
- 货源不可用（AK 失效/限流/网络）→ **成本记未知**，仍可输出价格带；
  利润维不参与评分（记「未知」，不补默认分）
- 两者都不可用 → `DATA_MISSING`，跳过并标注，**绝不伪造**

## 脏数据防御

价格可能含 `¥` / 千分位 / 区间（`"39.9-49.9"`）；销量含 `万` / `+` / 文本标签
（`"已拼10万+件"`）；比例含 `%`。一律经类型化解析器处理，失败按缺失记录
（带明确原因），**不中断整批**。

## V2.1 契约增量（价格带与利润）

共性条款见 `docs/V2.1_Skill契约.md`，本节只写差异：

1. **`price_band=None` 就是「不设限」**：配置为 `None` 时不得回退成 30–400 之类的隐含区间；
   脚本里也不许暗设默认带（V2.1 已删除该默认值）。
2. **销量不可用就不加权**：`sales_volume` 拿不到数值时（如只有「热销商品」文本标签），
   输出 `weighting: UNAVAILABLE` + `best_pricing_band.basis="SAMPLE_MODE"`，
   并明写「样本数最多的价格桶 ≠ 最好卖」。
3. **成本分级决定结论强度**：
   - `CATEGORY_REFERENCE`（品类最低价）→ 只能给「品类参考毛利」，**不得**写成单品已验证毛利
   - `VERIFIED_EQUIVALENT`（规格/SKU 级）→ 可参与单品利润结论，但仍需 `spec_known`
   - 无货源 → `expected_margin=null` + `unknown_reason`，**不填 0、不填占位值**
4. **毛利公式固定**：`(售价 − 进货价 − 售价×5% − 运费3) / 售价`，<10% 一票否决；
   参数改动必须记 `assumptions`，不得悄悄换公式。
5. **三层价格口径分开**：`sample_price` / `sourced_cost` / `suggested_price` 各自标注来源，
   不得混用同一个数字。
