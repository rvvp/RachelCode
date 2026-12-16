import sqlite3
from pathlib import Path


def connect(root):
    Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(Path(root) / "library.sqlite3", timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, content BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,
            file_id INTEGER NOT NULL REFERENCES files(id), source_code TEXT NOT NULL,
            chart_type TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS links (
            record_id INTEGER NOT NULL REFERENCES records(id), code TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY(record_id, code)
        );
        CREATE INDEX IF NOT EXISTS library_code_index ON links(code);
        CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL REFERENCES records(id),
            file_id INTEGER NOT NULL REFERENCES files(id), actor TEXT NOT NULL,
            action TEXT NOT NULL, codes TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    return conn


def save(conn, kind, title, name, data, items, actor, replace_id=None):
    file_id = conn.execute("INSERT INTO files(name, content) VALUES (?, ?)", (name, data)).lastrowid
    for source, chart_type, codes in items:
        if replace_id:
            record_id = replace_id
            conn.execute(
                "UPDATE records SET file_id=?, title=?, source_code=?, chart_type=? WHERE id=?",
                (file_id, title, source, chart_type, record_id),
            )
        else:
            record_id = conn.execute(
                "INSERT INTO records(kind,title,file_id,source_code,chart_type) VALUES(?,?,?,?,?)",
                (kind, title, file_id, source, chart_type),
            ).lastrowid
        link(conn, kind, record_id, codes)
        audit(conn, record_id, actor, "替换" if replace_id else "上传")


def link(conn, kind, record_id, codes):
    if not codes:
        raise ValueError("至少需要一个关联款号。")
    if kind == "size":
        for code in codes:
            if conn.execute(
                """SELECT 1 FROM links JOIN records ON records.id=links.record_id
                WHERE code=? AND records.kind='size' AND records.active=1 AND records.id<>?""",
                (code, record_id),
            ).fetchone():
                raise ValueError(f"{code} 已有关联尺寸表，请通过维护入口更新。")
    conn.execute("DELETE FROM links WHERE record_id=?", (record_id,))
    conn.executemany("INSERT INTO links VALUES(?,?)", ((record_id, code) for code in codes))


def codes_for(conn, record_id):
    return [row[0] for row in conn.execute("SELECT code FROM links WHERE record_id=? ORDER BY code", (record_id,))]


def audit(conn, record_id, actor, action):
    conn.execute(
        """INSERT INTO audit(record_id,file_id,actor,action,codes)
        SELECT id,file_id,?,?,? FROM records WHERE id=?""",
        (actor, action, "、".join(codes_for(conn, record_id)), record_id),
    )
