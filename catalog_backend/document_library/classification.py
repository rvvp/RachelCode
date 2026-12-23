"""Read-only product hints. Only an approved template choice changes library records."""
import hashlib
import hmac
import io
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from html import escape
from pathlib import Path

from openpyxl import Workbook
from openpyxl.worksheet.datavalidation import DataValidation

from . import aliases, charts, store

HEAD = ("款号", "关联款号", "商品品类", "系统建议", "人工修正", "记录编号", "版本校验")
CATEGORIES = {
    "上装": "上装 针织衫 衬衫 T恤 T恤衫 风衣 羽绒服 西装 小西装 夹克 大衣 卫衣 外套 毛衣 马甲 背心 吊带 雪纺衫",
    "连衣裙": "连衣裙 针织连衣裙",
    "裤子": "裤子 长裤 短裤 西裤 牛仔裤 休闲裤 阔腿裤 九分裤 七分裤",
    "半裙": "半裙 半身裙 短裙",
}
LOOKUP = {name: kind for kind, group in CATEGORIES.items() for name in group.split()}
PENDING_FILTER = "kind='size' AND active=1 AND chart_type IN (?,?)"


def sign(secret, value):
    return hmac.new(secret.encode(), json.dumps(value, ensure_ascii=False).encode(), hashlib.sha256).hexdigest()


def pending(conn, path, secret):
    conflicts = {c for group in aliases.prepare(conn, path) for c in group}
    categories = defaultdict(set)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        for code, value in db.execute("SELECT style_code,category FROM products WHERE lifecycle_status='active'"):
            if value and value.strip():
                categories[code.strip().upper()].add(value.strip())
    for row in conn.execute(
        "SELECT r.*, (SELECT MAX(id) FROM audit WHERE record_id=r.id) AS version FROM records r "
        f"WHERE {PENDING_FILTER} ORDER BY r.id", charts.LEGACY
    ):
        key = row["id"]
        codes = aliases.codes_for(conn, key)
        names = sorted({v for c in codes for v in categories[c.upper()]})
        hint = LOOKUP.get(names[0].upper()) if len(names) == 1 else None
        if any(c.upper() in conflicts for c in codes):
            hint = None
        token = sign(secret, (key, row["version"], row["file_id"], codes, names, hint))
        yield key, (row, codes, names, hint or "待确认", token)


def workbook(records):
    book = Workbook()
    sheet = book.active
    sheet.title = "历史尺寸表分类"
    sheet.append(HEAD)
    for key, (row, codes, names, hint, token) in records:
        sheet.append([row["source_code"], "、".join(codes), "、".join(names), hint, None, key, token])
        for cell in sheet[sheet.max_row][:4]:
            cell.data_type = "s"
    for col, width in zip("ABCDE", (24, 42, 30, 18, 18)):
        sheet.column_dimensions[col].width = width
    sheet.column_dimensions.group("F", "G", hidden=True)
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions
    choices = DataValidation(type="list", formula1='"连衣裙,上装,半裙,裤子,暂缓"', allow_blank=True)
    sheet.add_data_validation(choices)
    choices.add(f"E2:E{max(2, sheet.max_row)}")
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def choices(data):
    sheet = charts.read(data).active
    if sheet.max_column != len(HEAD) or sheet.max_row > 50001 or tuple(c.value for c in sheet[1]) != HEAD:
        raise ValueError("请使用历史分类清单，保留表头及隐藏列。")
    result = []
    for code, _, _, hint, manual, key, token in sheet.iter_rows(min_row=2, values_only=True):
        kind = manual or hint
        if kind in ("暂缓", "待确认", None):
            continue
        if kind not in charts.SHEETS or type(key) is not int or not isinstance(token, str):
            raise ValueError(f"{code}：请核对模板选择和记录编号。")
        result.append([key, code, hint, kind, token])
    if not 1 <= len(result) <= 200:
        raise ValueError("每次确认 1 至 200 份。请删除本次不处理的行或选择“暂缓”，勿仅隐藏行。")
    return result


def review(conn, path, secret, items, href, csrf, actor=None):
    records = dict(pending(conn, path, secret))
    template = charts.read(charts.TEMPLATE.read_bytes())
    seen = set()
    rows = []
    current = None
    for key, code, hint, kind, token in items:
        if key not in records or key in seen:
            raise ValueError("清单包含重复或已处理的记录，请重新下载。")
        seen.add(key)
        record, codes, names, suggested, expected = records[key]
        if code != record["source_code"] or hint != suggested or token != expected:
            raise ValueError("资料或品类已变化，请重新下载。请只修改“人工修正”列。")
        if current != record["file_id"]:
            current = record["file_id"]
            raw = conn.execute("SELECT content FROM files WHERE id=?", (current,)).fetchone()[0]
            blocks = charts.blocks(charts.read(raw))
        block = blocks[code.casefold()]
        _, _, sheet, _ = charts.converted(block, kind, template)
        if block[1] not in charts.LEGACY and block[1] != kind:
            raise ValueError(f"{code} 的原件表头对应{block[1]}，请核对。")
        end = charts.TYPES[kind][1][0][1]
        fields = [sheet.cell(2, col).value for col in range(3, end + 1)
                  if all(sheet.cell(i, col).value in (None, "/") for i in range(3, 10))]
        detail = "、".join(getattr(sheet, "omitted_fields", [])) or "无"
        cells = ("、".join(codes), "、".join(names) or "未知", kind, "、".join(fields) or "无", detail)
        rows.append("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in cells) + "</tr>")
    if actor:
        for key, code, hint, kind, token in items:
            conn.execute("UPDATE records SET chart_type=? WHERE id=?", (kind, key))
            store.audit(conn, key, actor, "历史模板确认：" + kind)
        return
    payload = escape(json.dumps(items, ensure_ascii=False))
    signature = sign(secret + csrf, items)
    return f"""<section class="panel"><h2>历史尺寸表转换预览 · {len(items)} 份</h2>
    <p>确认后关联款号共用新模板，原件不变。请重点核对全为空的部位和不再导出的旧数据。</p>
    <div class="table-wrap"><table><thead><tr><th>关联款号</th><th>品类</th><th>确认模板</th>
    <th>全部为斜杠</th><th>仅原件保留的测量项</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
    <form method="post" action="{href}&amp;action=classify">
    <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="payload" value="{payload}">
    <input type="hidden" name="signature" value="{signature}">
    <button>确认转换 {len(items)} 份</button></form></section>"""


def controls(conn, href, csrf):
    count = conn.execute(f"SELECT COUNT(*) FROM records WHERE {PENDING_FILTER}", charts.LEGACY).fetchone()[0]
    if not count:
        return ""
    return f"""<details><summary>历史尺寸表分类确认（待确认 {count} 份）</summary>
    <p>下载未分类清单，只填写“人工修正”列。留空采用系统建议，待确认或暂缓的行跳过。
    每次最多 200 份；请删除本次不处理的行，筛选隐藏的行仍会参与。先预览再确认，套装无需处理。</p>
    <a class="pill" href="{href}&amp;action=classification-sheet">下载分类清单</a>
    <form method="post" enctype="multipart/form-data" action="{href}&amp;action=classify">
    <input type="hidden" name="csrf" value="{csrf}">
    <div class="tools"><input type="file" name="classification" accept=".xlsx" required>
    <button type="submit">预览转换</button></div></form></details>"""
