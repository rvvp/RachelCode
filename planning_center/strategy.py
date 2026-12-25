"""Independent, admin-only storage for evolving merchandise strategy notes."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path


STRATEGY_TYPES = ("待整理", "季节策略", "月度策略", "平台大促策略", "调价策略", "临时策略", "灵感")
VALIDITY_SCOPES = ("长期有效", "当季有效", "限时有效", "不确定")
ENTRY_STATES = ("待整理", "进行中", "已完成", "已归档")
TASK_STATES = ("未开始", "进行中", "已完成", "暂缓")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _connection(path: str | Path) -> sqlite3.Connection:
    location = Path(path)
    location.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(location), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def ensure_schema(path: str | Path) -> None:
    with _connection(path) as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS strategy_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                strategy_type TEXT NOT NULL DEFAULT '待整理',
                validity_scope TEXT NOT NULL DEFAULT '不确定',
                validity_note TEXT NOT NULL DEFAULT '',
                valid_from TEXT NOT NULL DEFAULT '',
                valid_until TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT '待整理',
                archived_from TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                revision INTEGER NOT NULL DEFAULT 1,
                created_by TEXT NOT NULL,
                updated_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS strategy_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL REFERENCES strategy_entries(id),
                title TEXT NOT NULL,
                owner TEXT NOT NULL DEFAULT '',
                due_date TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT '未开始',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS strategy_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL REFERENCES strategy_entries(id),
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_strategy_entries_state_updated
                ON strategy_entries(state, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_strategy_tasks_entry_sort
                ON strategy_tasks(entry_id, sort_order, id);
            CREATE INDEX IF NOT EXISTS idx_strategy_history_entry_created
                ON strategy_history(entry_id, created_at DESC, id DESC);
        """)


def _clean_text(value, label: str, limit: int, *, required: bool = False) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"请填写{label}。")
    if len(text) > limit:
        raise ValueError(f"{label}不能超过 {limit} 个字符。")
    return text


def _clean_date(value, label: str) -> str:
    text = _clean_text(value, label, 10)
    if text:
        try:
            date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"{label}格式不正确。") from None
    return text


def _entry_values(values: dict) -> dict:
    title = _clean_text(values.get("title"), "策略名称", 200, required=True)
    content = _clean_text(values.get("content"), "策略内容", 50000)
    strategy_type = _clean_text(values.get("strategy_type") or "待整理", "策略类型", 80, required=True)
    validity = str(values.get("validity_scope") or "不确定").strip()
    if validity not in VALIDITY_SCOPES:
        raise ValueError("有效范围选项不正确。")
    valid_from = _clean_date(values.get("valid_from"), "开始日期")
    valid_until = _clean_date(values.get("valid_until"), "结束日期")
    if valid_from and valid_until and valid_from > valid_until:
        raise ValueError("结束日期不能早于开始日期。")
    state = str(values.get("state") or "待整理").strip()
    if state not in ENTRY_STATES[:-1]:
        raise ValueError("策略状态选项不正确。")
    return {
        "title": title,
        "strategy_type": strategy_type,
        "validity_scope": validity,
        "validity_note": _clean_text(values.get("validity_note"), "适用范围", 300),
        "valid_from": valid_from,
        "valid_until": valid_until,
        "state": state,
        "tags": _clean_text(values.get("tags"), "标签", 500),
        "content": content,
    }


def _history(connection, entry_id: int, action: str, actor: str, snapshot: dict) -> None:
    connection.execute(
        "INSERT INTO strategy_history(entry_id,action,actor,snapshot_json,created_at) VALUES(?,?,?,?,?)",
        (entry_id, action, _clean_text(actor, "操作人", 120, required=True),
         json.dumps(snapshot, ensure_ascii=False, sort_keys=True), _now()),
    )


def _task_rows(connection, entry_id: int) -> list[dict]:
    return [dict(row) for row in connection.execute(
        "SELECT * FROM strategy_tasks WHERE entry_id=? ORDER BY sort_order,id", (entry_id,)
    )]


