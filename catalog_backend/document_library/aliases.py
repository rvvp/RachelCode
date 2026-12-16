"""Request-local size chart associations. Never persist derived links."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import sqlite3


def groups(path, owners):
    styles = defaultdict(set)
    changes = []
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.3)) as catalog:
        for code, color, old in catalog.execute(
            "SELECT style_code, style_color, old_for_new FROM products WHERE lifecycle_status='active'"
        ):
            code, color, old = (str(value or "").strip().upper() for value in (code, color, old))
            if code and color:
                styles[color].add(code)
                if old:
                    changes.append((code, old))
    graph = defaultdict(set)
    for new, old in changes:
        candidates = styles[old]
        # Historical products may only have a chart and a three-digit color suffix.
        if not candidates and old[-3:].isdigit() and old[:-3] in owners:
            candidates = {old[:-3]}
        if len(candidates) != 1:
            continue
        previous = next(iter(candidates))
        graph[new].add(previous)
        graph[previous].add(new)
    while graph:
        pending = [next(iter(graph))]
        group = set()
        while pending:
            code = pending.pop()
            group.add(code)
            pending.extend(graph.pop(code, set()) - group)
        yield group


def prepare(conn, path):
    owners = {code.upper(): record for code, record in conn.execute(
        "SELECT code, record_id FROM links JOIN records ON records.id=record_id "
        "WHERE kind='size' AND active=1")}
    extra, conflicts = [], []
    for group in groups(path, owners):
        records = {owners[code] for code in group if code in owners}
        if len(records) == 1:
            record = records.pop()
            extra.extend((record, code) for code in group if code not in owners)
        elif len(records) > 1:
            conflicts.append(sorted(group))
    conn.execute("CREATE TEMP TABLE derived(record_id INTEGER, code TEXT COLLATE NOCASE)")
    conn.executemany("INSERT INTO derived VALUES (?,?)", extra)
    conn.execute("CREATE INDEX temp.derived_record ON derived(record_id)")
    conn.execute("CREATE TEMP VIEW size_links AS SELECT record_id,code FROM links "
                 "UNION ALL SELECT record_id,code FROM derived")
    return conflicts


def codes_for(conn, record_id):
    return [row[0] for row in conn.execute(
        "SELECT code FROM size_links WHERE record_id=? ORDER BY code", (record_id,))]
