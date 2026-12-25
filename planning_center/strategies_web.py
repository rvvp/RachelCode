"""Admin-only interface for the independent strategy thought container."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path
from urllib.parse import urlencode

from planning_center import strategy as service


def strategy_db_path(app) -> str:
    source = Path(app.db_path).resolve()
    store = source.with_name("product-strategies.db")
    if store.is_symlink() or (store.exists() and store.samefile(source)):
        raise ValueError("商品策略存储必须独立于上新审核数据库。")
    return str(store)


def require_admin(user: dict) -> None:
    if user.get("role") != "admin":
        raise PermissionError("商品策略目前仅对企划管理员开放。")


def _e(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _redirect(app, start_response, message: str, **params):
    query = {"notice": message, **params}
    return app.redirect(start_response, "/strategies?" + urlencode(query))


def _validity_options(selected: str) -> str:
    return "".join(
        f"<option value='{_e(value)}' {'selected' if value == selected else ''}>{_e(value)}</option>"
        for value in service.VALIDITY_SCOPES
    )


def _state_options(selected: str, *, include_archived: bool = False) -> str:
    states = service.ENTRY_STATES if include_archived else service.ENTRY_STATES[:-1]
    return "".join(
        f"<option value='{_e(value)}' {'selected' if value == selected else ''}>{_e(value)}</option>"
        for value in states
    )


def _task_state_options(selected: str) -> str:
    return "".join(
        f"<option value='{_e(value)}' {'selected' if value == selected else ''}>{_e(value)}</option>"
        for value in service.TASK_STATES
    )


def _entry_form(entry: dict | None = None) -> str:
    entry = entry or {}
    entry_id = entry.get("id", "")
    type_list_id = "strategy-types-" + str(entry_id or "new")
    action_label = "保存整理结果" if entry_id else "保存记录"
    return f"""<form class='strategy-form' method='post' action='/strategies/save'>
      <input type='hidden' name='id' value='{_e(entry_id)}'>
      <input type='hidden' name='revision' value='{_e(entry.get('revision', ''))}'>
      <label class='strategy-title'>标题<input name='title' maxlength='200' required value='{_e(entry.get('title', ''))}' placeholder='先记下这件事，之后再整理'></label>
      <label>策略类型<input name='strategy_type' list='{_e(type_list_id)}' maxlength='80' value='{_e(entry.get('strategy_type', '待整理'))}' placeholder='可暂时保留为待整理'>
        <datalist id='{_e(type_list_id)}'>{''.join(f"<option value='{_e(kind)}'>" for kind in service.STRATEGY_TYPES)}</datalist></label>
      <label>有效范围<select name='validity_scope'>{_validity_options(entry.get('validity_scope', '不确定'))}</select></label>
      <label>适用季节 / 范围<input name='validity_note' maxlength='300' value='{_e(entry.get('validity_note', ''))}' placeholder='例如：2027春夏、天猫官、全品类'></label>
      <label>开始日期<input type='date' name='valid_from' value='{_e(entry.get('valid_from', ''))}'></label>
      <label>结束日期<input type='date' name='valid_until' value='{_e(entry.get('valid_until', ''))}'></label>
      <label>整理状态<select name='state'>{_state_options(entry.get('state', '待整理'))}</select></label>
      <label>标签<input name='tags' maxlength='500' value='{_e(entry.get('tags', ''))}' placeholder='用逗号分隔，便于以后筛选'></label>
      <label class='strategy-content-label'>想法 / 策略内容
        <textarea name='content' maxlength='50000' rows='9' placeholder='可先写零散思路。表格可直接粘贴为制表符分隔内容或 Markdown 表格；保存时按原文保留。'>{_e(entry.get('content', ''))}</textarea>
      </label>
      {f"<label class='strategy-content-label'>初始任务（可选，每行一项）<textarea name='task_lines' rows='3' placeholder='不拆任务时留空'></textarea></label>" if not entry_id else ''}
      <div class='strategy-form-actions'><button class='primary' type='submit'>{action_label}</button></div>
    </form>"""


def _task_view(entry: dict) -> str:
    tasks = entry.get("tasks", [])
    rows = []
    for task in tasks:
        rows.append(f"""<form class='strategy-task' method='post' action='/strategies/task/update'>
          <input type='hidden' name='task_id' value='{task['id']}'>
          <div><strong>{_e(task['title'])}</strong><small>{'负责人：' + _e(task['owner']) if task['owner'] else '未指定负责人'}{'　·　计划：' + _e(task['due_date']) if task['due_date'] else ''}</small></div>
          <select name='state' aria-label='任务状态'>{_task_state_options(task['state'])}</select>
          <button type='submit'>更新</button>
        </form>""")
    task_rows = "".join(rows) or "<p class='strategy-empty'>这条记录还没有拆分任务。</p>"
    add_form = "" if entry["state"] == "已归档" else f"""<form class='strategy-add-task' method='post' action='/strategies/task/add'>
      <input type='hidden' name='entry_id' value='{entry['id']}'>
      <label>新增任务<input name='title' maxlength='200' required placeholder='任务名称'></label>
      <label>负责人<input name='owner' maxlength='120' placeholder='可留空'></label>
      <label>计划日期<input type='date' name='due_date'></label><button type='submit'>添加任务</button>
    </form>"""
    return f"<section class='strategy-tasks'><h3>拆分任务 <small>可选</small></h3>{task_rows}{add_form}</section>"


def _history_view(entry: dict) -> str:
    rows = []
    for record in entry.get("history", []):
        try:
            snapshot = json.dumps(json.loads(record["snapshot_json"]), ensure_ascii=False, indent=2)
        except (TypeError, ValueError, KeyError):
            snapshot = "历史快照无法显示。"
        rows.append(f"""<li><div><time>{_e(record['created_at'])}</time><strong>{_e(record['action'])}</strong><span>{_e(record['actor'])}</span></div>
          <details><summary>查看当时记录</summary><pre>{_e(snapshot)}</pre></details></li>""")
    return "".join(rows) or "<li>暂无历史记录。</li>"


def _entry_card(entry: dict, *, detail: bool = False) -> str:
    archived = entry["state"] == "已归档"
    actions = (
        f"<form method='post' action='/strategies/{entry['id']}/restore'><button type='submit'>恢复记录</button></form>"
        if archived else
        f"<form method='post' action='/strategies/{entry['id']}/archive' onsubmit=\"return confirm('归档后不删除记录，可随时恢复。确认归档？')\"><button type='submit'>归档</button></form>"
    )
    content = _e(entry["content"]) or "（尚未补充内容）"
    content_block = f"<pre class='strategy-content'>{content}</pre>"
    editor = "" if archived else f"<details class='strategy-edit'><summary>整理 / 修改记录</summary>{_entry_form(entry)}</details>"
    task_block = _task_view(entry)
    detail_link = "" if detail else f"<a class='button' href='/strategies/{entry['id']}'>查看历史</a>"
    history = f"<section class='strategy-history'><h3>修改与操作记录</h3><ol>{_history_view(entry)}</ol></section>" if detail else ""
    return f"""<article class='strategy-card'>
      <header><div><span class='strategy-kicker'>{_e(entry['strategy_type'])}　·　{_e(entry['validity_scope'])}</span>
        <h2>{_e(entry['title'])}</h2><p class='strategy-meta'>{_e(entry['validity_note'])}{'　·　' if entry['validity_note'] and (entry['valid_from'] or entry['valid_until']) else ''}{_e(entry['valid_from'])}{' 至 ' if entry['valid_from'] and entry['valid_until'] else ''}{_e(entry['valid_until'])}</p>
        <p class='strategy-meta'>状态：{_e(entry['state'])}{'　·　标签：' + _e(entry['tags']) if entry['tags'] else ''}　·　更新：{_e(entry['updated_at'])}</p></div>
        <div class='strategy-actions'>{detail_link}{actions}</div></header>
      {content_block}{task_block}{editor}{history}
    </article>"""


def render_strategy_page(app, user: dict, query: dict, store: str, entry: dict | None = None) -> str:
    if entry:
        content = f"""<section class='page-heading strategy-heading'><div><div class='eyebrow'>STRATEGY ARCHIVE</div><h1>商品策略记录</h1><p>独立保存的策略想法、适用范围和后续整理记录。</p></div><a class='button' href='/strategies'>返回策略列表</a></section>
          {_entry_card(entry, detail=True)}"""
    else:
        entries = service.list_entries(store, query)
        notice = f"<div class='alert success'>{_e(query['notice'])}</div>" if query.get("notice") else ""
        state = str(query.get("state") or "")
        kind = str(query.get("strategy_type") or "")
        validity = str(query.get("validity_scope") or "")
        state_filters = "<option value=''>全部状态</option>" + "".join(
            f"<option value='{_e(value)}' {'selected' if state == value else ''}>{_e(value)}</option>" for value in service.ENTRY_STATES
        )
        validity_filters = "<option value=''>全部有效范围</option>" + "".join(
            f"<option value='{_e(value)}' {'selected' if validity == value else ''}>{_e(value)}</option>" for value in service.VALIDITY_SCOPES
        )
        kind_filters = "<option value=''>全部类型</option>" + "".join(
            f"<option value='{_e(value)}' {'selected' if kind == value else ''}>{_e(value)}</option>" for value in service.STRATEGY_TYPES
        )
        cards = "".join(_entry_card(item) for item in entries) or "<section class='strategy-empty-panel'><h2>还没有策略记录</h2><p>可以先记下一个未成形的想法，类型和适用范围之后再补充。</p></section>"
        content = f"""<section class='page-heading strategy-heading'><div><div class='eyebrow'>STRATEGY NOTEBOOK</div><h1>商品策略</h1><p>管理员专用的独立思考容器。先记录，之后再归纳；不读取或联动其他业务资料，也不触发平台操作。</p></div><span class='strategy-private'>仅管理员可见</span></section>
          {notice}
          <details class='strategy-capture' open><summary>记录新策略 / 想法</summary><p>内容可以是零散文字、粘贴的表格或待整理的灵感；任务拆分和有效范围都可以稍后补充。</p>{_entry_form()}</details>
          <section class='strategy-list'><div class='strategy-list-heading'><div><h2>策略记录</h2><p>共显示 {len(entries)} 条，最多展示最近 500 条。</p></div>
            <form class='strategy-filter' method='get' action='/strategies'><input name='q' value='{_e(query.get('q', ''))}' placeholder='搜索标题、内容或标签'>
              <select name='strategy_type'>{kind_filters}</select><select name='validity_scope'>{validity_filters}</select><select name='state'>{state_filters}</select><button type='submit'>筛选</button></form></div>
            {cards}</section>"""
    css = """<style>
      .strategy-heading{display:flex;align-items:center;justify-content:space-between;gap:18px;margin-bottom:18px}
      .strategy-private{padding:9px 14px;border:1px solid #d6e4dc;border-radius:20px;background:#eef5f0;color:#315447;font-size:13px;font-weight:650;white-space:nowrap}
      .strategy-capture,.strategy-card,.strategy-empty-panel{background:#fffdf9;border:1px solid #e6dbcd;border-radius:12px;padding:20px 22px;margin:14px 0;box-shadow:0 5px 18px #63463508}
      .strategy-capture summary,.strategy-edit summary{cursor:pointer;color:#684936;font-weight:700;font-size:17px}
      .strategy-capture>p,.strategy-list-heading p{color:#75695f;font-size:13px;margin:8px 0 18px}
      .strategy-form{display:grid;grid-template-columns:repeat(4,minmax(130px,1fr));gap:13px 14px}
      .strategy-form label,.strategy-filter,.strategy-add-task label{display:flex;flex-direction:column;gap:5px;color:#75695f;font-size:12px}
      .strategy-form input,.strategy-form select,.strategy-form textarea,.strategy-filter input,.strategy-filter select,.strategy-task select,.strategy-add-task input{box-sizing:border-box;min-width:0;width:100%;border:1px solid #d9cbbb;border-radius:6px;background:white;padding:9px 10px;color:#29352f;font:inherit}
      .strategy-form .strategy-title,.strategy-form .strategy-content-label{grid-column:1/-1}
      .strategy-form textarea{font-size:14px;line-height:1.6;resize:vertical;min-height:82px}
      .strategy-form-actions{grid-column:1/-1;display:flex;justify-content:flex-end}
      .strategy-form button,.strategy-task button,.strategy-add-task button,.strategy-actions button,.strategy-filter button{min-height:38px;padding:0 15px;border-radius:6px;border:1px solid #cbb8a4;background:#f4eee5;color:#553927;font:inherit;cursor:pointer}
      .strategy-form button.primary{border-color:#315447;background:#315447;color:white}
      .strategy-list{margin-top:28px}.strategy-list-heading{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-bottom:10px}
      .strategy-list-heading h2{margin:0;color:#315447}.strategy-list-heading p{margin:5px 0 0}
      .strategy-filter{display:flex;flex-direction:row;align-items:center;gap:8px;flex-wrap:wrap}.strategy-filter>*{height:40px}
      .strategy-filter input{width:220px}.strategy-filter select{min-width:125px}.strategy-filter button{background:#315447;border-color:#315447;color:#fff}
      .strategy-card{padding:18px 20px}.strategy-card>header{display:flex;justify-content:space-between;gap:18px;align-items:flex-start}
      .strategy-card h2{margin:5px 0;color:#315447;font-size:20px}.strategy-kicker{font-size:12px;color:#8a6245;font-weight:700}
      .strategy-meta{margin:5px 0;color:#75695f;font-size:12px;overflow-wrap:anywhere}.strategy-actions{display:flex;gap:8px;align-items:center}
      .strategy-actions form{margin:0}.strategy-actions .button{display:inline-flex;align-items:center;justify-content:center;min-height:36px;padding:0 12px;border-radius:6px;background:#f4eee5;color:#553927;border:1px solid #d9cbbb;font-size:13px}
      .strategy-content{white-space:pre-wrap;overflow-wrap:anywhere;tab-size:4;margin:16px 0;padding:14px 16px;border-left:3px solid #d5bda4;background:#f8f4ee;color:#373d39;font-family:inherit;font-size:14px;line-height:1.7;min-height:28px}
      .strategy-tasks{border-top:1px solid #eee6dc;padding-top:12px}.strategy-tasks h3,.strategy-history h3{margin:0 0 9px;color:#684936;font-size:15px}.strategy-tasks h3 small{color:#8a8179;font-size:12px;font-weight:400}
      .strategy-task{display:flex;align-items:center;gap:10px;border:1px solid #eee6dc;border-radius:7px;padding:8px 10px;margin:7px 0}.strategy-task>div{flex:1;min-width:0}.strategy-task strong,.strategy-task small{display:block}.strategy-task small{margin-top:3px;color:#75695f;font-size:11px}.strategy-task select{width:auto;min-width:115px}.strategy-add-task{display:grid;grid-template-columns:minmax(180px,1fr) 150px 160px auto;align-items:end;gap:8px;margin-top:12px}
      .strategy-edit{margin-top:14px;border-top:1px solid #eee6dc;padding-top:12px}.strategy-edit .strategy-form{margin-top:12px}
      .strategy-history{margin-top:15px;border-top:1px solid #eee6dc;padding-top:12px}.strategy-history ol{list-style:none;padding:0;margin:0}.strategy-history li{display:grid;grid-template-columns:minmax(220px,1fr) minmax(160px,2fr);gap:12px;align-items:start;padding:8px 0;border-bottom:1px solid #f1ece5;font-size:12px}.strategy-history li>div{display:flex;gap:10px;flex-wrap:wrap}.strategy-history time,.strategy-history span{color:#75695f}.strategy-history pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:260px;overflow:auto;background:#f8f4ee;padding:10px;border-radius:5px}
      .strategy-empty,.strategy-empty-panel p{color:#75695f}.strategy-empty-panel{text-align:center;padding:32px}.strategy-empty-panel h2{color:#315447}
      @media(max-width:850px){.strategy-form{grid-template-columns:repeat(2,minmax(120px,1fr))}.strategy-list-heading{align-items:stretch}.strategy-filter{width:100%}}
      @media(max-width:580px){.strategy-heading,.strategy-card>header{align-items:stretch;flex-direction:column}.strategy-form{grid-template-columns:1fr}.strategy-form .strategy-title,.strategy-form .strategy-content-label,.strategy-form-actions{grid-column:auto}.strategy-filter{display:grid;grid-template-columns:1fr 1fr}.strategy-filter input{width:auto;grid-column:1/-1}.strategy-task{align-items:stretch;flex-wrap:wrap}.strategy-task>div{flex-basis:100%}.strategy-add-task{grid-template-columns:1fr}.strategy-history li{grid-template-columns:1fr;gap:5px}}
    </style>"""
    return app.shell("商品策略", css + content, user, "strategies")


def handle_strategy_request(app, environ, start_response, user: dict, query: dict, path: str, method: str):
    require_admin(user)
    store = strategy_db_path(app)
    service.ensure_schema(store)
    if method == "GET" and path == "/strategies":
        return app.html_response(start_response, render_strategy_page(app, user, query, store))
    match = re.fullmatch(r"/strategies/(\d+)", path)
    if method == "GET" and match:
        return app.html_response(start_response, render_strategy_page(
            app, user, query, store, service.get_entry(store, int(match.group(1)))
        ))
    if method != "POST":
        return app.html_response(start_response, app.render_message("页面不存在", "没有找到商品策略页面。"), status="404 Not Found")
    form = app.parse_form(environ)
    actor = user.get("display_name", "企划管理员")
    if path == "/strategies/save":
        if form.get("id"):
            service.update_entry(store, int(form["id"]), int(form.get("revision", "0")), form, actor)
            return _redirect(app, start_response, "策略记录已保存。", focus=form["id"])
        entry_id = service.create_entry(store, form, actor, form.get("task_lines", ""))
        return _redirect(app, start_response, "想法已收录，可以继续整理。", focus=str(entry_id))
    match = re.fullmatch(r"/strategies/(\d+)/(archive|restore)", path)
    if match:
        archived = match.group(2) == "archive"
        service.set_archived(store, int(match.group(1)), archived, actor)
        return _redirect(app, start_response, "策略记录已归档，内容仍会保留。" if archived else "策略记录已恢复。")
    if path == "/strategies/task/add":
        service.add_task(store, int(form.get("entry_id", "0")), form.get("title", ""),
                         form.get("owner", ""), form.get("due_date", ""), actor)
        return _redirect(app, start_response, "任务已添加。")
    if path == "/strategies/task/update":
        service.update_task(store, int(form.get("task_id", "0")), form.get("state", ""), actor)
        return _redirect(app, start_response, "任务状态已更新。")
    return app.html_response(start_response, app.render_message("页面不存在", "没有找到商品策略操作。"), status="404 Not Found")