def _entry_snapshot(connection, entry_id: int) -> dict:
    row = connection.execute("SELECT * FROM strategy_entries WHERE id=?", (entry_id,)).fetchone()
    if not row:
        raise LookupError("没有找到这条策略记录。")
    result = dict(row)
    result["tasks"] = _task_rows(connection, entry_id)
    return result


def create_entry(path: str | Path, values: dict, actor: str, task_lines: str = "") -> int:
    clean = _entry_values(values)
    now = _now()
    actor = _clean_text(actor, "操作人", 120, required=True)
    with _connection(path) as connection:
        cursor = connection.execute(
            """INSERT INTO strategy_entries
               (title,strategy_type,validity_scope,validity_note,valid_from,valid_until,state,tags,content,
                created_by,updated_by,created_at,updated_at)
               VALUES(:title,:strategy_type,:validity_scope,:validity_note,:valid_from,:valid_until,:state,
                      :tags,:content,:actor,:actor,:now,:now)""",
            {**clean, "actor": actor, "now": now},
        )
        entry_id = int(cursor.lastrowid)
        for order, line in enumerate(str(task_lines or "").splitlines()):
            title = _clean_text(line, "任务名称", 200)
            if title:
                connection.execute(
                    "INSERT INTO strategy_tasks(entry_id,title,sort_order,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (entry_id, title, order, now, now),
                )
        _history(connection, entry_id, "创建记录", actor, _entry_snapshot(connection, entry_id))
        return entry_id


def update_entry(path: str | Path, entry_id: int, revision: int, values: dict, actor: str) -> int:
    clean = _entry_values(values)
    actor = _clean_text(actor, "操作人", 120, required=True)
    now = _now()
    with _connection(path) as connection:
        cursor = connection.execute(
            """UPDATE strategy_entries SET title=:title,strategy_type=:strategy_type,
               validity_scope=:validity_scope,validity_note=:validity_note,valid_from=:valid_from,
               valid_until=:valid_until,state=:state,tags=:tags,content=:content,
               revision=revision+1,updated_by=:actor,updated_at=:now
               WHERE id=:id AND revision=:revision AND state!='已归档'""",
            {**clean, "actor": actor, "now": now, "id": int(entry_id), "revision": int(revision)},
        )
        if cursor.rowcount != 1:
            if not connection.execute("SELECT 1 FROM strategy_entries WHERE id=?", (entry_id,)).fetchone():
                raise LookupError("没有找到这条策略记录。")
            raise ValueError("策略记录已被其他操作更新或已归档，请刷新后重试。")
        _history(connection, int(entry_id), "整理/修改记录", actor, _entry_snapshot(connection, int(entry_id)))
        return int(revision) + 1


def set_archived(path: str | Path, entry_id: int, archived: bool, actor: str) -> None:
    actor = _clean_text(actor, "操作人", 120, required=True)
    with _connection(path) as connection:
        row = connection.execute("SELECT * FROM strategy_entries WHERE id=?", (int(entry_id),)).fetchone()
        if not row:
            raise LookupError("没有找到这条策略记录。")
        if archived:
            if row["state"] == "已归档":
                raise ValueError("这条策略已经归档。")
            connection.execute(
                "UPDATE strategy_entries SET archived_from=state,state='已归档',revision=revision+1,updated_by=?,updated_at=? WHERE id=?",
                (actor, _now(), int(entry_id)),
            )
            action = "归档记录"
        else:
            if row["state"] != "已归档":
                raise ValueError("这条策略目前不在归档状态。")
            previous = row["archived_from"] if row["archived_from"] in ENTRY_STATES[:-1] else "待整理"
            connection.execute(
                "UPDATE strategy_entries SET archived_from='',state=?,revision=revision+1,updated_by=?,updated_at=? WHERE id=?",
                (previous, actor, _now(), int(entry_id)),
            )
            action = "恢复记录"
        _history(connection, int(entry_id), action, actor, _entry_snapshot(connection, int(entry_id)))


