import io
import zipfile
from copy import copy

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from xml.etree.ElementTree import ParseError


TYPES = {
    "上装+连衣裙": (10, ((3, 10),), (2,)),
    "下装": (10, ((3, 10),), (2,)),
    "上装套装": (17, ((3, 10), (13, 17)), (2, 12)),
    "上下套装": (15, ((3, 10), (13, 15)), (2, 12)),
}


def read(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 32 * 1024 * 1024:
                raise ValueError("尺寸表解压后过大，请分批上传。")
        return load_workbook(io.BytesIO(data), keep_links=False)
    except (zipfile.BadZipFile, InvalidFileException, ParseError, KeyError, OSError) as exc:
        raise ValueError("无法读取尺寸表 Excel。") from exc


def blocks(workbook):
    result = {}
    for sheet in workbook:
        if sheet.max_row * sheet.max_column > 100000:
            raise ValueError("尺寸表范围过大，请分批上传。")
        for row in range(1, sheet.max_row + 1):
            if sheet.cell(row, 1).value != "款号":
                continue
            if sheet.cell(row + 1, 11).value == "尺码":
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
                # Single-table layouts share the same workbook structure; their
                # business label is optional because lookups use only the style code.
                kind = "上装+连衣裙"
            width, groups, identifiers = TYPES[kind]
            style = str(sheet.cell(row, 2).value or "").strip()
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
