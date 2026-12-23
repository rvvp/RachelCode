"""Annual budget import. Read cached results only; never execute workbook formulas."""
import cgi
import html
import io
import json
import re
import secrets
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from openpyxl import load_workbook
from . import merchandise as service

esc = html.escape


def amount(value, location):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value).replace(",", "").strip())
        if number.is_finite() and abs(number) < 10**15:
            return str(number)
    except InvalidOperation:
        pass
    raise ValueError(f"{location} 金额无效，请检查公式并重新计算后保存。")


def validate_scope(kind, year):
    if kind not in ("targets", "actuals") or not re.fullmatch(r"20\d\d", str(year)):
        raise ValueError("请选择目标年度和导入类型。")
    return int(year)


def export_saved(store, kind, year):
    year = validate_scope(kind, year)
    with service.get_connection(store) as db:
        data = current(db, store, year)
    if not data[kind]:
        raise ValueError("该年度尚无已保存的数据，请先下载模板。")
    return template(kind, year, records=data[kind], estimates=data["estimates"] if kind == "actuals" else ())


def template(kind, year, *, records=None, estimates=()):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    actual = kind == "actuals"
    period = validate_scope(kind, year) - int(actual)
    book = Workbook()
    sheet = book.active
    sheet.title = "平台月度目标"
    sheet.freeze_panes = "C2"
    sheet.append(["序号", "销售平台", f"{period}年{'到账' if actual else '目标'}合计", "平台占比",
                  *[f"{m}月{'实收' if actual else '目标'}{'（预估）' if m in estimates else ''}" for m in range(1, 13)]])
    end = max(50, len(records or {})) + 2
    sheet.cell(end, 2, "合计")
    for i, (name, months) in enumerate((records or {}).items(), 2):
        sheet.cell(i, 2, name).data_type = "s"
        for j, amount_value in enumerate(months, 5):
            if amount_value is not None:
                sheet.cell(i, j, Decimal(str(amount_value)))
    for i in range(2, end):
        sheet[f"A{i}"] = i - 1
        sheet[f"C{i}"] = f'=IF(COUNT(E{i}:P{i}),SUM(E{i}:P{i}),"")'
        sheet[f"D{i}"] = f'=IFERROR(C{i}/C${end},"")'
    for j in range(1, 17):
        letter = get_column_letter(j)
        sheet.column_dimensions[letter].width = 24 if j in (2, 3) else 16
        if j >= 3:
            sheet.cell(end,j,f"=SUM({letter}2:{letter}{end-1})")
        for i in range(1,end+1):
            cell = sheet.cell(i,j)
            if i in (1,end):
                cell.fill = PatternFill("solid", fgColor="315447")
                cell.font = Font(color="FFFFFF",bold=True)
            elif j == 2 or j >= 5:
                cell.font = Font(color="165EBC")
            if i > 1 and j >= 3:
                cell.number_format = "0.00%" if j == 4 else "#,##0.00"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def read_budget(content, kind, year):
    year = validate_scope(kind, year)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(i.file_size for i in archive.infolist()) > 20000000:
                raise ValueError()
        book = load_workbook(io.BytesIO(content), data_only=True, read_only=True, keep_links=False)
        try:
            sheets = {s.title: list(s.iter_rows(max_row=510, max_col=28, values_only=True))
                      for s in book if s.title == "平台月度目标" or re.fullmatch(r"20\d\d年来源明细",s.title)}
        finally:
            book.close()
    except Exception as e:
        raise ValueError("请使用有效的预算目标 .xlsx 文件。") from e

    def block(sheet, kind, optional=False):
        rows = sheets.get(sheet, [])
        for index, row in enumerate(rows):
            if row[1] not in ("销售平台","店铺"):
                continue
            if kind == "来源":
                year = int(sheet[:4])
            else:
                match = re.fullmatch(r"(20\d\d)年"+kind+"合计",str(row[2]))
                if not match:
                    continue
                year = int(match[1])
            cols, estimates = {}, []
            for j, title in enumerate(row):
                match = re.fullmatch(r"(\d{1,2})月(目标|实收)?(（预估）|预估)?",str(title))
                if match:
                    m = int(match[1])
                    if m in cols:
                        raise ValueError(f"{sheet} 月份重复。")
                    cols[m] = j
                    if match[3]:
                        estimates.append(m)
            if sorted(cols)!=list(range(1,13)):
                raise ValueError(f"{sheet} 需要完整的 1—12 月表头。")
            records = {}
            for n, data in enumerate(rows[index+1:], index+2):
                name = str(data[1] or "").strip()
                if data[0] in ("合计","明细重算合计") or name=="合计":
                    return year, records, estimates
                if all(data[c] is None for c in cols.values()):
                    continue
                if not name or name in records or len(name)>100:
                    raise ValueError(f"{sheet} 第 {n} 行店铺缺失或重复。")
                values = [amount(data[cols[m]],f"{name} {m}月") for m in range(1,13)]
                if kind=="目标" and any(v is None or Decimal(v)<0 for v in values):
                    raise ValueError(f"{name} 需要 12 个月的非负目标，无目标请填 0，公式请重算保存。")
                records[name] = values
            raise ValueError(f"{sheet} 找不到合计行。")
        if not optional:
            raise ValueError(f"未找到 {sheet} 的{kind}表头，请使用预算参考表格式。")
        return None, {}, []

    if kind == "targets":
        period, records, estimates = block("平台月度目标", "目标")
    else:
        period, records, estimates = block("平台月度目标", "到账", True)
        if not records:
            period, records, estimates = block(f"{year-1}年来源明细", "来源", True)
    expected = year - int(kind == "actuals")
    if period != expected or not records:
        raise ValueError(f"请检查文件类型和年份，需要 {expected} 年的有效店铺月度数据。")
    return records, estimates


