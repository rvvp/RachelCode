import html
import hashlib
import hmac
import io
import json
import re
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlencode

from catalog_backend.concurrency import FileSlotPool, TaskCapacityError
from openpyxl import Workbook
from . import aliases, batch, charts, classification, store


URL = "/document-library"
TITLE = "尺寸表检测报告"
LABELS = {"size": "尺寸表", "report": "检测报告"}
LIMIT = 20 * 1024 * 1024
REPORT_BATCH_LIMIT = 50
REPORT_BATCH_FILES_LIMIT = 85 * 1024 * 1024
REPORT_BATCH_REQUEST_LIMIT = 90 * 1024 * 1024
SIZE_TEMPLATE = charts.TEMPLATE
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ESC = html.escape


def allowed(user):
    return bool(user and user.get("department") in {"A", "B", "C", "DESIGN", "EXECUTIVE", "ADMIN"})


def codes(value):
    if not isinstance(value, str):
        raise ValueError("款号格式不正确。")
    result = list({item.casefold(): item for item in re.split(r"[\s,，;；]+", value.strip()) if item}.values())
    if len(result) > 200 or any(len(item) > 100 for item in result):
        raise ValueError("单次最多处理 200 个款号，每个款号最长 100 字。")
    return result


def binary(start, data, name, content_type, inline=False):
    start("200 OK", [
        ("Content-Type", content_type), ("Content-Length", str(len(data))),
        ("X-Content-Type-Options", "nosniff"), ("Cache-Control", "private, no-store"),
        ("Content-Security-Policy", "sandbox"),
        ("Content-Disposition", f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(name, safe='')}"),
    ])
    return [data]


