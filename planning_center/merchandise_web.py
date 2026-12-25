"""On-demand web routes for the isolated merchandise-planning workspace."""
from __future__ import annotations

import html
import json
from datetime import date
from . import annual_budget
from pathlib import Path
from urllib.parse import quote, urlencode

from planning_center import merchandise_excel as excel
from planning_center import merchandise as service

INPUTS = (0,3,4,5,6,8,9,*range(10,17),*range(18,25))

MERCHANDISE_CSS = """<style>
.merchandise-tabs{display:flex;gap:2px;margin:0 0 18px;border-bottom:1px solid var(--line);overflow-x:auto}.merchandise-tabs a{padding:11px 17px;border-bottom:3px solid transparent;color:var(--muted);white-space:nowrap}.merchandise-tabs a.active{border-color:var(--deep);color:var(--deep);font-weight:700}.merchandise-data-note{margin:12px 2px;color:var(--muted);font-size:12px}.merchandise-actions{display:flex;align-items:center;justify-content:flex-end;gap:9px;flex-wrap:wrap}.merchandise-actions form{margin:0}.merchandise-metrics{grid-template-columns:repeat(4,minmax(0,1fr));margin:16px 0}.merchandise-metrics>div{display:flex;flex-direction:column;gap:5px;padding:14px 16px;border:1px solid var(--line);background:#fff}.merchandise-metrics span{color:var(--muted);font-size:12px}.merchandise-metrics strong{font-size:21px;color:var(--deep);font-variant-numeric:tabular-nums}.merchandise-form{display:grid;grid-template-columns:repeat(4,minmax(140px,1fr));gap:12px 14px}.merchandise-form>label,.inline-form label,.inline-filter label{display:flex;flex-direction:column;gap:5px;color:var(--muted);font-size:12px}.merchandise-form input,.merchandise-form select,.inline-form input,.inline-filter input,.inline-filter select{padding:9px 10px;border:1px solid var(--line);border-radius:8px;min-width:0}.merchandise-month-grid{grid-column:1/-1;display:grid;grid-template-columns:repeat(6,minmax(90px,1fr));gap:8px}.merchandise-month-grid label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}.merchandise-category-form{grid-template-columns:repeat(4,minmax(160px,1fr))}.merchandise-monthly{grid-column:1/-1;border:1px solid var(--line);padding:12px}.merchandise-monthly summary{cursor:pointer;color:var(--deep);font-weight:700}.month-schedule{display:grid;grid-template-columns:repeat(6,minmax(150px,1fr));gap:8px;margin-top:12px}.month-pair{display:grid;grid-template-columns:38px 1fr 1fr;gap:5px;align-items:end;padding:8px;border:1px solid var(--line);background:#f8faf8}.month-pair strong{align-self:center;color:var(--deep)}.month-pair label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:11px}.month-pair input{min-width:0}.merchandise-table{min-width:1050px}.merchandise-table th,.merchandise-table td{vertical-align:middle}.merchandise-table tfoot th{background:#f3f6f3}.inline-filter{display:flex;align-items:flex-end;gap:8px;margin:0}.inline-form{display:flex;align-items:flex-end;gap:10px;margin:12px 0}.inline-form label{min-width:190px}.merchandise-table td form{display:inline;margin:0}
@media(max-width:1000px){.merchandise-form,.merchandise-category-form{grid-template-columns:repeat(2,minmax(0,1fr))}.month-schedule{grid-template-columns:repeat(3,minmax(140px,1fr))}.merchandise-month-grid{grid-template-columns:repeat(4,minmax(80px,1fr))}}
@media(max-width:620px){.merchandise-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.merchandise-form,.merchandise-category-form{grid-template-columns:1fr}.merchandise-month-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.month-schedule{grid-template-columns:1fr 1fr}.inline-form,.inline-filter{align-items:stretch;flex-direction:column}.merchandise-actions{align-items:stretch;flex-direction:column}}
</style>"""


def merchandise_db_path(app):
    source = Path(app.db_path).resolve()
    store = source.with_name("merchandise-planning.db")
    if store.is_symlink() or (store.exists() and store.samefile(source)):
        raise ValueError("企划文件必须与审核数据库独立。")
    return str(store)


def require_manager(user):
    if user.get("role") != "admin":
        raise PermissionError("商品企划由企划管理员维护，其他账号可以查看和导出。")


def notice_redirect(app, start_response, view, message, **params):
    query = {"view": view, **params, "notice": message}
    return app.redirect(start_response, "/category-planning?" + urlencode(query))


