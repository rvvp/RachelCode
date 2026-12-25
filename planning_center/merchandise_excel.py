"""Seasonal interchange: same column positions as the merchandising team's sheet."""
import io
import zipfile
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter as col
from openpyxl.styles import Alignment, Font, PatternFill, Border, Side

OLD_GROUPS = ("唯品上新计划", "天猫上新计划", "月上新计划")
GROUPS = ("天猫上新计划", "唯品上新计划", "月上新计划")
BASE = ["一级品类","自营","占比","二级品类","天猫SKU","唯品SKU","计划款数","自营合计","天猫渠道","唯品渠道"]


def fields(layout=None):
    return layout or [{"id":i,"name":name} for i,name in enumerate(BASE)]


def validate_layout(layout, previous):
    if not isinstance(layout,list) or not 10 <= len(layout) <= 30:
        raise ValueError("最多增加 20 个自定义字段。")
    ids, names = set(), set()
    known = {f["id"] for f in fields(previous)}
    result = []
    for field in layout:
        if not isinstance(field,dict):
            raise ValueError("请检查字段配置。")
        key = field.get("id")
        name = str(field.get("name") or "").strip()
        if type(key) is not int or key in ids or (key not in known and not 34 <= key < 100000000):
            raise ValueError("字段编号无效。")
        if not name or len(name)>30 or name in names or name.startswith("=") or name=="同款SKU":
            raise ValueError("请使用不重复的字段名，最长 30 个字，不能使用同款SKU。")
        ids.add(key)
        names.add(name)
        result.append({"id":key,"name":name,"hidden":bool(field.get("hidden")) and key not in (0,3,4,5)})
    if result[0]["id"]!=0 or not set(range(10)).issubset(ids):
        raise ValueError("一级品类须在首列，标准字段只能隐藏。")
    return result


def columns(layout):
    # Keep persisted channel keys and form field IDs stable across template versions.
    return [f["id"] for f in fields(layout)] + [*range(18,26), *range(10,18), *range(26,34)]


def custom_value(value):
    text = str(value if value is not None else "").strip()
    if len(text)>500 or text.startswith("="):
        raise ValueError("自定义字段请填写 500 字以内的文本，不支持公式。")
    return text


def months(season):
    return (12,1,2,3,4,5,6) if season.endswith("春夏") else (6,7,8,9,10,11,12)


def headers(season):
    return BASE + ([f"{m}月" for m in months(season)] + ["TOTAL"]) * 3


def inputs(item, season):
    return [item["primary_category"], None, None, item["category_name"],
            item["planned_colors_tmall"], item["planned_colors_vip"], item["planned_styles"],
            None, item["supply_band_tmall"], item["supply_band_vip"]] + [
                x for channel in ("唯品","天猫")
                for x in [*(item["monthly_values"].get(str(m), {}).get(channel) for m in months(season)), None]
            ]


def parse_rows(rows, season, legacy=False, layout=None):
    result, names = [], set()
    for n, row in enumerate(rows, 3):
        def address(i):
            return col(columns(layout).index(i)+1)
        def label(i):
            value = str(row[i] if row[i] is not None else "").strip()
            if value.startswith("=") or len(value)>100:
                raise ValueError(f"{address(i)}{n} 请填写文本。")
            return value

        def qty(i):
            v = row[i]
            if v is None or v == "":
                return None
            if isinstance(v,float) and v.is_integer():
                v = int(v)
            if not str(v).isascii() or not str(v).isdigit() or len(str(v))>8:
                raise ValueError(f"{address(i)}{n} 请填写非负整数，不用公式。")
            return int(v)

        if all(row[i] in (None,"") for i in (3,4,5,6,8,9,*range(10,17),*range(18,25))):
            continue
        primary, category = label(0), label(3)
        if not primary or not category or category in names:
            raise ValueError(f"第 {n} 行请填齐一、二级品类，二级品类不能重复。")
        if any(item["primary_category"] == primary for item in result):
            raise ValueError(f"第 {n} 行一级品类重复，无法唯一对应上新审核：{primary}。")
        names.add(category)
        t, v, styles = qty(4) or 0, qty(5) or 0, qty(6)
        if legacy and styles:
            raise ValueError(f"第 {n} 行 {primary} 有 {styles} 个同款SKU。请先分配到天猫或唯品，清空 G{n}，并调整两渠道月计划。")
        if not legacy and styles is not None and not 0 < styles <= t+v:
            raise ValueError(f"{address(6)}{n} 款数请留空，或填写不超过款色数的正整数。")
        data = {}
        for start,channel,target in [(10,"唯品",v),(18,"天猫",t)]:
            total = 0
            for j,m in enumerate(months(season)):
                amount = qty(start+j)
                if amount is not None:
                    data.setdefault(str(m), {})[channel] = amount
                    total += amount
            if total != target:
                raise ValueError(f"第 {n} 行 {primary}：{channel}月计划合计 {total}，应为 {target}。")
        for j,m in enumerate(months(season)):
            if row[26+j] not in (None,"") and not str(row[26+j]).startswith("="):
                if qty(26+j) != sum(data.get(str(m), {}).values()):
                    raise ValueError(f"第 {n} 行 {m} 月总数与渠道分配不一致。")
        for i in (1,7,17,25,33):
            if row[i] not in ("",None) and not str(row[i]).startswith("="):
                if qty(i) != {17:v,25:t}.get(i,t+v):
                    raise ValueError(f"{address(i)}{n} 合计与渠道计划不一致。")
        result.append(dict(primary_category=primary, category_name=category,
            planned_colors_tmall=t, planned_colors_vip=v, planned_styles=None if legacy else styles,
            supply_band_tmall=label(8), supply_band_vip=label(9), monthly_values=data))
        if len(row)>34:
            result[-1]["custom"] = row[34]
    if not result or not any(r["planned_colors_tmall"]+r["planned_colors_vip"] for r in result):
        raise ValueError("没有有效的款色计划，请填写品类及分月数量。")
    return result


