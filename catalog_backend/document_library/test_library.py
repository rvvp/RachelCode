import hashlib
import io
import re
import unittest
from urllib.parse import urlencode

from openpyxl import Workbook

from catalog_backend.document_library import charts
from tests import test_app


def workbook():
    book = Workbook()
    sheet = book.active
    for index, (kind, (width, ranges, identifiers)) in enumerate(charts.TYPES.items()):
        row = index * 11 + 1
        for col in identifiers:
            sheet.cell(row, col - 1, "款号")
            sheet.cell(row, col, f"TEST{index}")
            sheet.cell(row + 1, col - 1, "尺码")
            for i, size in enumerate(("F", "S", "M", "L", "XL", "2XL", "3XL"), 2):
                sheet.cell(row + i, col - 1, size)
                sheet.cell(row + i, col, "160/84A")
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
                         "4680a095382edb14baf21211fedcb54db5eff59f0be7bad3fe099ea9151b4724")

    def test_import_alias_export_and_password_scope(self):
        self.assertTrue(self.request("/document-library")["status"].startswith("302"))
        before = self.request("/api/products", cookie=self.a)["body"]
        data = workbook()
        result = self.upload("size", "four.xlsx", data)
        self.assertTrue(result["status"].startswith("302"), result["status"])
        listing = self.request("/document-library?codes=TEST0&type=下装", cookie=self.a)["body"].decode()
        self.assertNotIn('name="type"', listing)
        self.assertIn("<td>上装+连衣裙</td>", listing)
        self.assertIn('class="library-search-upload library-search-upload--paired"', listing)
        self.assertIn('class="library-size-upload">上传尺寸表', listing)
        self.assertLess(listing.index('name="document"'), listing.index('name="codes"'))
        readonly = self.request("/document-library", cookie=self.b)["body"].decode()
        self.assertNotIn('class="library-search-upload library-search-upload--paired"', readonly)
        self.assertNotIn('name="document"', readonly)
        self.assertIn('id="library-select" class="pill"', listing)
        self.assertLess(listing.index('id="library-select"'), listing.index('id="library-selected"'))
        duplicate = self.upload("size", "duplicate.xlsx", data)
        self.assertTrue(duplicate["status"].startswith("400"))
        target = "/document-library?kind=size&id=1&action="
        self.assertEqual(self.request(target + "original", cookie=self.b)["body"], data)
        for cookie, expected in ((self.b, "403"), (self.a, "302")):
            response = self.request(target + "link", method="POST", cookie=cookie,
                                    body=urlencode({"csrf": self.csrf, "codes": "TEST0 NEW0"}).encode())
            self.assertTrue(response["status"].startswith(expected))
        response = self.request("/document-library?kind=size&action=export&codes=NEW0,TEST1", cookie=self.b)
        self.assertEqual(set(charts.blocks(charts.read(response["body"]))), {"new0", "test1"})
        self.assertEqual(self.request("/api/products", cookie=self.a)["body"], before)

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
