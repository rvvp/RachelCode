import hashlib
import html
import json
import io
import re
import sqlite3
from contextlib import closing
import unittest
from urllib.parse import urlencode

from openpyxl import Workbook

from catalog_backend.document_library import charts
from tests import test_app


def workbook():
    book = Workbook()
    sheet = book.active
    for index, (kind, (width, ranges, identifiers)) in enumerate(list(charts.TYPES.items())[:4]):
        row = index * 11 + 1
        for col in identifiers:
            sheet.cell(row, col - 1, "款号")
            sheet.cell(row, col, f"TEST{index}")
            sheet.cell(row + 1, col - 1, "尺码")
            for i, size in enumerate(("F", "S", "M", "L", "XL", "2XL", "3XL"), 2):
                sheet.cell(row + i, col - 1, size)
                sheet.cell(row + i, col, "160/84A")
        if kind in {"上装套装", "上下套装"}:
            width = len(identifiers)
            extra_columns = range(13, 18) if kind == "上装套装" else range(13, 16)
            for col in extra_columns:
                sheet.cell(row + 1, col, f"部位{col}")
        sheet.cell(row, width + 1, kind)
        for first, _ in ranges:
            sheet.cell(row + 2, first, 0)
            sheet.cell(row + 3, first, "/")
        sheet.cell(row + 9, 1, "温馨提示")
        sheet.merge_cells(start_row=row + 9, start_column=2, end_row=row + 9, end_column=width)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class WorkbookTests(unittest.TestCase):
    def test_seven_layouts_roundtrip(self):
        book = charts.read(charts.TEMPLATE.read_bytes())
        for i, sheet in enumerate(book):
            sheet["B1"] = f"S{i}"
        book["套装模板"]["B12"] = "S5"
        book["套装模板"]["B23"] = "S6"
        book["套装模板"]["Y25"] = 75
        book["上装模板"]["L3"] = 38
        book["半裙"]["G3"] = "备注内容"
        book["裤子"]["J3"] = 0
        blocks = charts.blocks(book)
        self.assertEqual({b[1] for b in blocks.values()},
                         set(charts.SHEETS) | {"上下套装", "上装套装", "三件套套装"})
        result = charts.blocks(charts.read(charts.export([(b[0], b) for b in blocks.values()])))
        for _, layout, page, row in result.values():
            note = page.cell(row + 9, 1 if layout.endswith("套装") else 2).value
            self.assertIn("尺码表存在1-3cm误差，敬请谅解！", note)
        for key, cell, expected in (("s1", 12, 38), ("s3", 7, "备注内容"), ("s4", 10, 0)):
            _, kind, sheet, start = result[key]
            self.assertEqual(kind, blocks[key][1])
            self.assertEqual(sheet.cell(start + 2, cell).value, expected)
        _, kind, sheet, start = result["s6"]
        self.assertEqual(kind, "三件套套装")
        self.assertEqual([sheet.cell(start, col).value for col in (2, 12, 22)], ["S6"] * 3)
        self.assertEqual(sheet.cell(start + 2, 25).value, 75)
        self.assertEqual(sheet.cell(start + 3, 25).value, "/")
        plain = charts.read(charts.TEMPLATE.read_bytes())
        plain["半裙"]["B1"] = "B001"
        self.assertEqual(list(charts.blocks(plain)), ["b001"])

    def test_four_types_and_aliases(self):
        data = workbook()
        blocks = charts.blocks(charts.read(data))
        result = charts.read(charts.export([(f"NEW{i}", block) for i, block in enumerate(blocks.values())]))
        for code, kind, sheet, row in charts.blocks(result).values():
            width, ranges, identifiers = charts.TYPES[kind]
            self.assertTrue(code.startswith("NEW"))
            for col in identifiers:
                self.assertEqual(sheet.cell(row, col).value, code)
            for first, last in ranges:
                self.assertEqual(sheet.cell(row + 2, first).value, 0)
                self.assertEqual(sheet.cell(row + 3, first).value, "/")
                self.assertTrue(all(sheet.cell(row + 4, c).value == "/" for c in range(first, last + 1)))
            self.assertIsNone(sheet.cell(row + 1, width + 1).value)
            self.assertIsNone(sheet.cell(row + 10, 1).value)
        self.assertEqual(len(result.active.merged_cells.ranges), 4)
        self.assertIsNone(charts.read(data).active["C5"].value)

    def test_size_layout_detection_does_not_require_type_labels(self):
        book = charts.read(workbook())
        sheet = book.active
        for row, marker_col in ((1, 11), (12, 11), (23, 18), (34, 16)):
            sheet.cell(row, marker_col).value = None
        detected = charts.blocks(book)
        self.assertEqual(len(detected), 4)
        self.assertEqual([value[1] for value in detected.values()],
                         ["上装+连衣裙", "上装+连衣裙", "上装套装", "上下套装"])