def read_excel(content, season, layout=None):
    order = columns(layout)
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(i.file_size for i in archive.infolist()) > 12_000_000:
                raise ValueError()
        wb = load_workbook(io.BytesIO(content), read_only=True, keep_links=False)
        try:
            sheet = wb.worksheets[0]
            if (sheet.max_row or 0)>510 or (sheet.max_column or 0)>100:
                raise ValueError()
            rows = list(sheet.iter_rows(max_row=510,max_col=len(order)+1,values_only=True))
        finally:
            wb.close()
    except Exception as exc:
        raise ValueError("请上传有效的标准 .xlsx 企划表，最多 500 行品类。") from exc
    if len(rows)<3 or not str(rows[0][0]).startswith(season):
        raise ValueError("A1 年份季节与当前企划不一致。")
    if any(r[-1] is not None for r in rows):
        raise ValueError("表格有额外列，请先在字段设置中添加后下载新模板。")
    titles = list(rows[1][:-1])
    legacy = titles[6] == "同款SKU"
    if legacy:
        titles[6] = BASE[6]
    expected = [f["name"] for f in fields(layout)] + headers(season)[10:]
    groups = tuple(rows[0][len(order)-24:-1:8])
    if groups == OLD_GROUPS:
        order[-24:] = range(10,34)
    if titles != expected or groups not in (GROUPS, OLD_GROUPS):
        raise ValueError("请按当前季节模板保留表头、月份和渠道顺序。")
    def normalize(row):
        data = dict(zip(order,row))
        extra = {str(i):custom_value(data[i]) for i in order if i>=34}
        return [data[i] for i in range(34)] + ([extra] if extra else [])
    rows = [normalize(r) for r in rows]
    end = next((i for i,r in enumerate(rows) if r[0]=="合计"),0)
    if not 2 < end <= 502 or any(r[0] not in (None,"","占比","月度占比") or r[3] for r in rows[end+1:]):
        raise ValueError("请将所有品类放在“合计”行上方，最多 500 行。")
    return parse_rows(rows[2:end],season,legacy,layout)