def current(db, store, year):
    record = db.execute("SELECT payload FROM annual_versions WHERE year=? ORDER BY id DESC LIMIT 1",(year,)).fetchone()
    if record:
        return json.loads(record[0])
    legacy = service.list_annual_targets(store,year)
    targets = {r["store_name"]:[r["monthly_values"].get(str(m)) for m in range(1,13)] for r in legacy}
    return dict(year=year,targets=targets,actuals={},estimates=[])


def save_months(store, actor, form):
    kind = form.get("kind")
    year = validate_scope(kind, form.get("year"))
    with service.get_connection(store) as db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("SELECT coalesce(max(id),0) FROM annual_versions WHERE year=?", (year,)).fetchone()[0]
        if str(version) != form.get("version"):
            raise ValueError("该年度已有更新，请刷新后重新修改。")
        data = current(db,store,year)
        for i,(name,values) in enumerate(data[kind].items()):
            for j in range(12):
                key = f"m{i}_{j}"
                if key not in form:
                    raise ValueError("页面数据不完整，请刷新后重试。")
                value = amount(form[key].strip(),f"{name} {j+1}月")
                if kind == "targets" and (value is None or Decimal(value)<0):
                    raise ValueError(f"{name} {j+1}月目标须为非负金额，无目标请填 0。")
                values[j] = value
        if not any(v is not None for row in data[kind].values() for v in row):
            raise ValueError("不能清空整张表。")
        db.execute("INSERT INTO annual_versions(year,payload,actor,created_at) VALUES(?,?,?,?)",
                   (year,json.dumps(data,ensure_ascii=False),actor,service.utc_now()))
    return year


def handle(app,environ,start,user,store,path):
    from .merchandise_web import render_category_planning, notice_redirect
    actor = str(user["id"])
    if path.endswith("/annual-preview"):
        if not 0<int(environ.get("CONTENT_LENGTH") or 0)<=4000000 or not environ.get("CONTENT_TYPE","").startswith("multipart/form-data"):
            raise ValueError("请选择 4MB 以内的 Excel 文件。")
        form = cgi.FieldStorage(fp=environ["wsgi.input"],environ=environ)
        if "workbook" not in form or not getattr(form["workbook"],"file",None):
            raise ValueError("请选择预算表。")
        kind = form.getfirst("kind")
        year = validate_scope(kind, form.getfirst("year"))
        records, estimates = read_budget(form["workbook"].file.read(), kind, year)
        token = secrets.token_urlsafe(24)
        with service.get_connection(store) as db:
            db.execute("BEGIN IMMEDIATE")
            data = current(db, store, year)
            data[kind] = records
            if kind == "actuals":
                data["estimates"] = estimates
            db.execute("DELETE FROM annual_previews WHERE expires < datetime('now')")
            db.execute("""INSERT INTO annual_previews VALUES(?,?,?,datetime('now','+30 minutes'),
                        (SELECT coalesce(max(id),0) FROM annual_versions WHERE year=?))""",
                       (token,actor,json.dumps(data,ensure_ascii=False),data["year"]))
        query = dict(view="annual",pending=data,token=token,kind=kind)
        return app.html_response(start,render_category_planning(app,user,query,store))
    form = app.parse_form(environ)
    if path.endswith("/annual-edit"):
        year = save_months(store,actor,form)
        return notice_redirect(app,start,"annual","修改已保存。",year=year)
    with service.get_connection(store) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM annual_previews WHERE token=? AND actor=? AND expires>=datetime('now')",
                         (form.get("token"),actor)).fetchone()
        if not row:
            raise ValueError("预览已过期，请重新上传。")
        year = json.loads(row["payload"])["year"]
        if row["base"] != db.execute("SELECT coalesce(max(id),0) FROM annual_versions WHERE year=?",(year,)).fetchone()[0]:
            raise ValueError("该年度已被更新，请重新上传核对。")
        db.execute("INSERT INTO annual_versions(year,payload,actor,created_at) VALUES(?,?,?,?)",
                   (year,row["payload"],actor,service.utc_now()))
        db.execute("DELETE FROM annual_previews WHERE token=?",(row["token"],))
    return notice_redirect(app,start,"annual",f"{year} 年预算已保存。",year=year)


