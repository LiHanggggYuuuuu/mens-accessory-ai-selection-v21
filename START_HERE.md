# 从这里开始（正式版，2026-10-21 起）

正式路径：`D:\WorkBuddy\电商自动化应用开发`
版本：`master@f6a402a`（由实验分支 `workbuddy/master-8b9f615b` 快进合并，**未推送远端**）

```bat
cd /d D:\WorkBuddy\电商自动化应用开发

python scripts/coverage_board.py                                   :: 52 小类覆盖看板
python scripts/selection_round.py --tags cov1,cov2,cov3,cov4,cov5 :: 全量选品名单（42 件/18 小类）
python scripts/full_coverage.py --plan                             :: 下一步选品计划（零请求）
python run_tests.py                                                :: 531 项测试
```

- 详细启动方式 / 数据布局 / 恢复步骤：`docs\正式版启动与恢复_20261021.md`
- 旧版完整备份：`D:\WorkBuddy\backups\PROD_REPLACE_20261021\`（恢复看同目录 `RESTORE.md`）

注意事项：
1. `main.py status` 走的是 V1 审核库，当前为 0 件属正常；新版成果在 `data\full_coverage\` 与 `data\reports\`。
2. `selection_round.py` 默认只跑 `cov1,cov2,cov3`；要全量必须显式写 5 个 tag。
3. 旧数据库只作为备份保留，未合并进新库。
