-- ============================================================
-- 男士配饰 AI 选品系统 - 数据库建表脚本 (v1.1)
-- 依据 PRD v1.1 第 7.2 节定义
-- 约束：全部使用标准 SQL 语法，兼容 SQLite / PostgreSQL，一键迁移
-- 注意：禁止使用任何数据库特有函数（如 datetime('now') 等）
-- v1.1 变更：跨平台代理数据策略 + 两步制审核状态机
-- ============================================================

-- 1. 趋势快照表 (v1.1: 增加来源平台与抖音验证状态)
CREATE TABLE IF NOT EXISTS trends (
    id TEXT PRIMARY KEY,
    keyword TEXT NOT NULL,
    heat_score INTEGER,
    trend_direction TEXT,           -- UP, DOWN, STABLE
    source_platforms TEXT,          -- JSON 数组字符串，如 ["淘宝","小红书"]
    douyin_verified TEXT DEFAULT 'UNVERIFIED',  -- UNVERIFIED / VERIFIED / NOT_APPLICABLE
    content_examples TEXT,          -- JSON 数组字符串
    batch_id TEXT,                  -- 工作流批次号
    captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 2. 品类分析表 (v1.1: 增加数据来源与抖音竞争状态)
CREATE TABLE IF NOT EXISTS categories (
    id TEXT PRIMARY KEY,
    category_name TEXT NOT NULL,
    opportunity_score REAL,
    supply_count INTEGER,
    demand_growth TEXT,             -- 如 "+45%"
    content_potential REAL,         -- 内容潜力系数 0-1
    data_source TEXT,               -- 数据来源平台，如 "淘宝/天猫/1688/小红书"
    douyin_competition TEXT DEFAULT 'UNKNOWN',  -- UNKNOWN / VERIFIED
    best_pricing_band_min REAL,
    best_pricing_band_max REAL,
    estimated_cost REAL,
    expected_margin REAL,
    batch_id TEXT,
    analyzed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 3. 候选商品表 (核心, v1.1: 两步制审核状态机 + 抖音验证字段)
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    batch_id TEXT,                  -- 工作流批次号，审核按批次内编号定位
    source_platform TEXT,           -- 淘宝, 天猫, 1688, 小红书 等
    product_name TEXT NOT NULL,
    category_id TEXT,
    price REAL,
    sales_volume INTEGER,
    image_url TEXT,
    product_url TEXT,
    sourcing_cost REAL,             -- 1688 进货价
    trend_score REAL,
    competition_score REAL,
    profit_score REAL,
    content_score REAL,
    differentiation_score REAL,
    visual_score REAL,               -- 视觉质感分 0-20 (v1.2 视觉大模型)
    reputation_score REAL,           -- 口碑分 0-20 (v1.2)
    style_tag TEXT,                  -- 视觉风格标签 (v1.2)
    total_score REAL,
    confidence_level TEXT,          -- HIGH / MEDIUM / LOW (v1.1)
    recommendation TEXT,            -- STRONG_BUY, BUY, PASS
    reasoning TEXT,                 -- 推荐理由（AC2 要求）
    status TEXT DEFAULT 'PENDING' CHECK (
        status IN ('PENDING', 'CROSS_PLATFORM_APPROVED', 'REJECTED',
                   'FULLY_APPROVED', 'DOUYIN_REJECTED')
    ),  -- 两步制 5 态（审查 2.2：DB 层 CHECK 双保险）
    missing_dims TEXT,               -- Q1 (2026-08-31)：未验证维度 JSON 数组，如 ["视觉","口碑"]
    retracted_at TIMESTAMP,          -- Q3 (2026-08-31)：审核撤回时间戳（版本化纠错标记，不改写历史状态）
    retraction_reason TEXT,          -- Q3：撤回原因（强制填写，防手滑）
    uncertainty REAL,                -- 限制4 (2026-08-31)：分数区间半宽（未验证维满分和的一半），报告显示 68±10
    douyin_verified BOOLEAN DEFAULT FALSE,       -- 是否已在抖音验证 (v1.1)
    douyin_verification_notes TEXT,              -- 抖音验证备注 (v1.1)
    data_sources TEXT,              -- 数据来源平台 JSON 数组字符串 (v1.1)
    verification_prompt TEXT,       -- 给用户的抖音验证提示 (v1.1)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    cross_platform_reviewed_at TIMESTAMP,        -- 跨平台审核时间 (v1.1)
    douyin_reviewed_at TIMESTAMP                 -- 抖音验证时间 (v1.1)
);

-- 4. 竞品店铺监控表
CREATE TABLE IF NOT EXISTS competitors (
    id TEXT PRIMARY KEY,
    shop_name TEXT NOT NULL,
    platform TEXT,
    shop_url TEXT,
    is_active BOOLEAN DEFAULT TRUE
);

-- 5. 审核日志表 (v1.1: 动作扩展)
CREATE TABLE IF NOT EXISTS review_logs (
    id TEXT PRIMARY KEY,
    batch_id TEXT,
    product_id TEXT,
    action TEXT,                    -- CROSS_PLATFORM_APPROVED / REJECTED / FULLY_APPROVED / DOUYIN_REJECTED / REVOKED
    user_comment TEXT,
    reviewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 竞品动态快照表 (Skill 5 输出，识别上新/降价; v1.1.1: 增加 batch_id 按批次追溯)
CREATE TABLE IF NOT EXISTS competitor_snapshots (
    id TEXT PRIMARY KEY,
    competitor_id TEXT,
    batch_id TEXT,
    product_name TEXT,
    price REAL,
    sales_volume INTEGER,
    product_url TEXT,
    captured_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- ============================================================
-- 索引 (标准 SQL)
-- ============================================================
CREATE INDEX IF NOT EXISTS idx_trends_keyword ON trends (keyword);
CREATE INDEX IF NOT EXISTS idx_trends_batch ON trends (batch_id);
CREATE INDEX IF NOT EXISTS idx_categories_batch ON categories (batch_id);
CREATE INDEX IF NOT EXISTS idx_products_batch ON products (batch_id);
CREATE INDEX IF NOT EXISTS idx_products_batch_name ON products (batch_id, product_name);  -- 审查 N2(8/21)：幂等查询走复合索引
CREATE INDEX IF NOT EXISTS idx_products_status ON products (status);
CREATE INDEX IF NOT EXISTS idx_review_logs_product ON review_logs (product_id);
CREATE INDEX IF NOT EXISTS idx_snapshots_competitor ON competitor_snapshots (competitor_id, captured_at);