def handle_merchandise_request(app, environ, start_response, user, query, path, method):
    if (method != "GET" or path.startswith("/category-planning/annual-")
            or query.get("view") == "annual" or query.get("edit")
            or query.get("template") or query.get("revision")):
        require_manager(user)
    store = merchandise_db_path(app)
    service.ensure_schema(store)
    if method == "GET" and path == "/category-planning":
        return app.html_response(start_response, render_category_planning(app, user, query, store))
    if method == "GET" and path == "/category-planning/export.xlsx":
        return export_season_plan(app, start_response, user, query, store)
    if method == "GET" and path == "/category-planning/tracking.xlsx":
        season = query.get("season", "")
        result = service.category_progress(store, season, app.db_path)
        if not result or not result["progress"]:
            raise ValueError("请选择已有品类计划的季节。")
        return _download(start_response, excel.build_tracking(result), season + "执行追踪.xlsx")
    if method == "GET" and path in ("/category-planning/annual-template.xlsx", "/category-planning/annual-export.xlsx"):
        kind = query.get("kind")
        year = annual_budget.validate_scope(kind, query.get("year"))
        exporting = path.endswith("/annual-export.xlsx")
        content = annual_budget.export_saved(store, kind, year) if exporting else annual_budget.template(kind, year)
        filename = f"{year-1}年实际营业额.xlsx" if kind == "actuals" else f"{year}年净销售额目标.xlsx"
        if exporting:
            filename = filename.replace(".xlsx", "-已保存.xlsx")
        start_response("200 OK", [
            ("Cache-Control","private, no-store"),
            ("Content-Type","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            ("Content-Disposition",f"attachment; filename={kind}.xlsx; filename*=UTF-8''" + quote(filename)),
            ("Content-Length",str(len(content)))])
        return [content]
    if method != "POST":
        return app.html_response(start_response, app.render_message("页面不存在", "没有找到你要访问的商品企划页面。"), status="404 Not Found")
    if path == "/category-planning/preview":
        import cgi
        require_manager(user)
        if not 0 < int(environ.get("CONTENT_LENGTH") or 0) <= 4_000_000 or not environ.get("CONTENT_TYPE","").startswith("multipart/form-data"):
            raise ValueError("请选择不超过 4 MB 的 .xlsx 文件。")
        data = cgi.FieldStorage(fp=environ["wsgi.input"], environ=environ)
        season = data.getfirst("season_year")
        plan = service.get_season_plan(store, season)
        if not plan or str(plan["revision"]) != data.getfirst("revision"):
            raise ValueError("请刷新企划页面后重试。")
        if "workbook" not in data or not getattr(data["workbook"],"file",None):
            raise ValueError("请选择 Excel 文件。")
        rows = excel.read_excel(data["workbook"].file.read(), season,plan.get("layout"))
        return app.html_response(start_response, render_category_planning(
            app,user,{"season":season,"preview":rows,"base":plan["revision"]},store))
    if path in ("/category-planning/annual-preview","/category-planning/annual-save","/category-planning/annual-edit"):
        require_manager(user)
        return annual_budget.handle(app,environ,start_response,user,store,path)
    form = app.parse_form(environ)
    if path == "/category-planning/season":
        require_manager(user)
        plan = service.create_season_plan(store, form.get("year","")+form.get("half",""), user.get("display_name"))
        return notice_redirect(app, start_response, "season", "季节企划已建立。", season=plan["season_year"])
    if path == "/category-planning/layout":
        require_manager(user)
        plan = service.get_season_plan(store,form["season_year"])
        layout = excel.validate_layout(json.loads(form["layout"]),plan.get("layout"))
        service.save_revision(store,form["season_year"],form["revision"],user["display_name"],layout=layout)
        return notice_redirect(app,start_response,"season","字段设置已保存，请使用新版模板。",season=form["season_year"])
    if path == "/category-planning/save":
        require_manager(user)
        count = int(form.get("count","0"))
        if not 1 <= count <= 500:
            raise ValueError("品类行数量不正确。")
        rows = [[form[f"r{n}_{j}"] if j in INPUTS else None for j in range(34)] for n in range(count)]
        layout = service.get_season_plan(store,form["season_year"]).get("layout")
        extra = [f["id"] for f in excel.fields(layout) if f["id"]>=34]
        if extra:
            for n,row in enumerate(rows):
                row.append({str(j):excel.custom_value(form[f"r{n}_{j}"]) for j in extra})
        items = excel.parse_rows(rows,form["season_year"],layout=layout)
        service.save_revision(store,form["season_year"],form.get("revision"),user["display_name"],items)
        message = "已保存企划，执行追踪已更新。"
        return notice_redirect(app, start_response, "season", message, season=form.get("season_year", ""))
    return app.html_response(start_response, app.render_message("页面不存在", "没有找到你要访问的商品企划操作。"), status="404 Not Found")


def _esc(value):
    return html.escape(str(value if value is not None else ""))


def _selected(options, value):
    return "".join(f"<option value='{_esc(item)}' {'selected' if str(item) == str(value) else ''}>{_esc(item)}</option>" for item in options)


def layout_dialog(layout, hidden):
    config = _esc(json.dumps(excel.fields(layout), ensure_ascii=False))
    return f"""<button type=button onclick="document.getElementById('columns').showModal()">字段设置</button>
    <dialog id="columns" style="border:1px solid #c8d6cd;border-radius:10px;width:520px;color:var(--deep)">
    <form method=post action="/category-planning/layout">{hidden}
    <h2>字段设置</h2><p>仅用于当前季节。可拖动排序或点击箭头。月份按渠道固定排列。</p>
    <input type=hidden name=layout value='{config}'>
    <div id="field-list" style="max-height:50vh;overflow:auto"></div>
    <div class="inline-form"><button type=button id="add-field">＋ 添加文本列</button>
    <button type=button onclick="this.closest('dialog').close()">取消</button>
    <button class=primary>保存设置</button></div></form></dialog>""" + """
    <script>
    (() => {
      const form=document.querySelector('#columns form'), input=form.elements.layout,
            fields=JSON.parse(input.value), list=document.querySelector('#field-list');
      let dragging=null;
      function move(i,j){
        if(i<1||j<1||j>=fields.length)return;
        fields.splice(j,0,fields.splice(i,1)[0]);render();
      }
      function render(){
        list.replaceChildren();
        fields.forEach((f,i)=>{
          const line=document.createElement('div');
          line.style='display:flex;gap:6px;align-items:center;margin:6px 0';
          line.draggable=i>0;
          line.ondragstart=event=>{dragging=i;event.dataTransfer.setData('text/plain',String(i))};
          line.ondragover=event=>event.preventDefault();
          line.ondragend=()=>dragging=null;
          line.ondrop=event=>{event.preventDefault();if(dragging!==null)move(dragging,i)};
          const name=document.createElement('input');
          name.value=f.name;name.required=true;name.maxLength=30;name.style='width:164px;padding:7px';
          name.oninput=()=>f.name=name.value;
          line.append(name);
          function btn(label,action){
            const b=document.createElement('button');b.type='button';b.textContent=label;
            b.onclick=action;b.className='compact-button';line.append(b);return b;
          }
          btn('↑',()=>move(i,i-1)).disabled=i<=1;
          btn('↓',()=>move(i,i+1)).disabled=!i||i===fields.length-1;
          if(![0,3,4,5].includes(f.id))btn(f.hidden?'显示':'隐藏',()=>{f.hidden=!f.hidden;render()});
          if(f.id>=34)btn('移除',()=>{if(confirm('移除该列后仅历史版本保留原数据，是否继续？')){fields.splice(i,1);render()}});
          list.append(line);
        });
      }
      document.querySelector('#add-field').onclick=()=>{
        if(fields.length>=30)return alert('最多添加20列');
        fields.push({id:34+Math.floor(Math.random()*99999000),name:''});render();
        list.lastChild.firstChild.focus();
      };
      form.onsubmit=()=>input.value=JSON.stringify(fields);
      render();
    })();
    </script>"""


def _season_view(app, user, query, store):
    plans = service.list_season_plans(store)
    season = query.get("season") or (plans[0]["season_year"] if plans else "")
    manager = user["role"] == "admin"
    if plans:
        year = int(plans[0]["season_year"][:4])
        half = "秋冬" if plans[0]["season_year"].endswith("春夏") else "春夏"
        year += int(half == "春夏")
    else:
        year = date.today().year + int(date.today().month >= 7)
        half = "春夏"
    create = f"""<dialog id="new-season" style="border:1px solid #c8d6cd;border-radius:10px"><h2>新建季节企划</h2>
      <form class="inline-form" method="post" action="/category-planning/season">
      <label>年份<select name=year>{_selected(range(2000,2100),year)}</select></label>
      <label>季节<select name=half>{_selected(["春夏","秋冬"],half)}</select></label>
      <button type=button onclick="this.closest('dialog').close()">取消</button>
      <button class="primary">建立企划</button></form></dialog>""" if manager else ""
    plan = service.get_season_plan(store,season)
    if not plan:
        if not manager:
            return "<section class='panel'><h2>品类企划和上新计划</h2><p>暂无可查看的季节企划。</p></section>"
        link = "/category-planning/export.xlsx?season="+quote(season)
        actions = f"""<div class="season-actions"><div class="season-action-row">
          <form method=get action="/category-planning" class="season-picker"><select name=season aria-label="年份季节">
            <option value="{_esc(season)}" selected>{_esc(season)}</option><option value="__new__">＋新建季节</option></select></form>
          {create}<a class=button href="{link}&amp;template=1">下载模板</a>"""
        if manager:
            actions += f"""<form class="season-import" method=post enctype="multipart/form-data" action="/category-planning/preview">
              <input type=hidden name=season_year value="{_esc(season)}"><input type=hidden name=revision value="0">
              <label class="season-file"><input id="season-workbook" aria-label="选择文件" type=file name=workbook accept=".xlsx" required><span>选择文件</span></label>
              <span class="season-file-name" id="season-file-name"></span><button class=primary>导入</button></form>"""
        actions += "</div></div>"
        content = f"""<style>.season-actions{{display:grid;gap:8px;justify-items:end}}.season-action-row{{display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap}}.season-picker,.season-import{{margin:0}}.season-import{{display:flex;align-items:center;gap:6px}}.season-file{{position:relative;display:inline-flex;align-items:center;justify-content:center;min-width:94px;height:42px;padding:0 12px;border:1px solid var(--line);background:white;border-radius:4px;cursor:pointer;overflow:hidden}}.season-file input{{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer}}.season-file-name{{max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}@media(max-width:760px){{.season-actions{{justify-items:stretch}}.season-action-row{{justify-content:flex-start}}}}</style>
        <section class=panel><div class=panel-head><div><h2>品类企划和上新计划</h2>
        <p>当前尚无季节企划，请从右侧“＋新建季节”创建，或下载模板。</p></div>
        <div class=merchandise-actions>{actions}</div></div></section>
        <script>
        (()=>{{const picker=document.querySelector('.season-picker select');if(picker)picker.onchange=e=>{{if(e.target.value==='__new__'){{e.preventDefault();e.target.value='{_esc(season)}';document.getElementById('new-season').showModal()}}else e.target.form.submit()}};const file=document.getElementById('season-workbook'),label=document.getElementById('season-file-name');if(file)file.onchange=()=>label.textContent=file.files.length?file.files[0].name:'选择文件'}})()
        </script>"""
        return content
    link = "/category-planning/export.xlsx?season="+quote(season)
    preview = query.get("preview") if isinstance(query.get("preview"),list) else None
    if preview and query["base"] != plan["revision"]:
        raise ValueError("企划已更新，请重新导入。")
    editing = manager and (preview or query.get("edit")=="1")
    items = preview or plan["items"]
    hidden = f"<input type=hidden name=season_year value='{_esc(season)}'><input type=hidden name=revision value='{plan['revision']}'>"
    create_option = "<option value='__new__'>＋新建季节</option>" if manager and not editing else ""
    actions = f"""<div class="season-actions">
      <div class="season-action-row">
        <form method=get action="/category-planning" class="season-picker"><select name=season aria-label="年份季节">{_selected([p['season_year'] for p in plans],season)}{create_option}</select></form>"""
    if manager:
        actions += f'<a class=button href="{link}&amp;template=1">下载模板</a>'
    actions += create if manager and not editing else ""
    layout = plan.get("layout")
    if manager and not editing:
        actions += f"""<form class="season-import" method=post enctype="multipart/form-data" action="/category-planning/preview">{hidden}
          <label class="season-file"><input id="season-workbook" aria-label="选择文件" type=file name=workbook accept=".xlsx" required><span>选择文件</span></label><span class="season-file-name" id="season-file-name"></span>
          <button class=primary>导入</button></form>"""
    actions += "</div><div class='season-action-row season-action-row-right'>"
    if plan["items"]:
        actions += f'<a class="button" href="{link}">导出Excel</a>'
    if manager and not editing:
        actions += layout_dialog(layout,hidden)
        if items:
            actions += f'<a class=button href="/category-planning?season={quote(season)}&amp;edit=1">修改</a>'
    actions += "</div></div>"
    history = "".join(f"""<a href="{link}&amp;revision={r['id']}">下载 #{r['id']}　{_esc(r['created_at'])}　{_esc(r['actor'])}</a><br>""" for r in plan["history"])
    if not manager:
        history = ""
    if history:
        history = f"<details><summary>历史版本（{len(plan['history'])}）</summary>{history}</details>"
    groups = "".join(f'<th colspan=8>{name}</th>' for name in excel.GROUPS)
    fields = excel.fields(layout)
    order = excel.columns(layout)
    invisible = {f["id"] for f in fields if f.get("hidden")}
    labels = dict(enumerate(excel.headers(season)))
    labels.update({f["id"]:f["name"] for f in fields})
    visible = [j for j in order if j not in invisible]
    headings = "".join(f"<th>{_esc(labels[j])}</th>" for j in visible)
    span = len(visible)-24
    title = f"<th colspan={span}>{season} 马天奴红标商品企划</th>"
    if visible[span-2:span]==[8,9]:
        title = f"<th colspan={span-2}>{season} 马天奴红标商品企划</th><th colspan=2>畅销供货价</th>"
    total = sum(i["planned_colors_tmall"]+i["planned_colors_vip"] for i in items)
    totals = [0]*34
    body = []
    for n,item in enumerate(items):
        values = excel.inputs(item,season)+[None]*8
        values[1]=values[7]=sum(values[4:6])
        values[2]=f"{values[1]/total:.1%}" if total else "—"
        for j in range(7):
            values[26+j]=(values[10+j] or 0)+(values[18+j] or 0)
        for j in (10,18,26):
            values[j+7]=sum(x or 0 for x in values[j:j+7])
        cells=[]
        for j in order:
            value = values[j] if j<34 else item.get("custom",{}).get(str(j),"")
            if isinstance(value,int):
                totals[j]+=value
            content=_esc(value)
            if editing and (j in INPUTS or j>=34):
                content=f'<input name="r{n}_{j}" value="{content}" aria-label="{n+3}行 {_esc(labels[j])}" style="width:{110 if j>=34 or j in (0,3,8,9) else 42 if j>=10 else 65}px;padding:5px">'
            cells.append(f"<td {'hidden' if j in invisible else ''}>{content}</td>")
        body.append("<tr>"+"".join(cells)+"</tr>")
    totals[0:4]=["合计",total,"100%" if total else "—",""]
    totals[8:10]=["",""]
    if not totals[6]:
        totals[6]="—"
    footer="".join(f"<th>{totals[j] if j<34 else ''}</th>" for j in visible)
    share=["月度占比"]+[""]*33
    for j in (10,18,26):
        if totals[j+7]:
            for k in range(j,j+7):
                share[k]=f"{totals[k]/totals[j+7]:.1%}"
    shares="".join(f"<td>{share[j] if j<34 else ''}</td>" for j in visible)
    table=f"""<div class="table-wrap season-scroll"><table class="season-grid">
      <thead><tr>{title}{groups}</tr>
      <tr>{headings}</tr></thead><tbody>{''.join(body)}</tbody>
      <tfoot><tr>{footer}</tr><tr>{shares}</tr></tfoot></table></div>"""
    if editing:
        message = f"导入预览：{len(items)} 个品类，将替换当前企划的 {len(plan['items'])} 个品类，原版保留。" if preview else "编辑企划"
        table=f"""<form method=post action="/category-planning/save">{hidden}<input type=hidden name=count value="{len(items)}">
          <div class=inline-form><strong>{message}</strong>修改后保存时重新校验并计算。
          <button class=primary>{'确认导入' if preview else '保存修改'}</button><a class=button href="/category-planning?season={quote(season)}">取消</a></div>{table}</form>"""
    return f"""<style>
      .season-scroll{{overflow:auto;max-height:65vh}}.season-grid{{width:max-content;min-width:100%;font-variant-numeric:tabular-nums}}
      .season-grid :is(th,td){{text-align:center;padding:9px 12px;white-space:nowrap;border-right:1px solid #e2e8e4}}
      .season-grid tr>:nth-last-child(-n+24):not(:nth-last-child(8n+1)):not([colspan]){{padding-inline:4px;width:46px;min-width:46px}}
      .season-grid tfoot tr:last-child td:nth-last-child(-n+24){{font-size:12px}}
      .season-grid thead{{position:sticky;top:0;z-index:3}}.season-grid thead tr:first-child th{{background:#deebe3;color:#244838}}
      .season-grid thead tr:nth-child(2) th{{background:#315447;color:white}}
      .season-grid tr>:first-child{{position:sticky;left:0;background:#f5f8f5;font-weight:bold;z-index:1}}
      .season-grid tfoot th{{background:#e8f0ea}}.season-grid tr>:is(:nth-last-child(17),:nth-last-child(9),:last-child){{background:#edf4ef;font-weight:bold}}
      .season-actions{{display:grid;gap:8px;justify-items:end}}.season-action-row{{display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap}}.season-picker,.season-import{{margin:0}}.season-picker select option[value="__new__"]{{font-weight:700;color:#315447}}.season-import{{display:flex;align-items:center;gap:6px}}.season-file{{position:relative;display:inline-flex;align-items:center;justify-content:center;min-width:94px;height:42px;padding:0 12px;border:1px solid var(--line);background:white;border-radius:4px;cursor:pointer;overflow:hidden}}.season-file span{{white-space:nowrap}}.season-file input{{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer}}.season-file-name{{display:inline-block;max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--muted);font-size:12px}}@media(max-width:760px){{.season-actions{{justify-items:stretch}}.season-action-row,.season-action-row-right{{justify-content:flex-start}}.season-file-name{{max-width:90px}}}}
      </style><section class=panel><div class=panel-head><div><h2>品类企划和上新计划</h2>
      <p class=hint>{len(items)} 个品类　天猫 {totals[4]}　唯品 {totals[5]}　共 {total} 款色</p></div>
      <div class=merchandise-actions>{actions}</div></div>{table}
      <div class=inline-form>{history}</div></section>
      <script>
      (() => {{
        const picker=document.querySelector('.season-picker select');
        if(picker) picker.addEventListener('change', event => {{
          if(event.target.value==='__new__') {{
            event.preventDefault();event.target.value='{_esc(season)}';
            document.getElementById('new-season').showModal();
          }} else event.target.form.submit();
        }});
        const file=document.getElementById('season-workbook'), label=document.getElementById('season-file-name');
        if(file) file.addEventListener('change',()=>{{label.textContent=file.files.length?file.files[0].name:'未选择文件';}});
      }})();
      </script>"""


def _tracking_view(app, user, query, store):
    plans = service.list_season_plans(store)
    season = query.get("season") or (plans[0]["season_year"] if plans else "")
    options = "".join(f"<option value='{_esc(item['season_year'])}' {'selected' if item['season_year'] == season else ''}>{_esc(item['season_year'])}</option>" for item in plans)
    picker = f"""<form method="get" action="/category-planning" class="tracking-season">
      <input type="hidden" name="view" value="tracking">
      <label>年份季节<select name="season" onchange="this.form.submit()">{options}</select></label>
      <noscript><button type="submit">查看</button></noscript></form>""" if plans else ""
    result = service.category_progress(store, season, app.db_path) if season else None
    rows = []
    footer = ""
    if result and result["progress"]:
        picker = f"""<div class="tracking-actions">{picker}<a class="button" href="/category-planning/tracking.xlsx?season={quote(season)}">导出Excel</a></div>"""
        completed = planned = actual_styles = actual_colors = 0
        channel_totals = [0, 0]
        cost_totals = [0] * len(service.COST_LIMITS + (float("inf"),))
        launch_totals = [0] * len(service.LAUNCH_LIMITS + (float("inf"),))
        for item in result["progress"]:
            target = item["planned_colors_tmall"] + item["planned_colors_vip"]
            actual = item["actual_colors"]
            planned += target
            completed += actual
            actual_styles += item["actual_styles"]
            actual_colors += actual
            channel_totals = [total + value for total, value in zip(channel_totals, item["channel_distribution"])]
            cost_totals = [total + value for total, value in zip(cost_totals, item["cost_distribution"])]
            launch_totals = [total + value for total, value in zip(launch_totals, item["launch_distribution"])]
            progress = f"{actual:,} / {target:,}"
            rate = f"{actual/target:.1%}" if target else "—"
            styles = f"{item['actual_styles']:,}"
            if item["planned_styles"]:
                styles += f"<br><small>款数完成率 {item['completion_rate']:.1%}</small>"
            cost_cells = "".join(f"<td>{count:,}</td>" for count in item["cost_distribution"])
            channel_cells = "".join(f"<td>{count:,}</td>" for count in item["channel_distribution"])
            launch_total = sum(item["launch_distribution"])
            launch_cells = "".join(
                f"<td>{count:,}<small class='band-share'> / {count / launch_total:.0%}</small></td>"
                if launch_total else f"<td>{count:,}<small class='band-share'> / 0%</small></td>"
                for count in item["launch_distribution"]
            )
            rows.append(f"<tr><td>{_esc(item['primary_category'])}</td><td><strong>{_esc(item['category_name'])}</strong></td><td>{progress}</td><td>{rate}</td><td>{styles}</td><td>{item['actual_colors']:,}</td>{channel_cells}{cost_cells}{launch_cells}</tr>")
        total_rate = f"{completed/planned:.1%}" if planned else "—"
        launch_total = sum(launch_totals)
        channel_footer = "".join(f"<th>{count:,}</th>" for count in channel_totals)
        cost_footer = "".join(f"<th>{count:,}</th>" for count in cost_totals)
        launch_footer = "".join(
            f"<th>{count:,}<small class='band-share'> / {count / launch_total:.0%}</small></th>"
            if launch_total else f"<th>{count:,}<small class='band-share'> / 0%</small></th>"
            for count in launch_totals
        )
        footer = f"""<tfoot><tr><th scope="row" colspan="2">总进度</th>
          <th>{completed:,} / {planned:,}</th><th>{total_rate}</th><th>{actual_styles:,}</th><th>{actual_colors:,}</th>
          {channel_footer}{cost_footer}{launch_footer}</tr></tfoot>"""
    labels = "".join(f"<th scope='col'>{label}</th>" for limits in (service.COST_LIMITS,service.LAUNCH_LIMITS)
                     for label in service.band_labels(limits))
    channel_labels = "<th scope='col'>天猫</th><th scope='col'>唯品</th>"
    fixed = "".join(f"<th rowspan='2' scope='col'>{name}</th>" for name in
                    ("一级品类","二级品类","完成进度(款色数)","完成率","实际款数","实际款色数"))
    body = "".join(rows) or "<tr><td colspan='23' class='empty'>保存品类企划和上新计划后，即可查看执行进度。</td></tr>"

    return f"""<section class='panel'><div class='panel-head'><div><div class='eyebrow'>PLAN EXECUTION</div><h2>品类企划执行追踪</h2><p class='hint'>完成率按实际款色数 ÷ 计划款色数计算。按上新审核的年份季节和一级品类统计。进度、实际数量、渠道和价格带均计入待复核、复核通过待回传、已回传的款色。天猫统计天猫、天猫官、天猫奥及同款；唯品统计唯品及同款。上新价格带比例为各价格带款色数占本品类上新价格带款色总数。</p></div>{picker}</div>
      <style>
      .progress-grid :is(th,td){{white-space:nowrap;text-align:center;padding:11px 8px;font-variant-numeric:tabular-nums}}
      .progress-grid .band-share{{font-size:12px;color:var(--muted);font-weight:400}}
      .progress-grid tfoot tr th{{background:#dcece3;color:#174b38;font-weight:700;border-top:2px solid #97b6a5}}
      .progress-grid thead th{{background:#edf4ef;color:#254638}}
      .progress-grid thead tr:first-child th:nth-child(7),
      .progress-grid thead tr:nth-child(2) th:nth-child(-n+2){{background:var(--linen);color:var(--deep)}}
      .progress-grid thead tr:first-child th:nth-child(8),
      .progress-grid thead tr:nth-child(2) th:nth-child(n+3):nth-child(-n+7){{background:var(--sand);color:#553927}}
      .progress-grid thead tr:first-child th:nth-child(9),
      .progress-grid thead tr:nth-child(2) th:nth-child(n+8){{background:#dcc1a6;color:#462e20}}
      .progress-grid tbody td:nth-child(7),.progress-grid tbody td:nth-child(9),.progress-grid tbody td:nth-child(14){{border-left:1px solid var(--line)}}
      .progress-grid tr:first-child th:first-child,.progress-grid tbody td:first-child{{position:sticky;left:0;z-index:1;background:#f4f7f5}}
      </style>
      <div class='table-wrap'><table class='merchandise-table progress-grid'><thead><tr>{fixed}
      <th colspan='2' scope='colgroup'>渠道划分（款色数）</th><th colspan='5' scope='colgroup'>成本价格带（款色数）</th><th colspan='5' scope='colgroup'>上新价格带（款色数）</th>
      </tr><tr>{channel_labels}{labels}</tr></thead><tbody>{body}</tbody>{footer}</table></div></section>"""


WORKSPACE_THEME = """<style>
.merch-workspace{
  --deep:#684936;--accent:#99582f;--line:#e6dbcd;--muted:#75695f;
  --linen:#f4eee5;--paper:#fcf9f5;--sand:#eadac8;--caramel:#865d40;
}
.merch-workspace .category-heading{background:var(--linen);border:1px solid var(--line);
  padding:22px 26px;border-radius:12px;margin-bottom:14px}
.merch-workspace .merchandise-tabs a.active{background:#f7f1e9;border-radius:6px 6px 0 0}
.merch-workspace .panel{border-radius:12px}
.merch-workspace .panel-head{flex-wrap:wrap}
.merch-workspace h2,.merch-workspace summary{color:var(--deep)}
.merch-workspace :is(input,select,button,.button,.season-file):not(.primary):not(:disabled){border-color:#d9cbbb}
.merch-workspace :focus-visible{outline:2px solid var(--caramel);outline-offset:2px}
.merch-workspace .primary:hover{background:#523624;color:white}
.merch-workspace .merchandise-actions{margin-left:auto;max-width:100%}
.merch-workspace .season-picker select{
  box-sizing:border-box;width:auto;min-width:0;height:42px;padding:0 8px;border-radius:4px;font-size:14px}
.merch-workspace .tracking-actions,.merch-workspace .tracking-season{
  display:flex;align-items:flex-end;justify-content:flex-end;gap:10px;margin:0 0 0 auto;max-width:100%;flex-wrap:wrap}
.merch-workspace .tracking-season label{display:grid;gap:5px;font-size:12px;color:var(--muted)}
.merch-workspace .tracking-season select,.merch-workspace .tracking-actions .button,
.merch-workspace .tracking-season button{
  box-sizing:border-box;height:40px;min-height:40px;min-width:116px;border:1px solid #d9cbbb;
  border-radius:6px;padding:0 12px;margin:0;background:white;color:var(--ink);font-size:14px}
.merch-workspace .tracking-actions .button{display:inline-flex;align-items:center;justify-content:center}
.merch-workspace .tracking-actions .button:hover{background:var(--linen)}
.merch-workspace .table-wrap{border-radius:6px;border:1px solid var(--line)}
.merch-workspace table :is(th,td){border-color:var(--line)}
.merch-workspace tbody tr:hover td{background:#fbf5eb}
.merch-workspace #budget-targets thead th{background:var(--deep);color:white}
.merch-workspace #budget-actuals thead th{background:var(--sand);color:#523723}
.merch-workspace .budget tbody .yoy{background:var(--paper);color:var(--deep)}
.merch-workspace .budget tfoot tr td,.merch-workspace .season-grid tfoot tr>*{
  background:var(--linen);color:var(--deep)}
.merch-workspace .season-grid tbody tr>:first-child{background:var(--paper)}
.merch-workspace .season-grid tbody tr>:nth-last-child(8n+1):nth-last-child(-n+17){
  background:#f8f2e9;color:var(--deep)}
.merch-workspace .season-grid thead tr:first-child th,
.merch-workspace .progress-grid thead tr:first-child th{background:var(--linen);color:var(--deep)}
.merch-workspace .season-grid thead tr:first-child th:nth-last-child(3),
.merch-workspace .progress-grid thead tr:first-child th:nth-child(8),
.merch-workspace .progress-grid thead tr:nth-child(2) th:nth-child(n+3):nth-child(-n+7){background:var(--sand);color:#553927}
.merch-workspace .season-grid thead tr:first-child th:nth-last-child(2),
.merch-workspace .progress-grid thead tr:first-child th:nth-child(9),
.merch-workspace .progress-grid thead tr:nth-child(2) th:nth-child(n+8){background:#dcc1a6;color:#462e20}
.merch-workspace .progress-grid thead tr:first-child th:nth-child(7),
.merch-workspace .progress-grid thead tr:nth-child(2) th:nth-child(-n+2){background:var(--linen);color:var(--deep)}
.merch-workspace .season-grid thead tr:nth-child(2) th,
.merch-workspace .season-grid thead tr:first-child th:last-child{background:var(--deep);color:white}
.merch-workspace .season-grid thead tr:nth-child(2) th:nth-last-child(n+17):nth-last-child(-n+24){background:var(--caramel)}
.merch-workspace .season-grid thead tr:nth-child(2) th:nth-last-child(n+9):nth-last-child(-n+16){background:#755039}
.merch-workspace .progress-grid tbody td:first-child{background:var(--paper)}
.merch-workspace .progress-grid tbody td:nth-child(4){color:var(--deep);font-weight:700}
.merch-workspace .progress-grid tfoot tr th{background:var(--linen);color:var(--deep);border-top-color:#bca58e}
@media(max-width:760px){
  .merch-workspace .category-heading,.merch-workspace .panel{padding:16px}
  .merch-workspace .merchandise-tabs a{padding:10px 7px;font-size:13px}
  .merch-workspace .merchandise-actions{width:100%;margin:0}
  .merch-workspace .season-actions,.merch-workspace .season-import{min-width:0;flex-wrap:wrap}
  .merch-workspace .budget .merchandise-actions,.merch-workspace .budget .inline-form{
    flex-direction:row;flex-wrap:wrap;align-items:center;justify-content:flex-start}
  .merch-workspace .budget-file{min-width:0}
}
</style>"""


def render_category_planning(app, user, query, store):
    view = query.get("view", "season")
    tabs = [("season", "品类企划和上新计划"), ("tracking", "执行追踪")]
    description = "查看品类企划和上新计划，追踪上新审核的执行情况。"
    if user.get("role") == "admin":
        tabs.insert(0, ("annual", "年度店铺目标"))
        description = "维护年度店铺目标和季节品类计划，并追踪上新审核的执行情况。"
    tab_nav = "".join(f"<a class='{'active' if key == view else ''}' href='/category-planning?view={key}'>{label}</a>" for key, label in tabs)
    notice = app.alert(query.get("notice", ""), "success") if query.get("notice") else ""
    panel = annual_budget.annual_view(app, user, query, store) if view == "annual" else _tracking_view(app, user, query, store) if view == "tracking" else _season_view(app, user, query, store)
    content = f"""{MERCHANDISE_CSS}<section class='page-heading category-heading'><div><div class='eyebrow'>MERCHANDISE PLANNING</div><h1>商品企划</h1><p>{description}</p></div></section>
      <nav class='merchandise-tabs'>{tab_nav}</nav>{notice}{panel}
      <p class='merchandise-data-note'>本板块使用独立数据文件保存计划。上新审核资料仅用于只读统计，不修改定价记录、审核状态或藏宝阁资料。</p>"""
    return app.shell("商品企划", f'<div class="merch-workspace">{content}</div>{WORKSPACE_THEME}', user, "category-planning")


def export_season_plan(app, start_response, user, query, store):
    season = str(query.get("season") or "").strip()
    template = query.get("template")=="1"
    plan = service.get_season_plan(store, season, query.get("revision")) if season else None
    if not template and not plan:
        return app.html_response(start_response, app.render_message("无法导出", "请先选择已有的季节企划。"), status="400 Bad Request")
    items = [] if template else plan["items"]
    if template:
        items = [dict(primary_category=c,category_name="",planned_colors_tmall=None,planned_colors_vip=None,
                      planned_styles=None,supply_band_tmall="",supply_band_vip="",monthly_values={})
                 for c in service.list_planning_categories(app.db_path)]
    body = excel.build_excel(season,items,plan.get("layout"))
    suffix = "模板" if template else "版本"
    filename = f"{season}商品企划-{suffix}" + ("" if template else f"-{query.get('revision') or plan['revision']}") + ".xlsx"
    return _download(start_response, body, filename)


def _download(start_response, body, filename):
    start_response("200 OK", [
        ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("Content-Disposition", "attachment; filename=merchandise-plan.xlsx; filename*=UTF-8''" + quote(filename, safe="")),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ])
    return [body]