def add_task(path: str | Path, entry_id: int, title: str, owner: str, due_date: str, actor: str) -> int:
    title = _clean_text(title, "任务名称", 200, required=True)
    owner = _clean_text(owner, "负责人", 120)
    due_date = _clean_date(due_date, "任务日期")
    actor = _clean_text(actor, "操作人", 120, required=True)
    now = _now()
    with _connection(path) as connection:
        entry = connection.execute("SELECT state FROM strategy_entries WHERE id=?", (int(entry_id),)).fetchone()
        if not entry:
            raise LookupError("没有找到这条策略记录。")
        if entry["state"] == "已归档":
            raise ValueError("归档策略不能新增任务，请先恢复记录。")
        order = connection.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM strategy_tasks WHERE entry_id=?", (int(entry_id),)).fetchone()[0]
        cursor = connection.execute(
            "INSERT INTO strategy_tasks(entry_id,title,owner,due_date,sort_order,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (int(entry_id), title, owner, due_date, int(order), now, now),
        )
        connection.execute("UPDATE strategy_entries SET revision=revision+1,updated_by=?,updated_at=? WHERE id=?", (actor, now, int(entry_id)))
        _history(connection, int(entry_id), "新增拆分任务", actor,
                 {"task": dict(connection.execute("SELECT * FROM strategy_tasks WHERE id=?", (cursor.lastrowid,)).fetchone())})
        return int(cursor.lastrowid)


def update_task(path: str | Path, task_id: int, state: str, actor: str) -> None:
    state = str(state or "").strip()
    if state not in TASK_STATES:
        raise ValueError("任务状态选项不正确。")
    actor = _clean_text(actor, "操作人", 120, required=True)
    now = _now()
    with _connection(path) as connection:
        task = connection.execute("SELECT * FROM strategy_tasks WHERE id=?", (int(task_id),)).fetchone()
        if not task:
            raise LookupError("没有找到这条任务。")
        entry = connection.execute("SELECT state FROM strategy_entries WHERE id=?", (task["entry_id"],)).fetchone()
        if entry["state"] == "已归档":
            raise ValueError("归档策略中的任务不可修改，请先恢复记录。")
        connection.execute("UPDATE strategy_tasks SET state=?,updated_at=? WHERE id=?", (state, now, int(task_id)))
        connection.execute("UPDATE strategy_entries SET revision=revision+1,updated_by=?,updated_at=? WHERE id=?", (actor, now, task["entry_id"]))
        changed = dict(connection.execute("SELECT * FROM strategy_tasks WHERE id=?", (int(task_id),)).fetchone())
        _history(connection, int(task["entry_id"]), "更新任务状态", actor, {"task": changed})


def list_entries(path: str | Path, filters: dict | None = None) -> list[dict]:
    filters = filters or {}
    clauses = []
    params: list[str] = []
    for field, column, choices in (
        ("state", "state", ENTRY_STATES),
        ("strategy_type", "strategy_type", ()),
        ("validity_scope", "validity_scope", VALIDITY_SCOPES),
    ):
        value = str(filters.get(field) or "").strip()
        if value and (not choices or value in choices):
            clauses.append(f"{column}=?")
            params.append(value)
    search = str(filters.get("q") or "").strip()[:120]
    if search:
        clauses.append("(title LIKE ? OR content LIKE ? OR tags LIKE ? OR validity_note LIKE ?)")
        params.extend([f"%{search}%"] * 4)
    sql = "SELECT * FROM strategy_entries" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY CASE state WHEN '已归档' THEN 1 ELSE 0 END, updated_at DESC,id DESC LIMIT 500"
    with _connection(path) as connection:
        rows = [dict(row) for row in connection.execute(sql, params)]
        for row in rows:
            row["tasks"] = _task_rows(connection, row["id"])
    return rows


def get_entry(path: str | Path, entry_id: int) -> dict:
    with _connection(path) as connection:
        result = _entry_snapshot(connection, int(entry_id))
        result["history"] = [dict(row) for row in connection.execute(
            "SELECT * FROM strategy_history WHERE entry_id=? ORDER BY id DESC LIMIT 30", (int(entry_id),)
        )]
        return result
