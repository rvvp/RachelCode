"""Annual targets and seasonal merchandise planning for Planning Center."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from planning_center.db import get_connection, utc_now

MONTHS = tuple(range(1, 13))
CHANNELS = ("天猫", "唯品")


def _readonly_connection(db_path):
    path = Path(db_path).resolve()
    if not path.exists():
        raise FileNotFoundError("上新审核数据库不存在，无法读取执行数据。")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def list_planning_categories(db_path):
    with closing(_readonly_connection(db_path)) as connection:
        rows = connection.execute(
            "SELECT name FROM category_options WHERE enabled = 1 ORDER BY sort_order, id"
        ).fetchall()
    return [row["name"] for row in rows]


def ensure_schema(db_path):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with get_connection(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS merchandise_revisions (
                id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES merchandise_season_plans(id),
                snapshot TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS merchandise_revision_plan ON merchandise_revisions(plan_id,id);
            CREATE TABLE IF NOT EXISTS annual_versions (
                id INTEGER PRIMARY KEY, year INTEGER NOT NULL, payload TEXT NOT NULL,
                actor TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS annual_previews (
                token TEXT PRIMARY KEY, actor TEXT NOT NULL, payload TEXT NOT NULL,
                expires TEXT NOT NULL, base INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS merchandise_annual_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_year INTEGER NOT NULL,
                store_name TEXT NOT NULL,
                metric_name TEXT NOT NULL,
                unit TEXT NOT NULL,
                monthly_values TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                UNIQUE(target_year, store_name, metric_name)
            );
            CREATE TABLE IF NOT EXISTS merchandise_season_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                season_year TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'draft',
                version_no INTEGER NOT NULL DEFAULT 0,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS merchandise_category_plan_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id INTEGER NOT NULL REFERENCES merchandise_season_plans(id),
                primary_category TEXT NOT NULL DEFAULT '',
                category_name TEXT NOT NULL,
                planned_styles INTEGER,
                planned_colors_tmall INTEGER NOT NULL DEFAULT 0,
                planned_colors_vip INTEGER NOT NULL DEFAULT 0,
                supply_band_tmall TEXT NOT NULL DEFAULT '',
                supply_band_vip TEXT NOT NULL DEFAULT '',
                monthly_values TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE(plan_id, category_name)
            );
            CREATE INDEX IF NOT EXISTS idx_merch_plan_items ON merchandise_category_plan_items(plan_id, category_name);
            CREATE TABLE IF NOT EXISTS merchandise_plan_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id INTEGER NOT NULL REFERENCES merchandise_season_plans(id),
                version_no INTEGER NOT NULL,
                snapshot TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(plan_id, version_no)
            );
            """
        )


def list_annual_targets(db_path, target_year: int):
    with get_connection(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM merchandise_annual_targets WHERE target_year = ? AND metric_name = '净销售额' AND unit = '元' ORDER BY store_name",
            (int(target_year),),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["monthly_values"] = json.loads(item["monthly_values"] or "{}")
        result.append(item)
    return result


def list_season_plans(db_path):
    with get_connection(db_path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM merchandise_season_plans ORDER BY season_year DESC"
        ).fetchall()]


def get_season_plan(db_path, season_year, revision=None):
    with get_connection(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM merchandise_season_plans WHERE season_year = ?", (str(season_year).strip(),)
        ).fetchone()
        if not row:
            return None
        plan = dict(row)
        history = connection.execute(
            "SELECT id,actor,created_at FROM merchandise_revisions WHERE plan_id=? ORDER BY id DESC",
            (plan["id"],)).fetchall()
        plan["history"] = history
        plan["revision"] = history[0]["id"] if history else 0
        if revision or history:
            record = connection.execute(
                "SELECT snapshot FROM merchandise_revisions WHERE plan_id=? AND id=?",
                (plan["id"], revision or plan["revision"])).fetchone()
            if not record:
                raise ValueError("该季节没有此版本。")
            plan.update(json.loads(record["snapshot"]))
            return plan
        items = connection.execute(
            "SELECT * FROM merchandise_category_plan_items WHERE plan_id = ? ORDER BY primary_category, category_name",
            (plan["id"],),
        ).fetchall()
    plan["items"] = []
    for item in items:
        detail = dict(item)
        detail["monthly_values"] = json.loads(detail["monthly_values"] or "{}")
        plan["items"].append(detail)
    return plan


def create_season_plan(db_path, season_year, actor):
    season = str(season_year or "").strip()
    if not re.fullmatch(r"20[0-9]{2}(春夏|秋冬)", season):
        raise ValueError("请按 2027春夏 或 2027秋冬 的格式输入年份季节。")
    with get_connection(db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO merchandise_season_plans(season_year,updated_by,updated_at) VALUES(?,?,?)",
            (season, str(actor or ""), utc_now()),
        )
    return get_season_plan(db_path, season)