def handle(app, environ, start, user, query, method):
    kind = query.get("kind", "size")
    action = query.get("action", "")

    def page(body, status="200 OK", *, back_href=None):
        if back_href is None:
            back_href = f"{URL}?kind={kind}" if action and kind in LABELS else "/modules"
        return app.html_response(start, app.page(TITLE, body, user, back_href=back_href), status)

    if not allowed(user):
        return page('<section class="panel">当前账号无权访问资料库。</section>', "403 Forbidden")
    if kind not in LABELS or kind == "report" and user["department"] == "DESIGN":
        return page('<section class="panel">当前账号无权访问该资料。</section>', "403 Forbidden")
    writer = user["department"] in {"A", "ADMIN"} and not user.get("monitor_department")
    if not writer and action_forbidden(query.get("action", ""), kind):
        return page("仅跟单部和管理员可以使用此功能。", "403 Forbidden")
    root = Path(app.db_path).parent / "document-library"
    href = f"{URL}?kind={kind}"
    session = environ.get("HTTP_COOKIE", "")
    csrf = hmac.new(str(app.session_secret).encode(), f"document-library:{user['id']}:{session}".encode(),
                    hashlib.sha256).hexdigest()
    try:
        if method not in {"GET", "POST"}:
            return page("不支持此操作。", "405 Method Not Allowed")
        if action == "size-template":
            if method != "GET":
                return page("不支持此操作。", "405 Method Not Allowed")
            if kind != "size" or not writer:
                return page("当前账号无权下载该模板。", "403 Forbidden")
            return binary(start, SIZE_TEMPLATE.read_bytes(), "尺码表-模板.xlsx", XLSX_TYPE)
        if action == "report-mapping-template":
            if method != "GET":
                return page("不支持此操作。", "405 Method Not Allowed")
            if kind != "report" or not writer:
                return page("当前账号无权下载该模板。", "403 Forbidden")
            book = Workbook()
            sheet = book.active
            sheet.append(["PDF 文件名", "适用款号"])
            sheet.column_dimensions["A"].width = 45
            sheet.column_dimensions["B"].width = 40
            for row in sheet.iter_rows(min_row=2, max_row=REPORT_BATCH_LIMIT + 1, max_col=2):
                for cell in row:
                    cell.number_format = "@"
            output = io.BytesIO()
            book.save(output)
            return binary(start, output.getvalue(), "检测报告款号对照模板.xlsx", XLSX_TYPE)
        if method == "POST" and not writer:
            return page("当前账号没有维护权限。", "403 Forbidden")
        pool = FileSlotPool(root / "locks", "document-library", 2, wait_seconds=0)
        with pool.acquire(), closing(store.connect(root)) as conn, conn:
            if action in {"classification-sheet", "classify"}:
                if kind != "size" or not writer:
                    return page("无权确认模板。", "403 Forbidden")
                secret = str(app.session_secret)
                if action == "classification-sheet" and method == "GET":
                    records = classification.pending(conn, app.db_path, secret)
                    return binary(start, classification.workbook(records), "历史尺寸表分类.xlsx", XLSX_TYPE)
                if method != "POST" or action != "classify":
                    return page("不支持此操作。", "405 Method Not Allowed")
            if method == "POST" and action != "classify":
                conn.execute("BEGIN IMMEDIATE")
            record_id = int(query.get("id") or 0)
            record = conn.execute("SELECT * FROM records WHERE id=? AND kind=?", (record_id, kind)).fetchone()
            if record_id and (not record or (not record["active"] and not writer)):
                return page("资料不存在或已停用。", "404 Not Found")
            if method == "POST":
                length = int(environ.get("CONTENT_LENGTH") or 0)
                is_report_batch = kind == "report" and action == "upload" and not query.get("id")
                request_limit = REPORT_BATCH_REQUEST_LIMIT if is_report_batch else LIMIT
                if not 0 < length <= request_limit:
                    limit_mb = request_limit // (1024 * 1024)
                    raise ValueError(f"单次请求不得超过 {limit_mb} MB。")
                form, files = app.parse_form(environ)
                supplied = form.get("csrf")
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied, csrf):
                    return page("请重新打开资料库后再试。", "403 Forbidden")
                actor = user["username"]
                if action == "classify":
                    if "payload" in form:
                        items = json.loads(form["payload"])
                        if classification.sign(secret + csrf, items) != form.get("signature"):
                            raise ValueError("确认信息无效，请重新预览。")
                        conn.execute("BEGIN IMMEDIATE")
                        classification.review(conn, app.db_path, secret, items, href, csrf, actor)
                        return app.redirect(start, href)
                    file = files.get("classification")
                    if file is None or isinstance(file, list) or file.file is None:
                        raise ValueError("请选择历史分类清单。")
                    items = classification.choices(file.file.read())
                    return page(classification.review(conn, app.db_path, secret, items, href, csrf))
                if action == "batch-delete":
                    raw = form.get("ids", "")
                    ids = raw.split(",") if isinstance(raw, str) else []
                    if not 1 <= len(ids) <= 100 or not all(re.fullmatch(r"[1-9][0-9]{0,17}", i) for i in ids):
                        raise ValueError("请勾选本页需要删除的资料。")
                    marks = ",".join("?" for _ in ids)
                    count = conn.execute(
                        f"SELECT COUNT(*) FROM records WHERE active=1 AND kind=? AND id IN ({marks})",
                        [kind, *ids]).fetchone()[0]
                    if count != len(ids):
                        raise ValueError("所选资料已失效或重复，本次未删除任何资料，请刷新后重试。")
                    for item in ids:
                        conn.execute("UPDATE records SET active=0 WHERE id=?", (int(item),))
                        store.audit(conn, int(item), actor, "批量删除")
                elif action in {"link", "delete", "restore", "split"}:
                    if not record or (
                        not record["active"] and action != "restore"
                    ):
                        return page("无权执行此操作。", "403 Forbidden")
                    if action == "split":
                        linked = store.codes_for(conn, record_id)
                        chosen = {code.casefold() for code in codes(form.get("codes", ""))}
                        moved = [code for code in linked if code.casefold() in chosen]
                        remaining = [code for code in linked if code.casefold() not in chosen]
                        if kind != "size" or not moved or not remaining or len(chosen) != len(moved):
                            raise ValueError("请选择部分已关联款号拆分。")
                        store.link(conn, kind, record_id, remaining)
                        new_id = conn.execute(
                            "INSERT INTO records(kind,title,file_id,source_code,chart_type) "
                            "SELECT kind,title,file_id,source_code,chart_type FROM records WHERE id=?",
                            (record_id,),
                        ).lastrowid
                        store.link(conn, kind, new_id, moved)
                        store.audit(conn, record_id, actor, "拆分关联")
                        store.audit(conn, new_id, actor, "由原尺寸表拆分")
                        return app.redirect(start, f"{href}&action=manage&id={new_id}")
                    if action in {"link", "restore"}:
                        store.link(conn, kind, record_id, codes(form.get("codes", "")) if action == "link"
                                   else store.codes_for(conn, record_id))
                    if action != "link":
                        conn.execute("UPDATE records SET active=? WHERE id=?", (int(action == "restore"), record_id))
                    store.audit(conn, record_id, actor, {"link": "调整关联", "delete": "删除", "restore": "恢复"}[action])
                elif action in {"upload", "batch-update"}:
                    if action == "batch-update" and (kind != "size" or record_id):
                        raise ValueError("批量更新仅适用于尺寸表。")
                    if record and not record["active"]:
                        raise ValueError("请先恢复已停用资料。")
                    file = files.get("document")
                    if kind == "report" and not record_id and "batch" in form:
                        documents = file if isinstance(file, list) else [file] if file else []
                        if not 1 <= len(documents) <= REPORT_BATCH_LIMIT:
                            raise ValueError(f"请选择 1 至 {REPORT_BATCH_LIMIT} 份 PDF。")
                        names = [Path(doc.filename.replace("\\", "/")).name for doc in documents]
                        mapping_file = files.get("mapping")
                        mapping, batch_bytes = report_mapping(mapping_file, names) if mapping_file is not None else (None, 0)
                        if mapping is None:
                            raise ValueError("请上传 PDF 文件名与适用款号对照表。")
                        for index, document in enumerate(documents):
                            name = names[index]
                            data = document.file.read(LIMIT + 1)
                            if len(data) > LIMIT:
                                raise ValueError(f"「{name}」单个 PDF 不得超过 20 MB。")
                            batch_bytes += len(data)
                            if batch_bytes > REPORT_BATCH_FILES_LIMIT:
                                raise ValueError("本批 PDF 与对照表合计不得超过 85 MB。")
                            if not valid_report(name, data):
                                raise ValueError(f"「{name}」不是有效的 PDF 文件。")
                            try:
                                linked = mapping[name.casefold()]
                                if not linked:
                                    raise ValueError("请至少填写一个款号。")
                            except ValueError as exc:
                                raise ValueError(f"「{name}」：{exc}") from exc
                            store.save(conn, kind, name, name, data, [("", "", linked)], actor)
                        return app.redirect(start, href)
                    if file is None or isinstance(file, list) or file.file is None:
                        raise ValueError("请选择一个文件。")
                    name = Path(file.filename.replace("\\", "/")).name[:200]
                    data = file.file.read(LIMIT + 1)
                    if len(data) > LIMIT:
                        raise ValueError("文件超过 20 MB。")
                    title = str(form.get("title") or name).strip()[:200]
                    if kind == "size":
                        if not name.lower().endswith(".xlsx"):
                            raise ValueError("尺寸表只接受 .xlsx 文件。")
                        parsed = charts.blocks(charts.read(data))
                        for code, layout, sheet, block_row in parsed.values():
                            if layout in ("上装套装", "上下套装"):
                                right = str(sheet.cell(block_row, 12).value or "").strip()
                                if right and right.casefold() != code.casefold():
                                    raise ValueError(f"{code} 套装左右款号不一致。")
                            elif layout in charts.LEGACY and any(sheet.cell(block_row + 1, c).value for c in (11, 12)):
                                raise ValueError(f"{code} 无法识别表头，请使用最新版尺寸表模板。")
                        if record and record["chart_type"] in charts.SHEETS and any(
                            block[1] in charts.LEGACY for block in parsed.values()
                        ):
                            raise ValueError("已使用新模板，请勿用旧模板覆盖。")
                        if len(parsed) > 200 or record and len(parsed) != 1:
                            raise ValueError("一次最多导入 200 款，替换时请上传单款文件。")
                        if any(cell.data_type == "f" for _, _, sheet, row in parsed.values()
                               for cells in sheet.iter_rows(min_row=row, max_row=row + 9) for cell in cells):
                            raise ValueError("尺寸表中含公式，请先在 Excel 中粘贴为值。")
                        if action == "batch-update":
                            review = batch.update(conn, app.db_path, parsed, name, data, actor,
                                                  str(app.session_secret) + csrf, form.get("confirmation"))
                            return app.json_response(start, review or {"saved": True})
                        items = [(code, chart_type, store.codes_for(conn, record_id) if record else [code])
                                 for code, chart_type, _, _ in parsed.values()]
                    else:
                        if not valid_report(name, data):
                            raise ValueError("检测报告需为有效的 PDF 文件。")
                        items = [("", "", codes(form.get("codes", "")))]
                    store.save(conn, kind, title, name, data, items, actor, record_id or None)
                else:
                    return page("不支持此操作。", "405 Method Not Allowed")
                return app.redirect(start, href)

            selected = codes(query.get("codes", ""))
            conflicts = []
            link_table = "links"
            if kind == "size" and action not in {"original", "history-file", "manage"}:
                conflicts = aliases.prepare(conn, app.db_path)
                link_table = "size_links"
            conditions = ["r.kind=?", "r.active=1"]
            params = [kind]
            if selected:
                conditions.append(f"EXISTS(SELECT 1 FROM {link_table} l WHERE l.record_id=r.id AND l.code IN (" +
                                  ",".join("?" for _ in selected) + "))")
                params.extend(selected)
            if record_id:
                conditions.append("r.id=?")
                params.append(record_id)
            if query.get("ids"):
                ids = query["ids"].split(",")
                if len(ids) > 200 or any(not item.isascii() or not item.isdigit() for item in ids):
                    raise ValueError("请选择不超过 200 条资料。")
                conditions.append("r.id IN (" + ",".join("?" for _ in ids) + ")")
                params.extend(ids)
            where = " AND ".join(conditions)
            if action in {"original", "preview", "history-file"}:
                if not record or action == "history-file" and not writer:
                    return page("资料不存在或无权下载。", "404 Not Found")
                file_id = record["file_id"]
                if action == "history-file":
                    event = conn.execute("SELECT file_id FROM audit WHERE id=? AND record_id=?",
                                         (int(query.get("event") or 0), record_id)).fetchone()
                    if not event:
                        return page("历史版本不存在。", "404 Not Found")
                    file_id = event[0]
                file = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
                return binary(start, file["content"], file["name"],
                              "application/pdf" if kind == "report" else "application/octet-stream",
                              inline=action == "preview" and kind == "report")
            if action in {"export", "chart-preview"}:
                rows = conn.execute("SELECT r.* FROM records r WHERE " + where + " ORDER BY r.id LIMIT 201", params).fetchall()
                if not rows or len(rows) > 200:
                    raise ValueError("请筛选或勾选 1 至 200 条资料后导出。")
                total = conn.execute("SELECT SUM(length(content)) FROM files WHERE id IN (" +
                                     ",".join("?" for _ in rows) + ")", [row["file_id"] for row in rows]).fetchone()[0]
                if total > 64 * 1024 * 1024:
                    raise ValueError("本次原件体积超过 64 MB，请分批导出。")
                return download(conn, start, page, kind, rows, selected, action)
            if action == "manage":
                if not writer or not record:
                    return page("当前账号没有维护权限。", "403 Forbidden")
                return page(manage(conn, href, record, user, csrf))
            return page(listing(conn, kind, href, where, params, query, selected, writer, csrf,
                                show_report=user["department"] != "DESIGN", conflicts=conflicts),
                        back_href="/modules")
    except (ValueError, OverflowError) as exc:
        if action == "batch-update":
            return app.json_response(start, {"error": str(exc)}, "400 Bad Request")
        return page(f'<section class="panel">{ESC(str(exc))} <a href="{href}">返回资料库</a></section>', "400 Bad Request")
    except (TaskCapacityError, sqlite3.OperationalError):
        return page('<section class="panel">资料库暂时繁忙或不可用，请稍后重试。</section>', "503 Service Unavailable")


