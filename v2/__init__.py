# -*- coding: utf-8 -*-
"""V2 升级包 - 男士配饰 AI 选品系统

本包为 PRD《选品工具V2升级PRD_WorkBuddy执行版.md》的实现载体，
在不破坏既有 main.py 入口与历史数据的前提下增量升级。

模块划分（对应 PRD 章节）：
  errors     标准错误语义与重试策略（FR-01 §5.3）
  normalize  类型化数值/金额/比例解析、时区时间（FR-03 §7.3）
  identity   商品身份、URL 规范化、去重与新颖性（FR-03 §7.1/§7.4）
  links      链接四态与内网访问防护（FR-04 §8.2）
  registry   数据源注册表与能力体检（FR-01）
  planner    三轮搜索计划（FR-02 §6.2/§6.3）
  store      批次目录、任务存储、断点续跑、租约锁（FR-07 §11.1）
  importer   授权文件导入（JSON/CSV）与隔离（FR-01/M2）
  collectors 各来源适配器（M2，可禁用/契约测试）
  coverage   覆盖指标（§4）
  scoring    六维评分区间与决策（FR-05 §9.2/§9.3）
  opportunity 机会卡含义修正（FR-05 §9.1）
  pricing    货源匹配与贡献率口径（FR-04 §8.3）
  migrate    数据库增量迁移与回滚（§14）
  reports    推荐/待验证/覆盖缺口三清单与快照（FR-06）
  batch      批次生命周期编排（FR-07）
"""

__version__ = "2.0.0"

SCHEMA_VERSION = "2.0"
