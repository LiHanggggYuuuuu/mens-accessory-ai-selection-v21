# 男士配饰 AI 选品自动化系统 — 交付总览 (v1.1)

**版本**: V0.5 完整闭环 + 两步制审核（依据 PRD v1.1） | **日期**: 2026-08-05
**技术栈**: Python 3.13（零第三方依赖）+ SQLite（标准 SQL，可迁 PG）+ 本地构建 MCP 数据源

---

## 一、v1.1 升级内容（相对 v1.0）

| 项目 | v1.0 | v1.1 |
|------|------|------|
| 数据源策略 | 期望抖音数据 | **跨平台代理（淘宝/天猫/1688/小红书）+ 抖音人工验证** |
| Skill 1 | 抖音趋势洞察 | **跨平台趋势洞察**（来源平台标注 + douyin_verified=UNVERIFIED） |
| Skill 2/3 | 无偏差标注 | **data_source / douyin_competition=UNKNOWN / douyin_pricing_verified=false** |
| Skill 4 | 无置信度 | **confidence_level(HIGH/MEDIUM/LOW) + verification_prompt 抖音验证提示** |
| Skill 5 | 无盲区提示 | **抖音竞品人工补充建议** |
| 审核 | 单步 ✅/❌ | **两步制**：✅→CROSS_PLATFORM_APPROVED；抖音✅→FULLY_APPROVED；抖音❌→DOUYIN_REJECTED |
| 数据库 | 单状态 | **5 态状态机 + 新字段 + v1.0→v1.1 自动迁移** |

## 二、数据源配置状态（已完成）

| 数据源 | 状态 | 验证结果 |
|--------|------|---------|
| **cn-ecommerce-search** | ✅ 本地构建 + 真实调用验证 | npm 包 404 → 从 GitHub 源码构建成功；`search_products("男士钛钢项链")` 返回 12 条真实淘宝商品（价格/图片/店铺/销量） |
| **1688 官方 / 义乌购货源** | ✅ 本地适配器（source_1688.py / source_yiwugo.py） | 多平台货源 Top3 进货价（1688 API Key 7 天轮换；义乌购零门槛） |
| **WebSearch** | ✅ 内置 | — |

两者均已写入 `~/.workbuddy/mcp.json`，**用户需在连接器管理页点"信任"启用**。

## 三、测试验证结果（v1.1 全链路）

- ✅ **容错**：连接器未信任时工作流正常执行，DATA_MISSING 不崩溃
- ✅ **Skill 1**：多平台来源聚合（`['小红书','抖音']`）、douyin_verified=UNVERIFIED
- ✅ **Skill 4**：置信度 HIGH + 抖音验证提示完整生成
- ✅ **两步制审核（AC4）**：✅1,2→CROSS_PLATFORM_APPROVED；❌3→REJECTED；
  抖音✅1→FULLY_APPROVED；抖音❌2→DOUYIN_REJECTED（审核日志完整）
- ✅ **清单（AC2）**：趋势来源平台表 + 商品置信度/数据源/抖音验证提示 + 状态徽章
- ✅ **老库迁移**：v1.0 库自动 ALTER TABLE 补 v1.1 字段（幂等）

## 四、运行方式

```bash
python main.py check                        # 数据源状态
python main.py run                          # 运行工作流
python main.py report                       # 生成清单（含抖音验证提示）
python main.py review --command "✅ 1,3"     # 第一步: 跨平台
python main.py review --command "抖音✅ 1"   # 第二步: 抖音验证
python main.py status                       # 5 态统计
```

详细文档见 `docs/使用说明.md`

## 五、下一步

1. **用户启用连接器**：连接器管理页信任 cn-ecommerce-search（1688/义乌购货源为本地脚本，无需连接器）
2. **真实数据跑通**：Agent 用 MCP 工具抓真实数据写入 data/input/，跑通首轮真实选品
3. **抖音人工验证**：业务方按清单验证提示在抖音确认（V0.5 核心验证点）
4. **稳定后配置定时任务**：每周一/四 10:00（RRULE 在 config.py）
5. **V1.0**：审核日志反哺权重；盈利后接入蝉妈妈

## 六、已知边界（PRD v1.1 明确）

- 无抖音原生商品数据（抖音反爬 + API 需商家身份）→ 跨平台推断 + 人工验证
- cn-ecommerce-search 平台支持已核实为 3 个（淘宝/天猫/小红书）
- 单次工作流 < 15 分钟（PRD 8.1）；指数退避重试已实现