def action_forbidden(action, kind):
    return action in {"original", "history-file", "manage", "upload", "batch-update"} or (
        action == "preview" and kind == "size")


def download(conn, start, page, kind, rows, selected, action):
    selected = {code.casefold() for code in selected}
    cached = {}
    entries = []
    output = io.BytesIO()
    if kind == "report":
        mapping = Workbook()
        sheet = mapping.active
        sheet.append(["文件", "报告编号或名称", "款号"])
        with zipfile.ZipFile(output, "w") as archive:
            files = {}
            for row in rows:
                if row["file_id"] not in files:
                    f = conn.execute("SELECT * FROM files WHERE id=?", (row["file_id"],)).fetchone()
                    name = files[row["file_id"]] = f"{row['file_id']}-{f['name']}"
                    archive.writestr(name, f["content"])
                for code in store.codes_for(conn, row["id"]):
                    if not selected or code.casefold() in selected:
                        sheet.append([files[row["file_id"]], row["title"], code])
                        for cell in sheet[sheet.max_row]:
                            cell.data_type = "s"
            index = io.BytesIO()
            mapping.save(index)
            archive.writestr("款号与报告对应.xlsx", index.getvalue())
        return binary(start, output.getvalue(), "检测报告.zip", "application/zip")
    template = None
    for row in rows:
        if row["file_id"] not in cached:
            data = conn.execute("SELECT content FROM files WHERE id=?", (row["file_id"],)).fetchone()[0]
            cached[row["file_id"]] = charts.blocks(charts.read(data))
        block = cached[row["file_id"]][row["source_code"].casefold()]
        if row["chart_type"] in charts.SHEETS and block[1] in charts.LEGACY:
            if template is None:
                template = charts.read(SIZE_TEMPLATE.read_bytes())
            block = charts.converted(block, row["chart_type"], template)
        for code in aliases.codes_for(conn, row["id"]):
            if not selected or code.casefold() in selected:
                entries.append((code, block))
                if len(entries) > 200:
                    raise ValueError("单次最多导出 200 个款号，请分批下载。")
    if action == "chart-preview":
        code, (_, chart_type, sheet, row) = entries[0]
        width, ranges, _ = charts.TYPES[chart_type]
        html_rows = []
        for offset in range(1, 9):
            values = []
            for c in range(1, width + 1):
                value = sheet.cell(row + offset, c).value
                if offset >= 2 and any(low <= c <= high for low, high in ranges) and (
                    value is None or isinstance(value, str) and not value.strip()
                ):
                    value = "/"
                values.append(f"<td>{ESC(str(value) if value is not None else '')}</td>")
            html_rows.append("<tr>" + "".join(values) + "</tr>")
        return page(f'<section class="panel"><h2>{ESC(code)} · 尺寸表</h2>'
                    '<div class="table-wrap"><table>' + "".join(html_rows) + '</table></div></section>')
    return binary(start, charts.export(entries), "尺寸表.xlsx",
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def valid_report(name, data):
    return name.lower().endswith(".pdf") and data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


def report_mapping(file, names):
    if isinstance(file, list) or not file.filename.lower().endswith(".xlsx"):
        raise ValueError("请选择一份 .xlsx 款号对照表。")
    try:
        data = file.file.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("对照表文件超过 20 MB。")
        book = charts.read(data)
    except ValueError as exc:
        raise ValueError("无法读取款号对照表 Excel。") from exc
    try:
        if book.active.max_row > REPORT_BATCH_LIMIT + 1:
            raise ValueError(f"对照表最多填写 {REPORT_BATCH_LIMIT} 份 PDF。")
        rows = book.active.iter_rows(max_col=2, max_row=REPORT_BATCH_LIMIT + 2)
        if tuple(cell.value for cell in next(rows)) != ("PDF 文件名", "适用款号"):
            raise ValueError("款号对照表首行须为「PDF 文件名」和「适用款号」。")
        expected = {name.casefold() for name in names}
        if len(expected) != len(names):
            raise ValueError("所选 PDF 有同名文件，请先改名。")
        mapping = {}
        for name_cell, code_cell in rows:
            name, value = name_cell.value, code_cell.value
            if name is None and value is None:
                continue
            key = str(name or "").strip().casefold()
            if name_cell.data_type == "f" or code_cell.data_type == "f":
                raise ValueError("款号对照表请填写文本，不要使用公式。")
            if key not in expected or key in mapping:
                raise ValueError(f"「{name or '空白文件名'}」未选中或在对照表中重复。")
            mapping[key] = codes(str(value if value is not None else ""))
            if not mapping[key]:
                raise ValueError(f"「{name}」缺少适用款号。")
        missing = [name for name in names if name.casefold() not in mapping]
        if missing:
            raise ValueError("对照表缺少文件：" + "、".join(missing))
        return mapping, len(data)
    finally:
        book.close()


def report_batch_upload(href, csrf):
    return f"""
    <form action="{href}&amp;action=upload" method="post" enctype="multipart/form-data" id="library-report-upload">
      <input type="hidden" name="csrf" value="{csrf}">
      <input type="hidden" name="batch" value="1">
      <div class="library-report-file-pair">
        <label class="field">选择检测报告（可多选 PDF）
          <input type="file" name="document" accept=".pdf" multiple required>
        </label>
        <label class="field">款号对照表（Excel）
          <input type="file" name="mapping" accept=".xlsx" required>
        </label>
      </div>
      <div class="library-report-template-row">
        <a href="{href}&amp;action=report-mapping-template">下载款号对照模板</a>
      </div>
      <p>每份 PDF 对应对照表中的一行，文件名需完全一致（含 .pdf）。多个款号用空格或逗号分隔。每批最多 {REPORT_BATCH_LIMIT} 份，PDF 与对照表合计不超过 85 MB；单个 PDF 不超过 20 MB。</p>
      <div class="table-wrap" hidden><table><thead><tr><th>已选择的 PDF 文件</th></tr></thead>
        <tbody></tbody></table></div>
      <div class="library-search-actions"><button type="submit" disabled>确认上传</button></div>
    </form>
    <script>
      (() => {{
        const form = document.querySelector('#library-report-upload');
        const picker = form.elements.namedItem('document');
        const mapping = form.elements.namedItem('mapping');
        const table = form.querySelector('.table-wrap');
        const body = table.querySelector('tbody');
        const submit = form.querySelector('button');
        const update = () => {{
          const files = [...picker.files];
          const overLimit = files.length > {REPORT_BATCH_LIMIT}
            || [...files, ...mapping.files].some(file => file.size > {LIMIT})
            || [...files, ...mapping.files].reduce((sum, file) => sum + file.size, 0) > {REPORT_BATCH_FILES_LIMIT};
          picker.setCustomValidity(overLimit ? '每批最多 {REPORT_BATCH_LIMIT} 份，合计不超过 85 MB，单个文件不超过 20 MB。' : '');
          table.hidden = !files.length || overLimit;
          submit.disabled = table.hidden;
          return overLimit;
        }};
        mapping.addEventListener('change', update);
        picker.addEventListener('change', () => {{
          body.replaceChildren();
          const files = [...picker.files];
          const overLimit = update();
          if (overLimit) picker.reportValidity();
          files.slice(0, {REPORT_BATCH_LIMIT}).forEach((file, index) => {{
            const row = body.insertRow();
            row.insertCell().textContent = file.name;
          }});
          update();
        }});
      }})();
    </script>
    """


def upload(href, csrf, kind, replace=False):
    if kind == "report" and not replace:
        return report_batch_upload(href, csrf)
    fields = ('<label class="field">报告编号或名称<input name="title" maxlength="200"></label>'
              '<label class="field">关联款号<textarea name="codes" required></textarea></label>'
              if kind == "report" else "")
    label = "替换文件" if replace else f"上传{LABELS[kind]}"
    accept = ".pdf" if kind == "report" else ".xlsx"
    if kind == "size" and not replace:
        return (f'<form class="library-size-upload-form" action="{href}&amp;action=upload" '
                'method="post" enctype="multipart/form-data">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                '<div class="library-file-row"><input type="file" name="document" '
                'accept=".xlsx" aria-label="选择尺寸表文件" required></div>'
                '<div class="library-size-actions"><div class="library-size-buttons">'
                '<button type="submit" class="library-size-upload">新增尺寸表</button>'
                '<button type="button" id="library-update">批量更新尺寸表</button></div>'
                f'<a href="{href}&amp;action=size-template">下载尺寸表模板</a></div></form>'
                + batch.REVIEW)
    return (f'<form action="{href}&amp;action=upload" method="post" enctype="multipart/form-data">'
            f'<input type="hidden" name="csrf" value="{csrf}">{fields}'
            f'<div class="tools"><input type="file" name="document" accept="{accept}" required>'
            f'<button>{label}</button></div></form>')


def manage(conn, href, record, user, csrf):
    kind = record["kind"]
    href += f'&amp;id={record["id"]}'
    linked = ESC("\n".join(store.codes_for(conn, record["id"])))
    hidden = f'<input type="hidden" name="csrf" value="{csrf}">'
    history = []
    for event in conn.execute("SELECT * FROM audit WHERE record_id=? ORDER BY id DESC", (record["id"],)):
        history.append(f'<li>{ESC(event["created_at"])} UTC · {ESC(event["actor"])} · {event["action"]}'
                       f' · {ESC(event["codes"])} <a href="{href}&amp;action=history-file&amp;event={event["id"]}">原件</a></li>')
    restore = (f'<form method="post" action="{href}&amp;action=restore">{hidden}<button>恢复</button></form>'
               if not record["active"] else "")
    split = (f'<form method="post" action="{href}&amp;action=split">{hidden}'
             '<label class="field">拆分指定款号<textarea name="codes" required></textarea></label>'
             '<button>拆分为独立尺寸表</button></form>'
             if kind == "size" and len(store.codes_for(conn, record["id"])) > 1 else "")
    actions = (f'<form method="post" action="{href}&amp;action=link">{hidden}'
               f'<label class="field">关联款号<textarea name="codes" required>{linked}</textarea></label>'
               '<button>保存关联</button></form>'
               f'{upload(href, csrf, kind, True)}{split}'
               f'<form method="post" action="{href}&amp;action=delete" '
               f'onsubmit="return confirm(\'确认删除这份资料？所有关联款号将无法调用该资料。\')">{hidden}<button>删除</button></form>'
               if record["active"] else restore)
    return (f'<section class="panel"><h2>{ESC(record["title"])}</h2>{actions}'
            f'<h3>历史记录</h3><ul>{"".join(history)}</ul></section>')


def listing(conn, kind, href, where, params, query, selected, writer, csrf, show_report, conflicts):
    count = conn.execute("SELECT COUNT(*) FROM records r WHERE " + where, params).fetchone()[0]
    pages = max(1, (count + 99) // 100)
    current = max(1, min(pages, int(query.get("page") or 1)))
    rows = conn.execute("SELECT r.* FROM records r WHERE " + where + " ORDER BY r.id DESC LIMIT 100 OFFSET ?",
                        [*params, (current - 1) * 100]).fetchall()
    filters = ESC(urlencode({"codes": query.get("codes", "")}))
    matches = set()
    link_table = "size_links" if kind == "size" else "links"
    if selected:
        matches = {r[0].casefold() for r in conn.execute(
            f"SELECT l.code FROM {link_table} l JOIN records r ON r.id=l.record_id WHERE " + where, params)}
    missing = "、".join(code for code in selected if code.casefold() not in matches)
    requested = {code.upper() for code in selected}
    hints = "".join(
        f'<p>老换新款号 {ESC("、".join(group))} 已有多份尺寸表，未自动合并，请核对。</p>'
        for group in conflicts if writer and (not requested or requested.intersection(group))
    )
    items = []
    for row in rows:
        target = f'{href}&amp;id={row["id"]}'
        links = (aliases if kind == "size" else store).codes_for(conn, row["id"])
        visible = [code for code in links if kind == "size" or not selected or code.upper() in requested]
        preview = f"chart-preview&amp;{filters}" if kind == "size" else "preview"
        actions = f'<a href="{target}&amp;action={preview}">预览</a>'
        if writer:
            actions += f' <a href="{target}&amp;action=original">原件</a>'
        if kind == "size":
            actions += f' <a href="{target}&amp;action=export&amp;{filters}">Excel</a>'
        if writer:
            actions += f' <a href="{target}&amp;action=manage">维护</a>'
            actions += (f' <button type="button" class="library-delete" data-id="{row["id"]}" '
                        f'data-count="{len(links)}">删除</button>')
        latest = conn.execute("SELECT actor,created_at FROM audit WHERE record_id=? ORDER BY id DESC LIMIT 1",
                              (row["id"],)).fetchone()
        label = "待分类" if row["chart_type"] in charts.LEGACY else row["chart_type"]
        detail = f'<td>{ESC(label)}</td>' if kind == "size" else f'<td>{len(links)}</td>'
        items.append(f'<tr><td><input type="checkbox" value="{row["id"]}" aria-label="选择资料"></td>'
                     f'<td>{ESC(row["source_code"] if kind == "size" else row["title"])}</td>'
                     f'{detail}<td>{ESC("、".join(visible))}</td>'
                     f'<td>{ESC(latest["created_at"][:10])} · {ESC(latest["actor"])}</td><td>{actions}</td></tr>')
    tabs = f'<a class="pill" href="{URL}?kind=size">尺寸表</a>'
    if show_report:
        tabs += f' <a class="pill" href="{URL}?kind=report">检测报告</a>'
    pagination = " ".join(
        f'<a class="pill" href="{href}&amp;{filters}&amp;page={i}">{i}</a>'
        for i in range(max(1, current - 2), min(pages, current + 2) + 1)
    )
    inactive = ""
    delete_tools = ""
    if writer:
        delete_tools = (f'<form id="library-delete-form" method="post" action="{href}&amp;action=batch-delete">'
                        f'<input type="hidden" name="csrf" value="{csrf}">'
                        '<input type="hidden" name="ids">'
                        '<button class="pill" type="button" id="library-delete-selected">批量删除</button></form>')
        inactive = "".join(
            f'<li><a href="{href}&amp;action=manage&amp;id={r["id"]}">{ESC(r["source_code"] or r["title"])}</a></li>'
            for r in conn.execute("SELECT id,title,source_code FROM records WHERE kind=? AND active=0 ORDER BY id DESC", (kind,))
        )
    return f"""
    <style>
      .library-search-upload--paired {{
        display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px;
      }}
      .library-search-upload--paired textarea,
      .library-search-upload--paired .library-file-row input {{
        display: block; width: 100%; height: 92px; min-height: 92px;
      }}
      .library-search-upload--paired textarea {{ resize: none; }}
      .library-file-row input {{ padding-block: 30px; }}
      .library-search-actions {{
        display: grid; grid-template-columns: minmax(0, 1fr) max(20%, 7rem) minmax(0, 1fr);
        align-items: center; gap: 8px; margin: 12px 0 16px;
      }}
      .library-search-actions button {{ grid-column: 2; }}
      .library-search-actions a {{ justify-self: end; }}
      .library-search-upload--paired {{ --library-action-width: max(20%, 9rem); }}
      .library-search-upload--paired .library-search-actions {{
        grid-template-columns: minmax(0, 1fr) var(--library-action-width) minmax(0, 1fr);
      }}
      .library-size-actions {{
        display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
        gap: 8px; align-items: center; margin: 12px 0 16px;
      }}
      .library-size-buttons {{ grid-column: 2; display: flex; gap: 8px; }}
      .library-size-actions button {{ width: 9rem; }}
      .library-size-actions a {{ justify-self: end; white-space: nowrap; }}
      .library-size-actions a,
      .library-search-upload--paired .library-search-actions a {{ font-size: 14px; }}
      @media (max-width: 1200px) {{
        .library-size-actions {{ grid-template-columns: minmax(0, 1fr); }}
        .library-size-buttons {{ grid-column: 1; justify-content: center; flex-wrap: wrap; }}
      }}
      #library-review {{ width:min(480px,90vw); border:0; border-radius:18px; padding:24px; }}
      #library-review p {{ white-space:pre-line; max-height:50vh; overflow:auto; }}
      .library-report-file-pair {{
        display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px;
      }}
      .library-report-file-pair input {{ display: block; width: 100%; min-width: 0; }}
      .library-report-template-row {{ display: flex; justify-content: flex-end; margin: -4px 0 8px; }}
      .library-size-actions button,
      .library-search-upload--paired .library-search-actions button {{
        height: 48px; font-size: 16px; padding: 0 8px; white-space: nowrap;
      }}
      @media (max-width: 600px) {{
        .library-search-upload--paired {{ grid-template-columns: minmax(0, 1fr); gap: 0; }}
      }}
      .library-batch-tools {{ align-items: center; }}
      #library-delete-form {{ display: flex; width: auto; margin: 0; }}
      #library-results .library-delete {{
        background: none; border: 0; box-shadow: none; padding: 0; width: auto; min-height: 0;
        font: inherit; color: #983d29; cursor: pointer;
      }}
      .library-batch-tools #library-delete-selected,
      .library-batch-tools #library-select {{
        width: auto; border: 0; box-shadow: none;
      }}
      #library-list {{ scroll-margin-top: 128px; }}
      #library-list:target {{ min-height: calc(100vh - 128px); }}
      .library-list-summary {{ text-align: center; }}
      .library-report-upload-actions button {{ grid-column: 2; }}
      @media (max-width: 600px) {{
        .library-report-file-pair {{ grid-template-columns: minmax(0, 1fr); gap: 8px; }}
      }}
      .library-batch-downloads {{
        display: flex; align-items: center; justify-content: flex-end; white-space: nowrap;
        gap: 10px; margin-inline-start: auto;
      }}
    </style>
    <section class="panel"><h1>{TITLE}</h1><div class="tools">{tabs}</div>
      <div class="library-search-upload{' library-search-upload--paired' if writer and kind == 'size' else ''}">
      {upload(href, csrf, kind) if writer and kind == "size" else ""}
      {upload(href, csrf, kind) if writer and kind == "report" else ""}
      <form action="{URL}#library-list" method="get"><input type="hidden" name="kind" value="{kind}">
        <textarea name="codes" aria-label="款号" placeholder="输入单个或多个款号">{ESC(query.get("codes", ""))}</textarea>
        <div class="library-search-actions">
          <button type="submit">搜索筛选</button><a href="{href}">清空筛选</a>
        </div>
      </form>
      </div>
    </section>
    <section id="library-list" class="panel" style="margin-top:16px">
      <h2>{LABELS[kind]}列表</h2>
      {classification.controls(conn, href, csrf) if kind == "size" and writer else ""}
      <p class="library-list-summary">共 {count} 条 · 第 {current} / {pages} 页</p>
      {f'<p>未匹配款号：{ESC(missing)}</p>' if missing else ""}
      {hints}
      <div class="tools library-batch-tools">
        <button id="library-select" class="pill" type="button">勾选本页</button>
        <div class="library-batch-downloads">
          <a id="library-selected" class="pill" href="{href}&amp;action=export&amp;{filters}">下载勾选</a>
          <a class="pill" href="{href}&amp;action=export&amp;{filters}">下载全部筛选结果</a>
          {delete_tools}
        </div>
      </div>
      <div class="table-wrap"><table id="library-results"><thead><tr><th>选择</th>
        <th>{"款号" if kind == "size" else "报告"}</th><th>{"尺寸表类型" if kind == "size" else "关联数量"}</th>
        <th>关联款号</th><th>更新时间 / 更新人</th><th>操作</th></tr></thead>
        <tbody>{"".join(items) or '<tr><td colspan="6">暂无资料</td></tr>'}</tbody></table></div>
      <div class="tools">{pagination}</div>
      {f"<details><summary>已删除资料</summary><ul>{inactive}</ul></details>" if inactive else ""}
    </section>
    <script>
      (() => {{
        const boxes = [...document.querySelectorAll('#library-results input[type=checkbox]')];
        document.querySelector('#library-select').onclick = () => {{
          const check = boxes.some(box => !box.checked);
          boxes.forEach(box => box.checked = check);
        }};
        document.querySelector('#library-selected').onclick = event => {{
          event.preventDefault();
          const ids = boxes.filter(box => box.checked).map(box => box.value);
          if (!ids.length) return window.alert('请先勾选资料。');
          const url = new URL(event.currentTarget.href);
          url.searchParams.set('ids', ids.join(','));
          window.location.assign(url);
        }};
        const form = document.getElementById('library-delete-form');
        if (!form) return;
        const remove = buttons => {{
          if (!buttons.length) return window.alert('请先勾选资料。');
          const names = buttons.map(b => b.closest('tr').cells[1].textContent + '（关联' + b.dataset.count + '个款号）');
          if (!window.confirm('确认删除以下 ' + names.length + ' 份{LABELS[kind]}？所有关联款号将无法调用被删资料。\\n'
              + names.slice(0, 8).join('\\n') + (names.length > 8 ? '等' : ''))) return;
          const ids = buttons.map(b => b.dataset.id);
          if (ids.length === 1) {{
            const url = new URL(form.action);
            url.searchParams.set('action', 'delete');
            url.searchParams.set('id', ids[0]);
            form.action = url.href;
          }}
          form.elements.ids.value = ids.join(',');
          form.submit();
        }};
        document.querySelectorAll('#library-results .library-delete').forEach(b => b.onclick = () => remove([b]));
        document.getElementById('library-delete-selected').onclick = () =>
          remove(boxes.filter(b => b.checked).map(b => b.closest('tr').querySelector('.library-delete')));
      }})();
    </script>
    """
