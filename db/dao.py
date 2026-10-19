"""
数据访问层 (DAO) - 男士配饰 AI 选品系统

约束：
- 全部使用标准 SQL 语法，兼容 SQLite / PostgreSQL（满足 PRD 一键迁移要求）
- 禁止使用数据库特有函数
- 仅依赖 Python 标准库 sqlite3
"""
import os
import sqlite3
import uuid
import json
from contextlib import contextmanager
from datetime import datetime

DB_PATH = os.environ.get(
    "SELECTION_DB_PATH",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "data", "selection.db"),
)
SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


def new_id() -> str:
    """生成 UUID 主键"""
    return uuid.uuid4().hex


def now_local() -> str:
    """应用层本地时间戳（ISO 秒级）。审查 3.1：SQLite CURRENT_TIMESTAMP 是 UTC，
    统一由应用层写入本地时间，避免日志时区混用。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def backup_db(db_path: str = DB_PATH) -> str:
    """备份数据库到 <库目录>/backups/（流程缺口修复：防清库/迁移导致历史审核状态丢失）。
    返回备份文件路径；源库不存在时返回 None。"""
    import shutil
    if not os.path.exists(db_path):
        return None
    bak_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(bak_dir, exist_ok=True)
    bak = os.path.join(bak_dir, f"selection_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db")
    shutil.copy2(db_path, bak)
    return bak


def connect(db_path: str = DB_PATH) -> sqlite3.Connection:
    """建立连接，启用外键约束。timeout=30 避免并发写偶发 database is locked"""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def connection(db_path: str = DB_PATH):
    """复审核查：sqlite3 的 `with conn:` 只管理事务不管理连接生命周期，
    直接 with connect() 会导致连接泄漏（Windows 文件锁 + ResourceWarning）。
    本 contextmanager 保证退出时 commit + close。"""
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# 两步制状态机流转白名单（审查 2.2）
# PENDING ──✅/❌──▶ CROSS_PLATFORM_APPROVED / REJECTED
# CROSS_PLATFORM_APPROVED ──抖音✅/抖音❌──▶ FULLY_APPROVED / DOUYIN_REJECTED
# REJECTED / FULLY_APPROVED / DOUYIN_REJECTED 为终态，不可再流转
VALID_TRANSITIONS = {
    "PENDING": {"CROSS_PLATFORM_APPROVED", "REJECTED"},
    "CROSS_PLATFORM_APPROVED": {"FULLY_APPROVED", "DOUYIN_REJECTED"},
}


# v1.1 增量迁移：老库(v1.0)缺的新字段 (ALTER TABLE ADD COLUMN 为标准 SQL)
_MIGRATIONS = {
    "trends": [
        ("source_platforms", "TEXT"),
        ("douyin_verified", "TEXT DEFAULT 'UNVERIFIED'"),
    ],
    "categories": [
        ("data_source", "TEXT"),
        ("douyin_competition", "TEXT DEFAULT 'UNKNOWN'"),
    ],
    "products": [
        ("confidence_level", "TEXT"),
        ("douyin_verified", "BOOLEAN DEFAULT FALSE"),
        ("douyin_verification_notes", "TEXT"),
        ("data_sources", "TEXT"),
        ("verification_prompt", "TEXT"),
        ("cross_platform_reviewed_at", "TIMESTAMP"),
        ("douyin_reviewed_at", "TIMESTAMP"),
        ("visual_score", "REAL"),      # v1.2 视觉质感
        ("reputation_score", "REAL"),  # v1.2 口碑
        ("style_tag", "TEXT"),         # v1.2 风格标签
        ("missing_dims", "TEXT"),      # Q1 (2026-08-31) 未验证维度标记
        ("retracted_at", "TIMESTAMP"), # Q3 (2026-08-31) 审核撤回标记
        ("retraction_reason", "TEXT"), # Q3 (2026-08-31) 撤回原因
        ("uncertainty", "REAL"),       # 限制4 (2026-08-31) 分数区间半宽（未验证维满分和的一半）
    ],
    "competitor_snapshots": [
        ("batch_id", "TEXT"),   # 审查 3.14: 快照按批次追溯
    ],
}


def _migrate(conn) -> None:
    """增量迁移：为 v1.0 老表补充 v1.1 新字段（幂等）"""
    for table, cols in _MIGRATIONS.items():
        try:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.OperationalError:
            continue  # 表不存在（新库由 schema.sql 创建）
        for col, ddl in cols:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db(db_path: str = DB_PATH) -> None:
    """初始化数据库（幂等，可重复执行；老库自动增量迁移到 v1.1）"""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = connect(db_path)
    try:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


class Dao:
    """选品系统数据访问层"""

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        init_db(db_path)  # 幂等：建表 + v1.1 增量迁移

    # ---------------- 趋势 (trends) ----------------
    def insert_trend(self, keyword: str, heat_score: int, trend_direction: str,
                     content_examples: list = None, batch_id: str = None,
                     source_platforms: list = None,
                     douyin_verified: str = "UNVERIFIED",
                     captured_at: str = None) -> str:
        """复审核查 3.1：captured_at 默认应用层本地时间（避免 UTC 与本地混用）"""
        tid = new_id()
        ts = captured_at or now_local()
        with connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO trends (id, keyword, heat_score, trend_direction, "
                "source_platforms, douyin_verified, content_examples, batch_id, captured_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, keyword, heat_score, trend_direction,
                 json.dumps(source_platforms or [], ensure_ascii=False),
                 douyin_verified,
                 json.dumps(content_examples or [], ensure_ascii=False),
                 batch_id, ts),
            )
        return tid

    def get_trends_by_batch(self, batch_id: str) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM trends WHERE batch_id = ? ORDER BY heat_score DESC", (batch_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_batch_id(self) -> str:
        """获取最近一次工作流批次号"""
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT batch_id FROM trends WHERE batch_id IS NOT NULL "
                "ORDER BY captured_at DESC LIMIT 1"
            ).fetchone()
        return row["batch_id"] if row else None

    # ---------------- 品类 (categories) ----------------
    def insert_category(self, category_name: str, opportunity_score: float,
                        supply_count: int, demand_growth: str, content_potential: float = None,
                        best_pricing_band_min: float = None, best_pricing_band_max: float = None,
                        estimated_cost: float = None, expected_margin: float = None,
                        batch_id: str = None, data_source: str = None,
                        douyin_competition: str = "UNKNOWN",
                        analyzed_at: str = None) -> str:
        """复审核查 3.1：analyzed_at 默认应用层本地时间（避免 UTC 与本地混用）"""
        cid = new_id()
        ts = analyzed_at or now_local()
        with connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO categories (id, category_name, opportunity_score, supply_count, "
                "demand_growth, content_potential, best_pricing_band_min, best_pricing_band_max, "
                "estimated_cost, expected_margin, batch_id, data_source, douyin_competition, "
                "analyzed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, category_name, opportunity_score, supply_count, demand_growth,
                 content_potential, best_pricing_band_min, best_pricing_band_max,
                 estimated_cost, expected_margin, batch_id, data_source,
                 douyin_competition, ts),
            )
        return cid

    def get_categories_by_batch(self, batch_id: str) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM categories WHERE batch_id = ? ORDER BY opportunity_score DESC",
                (batch_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_category_by_name(self, category_name: str) -> dict:
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM categories WHERE category_name = ? ORDER BY analyzed_at DESC LIMIT 1",
                (category_name,),
            ).fetchone()
        return dict(row) if row else None

    def update_category_pricing(self, category_name: str, band_min: float = None,
                                band_max: float = None, estimated_cost: float = None,
                                expected_margin: float = None, batch_id: str = None) -> None:
        """Skill 3 更新品类价格带与毛利（审查 3.2）：
        - 仅更新非 None 字段，避免把已有毛利覆盖为 NULL；
        - 优先按 batch_id 定位当批记录，跨批次不错位。"""
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT id FROM categories WHERE category_name = ? "
                "AND (? IS NULL OR batch_id = ?) "
                "ORDER BY analyzed_at DESC LIMIT 1",
                (category_name, batch_id, batch_id),
            ).fetchone()
            if not row:
                return
            sets, params = [], []
            for col, val in (("best_pricing_band_min", band_min),
                             ("best_pricing_band_max", band_max),
                             ("estimated_cost", estimated_cost),
                             ("expected_margin", expected_margin)):
                if val is not None:
                    sets.append(f"{col} = ?")
                    params.append(val)
            if not sets:
                return
            params.append(row["id"])
            conn.execute(
                f"UPDATE categories SET {', '.join(sets)} WHERE id = ?", params)

    # ---------------- 商品 (products) ----------------
    def insert_product(self, **kw) -> str:
        """插入商品。可用字段见 schema，必填: product_name"""
        pid = new_id()
        fields = {
            "id": pid,
            "source_platform": kw.get("source_platform"),
            "product_name": kw["product_name"],
            "category_id": kw.get("category_id"),
            "price": kw.get("price"),
            "sales_volume": kw.get("sales_volume"),
            "image_url": kw.get("image_url"),
            "product_url": kw.get("product_url"),
            "sourcing_cost": kw.get("sourcing_cost"),
            "trend_score": kw.get("trend_score"),
            "competition_score": kw.get("competition_score"),
            "profit_score": kw.get("profit_score"),
            "content_score": kw.get("content_score"),
            "differentiation_score": kw.get("differentiation_score"),
            "visual_score": kw.get("visual_score"),        # v1.2 视觉质感
            "reputation_score": kw.get("reputation_score"),  # v1.2 口碑
            "style_tag": kw.get("style_tag"),              # v1.2 风格标签
            "missing_dims": json.dumps(kw.get("missing_dims") or [], ensure_ascii=False)
                            if isinstance(kw.get("missing_dims"), list) else kw.get("missing_dims"),
            "uncertainty": kw.get("uncertainty"),
            "total_score": kw.get("total_score"),
            "confidence_level": kw.get("confidence_level"),
            "recommendation": kw.get("recommendation"),
            "reasoning": kw.get("reasoning"),
            "status": kw.get("status", "PENDING"),
            "douyin_verified": kw.get("douyin_verified", False),
            "douyin_verification_notes": kw.get("douyin_verification_notes"),
            "data_sources": json.dumps(kw.get("data_sources") or [], ensure_ascii=False)
                            if isinstance(kw.get("data_sources"), list) else kw.get("data_sources"),
            "verification_prompt": kw.get("verification_prompt"),
            "batch_id": kw.get("batch_id"),
            # 第三轮复核建议：created_at 显式本地时间，与审核时间戳统一时区
            "created_at": kw.get("created_at") or now_local(),
        }
        cols = ", ".join(fields.keys())
        marks = ", ".join("?" * len(fields))
        with connection(self.db_path) as conn:
            conn.execute(
                f"INSERT INTO products ({cols}) VALUES ({marks})",
                tuple(fields.values()),
            )
        return pid

    def get_product_by_batch_and_name(self, batch_id: str, product_name: str):
        """幂等查询：同批次同商品名是否已存在（防止 scorecard 重复入库）"""
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE batch_id = ? AND product_name = ?",
                (batch_id, product_name),
            ).fetchone()
        return dict(row) if row else None

    def update_product_scores(self, product_id: str, force_none: set = None, **kw) -> None:
        """更新商品评分相关字段（幂等 upsert 用；不覆盖 status/审核时间戳）。

        审查 S2（8/21）：默认 None = 不更新（保留旧值）；但重跑批次时货源缺失
        （sourcing_cost=None）会导致旧成本残留、评分口径与展示不一致——
        调用方可通过 force_none={"sourcing_cost"} 显式把该字段置 NULL。
        审查 N1（8/21）：allowed 增加 product_url/image_url/source_platform/
        sales_volume，支持链接修复场景（Agent 换新链接后重跑批可刷新）。
        """
        allowed = {"trend_score", "competition_score", "profit_score", "content_score",
                   "differentiation_score", "visual_score", "reputation_score", "style_tag",
                   "total_score", "confidence_level", "recommendation", "reasoning",
                   "sourcing_cost", "price", "verification_prompt",
                   "product_url", "image_url", "source_platform", "sales_volume",
                   "missing_dims",   # Q1 (2026-08-31)：未验证维标记可更新
                   "uncertainty"}    # 限制4 (2026-08-31)：分数区间半宽可更新
        fields = {k: v for k, v in kw.items() if k in allowed and v is not None}
        for k in (force_none or set()):
            # 显式清空：调用方要求把该字段置 NULL（即使本次值为 None）
            if k in allowed:
                fields[k] = None
        # Q1 (2026-08-31)：missing_dims 传 list → 序列化 JSON 字符串入库
        if "missing_dims" in fields and isinstance(fields["missing_dims"], list):
            fields["missing_dims"] = json.dumps(fields["missing_dims"], ensure_ascii=False)
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        with connection(self.db_path) as conn:
            conn.execute(
                f"UPDATE products SET {sets} WHERE id = ?",
                tuple(fields.values()) + (product_id,),
            )

    def get_products_by_batch(self, batch_id: str) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM products WHERE batch_id = ? ORDER BY total_score DESC", (batch_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_products_by_status(self, status: str) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM products WHERE status = ? ORDER BY total_score DESC", (status,)
            ).fetchall()
        return [dict(r) for r in rows]

    def numbered_recommended_products(self, batch_id: str) -> list:
        """
        推荐商品编号视图（审查 2.1）：与报告推送口径完全一致——
        只对 recommendation in (STRONG_BUY, BUY) 的商品编号 1..N。
        报告与审核共用，避免编号基准漂移。
        返回: [{"number": 1, "product": {...}}, ...]
        """
        products = self.get_products_by_batch(batch_id)
        recommended = [p for p in products if p["recommendation"] in ("STRONG_BUY", "BUY")]
        return [{"number": i, "product": p} for i, p in enumerate(recommended, start=1)]

    def update_product_status(self, product_id: str, status: str,
                              user_comment: str = None, batch_id: str = None,
                              douyin_notes: str = None) -> bool:
        """
        更新商品状态并写审核日志（两步制状态机，v1.1 / AC4）。
        审查 2.2：严格按流转白名单校验——终态不可回退、已拒绝不可复活；
        非法流转返回 False 且不落库。
        返回 True 表示更新成功，False 表示非法流转被拒绝。
        """
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT status, retracted_at FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            if row is None:
                return False
            # P1 修复 (2026-08-31 审查)：撤回商品禁止任何状态流转——
            # 撤回标记必须真正"冻结"商品，否则 CROSS 撤回后仍可被「抖音✅」推成
            # FULLY_APPROVED（撤回形同虚设）。重新审核必须走「恢复」回 PENDING。
            if row["retracted_at"]:
                return False
            current = row["status"]
            allowed = VALID_TRANSITIONS.get(current, set())
            if status not in allowed:
                return False  # 非法流转：终态回退 / 跳步 / 复活，拒绝并返回

            ts = now_local()
            if status in ("FULLY_APPROVED", "DOUYIN_REJECTED"):
                conn.execute(
                    "UPDATE products SET status = ?, douyin_verified = TRUE, "
                    "douyin_verification_notes = ?, douyin_reviewed_at = ? "
                    "WHERE id = ?",
                    (status, douyin_notes or user_comment, ts, product_id),
                )
            else:
                conn.execute(
                    "UPDATE products SET status = ?, "
                    "cross_platform_reviewed_at = ? WHERE id = ?",
                    (status, ts, product_id),
                )
            conn.execute(
                "INSERT INTO review_logs (id, batch_id, product_id, action, user_comment) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), batch_id, product_id, status, user_comment),
            )
            conn.commit()
        return True

    def retract_product(self, product_id: str, reason: str, batch_id: str = None) -> bool:
        """
        Q3 修复 (2026-08-31)：审核撤回（版本化纠错，不改写历史状态）。
        店主手滑审错时，不物理回退状态（"终态不可回退"原则不变），而是给商品打
        "已撤回"标记（retracted_at + retraction_reason），review_logs 记 REVOKED 动作——
        历史通过记录完整保留、可追溯，纠正动作本身也是一条审计记录。
        - 仅非 PENDING 状态可撤回（PENDING 无审核结论，撤回无意义）
        - 必须附撤回理由（强制二次确认，防手滑）
        - 已撤回商品不再视为有效通过；原状态保留
        返回 True 表示撤回成功，False 表示不可撤回（不存在 / PENDING / 无理由 / 已撤回）。
        """
        if not reason or not str(reason).strip():
            return False   # 撤回必须附理由（防手滑）
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT status, retracted_at FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            if row is None:
                return False
            if row["retracted_at"]:
                return False   # 已撤回，不重复撤
            if row["status"] == "PENDING":
                return False   # PENDING 无审核结论，撤回无意义
            ts = now_local()
            conn.execute(
                "UPDATE products SET retracted_at = ?, retraction_reason = ? WHERE id = ?",
                (ts, str(reason).strip(), product_id),
            )
            conn.execute(
                "INSERT INTO review_logs (id, batch_id, product_id, action, user_comment) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), batch_id, product_id, "REVOKED", str(reason).strip()),
            )
            conn.commit()
        return True

    def recover_product(self, product_id: str, reason: str = None,
                        batch_id: str = None) -> bool:
        """
        限制2 (2026-08-31)：撤回后重新进入审核流程（版本化，不改写审计历史）。
        撤回 ≠ 死刑——店主想重新审核时，把商品打回 PENDING（清撤回标记与审核时间戳），
        review_logs 记 RECOVER 动作；此前 APPROVED → REVOKED 的审计链完整保留。
        返回 True 表示恢复成功，False 表示不可恢复（不存在 / 未撤回）。
        """
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT retracted_at, status FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            if row is None or not row["retracted_at"]:
                return False   # 不存在或未撤回
            conn.execute(
                "UPDATE products SET status = 'PENDING', retracted_at = NULL, "
                "retraction_reason = NULL, cross_platform_reviewed_at = NULL, "
                "douyin_reviewed_at = NULL, douyin_verified = FALSE WHERE id = ?",
                (product_id,),
            )
            conn.execute(
                "INSERT INTO review_logs (id, batch_id, product_id, action, user_comment) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), batch_id, product_id, "RECOVER", reason or "重新进入审核流程"),
            )
            conn.commit()
        return True

    # 六维分数列与满分（供人工修正命令复用，与 scorecard 口径一致）
    DIM_COLUMNS = {
        "趋势": ("trend_score", 15), "竞争": ("competition_score", 15),
        "利润": ("profit_score", 20), "内容": ("content_score", 10),
        "视觉": ("visual_score", 20), "口碑": ("reputation_score", 20),
    }

    def fix_product_dimension(self, product_id: str, dim: str, new_score: float,
                              reason: str = None, batch_id: str = None) -> dict:
        """
        限制1 (2026-08-31)：人工修正某维度分数（店主复核后给出真实值）。
        - 校验维度名与分数范围（0-满分，整数）
        - 更新该维分数 → 重算 total（六维求和）与 recommendation（≥80 强推 / ≥65 推荐 / PASS）
        - 该维从 missing_dims 移除（人工复核即"已验证"）→ 重算 uncertainty
        - review_logs 记 MANUAL_FIX，user_comment 含「维度:旧分→新分」供 diagnose 回流分析
        返回 {"ok": bool, "message": str, "old": float, "new": float, "total": float,
              "recommendation": str}
        """
        entry = self.DIM_COLUMNS.get(dim)
        if entry is None:
            return {"ok": False, "message": f"未知维度「{dim}」（支持: {'、'.join(self.DIM_COLUMNS)}）"}
        col_name, full = entry
        try:
            new_score = float(new_score)
        except (TypeError, ValueError):
            return {"ok": False, "message": f"分数必须是数字，收到: {new_score!r}"}
        if new_score < 0 or new_score > full or new_score != int(new_score):
            return {"ok": False, "message": f"分数须为 0-{full} 的整数，收到: {new_score}"}
        new_score = int(new_score)

        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "message": "商品不存在"}
            old_score = row[col_name]
            # 总分基数用 DB 权威 total_score（六维可能未全量入库，重新求和会失真）
            base_total = float(row["total_score"] or 0)
            if not base_total:
                base_total = sum(float(row[c] or 0) for c in
                                 ["trend_score", "competition_score", "profit_score",
                                  "content_score", "visual_score", "reputation_score"])
            delta = new_score - float(old_score or 0)
            total = round(base_total + delta, 1)
            recommendation = ("STRONG_BUY" if total >= 80
                              else ("BUY" if total >= 65 else "PASS"))
            # missing_dims：移除已修正维度
            md = []
            try:
                md = json.loads(row["missing_dims"]) if row["missing_dims"] else []
            except (json.JSONDecodeError, TypeError):
                md = []
            if dim in md:
                md.remove(dim)
            md_json = json.dumps(md, ensure_ascii=False)
            # uncertainty 重算：剩余未验证维满分和的一半
            uncertainty = sum(self.DIM_COLUMNS[d][1] for d in md) / 2
            conn.execute(
                f"UPDATE products SET {col_name} = ?, total_score = ?, "
                "recommendation = ?, missing_dims = ?, uncertainty = ? WHERE id = ?",
                (new_score, total, recommendation, md_json, uncertainty, product_id),
            )
            conn.execute(
                "INSERT INTO review_logs (id, batch_id, product_id, action, user_comment) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), batch_id, product_id, "MANUAL_FIX",
                 f"{dim}:{int(old_score) if old_score is not None else 0}→{new_score}"
                 + (f"；{reason}" if reason else "")),
            )
            conn.commit()
        return {"ok": True, "message": f"已修正{dim}分 "
                                       f"{int(old_score) if old_score is not None else 0}→{new_score}"
                                       f"（总分 {total}，{recommendation}）",
                "old": old_score, "new": new_score, "total": total,
                "recommendation": recommendation}

    def count_products(self) -> int:
        with connection(self.db_path) as conn:
            return conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]

    # ---------------- 竞品 (competitors) ----------------
    def insert_competitor(self, shop_name: str, platform: str = None, shop_url: str = None) -> str:
        cid = new_id()
        with connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO competitors (id, shop_name, platform, shop_url) VALUES (?, ?, ?, ?)",
                (cid, shop_name, platform, shop_url),
            )
        return cid

    def get_active_competitors(self) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM competitors WHERE is_active = TRUE ORDER BY shop_name"
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 竞品快照 (competitor_snapshots) ----------------
    def insert_snapshot(self, competitor_id: str, product_name: str, price: float,
                        sales_volume: int, product_url: str = None,
                        captured_at: str = None, batch_id: str = None) -> str:
        """插入快照。captured_at 建议由应用层传入 ISO 毫秒级时间戳
        （秒级 CURRENT_TIMESTAMP 无法区分同一秒内多个批次）；缺省用本地时间。
        batch_id: 工作流批次号，供按批次追溯（审查 3.14）。"""
        sid = new_id()
        ts = captured_at or now_local()
        with connection(self.db_path) as conn:
            conn.execute(
                "INSERT INTO competitor_snapshots (id, competitor_id, product_name, price, "
                "sales_volume, product_url, captured_at, batch_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (sid, competitor_id, product_name, price, sales_volume,
                 product_url, ts, batch_id),
            )
        return sid

    def get_latest_snapshots(self, competitor_id: str) -> list:
        """获取竞品最近一次快照。
        审查 O2（8/23 全量审计）：当前零调用（竞品对比用 get_previous_snapshots），
        保留为 DAO 完整 API 供后续功能使用。"""
        with connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT MAX(captured_at) AS t FROM competitor_snapshots WHERE competitor_id = ?",
                (competitor_id,),
            ).fetchone()
            if not row or not row["t"]:
                return []
            rows = conn.execute(
                "SELECT * FROM competitor_snapshots WHERE competitor_id = ? AND captured_at = ?",
                (competitor_id, row["t"]),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_previous_snapshots(self, competitor_id: str, before_ts: str = None) -> list:
        """
        获取竞品上一次快照（用于对比上新/降价）。
        before_ts: 本期批次时间戳（ISO 毫秒级）；传入时取早于本期的
        最新一批，语义健壮——无论本期是否已落库都正确。
        """
        with connection(self.db_path) as conn:
            if before_ts:
                row = conn.execute(
                    "SELECT MAX(captured_at) AS t FROM competitor_snapshots "
                    "WHERE competitor_id = ? AND captured_at < ?",
                    (competitor_id, before_ts),
                ).fetchone()
                if not row or not row["t"]:
                    return []
                prev_t = row["t"]
            else:
                rows = conn.execute(
                    "SELECT DISTINCT captured_at FROM competitor_snapshots "
                    "WHERE competitor_id = ? ORDER BY captured_at DESC LIMIT 2",
                    (competitor_id,),
                ).fetchall()
                if len(rows) < 2:
                    return []
                prev_t = rows[1]["captured_at"]
            prev = conn.execute(
                "SELECT * FROM competitor_snapshots WHERE competitor_id = ? AND captured_at = ?",
                (competitor_id, prev_t),
            ).fetchall()
        return [dict(r) for r in prev]

    # ---------------- 审核日志 (review_logs) ----------------
    def get_review_logs(self, limit: int = 50) -> list:
        with connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM review_logs ORDER BY reviewed_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
