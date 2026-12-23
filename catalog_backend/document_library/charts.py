import io
import zipfile
from copy import copy
from functools import lru_cache
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from xml.etree.ElementTree import ParseError


TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "size-chart-template.xlsx"
SHEETS = {"连衣裙": "连衣裙模板", "上装": "上装模板", "半裙": "半裙", "裤子": "裤子"}
LEGACY = ("上装+连衣裙", "下装")
TYPES = {
    "上装+连衣裙": (10, ((3, 10),), (2,)),
    "下装": (10, ((3, 10),), (2,)),
    "上装套装": (17, ((3, 10), (13, 17)), (2, 12)),
    "上下套装": (15, ((3, 10), (13, 15)), (2, 12)),
    "三件套套装": (26, ((3, 10), (13, 20), (23, 25)), (2, 12, 22)),
    "连衣裙": (9, ((3, 9),), (2,)),
    "上装": (12, ((3, 12),), (2,)),
    "半裙": (8, ((3, 6),), (2,)),
    "裤子": (10, ((3, 10),), (2,)),
}


def read(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 32 * 1024 * 1024:
                raise ValueError("尺寸表解压后过大，请分批上传。")
        return load_workbook(io.BytesIO(data), keep_links=False)
    except (zipfile.BadZipFile, InvalidFileException, ParseError, KeyError, OSError) as exc:
        raise ValueError("无法读取尺寸表 Excel。") from exc


def header(sheet, row):
    return tuple(str(sheet.cell(row, col).value or "").strip() for col in range(3, 13))


@lru_cache(maxsize=1)
def layouts():
    book = read(TEMPLATE.read_bytes())
    return {header(book[name], 2): kind for kind, name in SHEETS.items()}


def converted(block, kind, template):
    code, old, source, start = block
    if old not in LEGACY or kind not in SHEETS:
        return block
    sheet = template.copy_worksheet(template[SHEETS[kind]])
    sheet["B1"] = code
    labels = header(source, start + 1)
    targets = header(sheet, 2)
    sizes = {str(sheet.cell(i, 1).value).strip(): i for i in range(3, 10)}
    seen = set()
    omitted = set()
    for i in range(start + 2, start + 9):
        size = str(source.cell(i, 1).value).strip()
        if size not in sizes or size in seen:
            raise ValueError(f"{code} 尺码 {size} 重复或不在新模板中，请手工更新。")
        seen.add(size)
        row = sizes[size]
        for col, label in enumerate(labels, 3):
            cell = source.cell(i, col)
            if cell.value is None or str(cell.value).strip() in ("", "/"):
                continue
            if cell.data_type in ("f", "e"):
                raise ValueError(f"{code} 有公式或错误值，请核对原件。")
            if kind == "连衣裙" and label == "衣长(cm)":
                label = "裙长(cm)"
            if not label or label not in targets[:TYPES[kind][1][0][1]-2]:
                omitted.add(label or f"第{col}列")
                continue
            dest = sheet.cell(row, targets.index(label) + 3)
            if dest.value not in (None, "/"):
                raise ValueError(f"{code} 的{label}重复，请核对。")
            dest.value = cell.value
            dest.data_type = cell.data_type
            dest.number_format = cell.number_format
    sheet.omitted_fields = sorted(omitted)
    return code, kind, sheet, 1


def blocks(workbook):
    result = {}
    for sheet in workbook:
        if sheet.max_row * sheet.max_column > 100000:
            raise ValueError("尺寸表范围过大，请分批上传。")
        for row in range(1, sheet.max_row + 1):
            if sheet.cell(row, 1).value != "款号":
                continue
            if sheet.cell(row + 1, 21).value == "尺码":
                kind = "三件套套装"
            elif sheet.cell(row + 1, 11).value == "尺码":
                second_headers = [sheet.cell(row + 1, col).value for col in range(13, 18)]
                if all(value is not None and str(value).strip() for value in second_headers):
                    kind = "上装套装"
                elif all(value is not None and str(value).strip() for value in second_headers[:3]) and not any(
                    value is not None and str(value).strip() for value in second_headers[3:]
                ):
                    kind = "上下套装"
                else:
                    raise ValueError(f"第 {row} 行的第二组尺寸表表头不完整。")
            else:
                kind = layouts().get(header(sheet, row + 1), "上装+连衣裙")
            width, groups, identifiers = TYPES[kind]
            style = str(sheet.cell(row, 2).value or "").strip()
            if not style:
                # A downloaded workbook contains unused blocks with prefilled sizes.
                cells = (sheet.cell(i, col).value for i in range(row + 2, row + 9)
                         for first, last in groups for col in range(first, last + 1))
                if not any(sheet.cell(row, col).value for col in identifiers) and all(
                    value is None or str(value).strip() in ("", "/") for value in cells
                ):
                    continue
            if not style or style.casefold() in result:
                raise ValueError(f"第 {row} 行缺少款号或款号重复。")
            if any(sheet.cell(row + 1, col - 1).value != "尺码" for col in identifiers):
                raise ValueError(f"第 {row} 行的尺寸表表头不符合模板。")
            if any(not str(sheet.cell(row + offset, col - 1).value or "").strip()
                   for col in identifiers for offset in range(2, 9)):
                raise ValueError(f"第 {row} 行的尺寸表缺少尺码行。")
            if not str(sheet.cell(row + 9, 1).value or "").startswith("温馨提示"):
                raise ValueError(f"第 {row} 行的尺寸表缺少模板提示行。")
            result[style.casefold()] = (style, kind, sheet, row)
    if not result:
        raise ValueError("没有找到可导入的尺寸表。")
    return result


def export(entries):
    target = Workbook()
    sheet = target.active
    sheet.title = "尺码表"
    for index, (code, block) in enumerate(entries):
        _, kind, source, start = block
        width, groups, identifiers = TYPES[kind]
        offset = index * 11 + 1
        for col in range(1, width + 2):
            letter = source.cell(start, col).column_letter
            if letter in source.column_dimensions:
                sheet.column_dimensions[letter].width = max(
                    sheet.column_dimensions[letter].width, source.column_dimensions[letter].width
                )
        for delta in range(10):
            sheet.row_dimensions[offset + delta].height = source.row_dimensions[start + delta].height
            for col in range(1, width + 2):
                original = source.cell(start + delta, col)
                value = original.value
                if original.data_type == "f":
                    raise ValueError("尺寸表中含公式，请先在 Excel 中粘贴为值。")
                if delta == 0 and col in identifiers:
                    value = code
                if 2 <= delta <= 8 and any(first <= col <= last for first, last in groups):
                    if value is None or isinstance(value, str) and not value.strip():
                        value = "/"
                cell = sheet.cell(offset + delta, col, value)
                if isinstance(value, str):
                    cell.data_type = "s"
                for attr in ("font", "fill", "border", "alignment", "number_format", "protection"):
                    setattr(cell, attr, copy(getattr(original, attr)))
        for area in source.merged_cells.ranges:
            if start <= area.min_row <= area.max_row <= start + 9 and area.max_col <= width + 1:
                sheet.merge_cells(start_row=offset + area.min_row - start, start_column=area.min_col,
                                  end_row=offset + area.max_row - start, end_column=area.max_col)
    output = io.BytesIO()
    target.save(output)
    return output.getvalue()
