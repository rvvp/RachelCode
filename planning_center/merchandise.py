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


COST_LIMITS = (150, 250, 350, 500)
LAUNCH_LIMITS = (300, 500, 800, 1200)


def band_labels(limits):
    return [f"{limits[0]}以下", *(f"{a+1}-{b}" for a,b in zip(limits, limits[1:])),
            f"{limits[-1]+1}以上"]


def band_counts(rows, field, limits):
    from bisect import bisect_left
    counts = [0] * (len(limits)+1)
    for row in rows:
        if row[field] is not None:
            counts[bisect_left(limits, float(row[field]))] += 1
    return counts


def execution_rows(pricing_path, season=""):
    with closing(_readonly_connection(pricing_path)) as connection:
        return connection.execute(
            """SELECT sp.season_year, sp.style_code, pr.status, pr.category, pr.cost, pr.launch_price
               FROM source_products sp JOIN pricing_records pr ON pr.id = (
                   SELECT id FROM pricing_records WHERE source_product_id = sp.id
                   ORDER BY created_at DESC, id DESC LIMIT 1
               )
               WHERE (? = '' OR sp.season_year = ?)
                 AND pr.status IN ('review_pending','confirmed','published')""",
            (season, season),
        ).fetchall()


def launch_comparison(rows, season, categories):
    groups = {key: [] for key in categories or [""]}
    for row in rows:
        if season and row["season_year"] != season:
            continue
        key = row["category"] if categories else ""
        if key in groups:
            groups[key].append(row)
    labels = band_labels(LAUNCH_LIMITS)
    return {
        key: [{"label": label, "count": n, "share": 100 * n / len(items) if items else 0}
              for label, n in zip(labels, band_counts(items, "launch_price", LAUNCH_LIMITS))]
        for key, items in groups.items()
    }


def category_progress(db_path, season_year, pricing_db_path=None):
    plan = get_season_plan(db_path, season_year)
    if not plan:
        return None
    pricing_path = pricing_db_path or db_path
    price_rows = execution_rows(pricing_path, str(season_year))
    from collections import defaultdict
    # All metrics use the same latest pricing row per source color.
    actual = defaultdict(list)
    for row in price_rows:
        actual[row["category"]].append(row)
    output = []
    for item in plan["items"]:
        rows = actual[item["primary_category"]]
        reviewed = [r for r in rows if r["status"] in ("confirmed", "published")]
        published = [r for r in rows if r["status"] == "published"]
        actual_styles = len({r["style_code"] for r in rows})
        actual_colors = len(rows)
        has_style_plan = item["planned_styles"] is not None
        planned = int(item["planned_styles"] or 0) if has_style_plan else int(item["planned_colors_tmall"] or 0) + int(item["planned_colors_vip"] or 0)
        completed = actual_styles if has_style_plan else actual_colors
        output.append({
            **item, "actual_styles": actual_styles, "actual_colors": actual_colors,
            "reviewed_styles": len({r["style_code"] for r in reviewed}),
            "reviewed_colors": len(reviewed),
            "published_styles": len({r["style_code"] for r in published}),
            "published_colors": len(published),
            "completion_basis": "款数" if has_style_plan else "款色数",
            "planned_basis": planned, "completed_basis": completed,
            "completion_rate": (completed / planned) if planned else None,
            "cost_distribution": band_counts(rows, "cost", COST_LIMITS),
            "launch_distribution": band_counts(rows, "launch_price", LAUNCH_LIMITS),
        })
    return {**plan, "progress": output}
