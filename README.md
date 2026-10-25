# 男士配饰 AI 选品系统（V2.1）

面向抖音小店的选品辅助系统：10 大类 / 52 小类品类体系下，按「选款合格 → 货源确认 → 可以采购 → 人工审批」四层分离的口径产出可审核选品名单。

纯 Python 标准库实现（无第三方依赖），SQLite 存储，命令行驱动。

## 核心设计

| 关注点 | 做法 |
|---|---|
| 状态分离 | `selection_status`（选款）/ `sourcing_status`（货源）/ `purchase_ready`（可采购）/ `approval_status`（审批）四轴互不冒充 |
| 三层覆盖 | `raw`（唯一商品身份）/ `selected`（合格唯一款式）/ `purchase_ready`（货源已确认），另有 research 候选单列，不计入达标 |
| 款式去重 | 标题去颜色/尺码归一后做簇键，同簇只计 1 款，避免同款多链接凑数 |
| 证据新鲜度 | 可售证据默认 7 天有效，超期判 `STALE`；导入时间不等于观测时间 |
| 视觉评分 | 正式选款门槛 12/20，8–11 分只进研究候选；单次评分不稳定，用多次取中位 |
| 来源契约 | `implementation_status` / `auth_status` / `live_verified` 三态分开；9 种错误语义互斥 |
| 预算账本 | 单一总账分桶（缺口 / 富化 / 探索），重试继承原桶，缓存命中记 0，续跑不清零 |
| 未知值 | 拿不到的销量、口碑、竞品数一律留空，不写 0，不猜数值 |

## 目录结构

```
main.py                 命令行入口（V1 / V2 双通道）
v2/                     选品核心：选款判定、覆盖计算、来源契约、预算、调度、报告
db/                     SQLite 访问层与表结构
scripts/                覆盖看板、批次跑批、离线派生批次、校验脚本
skills/                 5 个分析 Skill（趋势 / 品类 / 价格 / 评分卡 / 竞品）+ 联盟搜品
tests/                  单元与集成测试
docs/                   使用说明、契约、启动与恢复
```

## 快速开始

```bash
python -m unittest discover -s tests -q      # 或 python run_tests.py
python main.py --help                        # 查看全部子命令
python scripts/coverage_board.py             # 52 小类覆盖看板（只读，零采集）
python scripts/category_catalog.py           # 小类明细与补采优先级
python scripts/full_coverage.py --plan       # 缺口与成本计划（不发请求）
```

## 数据源状态

| 来源 | 已实现 | 已授权 | 实测接通 |
|---|---|---|---|
| manual_import | 是 | 本地可用 | 是 |
| alibaba_1688 | 是 | 本地可用 | 是（无图片、无分页） |
| shopme | 是 | 需官方 Key | 否（仅免鉴权搜索通道可用） |
| taobao / jd / pdd 联盟 | 仅声明 | 需凭证 | 否 |
| yiwugo | 部分 | 本地可用 | 否（未端到端验证） |

拿不到的数据记为 `DATA_MISSING` 并跳过，不使用 mock 冒充接通。

## 说明

- 本仓库不含真实店铺数据、批次数据库、商品图片与经营记录；这些仅本地留存。
- 视觉评分只评估图片设计质量，不代表实物质量或可采购性；货源需另行核验与索样。