def save_revision(db_path, season, revision, actor, items=None, *, layout=None):
    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        plan = get_season_plan(db_path, season)
        if not plan or str(plan["revision"]) != str(revision):
            raise ValueError("企划已更新，请刷新页面后重试。")
        now = utc_now()

        def snapshot():
            data = {key: plan[key] for key in ("items","version_no","status")}
            data["layout"] = plan.get("layout")
            conn.execute("INSERT INTO merchandise_revisions(plan_id,snapshot,actor,created_at) VALUES(?,?,?,?)",
                         (plan["id"],json.dumps(data,ensure_ascii=False),actor,now))

        if not plan["revision"] and plan["items"]:
            snapshot()
        if layout is not None:
            plan["layout"] = layout
        elif items:
            plan["items"] = items
        else:
            raise ValueError("请填写品类计划。")
        plan["status"] = "active"
        plan["version_no"] += 1
        snapshot()
        conn.execute("UPDATE merchandise_season_plans SET status=?,version_no=?,updated_by=?,updated_at=? WHERE id=?",
                     (plan["status"],plan["version_no"],actor,now,plan["id"]))


def category_progress(db_path, season_year, pricing_db_path=None):
    plan = get_season_plan(db_path, season_year)
    if not plan:
        return None
    pricing_path = pricing_db_path or db_path
    with closing(_readonly_connection(pricing_path)) as connection:
        actual_rows = connection.execute(
            """WITH ranked AS (
                 SELECT sp.style_code, pr.status, pr.category, pr.cost, pr.launch_price
                 FROM source_products sp JOIN pricing_records pr ON pr.id = (
                     SELECT id FROM pricing_records WHERE source_product_id = sp.id
                     ORDER BY created_at DESC, id DESC LIMIT 1
                 ) WHERE sp.season_year = ?
               )
               SELECT r.category, COUNT(*) AS colors, COUNT(DISTINCT r.style_code) AS styles,
                      SUM(CASE WHEN r.status IN ('confirmed','published') THEN 1 ELSE 0 END) AS reviewed_colors,
                      COUNT(DISTINCT CASE WHEN r.status IN ('confirmed','published') THEN r.style_code END) AS reviewed_styles,
                      SUM(CASE WHEN r.status = 'published' THEN 1 ELSE 0 END) AS published_colors,
                      COUNT(DISTINCT CASE WHEN r.status = 'published' THEN r.style_code END) AS published_styles,
                      AVG(r.cost) AS avg_cost, AVG(r.launch_price) AS avg_launch
               FROM ranked r WHERE r.status IN ('suggested','review_pending','confirmed','published')
               GROUP BY r.category""",
            (str(season_year),),
        ).fetchall()
        bands = connection.execute(
            "SELECT label, lower_bound, upper_bound FROM price_bands WHERE enabled = 1 ORDER BY sort_order, id"
        ).fetchall()
        price_rows = connection.execute(
            """WITH ranked AS (
                 SELECT sp.style_code, pr.status, pr.category, pr.cost, pr.launch_price
                 FROM source_products sp JOIN pricing_records pr ON pr.id = (
                     SELECT id FROM pricing_records WHERE source_product_id = sp.id
                     ORDER BY created_at DESC, id DESC LIMIT 1
                 ) WHERE sp.season_year = ?
               ) SELECT category, cost, launch_price FROM ranked
               WHERE status IN ('confirmed','published')""",
            (str(season_year),),
        ).fetchall()
    def band_for(value):
        for band in bands:
            low, high = band["lower_bound"], band["upper_bound"]
            if (low is None or float(value) > float(low)) and (high is None or float(value) <= float(high)):
                return band["label"]
        return "未配置价格带"
    from collections import Counter, defaultdict
    distributions = defaultdict(lambda: {"cost": Counter(), "launch": Counter()})
    for row in price_rows:
        distributions[row["category"]]["cost"][band_for(row["cost"])] += 1
        distributions[row["category"]]["launch"][band_for(row["launch_price"])] += 1
    actual = {row["category"]: dict(row) for row in actual_rows}
    output = []
    for item in plan["items"]:
        row = actual.get(item["primary_category"], {})
        actual_styles = int(row.get("styles") or 0)
        actual_colors = int(row.get("colors") or 0)
        has_style_plan = item["planned_styles"] is not None
        planned = int(item["planned_styles"] or 0) if has_style_plan else int(item["planned_colors_tmall"] or 0) + int(item["planned_colors_vip"] or 0)
        completed = int(row.get("published_styles" if has_style_plan else "published_colors") or 0)
        output.append({
            **item, "actual_styles": actual_styles, "actual_colors": actual_colors,
            "reviewed_styles": int(row.get("reviewed_styles") or 0),
            "reviewed_colors": int(row.get("reviewed_colors") or 0),
            "published_styles": int(row.get("published_styles") or 0),
            "published_colors": int(row.get("published_colors") or 0),
            "completion_basis": "款数" if has_style_plan else "款色数",
            "planned_basis": planned, "completed_basis": completed,
            "completion_rate": (completed / planned) if planned else None,
            "cost_distribution": dict(distributions[item["category_name"]]["cost"]),
            "launch_distribution": dict(distributions[item["category_name"]]["launch"]),
        })
    return {**plan, "progress": output}