def money(value):
    return "—" if value is None else f"{value.quantize(Decimal('0.01'),rounding=ROUND_HALF_UP):,.2f}"


def table(data, actual, actions, editing=False):
    records = data["actuals" if actual else "targets"]
    year = data["year"]-int(actual)
    title = "实际营业额（到账口径）" if actual else "净销售额目标"
    names = list(dict.fromkeys([*data["targets"],*data["actuals"]]))
    estimates = data["estimates"] if actual else []
    compare = "" if actual else "<th>同比</th>"
    headers = "".join(f"<th>{m}月{'（预估）' if m in estimates else ''}</th>{compare}" for m in range(1,13))
    rows = [[Decimal(v) if v is not None else None for v in records.get(name,[None]*12)] for name in names]
    def total(values):
        valid = [v for v in values if v is not None]
        return sum(valid) if valid else None
    totals = [total(month) for month in zip(*rows)]
    overall = total(totals)
    previous = [[Decimal(v) if v is not None else None for v in data["actuals"].get(name,[None]*12)] for name in names]
    indices = {name:i for i,name in enumerate(records)}
    def line(name,values,prior,detail=False):
        subtotal = total(values)
        share = f"{subtotal/overall:.2%}" if overall and subtotal is not None else "—"
        cells = ""
        for j,(v, base) in enumerate(zip(values,prior)):
            if editing and detail and name in indices:
                raw = "" if v is None else str(v)
                cells += f'<td><input form="amounts" name="m{indices[name]}_{j}" aria-label="{esc(name)} {j+1}月" inputmode="decimal" style="text-align:right;width:130px" value="{raw}"></td>'
            else:
                cells += f"<td>{money(v)}</td>"
            if not actual:
                change = f"{(v-base)/base:+.1%}" if base and v is not None else "—"
                cells += f'<td class="yoy">{change}</td>'
        return f"<tr><td>{esc(name)}</td><td><b>{money(subtotal)}</b></td><td>{share}</td>{cells}</tr>"
    details = "".join(line(name,row,p,True) for name,row,p in zip(names,rows,previous))
    note = " · ".join(f"{m}月为预估" for m in estimates)
    subtitle = "　".join(filter(None,[note,"— 表示未提供，合计仅含已填金额" if any(None in r for r in rows) else ""]))
    if overall is None:
        subtitle = "尚未提供上一年实收明细。" if actual else "请上传年度预算 Excel。"
    if not actual:
        subtitle = "同比按上年同月营业额计算，基数为零或缺失时显示 —。" + " ".join(f"{m}月基数为预估。" for m in data["estimates"])
    anchor = "budget-actuals" if actual else "budget-targets"
    return f"""<section id="{anchor}" class="panel budget"><div class="panel-head"><div>
      <h2>{year} 年{title}　{money(overall)} 元</h2><small>{esc(subtitle)}</small></div>{actions}</div>
      <div class="table-wrap"><table><thead><tr><th>销售平台</th><th>全年合计</th><th>平台占比</th>{headers}</tr></thead>
      <tbody>{details}</tbody><tfoot>{line("全部店铺",totals,[total(m) for m in zip(*previous)])}</tfoot></table></div></section>"""