class LibraryRouteTests(unittest.TestCase):
    def setUp(self):
        fixture = test_app.CatalogAppTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        self.request = fixture.request
        self.a = fixture.login("a_editor", "demo123")
        self.b = fixture.login("b_editor", "demo123")
        page = self.request("/document-library", cookie=self.a)["body"].decode()
        self.csrf = re.search('name="csrf" value="([^"]+)"', page)[1]

    def upload(self, kind, name, data, **fields):
        return self.request(
            f"/document-library?kind={kind}&action=upload", method="POST",
            cookie=self.a, content_type="multipart/form-data; boundary=----WebKitFormBoundaryCatalogTest",
            body=self.fixture.build_multipart("document", name, data, extra_fields={"csrf": self.csrf, **fields}),
        )

    def test_readonly_style_aliases(self):
        from catalog_backend import db
        old, new = "VTS334DRX0", "VYSA45DRA0"
        with closing(sqlite3.connect(self.fixture.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            actor = conn.execute("SELECT id FROM users WHERE username='a_editor'").fetchone()[0]
            for code, color, previous in [(old, "660", ""), (new, "770", old+"660"),
                                          (new, "880", ""), ("NEXT", "001", new+"770")]:
                db.create_product(conn, dict(style_code=code, style_color=code+color, old_for_new=previous), actor, "A")
            before = conn.execute("SELECT * FROM products").fetchall()
        book = charts.read(workbook())
        book.active["B1"] = old
        output = io.BytesIO()
        book.save(output)
        self.assertTrue(self.upload("size", "styles.xlsx", output.getvalue())["status"].startswith("302"))
        path = "/document-library?kind=size&codes=" + new
        result = self.request(path, cookie=self.b)["body"].decode()
        self.assertIn(old, result)
        self.assertIn("NEXT", result)
        self.assertNotIn("未匹配款号", result)
        data = self.request(path + "&action=export", cookie=self.b)["body"]
        self.assertEqual(list(charts.blocks(charts.read(data))), [new.lower()])
        self.upload("report", "old.pdf", b"%PDF-1.4\n%%EOF", codes=old)
        self.assertNotIn(b"old.pdf", self.request(path.replace("size", "report"), cookie=self.b)["body"])
        with closing(sqlite3.connect(self.fixture.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(before, conn.execute("SELECT * FROM products").fetchall())
            conn.execute("UPDATE products SET old_for_new='' WHERE style_code=?", (new,))
        self.assertNotIn(old, self.request(path, cookie=self.b)["body"].decode())
        with closing(sqlite3.connect(self.fixture.db_path)) as conn, conn:
            conn.execute("UPDATE products SET old_for_new=? WHERE style_color=?", (old+"660", new+"770"))
        book.active["B1"] = new
        book.active.delete_rows(11, 40)
        output = io.BytesIO()
        book.save(output)
        self.assertTrue(self.upload("size", "new.xlsx", output.getvalue())["status"].startswith("302"))
        self.assertIn("未自动合并", self.request(path, cookie=self.a)["body"].decode())

    def test_classification_preview_confirm_and_stale(self):
        from catalog_backend import db
        home = "/document-library?kind=size"
        label = "历史尺寸表分类确认"
        self.assertNotIn(label, self.request(home, cookie=self.a)["body"].decode())
        with closing(sqlite3.connect(self.fixture.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            actor = conn.execute("SELECT id FROM users WHERE username='a_editor'").fetchone()[0]
            for code, suffix, category in (("TEST0", "001", "连衣裙"), ("TEST1", "001", "裤子"),
                                           ("TEST1", "002", "半裙")):
                db.create_product(conn, dict(style_code=code, style_color=code+suffix, category=category), actor, "A")
        book = charts.read(workbook())
        book.active["E2"], book.active["E3"] = "衣长(cm)", 89.5
        book.active["G13"], book.active["G14"] = "腰围(cm)", 64
        original = io.BytesIO()
        book.save(original)
        self.upload("size", "legacy.xlsx", original.getvalue())
        self.assertIn(label + "（待确认 2 份）", self.request(home, cookie=self.a)["body"].decode())
        self.assertNotIn(label, self.request(home, cookie=self.b)["body"].decode())
        path = "/document-library?kind=size&action="
        download = path + "classification-sheet"
        self.assertTrue(self.request(download, cookie=self.b)["status"].startswith("403"))
        review = charts.read(self.request(download, cookie=self.a)["body"])
        self.assertEqual(review.active.max_row, 3)
        self.assertEqual(review.active["D2"].value, "连衣裙")
        self.assertEqual(review.active["D3"].value, "待确认")
        review.active["E3"] = "裤子"
        data = io.BytesIO()
        review.save(data)
        response = self.request(path + "classify", method="POST", cookie=self.a,
            content_type="multipart/form-data; boundary=----WebKitFormBoundaryCatalogTest",
            body=self.fixture.build_multipart("classification", "check.xlsx", data.getvalue(),
                                              extra_fields={"csrf": self.csrf}))
        self.assertEqual(response["status"], "200 OK")
        body = response["body"].decode()
        self.assertIn("确认转换 2 份", body)
        form = {name: html.unescape(value) for name, value in re.findall('name="(csrf|payload|signature)" value="([^"]+)"', body)}
        def confirm():
            return self.request(path + "classify", method="POST", cookie=self.a, body=urlencode(form).encode())
        self.assertEqual(charts.read(self.request(download, cookie=self.a)["body"]).active.max_row, 3)
        self.assertTrue(confirm()["status"].startswith("302"))
        self.assertNotIn(label, self.request(home, cookie=self.a)["body"].decode())
        self.assertTrue(confirm()["status"].startswith("400"))
        self.assertEqual(self.request(path+"original&id=1", cookie=self.a)["body"], original.getvalue())
        dress = charts.read(self.request(path+"export&id=1", cookie=self.b)["body"]).active
        self.assertEqual((dress["G2"].value, dress["G3"].value), ("裙长(cm)", 89.5))
        pants = charts.read(self.request(path+"export&id=2", cookie=self.b)["body"]).active
        self.assertEqual((pants["C3"].value, pants["E3"].value), (64, "/"))
        extra = charts.export([("LATE01", charts.blocks(book)["test0"])])
        self.upload("size", "late.xlsx", extra)
        self.assertIn(label + "（待确认 1 份）", self.request(home, cookie=self.a)["body"].decode())

    def test_size_template_download(self):
        path = "/document-library?kind=size&action=size-template"
        self.assertIn("下载尺寸表模板".encode(), self.request("/document-library", cookie=self.a)["body"])
        self.assertNotIn(b"action=size-template", self.request("/document-library", cookie=self.b)["body"])
        self.assertTrue(self.request(path)["status"].startswith("302"))
        self.assertTrue(self.request(path, cookie=self.b)["status"].startswith("403"))
        response = self.request(path, cookie=self.a)
        self.assertEqual(response["status"], "200 OK")
        headers = dict(response["headers"])
        self.assertEqual(headers["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertTrue(headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(hashlib.sha256(response["body"]).hexdigest(),
                         "b936b413b1ff5c009580280a229ee427f3643f52e66d0ad8b3ff12485f4e13c6")

    def test_import_alias_export_and_password_scope(self):
        self.assertTrue(self.request("/document-library")["status"].startswith("302"))
        before = self.request("/api/products", cookie=self.a)["body"]
        data = workbook()
        result = self.upload("size", "four.xlsx", data)
        self.assertTrue(result["status"].startswith("302"), result["status"])
        listing = self.request("/document-library?codes=TEST0&type=下装", cookie=self.a)["body"].decode()
        self.assertNotIn('name="type"', listing)
        self.assertNotIn("<th>类型</th>", listing)
        self.assertIn('class="library-search-upload library-search-upload--paired"', listing)
        self.assertIn('class="library-size-upload">新增尺寸表', listing)
        self.assertIn("批量更新尺寸表", listing)
        self.assertLess(listing.index('name="document"'), listing.index('name="codes"'))
        readonly = self.request("/document-library", cookie=self.b)["body"].decode()
        self.assertNotIn('class="library-search-upload library-search-upload--paired"', readonly)
        self.assertNotIn('name="document"', readonly)
        self.assertIn('id="library-select" class="pill"', listing)
        self.assertLess(listing.index('id="library-select"'), listing.index('id="library-selected"'))
        duplicate = self.upload("size", "duplicate.xlsx", data)
        self.assertTrue(duplicate["status"].startswith("400"))
        target = "/document-library?kind=size&id=1&action="
        self.assertEqual(self.request(target + "original", cookie=self.a)["body"], data)
        self.assertTrue(self.request(target + "original", cookie=self.b)["status"].startswith("403"))
        for cookie, expected in ((self.b, "403"), (self.a, "302")):
            response = self.request(target + "link", method="POST", cookie=cookie,
                                    body=urlencode({"csrf": self.csrf, "codes": "TEST0 NEW0"}).encode())
            self.assertTrue(response["status"].startswith(expected))
        response = self.request("/document-library?kind=size&action=export&codes=NEW0,TEST1", cookie=self.b)
        self.assertEqual(set(charts.blocks(charts.read(response["body"]))), {"new0", "test1"})
        self.assertEqual(self.request("/api/products", cookie=self.a)["body"], before)

    def test_cross_batch(self):
        blocks = list(charts.blocks(charts.read(workbook())).values())
        first = charts.export([("A001", blocks[0]), ("A002", blocks[1])])
        second = charts.export([("B008", blocks[2])])
        self.upload("size", "first.xlsx", first)
        self.upload("size", "second.xlsx", second)
        path = "/document-library?kind=size&action="

        def submit(data, token=""):
            return self.request(path + "batch-update", cookie=self.a, method="POST",
                                content_type="multipart/form-data; boundary=----WebKitFormBoundaryCatalogTest",
                                body=self.fixture.build_multipart("document", "update.xlsx", data,
                                    extra_fields={"csrf": self.csrf, "confirmation": token}))

        def original(i):
            return self.request(path + "original&id=" + str(i), cookie=self.a)["body"]

        self.assertTrue(submit(workbook())["status"].startswith("400"))
        export = self.request(path + "export", cookie=self.b)["body"]
        self.assertFalse(json.loads(submit(export)["body"])["changed"])
        book = charts.read(export)
        book.active["C3"], book.active["C25"] = 45, 46
        output = io.BytesIO()
        book.save(output)
        data = output.getvalue()
        review = json.loads(submit(data)["body"])
        self.assertEqual(review["changed"], ["A001", "B008"])
        self.assertEqual(review["unchanged"], ["A002"])
        self.assertEqual(original(1), first)
        self.assertTrue(submit(export, review["confirmation"])["status"].startswith("400"))
        self.assertTrue(json.loads(submit(data, review["confirmation"])["body"])["saved"])
        self.assertEqual([original(i) for i in (1, 2, 3)], [data, first, data])
        self.assertEqual(self.request(path + "history-file&id=1&event=1", cookie=self.a)["body"], first)
        self.assertTrue(submit(data, review["confirmation"])["status"].startswith("400"))
        self.request(path + "link&id=1", cookie=self.a, method="POST",
                     body=urlencode({"csrf": self.csrf, "codes": "A001 NEW"}).encode())
        conflict = charts.export([("A001", blocks[0]), ("NEW", blocks[2])])
        self.assertIn("共用尺寸表", submit(conflict)["body"].decode())

    def test_read_only_roles(self):
        self.upload("size", "styles.xlsx", workbook())
        self.upload("report", "file.pdf", b"%PDF-1.4\n%%EOF", codes="A001")
        admin = self.fixture.login("admin_reviewer", "demo123")
        for kind, key in (("size", 1), ("report", 5)):
            path = f"/document-library?kind={kind}&id={key}&action="
            listing = self.request(path, cookie=admin)["body"].decode()
            self.assertIn("action=manage", listing)
            self.assertIn("action=original", listing)
            self.assertEqual(self.request(path + "original", cookie=admin)["status"], "200 OK")
            if kind == "size":
                self.assertIn(">Excel</a>", listing)
        for cookie in (self.b, self.fixture.login("c_viewer", "demo123")):
            for kind, key in (("size", 1), ("report", 5)):
                path = f"/document-library?kind={kind}&id={key}&action="
                listing = self.request(path, cookie=cookie)["body"].decode()
                self.assertNotIn("action=original", listing)
                self.assertNotIn("action=manage", listing)
                self.assertNotIn('name="document"', listing)
                for action in ("original", "history-file", "manage", "preview" if kind == "size" else "upload"):
                    self.assertTrue(self.request(path + action, cookie=cookie)["status"].startswith("403"))
                self.assertEqual(self.request(path + "export", cookie=cookie)["status"], "200 OK")

    def test_library_deletions(self):
        self.upload("size", "styles.xlsx", workbook())
        for name in ("first.pdf", "second.pdf"):
            self.upload("report", name, b"%PDF-1.4\n%%EOF", codes="A001 A002")
        admin = self.fixture.login("admin_reviewer", "demo123")
        for kind, cookie, ids, other in (("size", self.a, "1,2", "5"), ("report", admin, "5,6", "3")):
            path = "/document-library?kind=" + kind
            body = self.request(path, cookie=cookie)["body"].decode()
            self.assertLess(body.index("下载全部筛选结果"), body.index(">批量删除<"))
            self.assertIn(">删除</button>", body)
            csrf = re.search('name="csrf" value="([^"]+)"', body)[1]
            first = ids.split(",")[0]

            def post(action, selection="", actor=cookie):
                return self.request(path + "&action=" + action, cookie=actor, method="POST",
                                    body=urlencode({"csrf": csrf, "ids": selection}).encode())["status"][:3]

            self.assertNotIn(">批量删除<", self.request(path, cookie=self.b)["body"].decode())
            self.assertEqual(post("batch-delete", ids, self.b), "403")
            self.assertEqual(post("delete&id=" + first, actor=self.b), "403")
            self.assertEqual(post("batch-delete", ids + "," + other), "400")
            self.assertEqual(post("batch-delete", ids), "302")
            for key in ids.split(","):
                self.assertTrue(self.request(path + "&id=" + key, cookie=self.b)["status"].startswith("404"))
            self.assertEqual(post("restore&id=" + first), "302")
            self.assertEqual(post("delete&id=" + first), "302")

    def test_action_pages_return_to_the_matching_library_home(self):
        self.upload("size", "styles.xlsx", workbook())
        self.upload("report", "file.pdf", b"%PDF-1.4\n%%EOF", codes="A001")
        for path in ("", "?kind=size", "?kind=report", "?kind=size&codes=A001"):
            response = self.request("/document-library" + path, cookie=self.a)["body"].decode()
            self.assertIn('class="page-back-link" href="/modules"', response)
        for kind, action, record_id in (("size", "manage", 1), ("size", "chart-preview", 1),
                                        ("report", "manage", 5)):
            response = self.request(
                f"/document-library?kind={kind}&id={record_id}&action={action}", cookie=self.a
            )
            self.assertEqual(response["status"], "200 OK")
            self.assertIn(f'class="page-back-link" href="/document-library?kind={kind}"',
                          response["body"].decode())

    def test_search_targets_library_list(self):
        for kind, label in (("size", "尺寸表"), ("report", "检测报告")):
            for cookie in (self.a, self.b):
                page = self.request(f"/document-library?kind={kind}&codes=UNKNOWN", cookie=cookie)["body"].decode()
                self.assertIn('<form action="/document-library#library-list" method="get">', page)
                self.assertEqual(page.count('id="library-list"'), 1)
                result = page.split('id="library-list"')[1]
                self.assertIn(f"<h2>{label}列表</h2>", result)
                self.assertIn("未匹配款号：UNKNOWN", result)

    def test_report_batch_requires_mapping_and_links_by_file(self):
        page = self.request("/document-library?kind=report", cookie=self.a)["body"]
        self.assertIn(b'accept=".pdf" multiple', page)
        self.assertIn("合计不超过 85 MB".encode(), page)
        self.assertIn("单个 PDF 不超过 20 MB".encode(), page)
        self.assertIn(b'class="library-report-file-pair"', page)
        self.assertIn(b'class="library-report-template-row"', page)
        self.assertLess(page.index(b'id="library-report-upload"'), page.index(b'<form action="/document-library#library-list"'))
        self.assertIn('class="library-search-actions"><button type="submit" disabled>确认上传</button>'.encode(),
                      page)
        boundary = "----WebKitFormBoundaryCatalogTest"

        documents = (("A001面料报告.pdf", b"%PDF-1.4\nFabric\n%%EOF"),
                     ("A001里料报告.pdf", b"%PDF-1.4\nLining\n%%EOF"),
                     ("B538.pdf", b"%PDF-1.4\nB538\n%%EOF"))

        def submit(with_mapping):
            fields = {"csrf": self.csrf, "batch": "1"}
            parts = [self.fixture.build_multipart("document", name, data,
                                                   extra_fields=fields if not i else None)
                     for i, (name, data) in enumerate(documents)]
            if with_mapping:
                book = Workbook()
                sheet = book.active
                sheet.append(["PDF 文件名", "适用款号"])
                sheet.append([documents[0][0], "A001 A002"])
                sheet.append([documents[1][0], "A001"])
                sheet.append([documents[2][0], "B538"])
                output = io.BytesIO()
                book.save(output)
                parts.append(self.fixture.build_multipart("mapping", "mapping.xlsx", output.getvalue()))
            end = f"--{boundary}--\r\n".encode()
            body = b"".join(part.removesuffix(end) for part in parts) + end
            return self.request("/document-library?kind=report&action=upload", method="POST", cookie=self.a,
                                content_type=f"multipart/form-data; boundary={boundary}",
                                body=body)

        def results(code):
            return self.request(f"/document-library?kind=report&codes={code}", cookie=self.b)["body"].decode()

        self.assertTrue(submit(False)["status"].startswith("400"))
        self.assertNotIn("A001面料报告.pdf", results("A001"))
        self.assertTrue(submit(True)["status"].startswith("302"))
        self.assertIn("A001面料报告.pdf", results("A001"))
        self.assertIn("A001里料报告.pdf", results("A001"))
        self.assertNotIn("A001里料报告.pdf", results("A002"))
        self.assertIn("B538.pdf", results("B538"))
        self.assertNotIn("B538.pdf", results("A001"))

    def test_report_access_has_no_channel_filter(self):
        data = b"%PDF-1.4\n%%EOF\n"
        self.assertTrue(self.upload("report", "report.pdf", data, codes="UNKNOWN1 UNKNOWN2")["status"].startswith("302"))
        for account in ("b_editor", "c_viewer"):
            cookie = self.fixture.login(account, "demo123")
            path = "/document-library?kind=report&id=1&action=preview"
            self.assertEqual(self.request(path, cookie=cookie)["body"], data)
        from catalog_backend import db
        db.create_user(self.fixture.db_path, "library_design", "美工", "DESIGN", "demo123", must_change_password=False)
        design = self.fixture.login("library_design", "demo123")
        self.assertTrue(self.request(path, cookie=design)["status"].startswith("403"))
        self.assertNotIn(b"kind=report", self.request("/document-library", cookie=design)["body"])
        readonly_report = self.request("/document-library?kind=report", cookie=self.b)["body"]
        self.assertNotIn(b'id="library-report-upload"', readonly_report)

    def test_report_batch_excel_mapping_matches_full_file_name(self):
        boundary = "----WebKitFormBoundaryCatalogTest"
        end = f"--{boundary}--\r\n".encode()
        path = "/document-library?kind=report"
        template = self.request(path + "&action=report-mapping-template", cookie=self.a)
        self.assertEqual(template["status"], "200 OK")
        self.assertTrue(self.request(path + "&action=report-mapping-template", cookie=self.b)["status"].startswith("403"))
        book = charts.read(template["body"])
        self.assertEqual([cell.value for cell in book.active[1]], ["PDF 文件名", "适用款号"])
        fabric, lining = "A001面料报告.pdf", "A001里料报告.pdf"

        def submit(second_name):
            book.active["A2"], book.active["B2"] = lining, "A001"
            book.active["A3"], book.active["B3"] = second_name, "A001 A002"
            output = io.BytesIO()
            book.save(output)
            parts = [
                self.fixture.build_multipart("document", fabric, b"%PDF-1.4\n%%EOF",
                                             extra_fields={"csrf": self.csrf, "batch": "1"}),
                self.fixture.build_multipart("document", lining, b"%PDF-1.4\n%%EOF"),
                self.fixture.build_multipart("mapping", "mapping.xlsx", output.getvalue()),
            ]
            return self.request(path + "&action=upload", cookie=self.a, method="POST",
                                content_type=f"multipart/form-data; boundary={boundary}",
                                body=b"".join(part.removesuffix(end) for part in parts) + end)

        self.assertTrue(submit("typo.pdf")["status"].startswith("400"))
        self.assertTrue(submit(fabric)["status"].startswith("302"))
        result = self.request(path + "&codes=A002", cookie=self.b)["body"].decode()
        self.assertIn(fabric, result)
        self.assertNotIn(lining, result)