def build_tracking(result):
    from .merchandise import COST_LIMITS, LAUNCH_LIMITS, band_labels

    book = Workbook()
    sheet = book.active
    sheet.title = "执行追踪"
    sheet.freeze_panes = "C3"
    sheet.append([result["season_year"] + " · 执行追踪"] + [None] * 6 +
                 ["渠道划分（款色数）"] + [None] + ["成本价格带（款色数）"] + [None] * 4 +
                 ["上新价格带（款色数 / 本品类占比）"])
    for span in ("A1:G1", "H1:I1", "J1:N1", "O1:X1"):
        sheet.merge_cells(span)
    sheet.append(["一级品类", "二级品类", "计划款数", "实际款数", "计划款色数", "实际款色数", "款色完成率", "天猫", "唯品"]
                 + band_labels(COST_LIMITS)
                 + [label + suffix for label in band_labels(LAUNCH_LIMITS) for suffix in ("款色数", "占比")])
    actual = planned = actual_styles = planned_styles = 0
    channel_totals = [0, 0]
    cost_totals = [0] * (len(COST_LIMITS) + 1)
    launch_totals = [0] * (len(LAUNCH_LIMITS) + 1)
    for item in result["progress"]:
        target = item["planned_colors_tmall"] + item["planned_colors_vip"]
        count = item["actual_colors"]
        actual += count
        planned += target
        actual_styles += item["actual_styles"]
        planned_styles += int(item["planned_styles"] or 0)
        channel_totals = [total + value for total, value in zip(channel_totals, item["channel_distribution"])]
        cost_totals = [total + value for total, value in zip(cost_totals, item["cost_distribution"])]
        launch_totals = [total + value for total, value in zip(launch_totals, item["launch_distribution"])]
        total = sum(item["launch_distribution"])
        sheet.append([item["primary_category"], item["category_name"], item["planned_styles"],
                      item["actual_styles"], target, count, count / target if target else None]
                     + item["channel_distribution"] + item["cost_distribution"]
                     + [v for n in item["launch_distribution"] for v in (n, n / total if total else 0)])
        for cell in sheet[sheet.max_row][:2]:
            cell.data_type = "s"
    sheet.auto_filter.ref = f"A2:X{sheet.max_row}"
    launch_total = sum(launch_totals)
    sheet.append(["总进度", None, planned_styles, actual_styles, planned, actual,
                  actual / planned if planned else None]
                 + channel_totals + cost_totals
                 + [value for count in launch_totals
                    for value in (count, count / launch_total if launch_total else 0)])
    for i in range(1, 25):
        sheet.column_dimensions[col(i)].width = 22 if i <= 2 else 19
    for row in sheet:
        for cell in row:
            cell.alignment = Alignment(horizontal="center")
            if cell.row <= 2 or cell.row == sheet.max_row:
                cell.fill = PatternFill("solid", fgColor="684936" if cell.row == 1 else "EADAC8")
                cell.font = Font(bold=True, color="FFFFFF" if cell.row == 1 else "462E20")
            if cell.row > 2 and cell.column in (7, 16, 18, 20, 22, 24):
                cell.number_format = "0.0%" if cell.column == 7 else "0%"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def build_excel(season, items, layout=None):
    order = columns(layout)
    pos = {key:i+1 for i,key in enumerate(order)}
    def letter(key):
        return col(pos[key])
    size = len(order)-24
    book = Workbook()
    sheet = book.active
    sheet.title = "商品企划"
    sheet.freeze_panes = "B3"
    end = max(14,len(items))+3
    sections = [(1,size,season+" 马天奴红标商品企划")]
    if order[size-2:size]==[8,9]:
        sections = [(1,size-2,sections[0][2]),(size-1,size,"畅销供货价")]
    for i,title in enumerate(GROUPS):
        sections.append((size+8*i+1,size+8*i+8,title))
    for start,stop,title in sections:
        sheet.merge_cells(start_row=1,end_row=1,start_column=start,end_column=stop)
        sheet.cell(1,start,title)
    sheet.append([f["name"] for f in fields(layout)] + headers(season)[10:])
    for field in fields(layout):
        if field.get("hidden"):
            sheet.column_dimensions[letter(field["id"])].hidden=True
    for n in range(3,end):
        if n-3 < len(items):
            item = items[n-3]
            data = dict(enumerate(inputs(item,season)))
            data.update({int(k):v for k,v in item.get("custom",{}).items() if int(k) in pos})
            for j,val in data.items():
                if val is not None:
                    cell = sheet.cell(n,pos[j],val)
                    if isinstance(val,str):
                        cell.data_type="s"
        b = letter(1)
        sheet.cell(n,pos[1],f'=IF(A{n}="","",{letter(7)}{n})')
        sheet.cell(n,pos[2],f'=IF(OR(A{n}="",${b}${end}=0),"",{b}{n}/${b}${end})')
        sheet.cell(n,pos[7],f'=IF(A{n}="","",SUM({letter(4)}{n},{letter(5)}{n}))')
        for j in (10,18,26):
            sheet.cell(n,pos[j+7],f'=IF(A{n}="","",SUM({letter(j)}{n}:{letter(j+6)}{n}))')
        for j in range(7):
            a,b=f"{letter(10+j)}{n}",f"{letter(18+j)}{n}"
            sheet.cell(n,pos[26+j],f'=IF(COUNT({a},{b})=0,"",SUM({a},{b}))')
    sheet.cell(end,1,"合计")
    sheet.cell(end+1,1,"月度占比")
    for j in (2,3,5,6,7,8,*range(11,35)):
        j=pos[j-1]
        ref=f"{col(j)}3:{col(j)}{end-1}"
        sheet.cell(end,j,f'=IF(COUNT({ref})=0,"",SUM({ref}))')
        if j>size and (j-size)%8:
            denom=f"${col(size+8+8*((j-size-1)//8))}${end}"
            sheet.cell(end+1,j,f'=IF(OR({denom}=0,{denom}=""),"",{col(j)}{end}/{denom})')
    thin=Side(style="thin",color="A0A0A0")
    for j,key in enumerate(order,1):
        sheet.column_dimensions[col(j)].width = [16,9,10,18,12,12,12,12,15,15][key] if key<10 else 20 if key>=34 else 9 if key in (17,25,33) else 6
    for n,row in enumerate(sheet.rows,1):
        sheet.row_dimensions[n].height=36 if n==1 else 24
        for j,c in enumerate(row,1):
            c.alignment=Alignment(horizontal="left" if n==j==1 else "center",vertical="center")
            c.font=Font(name="微软雅黑",size=18 if n==j==1 else 11,bold=n<=2 or n==end,
                        color="FFFFFF" if n==2 else "222222")
            fill=("FFC000" if j==size-1 else "C6E0B4" if j>size else None) if n==1 else (
                "404040" if n==2 else "E9F0EB" if n==end else "FFFF00" if j==1 and c.value and n<end else None)
            if fill:
                c.fill=PatternFill("solid",fgColor=fill)
            if 2<=n<=end:
                c.border=Border(left=thin,right=thin,top=thin,bottom=thin)
            if j==pos[2] or n>end:
                c.number_format="0.0%" if n<=end else "0%"
    out=io.BytesIO()
    book.save(out)
    return out.getvalue()
