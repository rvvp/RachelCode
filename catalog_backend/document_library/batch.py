import hashlib
import hmac

from . import aliases, charts, store


REVIEW = r"""
<dialog id="library-review">
  <h2>尺寸表更新清单</h2>
  <p></p>
  <div class="tools"><button type="button" class="pill">取消</button>
  <button type="button" id="library-confirm">确认更新</button></div>
</dialog>
<script>
(() => {
  const button = document.querySelector('#library-update');
  const form = button.form;
  const dialog = document.querySelector('#library-review');
  const confirm = dialog.querySelector('#library-confirm');
  dialog.querySelector('button').onclick = () => dialog.close();
  const url = new URL(form.action);
  url.searchParams.set('action', 'batch-update');
  async function send(body) {
    const response = await fetch(url, {method:'POST', body});
    if (!response.headers.get('content-type')?.includes('application/json'))
      throw Error('请检查登录状态或稍后重试。');
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '更新失败，请重新核对。');
    return result;
  }
  button.onclick = async () => {
    if (!form.reportValidity()) return;
    const body = new FormData(form);
    button.disabled = true;
    try {
      const review = await send(body);
      dialog.querySelector('p').textContent = [
        '将更新 ' + review.changed.length + ' 份（含关联款号）',
        ...review.changed, '', '无变化，跳过 ' + review.unchanged.length + ' 份',
        ...review.unchanged
      ].join('\n');
      confirm.disabled = !review.changed.length;
      confirm.onclick = async () => {
        confirm.disabled = true;
        body.set('confirmation', review.confirmation);
        try {
          const result = await send(body);
          if (result.saved) {
            alert('已更新 ' + review.changed.length + ' 份尺寸表。');
            location.reload();
          }
        } catch (error) { alert(error.message); }
        finally { dialog.close(); }
      };
      dialog.showModal();
    } catch (error) { alert(error.message); }
    finally { button.disabled = false; }
  };
})();
</script>
"""


def values(block):
    _, kind, sheet, start = block
    width, ranges, identifiers = charts.TYPES[kind]
    result = []
    for offset in range(10):
        for col in range(1, width + 1):
            if offset == 0 and col in identifiers:
                continue
            value = sheet.cell(start + offset, col).value
            if isinstance(value, str) and not value.strip():
                value = None
            if value is None and 2 <= offset <= 8 and any(a <= col <= b for a, b in ranges):
                value = "/"
            result.append(value)
    return result


def update(conn, path, parsed, name, data, actor, secret, confirmation):
    aliases.prepare(conn, path)
    targets = {}
    for block in parsed.values():
        code = block[0]
        _, kind, sheet, start = block
        for column in charts.TYPES[kind][2]:
            label = str(sheet.cell(start, column).value or "").strip()
            if label and label.casefold() != code.casefold():
                raise ValueError(f"{code} 的套装左右款号不一致，请核对。")
        row = conn.execute(
            "SELECT r.* FROM records r JOIN size_links l ON l.record_id=r.id "
            "WHERE r.active=1 AND r.kind='size' AND l.code=?", (code,)
        ).fetchone()
        if not row:
            raise ValueError(f"{code} 没有可更新的尺寸表，请核对款号。")
        key = row["id"]
        if key in targets and values(targets[key][1]) != values(block):
            raise ValueError(f"{targets[key][1][0]} 与 {code} 共用尺寸表，修改内容不一致。")
        targets[key] = row, block

    changes, unchanged, versions = [], [], []
    previous_id = None
    template = None
    for row, block in sorted(targets.values(), key=lambda pair: pair[0]["file_id"]):
        if previous_id != row["file_id"]:
            previous_id = row["file_id"]
            raw = conn.execute("SELECT content FROM files WHERE id=?", (previous_id,)).fetchone()[0]
            previous = charts.blocks(charts.read(raw))
        linked = aliases.codes_for(conn, row["id"])
        versions.append((row["id"], previous_id, linked, row["chart_type"]))
        original = previous[row["source_code"].casefold()]
        if row["chart_type"] in charts.SHEETS:
            if block[1] in charts.LEGACY:
                raise ValueError(f"{block[0]} 请使用新模板更新。")
            if original[1] in charts.LEGACY:
                if template is None:
                    template = charts.read(charts.TEMPLATE.read_bytes())
                original = charts.converted(original, row["chart_type"], template)
        if values(original) == values(block):
            unchanged.append(block[0])
        else:
            changes.append((row["id"], block[0], block[1], linked))
    token = hmac.new(secret.encode(), data, hashlib.sha256)
    token.update(repr((name, versions)).encode())
    signature = token.hexdigest()
    if not confirmation:
        return {"changed": ["、".join(item[3]) for item in changes],
                "unchanged": unchanged, "confirmation": signature}
    if not isinstance(confirmation, str) or not hmac.compare_digest(confirmation.encode(), signature.encode()):
        raise ValueError("文件、关联款号或现有版本已变化，请重新核对更新清单。")
    if changes:
        file_id = conn.execute("INSERT INTO files(name,content) VALUES (?,?)", (name, data)).lastrowid
        for key, code, kind, linked in changes:
            conn.execute("UPDATE records SET file_id=?, title=?, source_code=?, chart_type=? WHERE id=?",
                         (file_id, name, code, kind, key))
            store.audit(conn, key, actor, "批量更新")
