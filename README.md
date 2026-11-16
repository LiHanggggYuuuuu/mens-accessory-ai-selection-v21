# 男士配饰 AI 选品工作台

本机使用的选品辅助工具：在网页提交任务，由后台采集商品、核验可售证据、进行视觉评估，再保存结果供店主筛选和审核。前端 **Vue 3 + TypeScript + Vite**，后端 **FastAPI + Python**，数据保存在本机 **SQLite**。旧版 V2.1 命令行工具继续保留。

## 当前功能

- 11大类、37个起始小类；冷帽与毛线帽合并为针织帽，链型、图案、帽型等作为属性。
- 定向搜索和开放探索共用来源请求总预算，默认30%用于探索；目录外商品保留为待确认候选。
- 多查询取样、商品与款式去重、轮流视觉初筛及有预算限制的追加评估。
- 按大类保存店主喜欢／不喜欢的样例链接及理由，支持编辑、停用、恢复。
- 任务队列、进度、历史复核、结果筛选、CSV／报告导出、持久化反馈与独立验收统计。
- 选款合格、货源确认、可采购和人工审批分开记录；高分不等于可以采购。

## 首次安装（Windows PowerShell）

本次验证环境为 Windows、Python 3.14、Node.js 24，并已安装 pnpm。先准备 Python、Node.js 和 pnpm，再执行：

```powershell
git clone https://github.com/LiHanggggYuuuuu/mens-accessory-ai-selection-v21.git
cd mens-accessory-ai-selection-v21
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-web.txt
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
```

然后双击根目录 **start-web.cmd**；或者在项目根目录运行：

```powershell
.venv/Scripts/python.exe -m backend.launcher
```

浏览器打开 **http://127.0.0.1:8787**。保持启动窗口运行；关闭窗口或按 Ctrl+C 会停止服务。启动器同时管理 API 和后台执行器，本机同一时间只运行一个实例。

仓库不含真实历史批次、数据库、商品图片、缓存、登录信息或模型密钥。首次启动会创建本地数据目录；没有历史批次时，请选择「在线选品」。

## 第一次怎么用

1. 打开「样例库」，选择大类；必要时选填小类。建议重点大类先填3个喜欢、3个不喜欢的款，写清比例、配色、图案等具体原因。
2. 进入「新建任务」→「在线选品」，勾选少量小类，设置候选数量、来源请求上限和模型额度，再提交。
3. 在「任务记录」查看进度，完成后进入「选品结果」，查看图片、分数、理由、可售证据和分类属性。
4. 标注喜欢／不喜欢及原因，将未参与校准的新商品留作独立验收。满意款仍需人工核验货源和索样。

**样例链接当前只保存并供手动打开，不会自动读取页面或样例图片。模型参考你填写的名称、喜好和文字理由。** 独立验收样例不传入评分模型。

「未归类」商品仍可被评估；满足候选条件时显示「新方向候选」，仍待人工确认，不计作正式选款合格。

## 视觉评估需要额外配置

本仓库复用已有的 WorkBuddy／Qwen 视觉工具，**不包含该外部工具及其凭证**。调用入口预期存在于：

```text
%USERPROFILE%/.workbuddy/skills/deepseek-vision/scripts/vision.py
```

外部脚本需支持 `图片路径 --question 提示词 --max-chars 数量`，输出包含评分字段的 JSON。适配器见 [visual_assess.py](skills/product-scorecard/scripts/visual_assess.py)。模型名称和兼容端点可通过 `QWEN_VISION_MODEL`、`QWEN_BASE_URL` 配置；API Key 由外部视觉工具读取，配置在其本地环境中，不要提交到本仓库。

没有配置视觉工具时，把模型额度设为 **0**，可以仅采集并保存待评分商品；它们不会自动变成选款合格。网页存在不代表模型已经接通。图片下载与模型 API 请求不计入来源请求次数，模型另有额度并保守预留内部重试；实际模型调用可能产生费用。

## 数据保存与历史复核

- 默认网页数据库：`data/web/web.db`；每个任务的快照与报告在 `data/web/jobs/<任务编号>/`。
- 历史来源：`data/full_coverage/work/<批次>/<原小类>.json`，证据库位于 `data/full_coverage/db/`。
- `SELECTION_SOURCE_ROOT` 可指定历史来源根目录，`SELECTION_WEB_ROOT` 可指定网页数据根目录。
- 历史复核只读原始数据，使用新分类适配；没有历史输入时不会产生示例商品冒充真实结果。
- 备份与恢复应在停止服务后复制整个 `data/web`；历史来源数据另外备份。

## 开发与验证

在项目根目录启动 API 和执行器，分别使用两个终端：

```powershell
.venv/Scripts/python.exe -m backend.launcher --api
.venv/Scripts/python.exe -m backend.worker
```

再运行 `pnpm --dir frontend dev`。开发网页为 http://127.0.0.1:5173，Vite 将 `/api` 转发到8787；接口文档在 http://127.0.0.1:8787/docs。

```powershell
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt
$env:PYTHONUTF8='1'
$env:PYTHONIOENCODING='utf-8'
.venv/Scripts/python.exe -m unittest discover -s tests/web -q
pnpm --dir frontend test
pnpm --dir frontend build
```

完整旧套件可用 `python -m unittest discover -s tests -q`。部分旧测试依赖未发布的历史文件；本机既有1项 Cookie 提示断言失败。本次网页后端44项和前端2项验证通过，不将完整旧套件描述为全部通过。

## 目录与说明

| 目录／文件 | 用途 |
| --- | --- |
| `frontend/` | 网页表单、任务记录、结果、反馈和样例库 |
| `backend/` | API、任务存储、后台执行器、分类和采集适配 |
| `v2/` | 原选款判定、商品身份、价格及证据规则 |
| `skills/` | 分析与视觉评分工具适配 |
| `scripts/`、`main.py` | 旧版命令行批处理与辅助工具 |
| `tests/web/` | 网页后端回归测试 |
| `docs/web/` | 当前网页版本使用与开发说明 |

- [新分类与样例库使用说明](docs/web/新分类与样例库使用说明.md)
- [开发与使用指南](docs/web/开发与使用指南.md)
- [选品效果与店主待办](docs/web/选品效果升级与待办.md)
- [旧版命令行使用说明](docs/使用说明.md)

当前版本面向本机单用户，监听127.0.0.1。未提供公网部署所需的多人账号、权限和运维。在线网页选品来源目前为义乌购；原 CLI 的其他来源声明不代表网页已完成接入。视觉评分只表达图片中的风格和观感，不证明实物质量、销量、材质或采购条件。
