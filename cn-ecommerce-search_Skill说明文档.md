# cn-ecommerce-search Skill 说明文档

> 中国电商跨平台商品搜索 MCP Skill，零配置、免 API Key。

---

## 一、基本信息

| 项目 | 内容 |
|------|------|
| **Skill 名称** | cn-ecommerce-search |
| **开发团队** | Shopme (shopmeskills) |
| **GitHub 仓库** | https://github.com/shopmeskills/mcp |
| **npm 包** | `@shopmeagent/cn-ecommerce-search-mcp` |
| **后端 API** | `https://api.shopmeagent.com` |
| **费用** | 免费，无需 API Key |
| **协议** | 开源社区 Skill |
| **文档参考** | https://www.toolify.ai/zh/openclaw-skills/cn-ecommerce-search-16518 |

---

## 二、安装与配置

### MCP Server 配置

```json
{
  "mcpServers": {
    "cn-ecommerce-search": {
      "command": "npx",
      "args": ["-y", "@shopmeagent/cn-ecommerce-search-mcp"]
    }
  }
}
```

### 环境变量

**无需任何环境变量即可使用。**

可选配置：

| 变量名 | 默认值 | 说明 |
|--------|--------|------|
| `SHOPME_API_BASE` | `https://api.shopmeagent.com` | 覆盖 API 端点（如本地开发用 `http://localhost:8000`） |

---

## 三、支持的电商平台

| 平台 | 代码 | 定位 | 价格区间 | 典型买家 |
|------|------|------|----------|----------|
| 淘宝 | `taobao` | 最大商品池，消费品 | ¥ 低-中 | 大众消费者 |
| 天猫 | `tmall` | 品牌旗舰店，品质保证 | ¥ 中-高 | 品质导向用户 |
| 京东 | `jd` | 电子产品，快物流 | ¥ 中 | 品质+速度需求 |
| 拼多多 | `pdd` | 最低价格，团购 | ¥ 低 | 价格敏感用户 |
| 1688 | `ali1688` | 批发/工厂价 | ¥ 最低 | B端/无货源卖家 |
| 速卖通 | `aliexpress` | 跨境出口 | ¥ 中 | 海外买家 |
| 抖音 | `douyin` | 直播电商，趋势品 | ¥ 低-中 | 年轻潮流用户 |
| 小红书 | `xhs` | 种草/生活方式 | ¥ 中 | 年轻女性为主 |

> **注意**：部分文档显示实际仅支持 3 个平台（淘宝、天猫、小红书），"8 大平台"为宣传口径，实际覆盖范围需工程师接入后验证。

---

## 四、核心能力（3 个工具）

### 4.1 search_products — 关键词搜索

跨平台检索商品，支持排序和筛选。

| 参数 | 类型 | 必填 | 默认值 | 说明 |
|------|------|------|--------|------|
| `keyword` | string | 是 | — | 搜索词（中文或英文） |
| `platform` | string | 否 | `all` | 按平台过滤（如 `taobao`, `jd`, `pdd`） |
| `sort_by` | string | 否 | `relevance` | 排序方式：`relevance` / `price_asc` / `price_desc` / `sales_desc` / `created_at` |
| `page` | number | 否 | `1` | 页码 |
| `limit` | number | 否 | `10` | 每页条数（最大 50） |

### 4.2 get_product_detail — 商品详情

通过商品 ID 或 URL 获取完整商品信息。

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `product_id` | string | 二选一 | 商品 ID（推荐，更快） |
| `url` | string | 二选一 | 商品 URL |
| `platform` | string | 否 | 平台提示，加速查找 |

### 4.3 parse_product_link — 链接解析

本地解析商品 URL，识别平台与商品 ID，无需 API 调用。

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `url` | string | 是 | 商品 URL 或包含 URL 的文本 |

---

## 五、支持的 URL 格式

| 平台 | URL 示例 |
|------|----------|
| 淘宝 | `item.taobao.com/item.htm?id=123456` |
| 天猫 | `detail.tmall.com/item.htm?id=123456` |
| 小红书 | `mall.xiaohongshu.com/goods-detail/xxx` |
| 短链接 | `e.tb.cn/xxx`, `m.tb.cn/xxx` |

---

## 六、价格说明

- 所有价格以 **人民币 (¥ / CNY)** 返回
- 参考汇率：1 USD ≈ 7.2 CNY
- 价格**不含运费和税费**，实际到手成本可能更高
- 1688 批发价通常比零售低 30%-70%

---

## 七、搜索技巧

1. **中文关键词效果最好**：英文关键词会自动同义词扩展，但中文结果更多
2. **用 `sales_desc` 排序找爆款**：按销量降序，快速发现热销品
3. **用 `platform` 过滤聚焦**：如只看抖音趋势品，设 `platform=douyin`
4. **URL 直达详情**：`get_product_detail` 支持直接传 URL，无需先解析

---

## 八、已知局限与风险

| 维度 | 说明 |
|------|------|
| **数据新鲜度** | 依赖 Shopme 聚合数据库，非实时直连各平台，价格/库存可能有延迟 |
| **平台覆盖存疑** | 宣传 8 大平台，部分文档仅确认 3 个（淘宝/天猫/小红书），需实测验证 |
| **功能边界** | 仅支持商品信息检索，无法下单、支付、跟踪物流 |
| **长期可持续性** | 免费第三方聚合服务，若 Shopme 停止运营或各平台封堵接口，服务可能中断 |
| **数据隐私** | 搜索关键词会上传至 Shopme 服务器，存在数据留痕风险 |
| **商品真实性** | 聚合数据未经平台官方验证，存在描述不符、假冒风险 |

---

## 九、在本项目中的角色

在「男士配饰 AI 选品自动化系统」中，cn-ecommerce-search 承担**数据获取层**的核心角色：

- **Skill 1 (趋势洞察)**：搜索各平台商品，分析品类供给量
- **Skill 2 (品类机会)**：获取品类商品数量、销量数据，计算机会指数
- **Skill 3 (价格带分析)**：拉取价格分布数据
- **Skill 4 (评分卡)**：获取候选商品详情
- **Skill 5 (竞品监控)**：查询竞品店铺在售商品

**降级方案**：当 cn-ecommerce-search 数据不足时，用 WebSearch 抓取公开报告/文章作为补充。

---

*文档生成时间：2026-08-05*