def annual_view(app,user,query,store):
    if user.get("role") != "admin":
        raise PermissionError("仅企划管理员可查看年度店铺目标。")
    from datetime import date
    pending = query.get("pending")
    with service.get_connection(store) as db:
        years = [r[0] for r in db.execute("""SELECT year FROM annual_versions UNION
            SELECT target_year FROM merchandise_annual_targets WHERE metric_name='净销售额' AND unit='元' ORDER BY 1 DESC""")]
        year = validate_scope("targets", query.get("year") or (years[0] if years else date.today().year+1))
        db.execute("BEGIN")
        version = db.execute("SELECT coalesce(max(id),0) FROM annual_versions WHERE year=?", (year,)).fetchone()[0]
        data = pending if isinstance(pending,dict) else current(db,store,year)
    year = data["year"]
    editing = query.get("edit") if user["role"]=="admin" and not pending else None
    if editing not in ("targets","actuals") or not data[editing]:
        editing = None
    def controls(kind):
        if editing:
            if editing != kind:
                return ""
            return f"""<form id="amounts" class="inline-form" method=post action="/category-planning/annual-edit">
              <input type=hidden name=kind value="{kind}"><input type=hidden name=year value="{year}">
              <input type=hidden name=version value="{version}"><span>保存后重新计算</span>
              <a class=button href="/category-planning?view=annual&year={year}">取消</a>
              <button class=primary>保存修改</button></form>"""
        if isinstance(pending,dict):
            if query["kind"] != kind:
                return ""
            label = "上年实际营业额" if kind == "actuals" else "年度目标"
            return f"""<form class="inline-form" method=post action="/category-planning/annual-save#budget-{kind}">
              <input type=hidden name=token value="{esc(query['token'])}"><strong>预览 · 仅替换{label}，原版留存</strong>
              <a class=button href="/category-planning?view=annual&year={year}#budget-{kind}">取消</a><button class=primary>确认导入</button></form>"""
        actions = '<div class="merchandise-actions">'
        if kind == "targets":
            choices = sorted(set(years + [year, date.today().year, date.today().year+1, min(2099,year+1)]),reverse=True)
            options = "".join(f"<option {'selected' if y==year else ''}>{y}</option>" for y in choices)
            actions += f"""<form method=get action="/category-planning"><input type=hidden name=view value=annual>
              <select name=year aria-label="目标年度" onchange="this.form.submit()">{options}</select></form>"""
        actions += f'<a class="button" href="/category-planning/annual-template.xlsx?kind={kind}&year={year}">下载模板</a>'
        if data[kind]:
            actions += f'<a class="button" href="/category-planning/annual-export.xlsx?kind={kind}&year={year}">导出Excel</a>'
        else:
            actions += '<button class="button" type="button" disabled title="请先导入并确认保存本表数据">导出Excel</button>'
        if user["role"]=="admin":
            actions += f"""<form class="inline-form" method=post enctype="multipart/form-data" action="/category-planning/annual-preview#budget-{kind}">
              <input type=hidden name=kind value="{kind}"><input type=hidden name=year value="{year}">
              <label class="button budget-file"><input type=file name=workbook accept=".xlsx" required
              onchange="this.nextElementSibling.textContent=this.files[0]?.name||'选择文件'"><span>选择文件</span></label>
              <button class=primary>导入Excel</button></form>"""
            if data[kind]:
                actions += f'<a class="button" href="/category-planning?view=annual&year={year}&edit={kind}">修改</a>'
            else:
                actions += '<button class="button" type="button" disabled title="请先导入并确认保存本表数据">修改</button>'
        return actions + "</div>"
    return """<style>.budget{scroll-margin-top:80px}.budget+.budget{margin-top:20px}.budget small{color:var(--muted)}
    .budget tbody .yoy{background:#f1f7f4;color:#315447}
    .budget button.button:disabled{background:#eff1f0;color:#727b76;border-color:#dce1de;cursor:not-allowed;opacity:1}
    .budget table{min-width:max-content;font-variant-numeric:tabular-nums}
    .budget :is(th,td){text-align:right;white-space:nowrap;padding:10px 12px}
    .budget tr>:first-child{position:sticky;left:0;text-align:left;background:white;z-index:1}
    .budget thead tr th{background:#315447;color:white}
    .budget tfoot tr td{background:#e6efe9;font-weight:700}
    .budget .budget-file{position:relative;overflow:hidden;cursor:pointer}
    .budget-file span{max-width:180px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    .budget-file input{opacity:0;position:absolute;inset:0;cursor:pointer;width:100%}
    </style>""" + table(data,False,controls("targets"),editing=="targets") + table(data,True,controls("actuals"),editing=="actuals")
