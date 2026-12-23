from __future__ import annotations

import io
import json
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from threading import Event, Thread, current_thread
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlencode, urlsplit
from wsgiref.util import setup_testing_defaults
from zipfile import ZipFile

from openpyxl import load_workbook

from catalog_backend import CatalogApplication, init_db as init_catalog_db
from catalog_backend import db as catalog_db
from catalog_backend.policies import editable_field_keys_for_user
from planning_center import PlanningApplication
from planning_center import db as planning_db


class PlanningCenterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.catalog_db_path = root / "catalog.db"
        self.planning_db_path = root / "planning.db"
        init_catalog_db(self.catalog_db_path)
        planning_db.init_db(self.planning_db_path)

    def tearDown(self):
        self.temp.cleanup()

    def test_desktop_workspace_uses_full_width_without_changing_mobile_layout(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        css = app.css()
        self.assertIn("@media(min-width:901px){.app-shell>header{padding-left:24px;padding-right:24px}", css)
        self.assertIn(".app-shell>.main{max-width:none;margin:0;padding-left:24px;padding-right:24px}", css)
        self.assertIn(".app-shell>footer{max-width:none;margin:0;padding-left:24px;padding-right:24px}", css)
        self.assertIn(".app-shell>header>nav>a{flex:0 0 auto;white-space:nowrap}", css)
        self.assertIn(".main{padding:28px 18px 45px}", css)
        self.assertIn(".main{padding-left:13px;padding-right:13px}", css)
        self.assertIn(".pricing-table[data-resizable-columns]{table-layout:fixed", css)
        self.assertIn(".pricing-table[data-resizable-columns] .pricing-image-cell{left:var(--select-column-width)", css)
        user = {"role": "admin", "display_name": "企划管理员"}
        for current in ("dashboard", "workbench", "stats", "rules", "accounts"):
            with self.subTest(page=current):
                page = app.shell("布局检查", "<section>现有业务内容</section>", user, current)
                self.assertIn("<main class='main'><section>现有业务内容</section></main>", page)
                self.assertIn(".app-shell>.main{max-width:none", page)

    def wsgi_request(self, app, path, method="GET", body=b"", content_type="application/x-www-form-urlencoded", cookie="", authorization="", planning_image_source=""):
        environ = {}
        setup_testing_defaults(environ)
        if "?" in path:
            path, environ["QUERY_STRING"] = path.split("?", 1)
        environ.update({"PATH_INFO": path, "REQUEST_METHOD": method, "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": content_type, "wsgi.input": io.BytesIO(body)})
        if cookie:
            environ["HTTP_COOKIE"] = cookie
        if authorization:
            environ["HTTP_AUTHORIZATION"] = authorization
        if planning_image_source:
            environ["HTTP_X_PLANNING_IMAGE_SOURCE"] = planning_image_source
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = headers

        captured["body"] = b"".join(app(environ, start_response))
        return captured

    def login_cookie(self, app, username):
        response = self.wsgi_request(app, "/login", method="POST", body=urlencode({"username": username, "password": "demo123"}).encode())
        return dict(response["headers"])["Set-Cookie"].split(";", 1)[0]

    def hidden_form_values(self, markup: str, form_id: str) -> dict:
        values = {}

        class FormParser(HTMLParser):
            active = False

            def handle_starttag(self, tag, attrs):
                attributes = dict(attrs)
                if tag == "form":
                    self.active = attributes.get("id") == form_id
                elif tag == "input" and self.active and attributes.get("type") == "hidden":
                    values[attributes["name"]] = attributes.get("value", "")

            def handle_endtag(self, tag):
                if tag == "form":
                    self.active = False

        FormParser().feed(markup)
        return values

    def workbook_multipart(self, workbook_bytes: bytes, filename: str = "initial-review.xlsx", fields: dict | None = None) -> tuple[bytes, str]:
        boundary = "----PlanningCenterExcelTest"
        body = b"".join(
            (f"--{boundary}\r\n" f'Content-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n').encode("utf-8")
            for key, value in (fields or {}).items()
        ) + (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="workbook"; filename="{filename}"\r\n'
            "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
        ).encode("utf-8") + workbook_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
        return body, f"multipart/form-data; boundary={boundary}"

    def planning_publication_payload(self, source: dict, **overrides) -> dict:
        payload = {
            "publication_id": f"PC-TEST-{source['id']}",
            "source_product_id": int(source["id"]),
            "source_version_no": int(source.get("source_version_no") or source.get("current_version_no") or 1),
            "source_style_code": str(source.get("style_code") or ""),
            "source_style_color": str(source.get("style_color") or ""),
            "source_cost": source.get("tax_included_price"),
            "planning_request_no": int(source.get("planning_request_no") or 0),
            "category": "连衣裙",
            "launch_channel": "唯品",
            "launch_price": 599,
        }
        payload.update(overrides)
        return payload

    def test_legacy_approved_reentry_gets_one_idempotent_request_batch(self):
        product = next(item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                """
                UPDATE products
                SET planning_reentry_state = 'approved', planning_request_no = 0
                WHERE id = ?
                """,
                (product["id"],),
            )
            connection.execute(
                "DELETE FROM app_settings WHERE setting_key = ?",
                ("migration_planning_request_no_v1",),
            )

        init_catalog_db(self.catalog_db_path)
        migrated = catalog_db.get_product(self.catalog_db_path, product["id"])
        self.assertEqual(migrated["planning_reentry_state"], "approved")
        self.assertEqual(migrated["planning_request_no"], 1)

        init_catalog_db(self.catalog_db_path)
        migrated_again = catalog_db.get_product(self.catalog_db_path, product["id"])
        self.assertEqual(migrated_again["planning_request_no"], 1)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            marker_count = connection.execute(
                "SELECT COUNT(*) FROM app_settings WHERE setting_key = ?",
                ("migration_planning_request_no_v1",),
            ).fetchone()[0]
        self.assertEqual(marker_count, 1)

    def test_internal_api_requires_token_and_publishes_with_version_check(self):
        app = CatalogApplication(self.catalog_db_path, Path(self.temp.name) / "uploads", planning_api_token="planning-secret")
        pending_product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET tax_included_price = 150 WHERE id = ?",
                (pending_product["id"],),
            )
            connection.execute(
                "DELETE FROM product_logs WHERE product_id = ? AND action = 'status:pending'",
                (pending_product["id"],),
            )
        response = self.wsgi_request(app, "/api/internal/planning/products")
        self.assertTrue(response["status"].startswith("401"))
        response = self.wsgi_request(app, "/api/internal/planning/products", authorization="Bearer planning-secret")
        payload = json.loads(response["body"])
        self.assertEqual(payload["count"], 1)
        self.assertTrue(payload["workflow_gate"])
        self.assertEqual(payload["workflow_gate_status"], "pending")
        self.assertEqual(payload["workflow_gate_label"], "A/B协作中")
        self.assertTrue(payload["image_gate"])
        self.assertTrue(payload["cost_gate"])
        self.assertEqual(payload["eligibility_gate_version"], 3)
        self.assertEqual(
            payload["required_source_fields"],
            ["season_year", "style_code", "style_color", "product_name", "supplier"],
        )
        self.assertEqual({item["status"] for item in payload["items"]}, {"pending"})
        self.assertEqual({item["lifecycle_status"] for item in payload["items"]}, {"active"})
        self.assertEqual(payload["withdrawn_ids"], [])
        source = payload["items"][0]
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        before_image_version = int(source["image_version_no"])
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.update_product(
                connection,
                source["id"],
                {
                    "image_url": "https://example.com/images/pending-professional.jpg",
                    "image_gallery_json": json.dumps(["https://example.com/images/pending-professional.jpg"]),
                },
                b_user["id"],
            )
        refreshed_source = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(refreshed_source["current_version_no"], source["source_version_no"])
        self.assertEqual(refreshed_source["image_version_no"], before_image_version + 1)
        source = catalog_db.planning_source_payloads(self.catalog_db_path, source["id"])[0]
        publication = self.planning_publication_payload(
            source,
            publication_id="PC-TEST-001",
            fixed_multiplier=4,
            supplier_coefficient=1,
            raw_price=600,
            operator_name="测试企划员",
        )
        protected_before = {
            field.key: refreshed_source.get(field.key)
            for field in catalog_db.PRODUCT_FIELDS
            if field.key not in catalog_db.PLANNING_PRODUCT_MUTABLE_FIELD_KEYS
        }
        forbidden_source_changes = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(
                dict(
                    publication,
                    publication_id="PC-TEST-FORBIDDEN-SOURCE",
                    style_code="FORGED-STYLE",
                    tax_included_price=1,
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(forbidden_source_changes["status"].startswith("400"))
        self.assertIn("不允许回传字段", forbidden_source_changes["body"].decode("utf-8"))
        unchanged = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(unchanged["style_code"], source["style_code"])
        self.assertEqual(unchanged["tax_included_price"], source["tax_included_price"])
        callback_tampering = (
            ("product-id", {"source_product_id": source["id"] + 999}, "400", "来源商品 ID"),
            ("style-code", {"source_style_code": "FORGED-STYLE"}, "400", "款号"),
            ("style-color", {"source_style_color": "FORGED-COLOR"}, "400", "款色"),
            ("cost", {"source_cost": float(source["tax_included_price"]) + 1}, "409", "含税成本"),
            ("request", {"planning_request_no": 999}, "409", "企划批次"),
        )
        for suffix, changes, expected_status, expected_message in callback_tampering:
            with self.subTest(callback_tampering=suffix):
                tampered = dict(publication, publication_id=f"PC-TAMPER-{suffix}", **changes)
                tampered_response = self.wsgi_request(
                    app,
                    f"/api/internal/planning/products/{source['id']}/price-publication",
                    method="POST",
                    body=json.dumps(tampered).encode(),
                    content_type="application/json",
                    authorization="Bearer planning-secret",
                )
                self.assertTrue(tampered_response["status"].startswith(expected_status))
                self.assertIn(expected_message, tampered_response["body"].decode("utf-8"))
        unchanged_after_tampering = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(unchanged_after_tampering["style_code"], source["style_code"])
        self.assertEqual(unchanged_after_tampering["tax_included_price"], source["tax_included_price"])
        fractional = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(dict(publication, publication_id="PC-TEST-FRACTION", launch_price=599.5)).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(fractional["status"].startswith("400"))
        self.assertIn("必须是大于 0 的整数", fractional["body"].decode("utf-8"))
        stale_version = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(
                dict(
                    publication,
                    publication_id="PC-TEST-STALE-VERSION",
                    source_version_no=int(source["source_version_no"]) + 1,
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(stale_version["status"].startswith("409"))
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(publication).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        published_product = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(published_product["launch_price"], 599)
        self.assertEqual(published_product["launch_channel"], "唯品")
        self.assertEqual(published_product["category"], "连衣裙")
        protected_after = {
            field.key: published_product.get(field.key)
            for field in catalog_db.PRODUCT_FIELDS
            if field.key not in catalog_db.PLANNING_PRODUCT_MUTABLE_FIELD_KEYS
        }
        self.assertEqual(protected_after, protected_before)
        retry = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(publication).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertEqual(json.loads(retry["body"])["status"], "already_published")
        stale = dict(publication, publication_id="PC-TEST-002")
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(stale).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(json.loads(response["body"])["status"], "already_published")

        completed_product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "published"
        )
        rejected_completed = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{completed_product['id']}/price-publication",
            method="POST",
            body=json.dumps(
                self.planning_publication_payload(
                    completed_product,
                    publication_id="PC-COMPLETED-001",
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(rejected_completed["status"].startswith("400"))
        self.assertIn("只支持处于", rejected_completed["body"].decode("utf-8"))

    def test_internal_planning_api_accepts_large_known_id_payloads_by_post(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        product = next(item for item in catalog_db.list_products(self.catalog_db_path))
        body = json.dumps({"known_ids": [product["id"], 999999]}).encode("utf-8")
        response = self.wsgi_request(
            app,
            "/api/internal/planning/products",
            method="POST",
            body=body,
            content_type="application/json",
            authorization="Bearer planning-secret",
        )

        self.assertTrue(response["status"].startswith("200"))
        payload = json.loads(response["body"].decode("utf-8"))
        self.assertEqual(payload["source"], "cangbaoge")
        self.assertTrue(any(item["id"] == product["id"] for item in payload["image_updates"]))

    def test_catalog_style_publication_is_atomic_across_all_colors(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        a_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["department"] == "A")
        product_ids = []
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            for color in ("ATOMIC-黑", "ATOMIC-白"):
                product_id = catalog_db.create_product(
                    connection,
                    {
                        "season_year": "2026秋冬",
                        "style_code": "ATOMIC-STYLE",
                        "style_color": color,
                        "product_name": "整款原子回传测试",
                        "supplier": "原子回传供应商",
                        "tax_included_price": 150,
                        "image_url": f"https://example.com/{color}.jpg",
                    },
                    int(a_user["id"]),
                    "A",
                )
                connection.execute("UPDATE products SET status = 'pending' WHERE id = ?", (product_id,))
                product_ids.append(product_id)
        sources = [catalog_db.planning_source_payloads(self.catalog_db_path, product_id)[0] for product_id in product_ids]
        publications = [
            self.planning_publication_payload(
                source,
                publication_id=f"PC-ATOMIC-{source['id']}",
                category="其他",
                launch_channel="天猫",
                launch_price=599,
            )
            for source in sources
        ]

        incomplete = self.wsgi_request(
            app,
            "/api/internal/planning/style-publications",
            method="POST",
            body=json.dumps({"style_code": "ATOMIC-STYLE", "publications": publications[:1]}).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(incomplete["status"].startswith("400"))
        self.assertIn("未纳入回传", incomplete["body"].decode("utf-8"))

        inconsistent = self.wsgi_request(
            app,
            "/api/internal/planning/style-publications",
            method="POST",
            body=json.dumps(
                {
                    "style_code": "ATOMIC-STYLE",
                    "publications": [publications[0], dict(publications[1], launch_price=609)],
                }
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(inconsistent["status"].startswith("400"))
        self.assertIn("同款各颜色", inconsistent["body"].decode("utf-8"))

        invalid_publications = [dict(publications[0]), dict(publications[1], source_cost=151)]
        failed = self.wsgi_request(
            app,
            "/api/internal/planning/style-publications",
            method="POST",
            body=json.dumps({"style_code": "ATOMIC-STYLE", "publications": invalid_publications}).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(failed["status"].startswith("409"))
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            publication_count = connection.execute(
                "SELECT COUNT(*) FROM planning_publications WHERE product_id IN (?, ?)",
                product_ids,
            ).fetchone()[0]
        self.assertEqual(publication_count, 0)
        self.assertTrue(all(catalog_db.get_product(self.catalog_db_path, product_id)["launch_price"] in (None, 0) for product_id in product_ids))

        published = self.wsgi_request(
            app,
            "/api/internal/planning/style-publications",
            method="POST",
            body=json.dumps({"style_code": "ATOMIC-STYLE", "publications": publications}).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(published["status"].startswith("200"))
        published_payload = json.loads(published["body"])
        self.assertEqual(published_payload["count"], 2)
        self.assertEqual({item["status"] for item in published_payload["results"]}, {"published"})
        self.assertTrue(all(catalog_db.get_product(self.catalog_db_path, product_id)["launch_price"] == 599 for product_id in product_ids))

    def test_single_publish_submits_every_color_of_style_once(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        sources = [
            {
                "id": product_id,
                "style_code": "STYLE-ALL-COLORS",
                "style_color": color,
                "product_name": "同款全部颜色回传",
                "season_year": "2026秋冬",
                "supplier": "同款供应商",
                "category": "其他",
                "actual_cost": 150,
                "tax_included_price": 150,
                "image_url": f"https://example.com/{color}.jpg",
                "status": "pending",
                "lifecycle_status": "active",
                "source_version_no": 1,
                "planning_request_no": 0,
                "planning_reentry_state": "initial",
            }
            for product_id, color in ((8601, "黑"), (8602, "白"), (8603, "红"))
        ]
        planning_db.upsert_source_products(self.planning_db_path, sources)
        records = [planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员") for source in sources]
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed', category = '其他', channel = '天猫', launch_price = 599 WHERE style_code = ?",
                ("STYLE-ALL-COLORS",),
            )
        records = [planning_db.get_pricing_record(self.planning_db_path, record["id"]) for record in records]
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        planner_cookie = self.login_cookie(app, "planner")
        response_body = json.dumps(
            {
                "status": "published",
                "style_code": "STYLE-ALL-COLORS",
                "count": 3,
                "results": [
                    {
                        "status": "published",
                        "source_product_id": int(record["source_product_id"]),
                        "planning_request_no": 0,
                    }
                    for record in records
                ],
            }
        ).encode("utf-8")
        with patch("planning_center.web.urlopen", return_value=io.BytesIO(response_body)) as mocked_urlopen:
            response = self.wsgi_request(
                app,
                f"/pricing/{records[0]['id']}/publish",
                method="POST",
                cookie=planner_cookie,
            )

        self.assertTrue(response["status"].startswith("302"))
        self.assertEqual(mocked_urlopen.call_count, 1)
        request = mocked_urlopen.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/api/internal/planning/style-publications"))
        request_payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request_payload["style_code"], "STYLE-ALL-COLORS")
        self.assertEqual({item["source_product_id"] for item in request_payload["publications"]}, {8601, 8602, 8603})
        self.assertEqual(
            {planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"] for record in records},
            {"published"},
        )

    def prepare_reduced_color_style(self, *, removed_status="confirmed", lifecycle="deleted"):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        a_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["department"] == "A")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            product_ids = []
            for color in ("880", "770", "220"):
                product_id = catalog_db.create_product(
                    connection,
                    {
                        "season_year": "2026秋冬", "style_code": "REDUCED-COLORS",
                        "style_color": f"REDUCED-COLORS-{color}", "product_name": "删减颜色测试大衣",
                        "supplier": "删色供应商", "tax_included_price": 580,
                        "image_url": f"https://example.com/{color}.jpg",
                    },
                    int(a_user["id"]), "A",
                )
                connection.execute("UPDATE products SET status = 'pending' WHERE id = ?", (product_id,))
                product_ids.append(product_id)
        sources = [catalog_db.planning_source_payloads(self.catalog_db_path, product_id)[0] for product_id in product_ids]
        planning_db.synchronize_source_products(self.planning_db_path, sources)
        records = [planning_db.create_pricing_record(self.planning_db_path, source, "初审员") for source in sources]
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET status = 'confirmed', category = '其他', channel = '天猫', launch_price = 2099")
            connection.execute("UPDATE pricing_records SET status = ? WHERE id = ?", (removed_status, records[2]["id"]))
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.change_product_lifecycle(connection, sources[2]["id"], lifecycle, int(a_user["id"]), "测试删减颜色", "三色减为两色")
        catalog_app = CatalogApplication(self.catalog_db_path, Path(self.temp.name) / "uploads", planning_api_token="planning-secret")
        sync = self.wsgi_request(
            catalog_app, "/api/internal/planning/products?" + urlencode({"known_ids": ",".join(map(str, product_ids))}),
            authorization="Bearer planning-secret",
        )
        self.assertTrue(sync["status"].startswith("200"))
        sync_payload = json.loads(sync["body"])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        items, withdrawn_ids, image_updates = app.catalog_sync_details(sync_payload)
        planning_db.synchronize_source_products(self.planning_db_path, items, withdrawn_ids=withdrawn_ids, image_updates=image_updates)
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, sources[2]["id"])["lifecycle_status"], "withdrawn")
        return app, catalog_app, sources, records

    def reduced_color_publication_fixture(self, *, removed_status="confirmed", lifecycle="deleted", batch=False):
        app, catalog_app, sources, records = self.prepare_reduced_color_style(removed_status=removed_status, lifecycle=lifecycle)
        product_ids = [source["id"] for source in sources]
        cookie = self.login_cookie(app, "planner")
        before = {source["id"]: catalog_db.get_product(self.catalog_db_path, source["id"]) for source in sources}
        removed_record_before = planning_db.get_pricing_record(self.planning_db_path, records[2]["id"])
        calls = []

        def publish_to_catalog(request, timeout):
            self.assertTrue(request.full_url.endswith("/api/internal/planning/style-publications"))
            payload = json.loads(request.data)
            calls.append(payload)
            response = self.wsgi_request(catalog_app, "/api/internal/planning/style-publications", method="POST", body=request.data, content_type="application/json", authorization="Bearer planning-secret")
            self.assertTrue(response["status"].startswith("200"), response["body"].decode())
            return io.BytesIO(response["body"])

        with patch("planning_center.web.urlopen", side_effect=publish_to_catalog):
            if batch:
                response = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({"batch_action": "publish", "selection_scope": "filtered", "status": "confirmed", "search": "REDUCED-COLORS"}).encode(), cookie=cookie)
            else:
                response = self.wsgi_request(app, f"/pricing/{records[0]['id']}/publish", method="POST", cookie=cookie)
        self.assertTrue(response["status"].startswith("302"))
        location = unquote(dict(response["headers"])["Location"])
        self.assertNotIn("error=", location)
        self.assertEqual(len(calls), 1)
        self.assertEqual({item["source_product_id"] for item in calls[0]["publications"]}, set(product_ids[:2]))
        for source, record in zip(sources[:2], records[:2]):
            self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "published")
            after = catalog_db.get_product(self.catalog_db_path, source["id"])
            self.assertEqual((after["launch_price"], after["launch_channel"], after["category"]), (2099, "天猫", "其他"))
            for key in ("style_code", "style_color", "tax_included_price", "image_url", "supplier", "season_year", "product_name"):
                self.assertEqual(after[key], before[source["id"]][key])
        self.assertEqual(catalog_db.get_product(self.catalog_db_path, sources[2]["id"]), before[sources[2]["id"]])
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[2]["id"]), removed_record_before)

    def test_deleted_color_does_not_block_remaining_style_publication(self):
        self.reduced_color_publication_fixture()

    def test_deleted_unreviewed_color_does_not_block_remaining_style_publication(self):
        self.reduced_color_publication_fixture(removed_status="suggested")

    def test_archived_color_does_not_block_filtered_batch_style_publication(self):
        self.reduced_color_publication_fixture(lifecycle="archived", batch=True)

    def test_active_color_without_pricing_still_blocks_whole_style(self):
        app, _, sources, records = self.prepare_reduced_color_style()
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("DELETE FROM pricing_records WHERE id = ?", (records[1]["id"],))
        with patch("planning_center.web.urlopen") as remote:
            with self.assertRaisesRegex(ValueError, "尚未生成定价记录"):
                app.publish_pricing_style(records[0], {"display_name": "初审员"})
        remote.assert_not_called()
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["status"], "confirmed")

    def test_active_unreviewed_color_still_blocks_whole_style(self):
        app, _, sources, records = self.prepare_reduced_color_style()
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET status = 'review_pending' WHERE id = ?", (records[1]["id"],))
        with patch("planning_center.web.urlopen") as remote:
            with self.assertRaisesRegex(ValueError, "尚未完成复核"):
                app.publish_pricing_style(records[0], {"display_name": "初审员"})
        remote.assert_not_called()

    def test_withdrawn_color_cannot_publish_via_stale_link_or_payload(self):
        app, _, _, records = self.prepare_reduced_color_style()
        user = {"display_name": "初审员"}
        before = planning_db.get_pricing_record(self.planning_db_path, records[2]["id"])
        with patch("planning_center.web.urlopen") as remote:
            for operation in (app.publish_pricing_style, app.pricing_publication_payload):
                with self.subTest(operation=operation.__name__):
                    with self.assertRaisesRegex(ValueError, "已退出当前上新审核范围"):
                        operation(records[2], user)
        remote.assert_not_called()
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[2]["id"]), before)

    def test_restored_color_must_rejoin_whole_style_review(self):
        app, _, sources, records = self.prepare_reduced_color_style(removed_status="suggested")
        # A subsequent eligible sync restores this same stable source ID.
        planning_db.synchronize_source_products(self.planning_db_path, [sources[2]])
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, sources[2]["id"])["lifecycle_status"], "active")
        with patch("planning_center.web.urlopen") as remote:
            with self.assertRaisesRegex(ValueError, "尚未完成复核"):
                app.publish_pricing_style(records[0], {"display_name": "初审员"})
        remote.assert_not_called()

    def test_sync_repairs_legacy_partial_publication_states(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        approved_source = {
            "id": 8701,
            "style_code": "LEGACY-BATCH",
            "style_color": "LEGACY-BATCH-黑",
            "product_name": "旧批次待回传",
            "season_year": "2026秋冬",
            "supplier": "历史兼容供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/legacy-batch.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "planning_request_no": 0,
            "planning_reentry_state": "initial",
        }
        acknowledged_source = dict(
            approved_source,
            id=8702,
            style_code="LEGACY-ACK",
            style_color="LEGACY-ACK-红",
            product_name="已写入未确认",
            image_url="https://example.com/legacy-ack.jpg",
        )
        planning_db.upsert_source_products(self.planning_db_path, [approved_source, acknowledged_source])
        approved_record = planning_db.create_pricing_record(self.planning_db_path, approved_source, "商品部企划员")
        acknowledged_record = planning_db.create_pricing_record(self.planning_db_path, acknowledged_source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'conflict', channel = '天猫', launch_price = 599 WHERE id IN (?, ?)",
                (approved_record["id"], acknowledged_record["id"]),
            )

        approved_sync = dict(
            approved_source,
            source_version_no=2,
            planning_request_no=1,
            planning_reentry_state="approved",
            planning_reentry_reason="manual_revision",
        )
        acknowledged_sync = dict(
            acknowledged_source,
            source_version_no=2,
            planning_last_publication_id="CATALOG-LEGACY-ACK",
            planning_last_publication_request_no=0,
            planning_last_publication_category="其他",
            planning_last_publication_channel="天猫",
            planning_last_publication_price=599,
        )
        result = planning_db.synchronize_source_products(
            self.planning_db_path,
            [approved_sync],
            image_updates=[acknowledged_sync],
        )

        repaired_batch = planning_db.get_pricing_record(self.planning_db_path, approved_record["id"])
        repaired_ack = planning_db.get_pricing_record(self.planning_db_path, acknowledged_record["id"])
        self.assertEqual(repaired_batch["status"], "confirmed")
        self.assertEqual(repaired_batch["planning_request_no"], 1)
        self.assertEqual(repaired_batch["source_version_no"], 2)
        self.assertEqual(repaired_ack["status"], "published")
        self.assertEqual(result["publication_requests_rebased"], 1)
        self.assertEqual(result["publications_acknowledged"], 1)

    def test_planning_sync_uses_json_post_for_large_source_history(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        response_payload = json.dumps(
            {
                "source": "cangbaoge",
                "items": [],
                "withdrawn_ids": [],
                "image_updates": [],
                "workflow_gate": True,
                "image_gate": True,
                "cost_gate": True,
                "workflow_gate_status": "pending",
                "required_source_fields": ["season_year", "style_code", "style_color", "product_name", "supplier"],
                "eligibility_gate_version": 3,
            }
        ).encode("utf-8")

        with patch("planning_center.web.urlopen", return_value=io.BytesIO(response_payload)) as mocked_urlopen:
            app.fetch_catalog_products(list(range(1, 1002)))

        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "http://catalog.test/api/internal/planning/products")
        self.assertEqual(len(json.loads(request.data.decode("utf-8"))["known_ids"]), 1001)

    def test_internal_planning_image_api_serves_pending_product_media(self):
        upload_dir = Path(self.temp.name) / "uploads"
        upload_dir.mkdir()
        image_bytes = b"\x89PNG\r\n\x1a\nplanning-image"
        (upload_dir / "planning-test.png").write_bytes(image_bytes)
        product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_url = ? WHERE id = ?",
                ("/media/planning-test.png", product["id"]),
            )
        app = CatalogApplication(
            self.catalog_db_path,
            upload_dir,
            planning_api_token="planning-secret",
        )

        unauthorized = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{product['id']}/image",
        )
        self.assertTrue(unauthorized["status"].startswith("401"))
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{product['id']}/image",
            authorization="Bearer planning-secret",
        )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], image_bytes)
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/png")

    def test_internal_planning_image_api_uses_authenticated_source_hint_for_stale_product(self):
        upload_dir = Path(self.temp.name) / "uploads"
        upload_dir.mkdir()
        image_bytes = b"\x89PNG\r\n\x1a\nsource-hint-image"
        (upload_dir / "stale-planning.png").write_bytes(image_bytes)
        product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET lifecycle_status = 'archived', image_url = '' WHERE id = ?",
                (product["id"],),
            )
        app = CatalogApplication(
            self.catalog_db_path,
            upload_dir,
            planning_api_token="planning-secret",
        )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{product['id']}/image",
            authorization="Bearer planning-secret",
            planning_image_source="/media/stale-planning.png",
        )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], image_bytes)
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/png")

    def test_internal_planning_image_api_proxies_saved_external_image(self):
        product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        image_url = "http://image-host.test/styles/new-arrival.jpg"
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_url = ? WHERE id = ?",
                (image_url, product["id"]),
            )
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        image_bytes = b"external-catalog-image"

        class ExternalImageResponse(io.BytesIO):
            headers = {"Content-Type": "image/jpeg"}

            def geturl(self):
                return image_url

        with patch("catalog_backend.web.urlopen", return_value=ExternalImageResponse(image_bytes)) as mocked_urlopen:
            response = self.wsgi_request(
                app,
                f"/api/internal/planning/products/{product['id']}/image",
                authorization="Bearer planning-secret",
            )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], image_bytes)
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/jpeg")
        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, image_url)
        self.assertEqual(request.get_header("Accept"), "image/*")

    def test_internal_planning_image_api_sniffs_opaque_external_jpeg(self):
        product = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        image_url = "https://image-host.test/asset?id=professional-001"
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_url = ? WHERE id = ?",
                (image_url, product["id"]),
            )
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )

        class OpaqueImageResponse(io.BytesIO):
            headers = {"Content-Type": "application/octet-stream"}

            def geturl(self):
                return image_url

        with patch(
            "catalog_backend.web.urlopen",
            return_value=OpaqueImageResponse(b"\xff\xd8\xffopaque-jpeg"),
        ):
            response = self.wsgi_request(
                app,
                f"/api/internal/planning/products/{product['id']}/image",
                authorization="Bearer planning-secret",
            )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], b"\xff\xd8\xffopaque-jpeg")
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/jpeg")

    def test_planning_revision_publication_updates_same_catalog_product(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        initial = self.planning_publication_payload(
            source,
            publication_id="PC-REVISION-INITIAL",
            category="其他",
        )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(initial).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        first_published = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(first_published["status"], "pending")

        b_cookie = self.login_cookie(app, "b_editor")
        revision_request = self.wsgi_request(
            app,
            f"/products/{source['id']}/planning-revision",
            method="POST",
            cookie=b_cookie,
        )
        self.assertTrue(revision_request["status"].startswith("302"))
        requested = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(requested["planning_reentry_state"], "approved")
        self.assertEqual(requested["planning_reentry_reason"], "manual_revision")
        self.assertEqual(requested["planning_request_no"], 1)

        revision_source = catalog_db.planning_source_payloads(self.catalog_db_path, source["id"])[0]
        revision = self.planning_publication_payload(
            revision_source,
            publication_id="PC-REVISION-SECOND",
            category="连衣裙",
            launch_channel="天猫",
            launch_price=629,
        )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(revision).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        updated = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["current_version_no"], first_published["current_version_no"] + 1)
        self.assertEqual(updated["category"], "连衣裙")
        self.assertEqual(updated["launch_channel"], "天猫")
        self.assertEqual(updated["launch_price"], 629)
        self.assertEqual(updated["planning_reentry_state"], "initial")
        self.assertEqual(updated["planning_request_no"], 1)
        self.assertEqual(updated["workflow_restart_required"], 0)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            publications = connection.execute(
                "SELECT publication_id, planning_request_no FROM planning_publications WHERE product_id = ? ORDER BY id",
                (source["id"],),
            ).fetchall()
        self.assertEqual(
            [(row["publication_id"], row["planning_request_no"]) for row in publications],
            [("PC-REVISION-INITIAL", 0), ("PC-REVISION-SECOND", 1)],
        )

    def test_recalled_catalog_product_requires_b_decision_before_planning_sync(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        publication = self.planning_publication_payload(
            source,
            publication_id="PC-RECALL-GATE-INITIAL",
            category="其他",
        )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(publication).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.change_product_status(
                connection,
                source["id"],
                "published",
                b_user["id"],
                "确认资料齐全，提交运营部",
                "回归测试发布。",
            )
            catalog_db.change_product_status(
                connection,
                source["id"],
                "pending",
                b_user["id"],
                "召回到 A/B 协作",
                "仅修改非企划字段。",
            )
        recalled = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(recalled["planning_reentry_state"], "decision_pending")

        blocked = self.wsgi_request(
            app,
            f"/api/internal/planning/products?known_ids={source['id']}",
            authorization="Bearer planning-secret",
        )
        blocked_payload = json.loads(blocked["body"])
        self.assertNotIn(source["id"], {item["id"] for item in blocked_payload["items"]})
        self.assertIn(source["id"], blocked_payload["withdrawn_ids"])

        b_cookie = self.login_cookie(app, "b_editor")
        decision_page = self.wsgi_request(
            app,
            "/products?marker=planning_reentry",
            cookie=b_cookie,
        )
        decision_page_body = decision_page["body"].decode("utf-8")
        self.assertIn("重回企划判断", decision_page_body)
        self.assertIn("批量企划判断", decision_page_body)
        self.assertIn('class="export-menu export-menu-compact products-bulk-planning-menu"', decision_page_body)
        self.assertIn(".products-list-control-bar {\n      position: relative;\n      z-index: 10;", decision_page_body)
        self.assertIn("批量重回企划", decision_page_body)
        self.assertIn("批量不回企划", decision_page_body)
        self.assertLess(decision_page_body.index("批量召回"), decision_page_body.index("批量重回企划"))
        self.assertLess(decision_page_body.index("批量重回企划"), decision_page_body.index("批量不回企划"))
        self.assertIn('value="submit_to_planning_selected"', decision_page_body)
        self.assertIn('value="skip_planning_selected"', decision_page_body)
        self.assertIn("提交企划", decision_page_body)
        self.assertIn("无需重走", decision_page_body)
        decision_response = self.wsgi_request(
            app,
            f"/products/{source['id']}/planning-reentry",
            method="POST",
            body=urlencode({"decision": "approve"}).encode(),
            cookie=b_cookie,
        )
        self.assertTrue(decision_response["status"].startswith("302"))
        approved = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(approved["planning_reentry_state"], "approved")
        allowed = self.wsgi_request(
            app,
            "/api/internal/planning/products",
            authorization="Bearer planning-secret",
        )
        allowed_payload = json.loads(allowed["body"])
        self.assertIn(source["id"], {item["id"] for item in allowed_payload["items"]})

    def test_recalled_catalog_product_marked_skip_cannot_receive_planning_callback(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.change_product_status(
                connection,
                source["id"],
                "published",
                b_user["id"],
                "确认资料齐全，提交运营部",
                "回归测试发布。",
            )
            catalog_db.change_product_status(
                connection,
                source["id"],
                "pending",
                b_user["id"],
                "召回到 A/B 协作",
                "回归测试召回。",
            )
            catalog_db.decide_planning_reentry(connection, source["id"], "skip", b_user["id"])
        skipped = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(skipped["planning_reentry_state"], "not_required")
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(
                self.planning_publication_payload(
                    skipped,
                    publication_id="PC-RECALL-GATE-SKIPPED",
                    category="其他",
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("400"))
        self.assertIn("尚未由商品部确认", response["body"].decode("utf-8"))

    def test_approved_reentry_sync_starts_one_new_pricing_revision(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 5910,
            "style_code": "REENTRY-5910",
            "style_color": "REENTRY-5910-黑",
            "product_name": "召回重走企划测试款",
            "season_year": "2026秋冬",
            "supplier": "召回测试供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/images/reentry-5910.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "image_version_no": 1,
            "planning_request_no": 0,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        published = planning_db.create_pricing_record(self.planning_db_path, source, "首次企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'published', published_at = ? WHERE id = ?",
                (planning_db.utc_now(), published["id"]),
            )
            connection.execute(
                "UPDATE source_products SET status = 'published', lifecycle_status = 'withdrawn' WHERE id = ?",
                (source["id"],),
            )

        approved_reentry = dict(
            source,
            planning_reentry_state="approved",
            planning_reentry_reason="recall",
            planning_request_no=1,
            updated_at="2026-09-21T10:00:00Z",
        )
        result = planning_db.synchronize_source_products(self.planning_db_path, [approved_reentry])

        self.assertEqual(result["synced"], 1)
        self.assertEqual(result["revisions_started"], 1)
        records = planning_db.list_pricing_records(self.planning_db_path)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["status"], "suggested")
        self.assertEqual(records[1]["status"], "published")
        self.assertEqual(
            planning_db.get_source_product(self.planning_db_path, source["id"])["lifecycle_status"],
            "active",
        )

        # The next automatic/manual sync must be idempotent while the new
        # revision is still in progress.
        second_result = planning_db.synchronize_source_products(self.planning_db_path, [approved_reentry])
        self.assertNotIn("revisions_started", second_result)
        self.assertEqual(len(planning_db.list_pricing_records(self.planning_db_path)), 2)

    def test_planning_sync_rejects_recalled_item_without_b_decision(self):
        source = {
            "id": 5911,
            "style_code": "REENTRY-5911",
            "style_color": "REENTRY-5911-黑",
            "product_name": "未判定召回款",
            "season_year": "2026秋冬",
            "supplier": "召回测试供应商",
            "tax_included_price": 150,
            "image_url": "https://example.com/images/reentry-5911.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "planning_reentry_state": "decision_pending",
            "source_version_no": 1,
        }
        result = planning_db.synchronize_source_products(self.planning_db_path, [source])
        self.assertEqual(result["synced"], 0)
        self.assertEqual(result["rejected"], 1)
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, source["id"]))

    def test_catalog_cost_change_after_publication_waits_for_b_decision(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(
            item for item in catalog_db.planning_source_payloads(self.catalog_db_path)
            if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.publish_planning_price(
                connection,
                source["id"],
                self.planning_publication_payload(
                    source,
                    publication_id="PC-COST-DECISION-INITIAL",
                    category="其他",
                ),
                catalog_db.get_or_create_planning_service_user(connection),
            )
        a_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "a_editor")
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.update_product(
                connection,
                source["id"],
                {"tax_included_price": 180},
                a_user["id"],
            )
        changed = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(changed["planning_reentry_state"], "decision_pending")
        self.assertEqual(changed["planning_reentry_reason"], "cost_change")
        self.assertEqual(changed["planning_request_no"], 0)
        blocked_payload = json.loads(
            self.wsgi_request(
                app,
                "/api/internal/planning/products",
                authorization="Bearer planning-secret",
            )["body"]
        )
        self.assertNotIn(source["id"], {item["id"] for item in blocked_payload["items"]})

        b_cookie = self.login_cookie(app, "b_editor")
        detail = self.wsgi_request(app, f"/products/{source['id']}", cookie=b_cookie)["body"].decode("utf-8")
        self.assertIn("含税成本变动后的企划判定", detail)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.decide_planning_reentry(connection, source["id"], "skip", b_user["id"])
        skipped = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(skipped["planning_reentry_state"], "not_required")
        self.assertEqual(skipped["planning_request_no"], 0)

        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.update_product(
                connection,
                source["id"],
                {"tax_included_price": 190},
                a_user["id"],
            )
            catalog_db.decide_planning_reentry(connection, source["id"], "approve", b_user["id"])
        approved = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(approved["planning_reentry_state"], "approved")
        self.assertEqual(approved["planning_request_no"], 1)
        allowed = catalog_db.planning_source_payloads(self.catalog_db_path, source["id"])
        self.assertEqual(len(allowed), 1)
        self.assertEqual(allowed[0]["tax_included_price"], 190)
        self.assertEqual(allowed[0]["planning_request_no"], 1)

    def test_catalog_ab_product_requires_b_to_start_one_revision_batch(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(item for item in catalog_db.planning_source_payloads(self.catalog_db_path))
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.publish_planning_price(
                connection,
                source["id"],
                self.planning_publication_payload(
                    source,
                    publication_id="PC-MANUAL-REVISION-INITIAL",
                    category="其他",
                ),
                catalog_db.get_or_create_planning_service_user(connection),
            )
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        b_cookie = self.login_cookie(app, "b_editor")
        list_page = self.wsgi_request(app, "/products", cookie=b_cookie)["body"].decode("utf-8")
        self.assertIn(f'formaction="/products/{source["id"]}/planning-revision"', list_page)
        self.assertIn("批量二次企划", list_page)
        self.assertNotIn("批量发起二次企划", list_page)

        response = self.wsgi_request(
            app,
            "/products/bulk",
            method="POST",
            body=urlencode(
                {
                    "product_ids": str(source["id"]),
                    "bulk_action": "request_planning_revision_selected",
                    "return_to": "/products",
                }
            ).encode(),
            cookie=b_cookie,
        )
        self.assertTrue(response["status"].startswith("302"))
        requested = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(requested["planning_reentry_state"], "approved")
        self.assertEqual(requested["planning_request_no"], 1)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            self.assertEqual(
                catalog_db.request_planning_revision(connection, source["id"], int(b_user["id"])),
                1,
            )
        self.assertEqual(catalog_db.get_product(self.catalog_db_path, source["id"])["planning_request_no"], 1)

        a_cookie = self.login_cookie(app, "a_editor")
        forbidden = self.wsgi_request(
            app,
            f"/products/{source['id']}/planning-revision",
            method="POST",
            cookie=a_cookie,
        )
        self.assertTrue(forbidden["status"].startswith("403"))

    def test_only_b_department_can_see_or_use_planning_connection_actions(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(item for item in catalog_db.planning_source_payloads(self.catalog_db_path))
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.publish_planning_price(
                connection,
                source["id"],
                self.planning_publication_payload(
                    source,
                    publication_id="PC-B-ONLY-INITIAL",
                    category="其他",
                ),
                catalog_db.get_or_create_planning_service_user(connection),
            )
            b_user = next(
                user
                for user in catalog_db.list_users(self.catalog_db_path)
                if user["username"] == "b_editor"
            )
            catalog_db.change_product_status(
                connection,
                source["id"],
                "published",
                b_user["id"],
                "确认资料齐全，提交运营部",
                "回归测试发布。",
            )
            catalog_db.change_product_status(
                connection,
                source["id"],
                "pending",
                b_user["id"],
                "召回到 A/B 协作",
                "回归测试召回。",
            )

        catalog_db.create_user(
            self.catalog_db_path,
            "executive_test",
            "管理层测试",
            "EXECUTIVE",
            "demo123",
            must_change_password=False,
        )
        catalog_db.create_user(
            self.catalog_db_path,
            "design_test",
            "美工部测试",
            "DESIGN",
            "demo123",
            must_change_password=False,
        )

        b_page = self.wsgi_request(
            app,
            "/products?marker=planning_reentry",
            cookie=self.login_cookie(app, "b_editor"),
        )["body"].decode("utf-8")
        self.assertIn('value="submit_to_planning_selected"', b_page)
        self.assertIn('value="skip_planning_selected"', b_page)
        self.assertIn('value="request_planning_revision_selected"', b_page)
        self.assertIn(f'formaction="/products/{source["id"]}/planning-reentry"', b_page)

        planning_bulk_actions = (
            "submit_to_planning_selected",
            "skip_planning_selected",
            "request_planning_revision_selected",
        )
        for username in (
            "a_editor",
            "c_viewer",
            "admin_reviewer",
            "executive_test",
            "design_test",
        ):
            with self.subTest(username=username):
                cookie = self.login_cookie(app, username)
                list_page = self.wsgi_request(app, "/products", cookie=cookie)["body"].decode("utf-8")
                self.assertNotIn('value="submit_to_planning_selected"', list_page)
                self.assertNotIn('value="skip_planning_selected"', list_page)
                self.assertNotIn('value="request_planning_revision_selected"', list_page)
                self.assertNotIn(f'formaction="/products/{source["id"]}/planning-reentry"', list_page)
                self.assertNotIn(f'formaction="/products/{source["id"]}/planning-revision"', list_page)

                detail_page = self.wsgi_request(
                    app,
                    f"/products/{source['id']}",
                    cookie=cookie,
                )["body"].decode("utf-8")
                self.assertNotIn(f'action="/products/{source["id"]}/planning-reentry"', detail_page)
                self.assertNotIn(f'action="/products/{source["id"]}/planning-revision"', detail_page)

                for endpoint in ("planning-reentry", "planning-revision"):
                    response = self.wsgi_request(
                        app,
                        f"/products/{source['id']}/{endpoint}",
                        method="POST",
                        body=urlencode({"decision": "approve"}).encode(),
                        cookie=cookie,
                    )
                    self.assertTrue(response["status"].startswith("403"))

                for action in planning_bulk_actions:
                    response = self.wsgi_request(
                        app,
                        "/products/bulk",
                        method="POST",
                        body=urlencode(
                            {
                                "product_ids": str(source["id"]),
                                "bulk_action": action,
                                "return_to": "/products",
                            }
                        ).encode(),
                        cookie=cookie,
                    )
                    self.assertTrue(response["status"].startswith("403"))

        unchanged = catalog_db.get_product(self.catalog_db_path, source["id"])
        self.assertEqual(unchanged["planning_reentry_state"], "decision_pending")
        self.assertEqual(unchanged["planning_request_no"], 0)

    def test_tmall_official_channel_is_accepted_by_catalog_callback(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        source = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{source['id']}/price-publication",
            method="POST",
            body=json.dumps(
                self.planning_publication_payload(
                    source,
                    publication_id="PC-TMALL-OFFICIAL-CHANNEL",
                    category="其他",
                    launch_channel="天猫官",
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(catalog_db.get_product(self.catalog_db_path, source["id"])["launch_channel"], "天猫官")

    def test_existing_planning_database_adds_five_standard_channels_in_business_order(self):
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("DELETE FROM channel_options WHERE name IN ('天猫官', '天猫奥')")
            connection.execute("UPDATE channel_options SET sort_order = 20 WHERE name = '唯品'")
            connection.execute("UPDATE channel_options SET sort_order = 30 WHERE name = '同款'")

        planning_db.init_db(self.planning_db_path)

        channels = planning_db.list_channel_options(self.planning_db_path, enabled_only=True)
        self.assertEqual(
            [item["name"] for item in channels[:5]],
            ["天猫", "天猫官", "天猫奥", "唯品", "同款"],
        )
        planning_db.init_db(self.planning_db_path)
        self.assertEqual(
            [item["name"] for item in planning_db.list_channel_options(self.planning_db_path, enabled_only=True)[:5]],
            ["天猫", "天猫官", "天猫奥", "唯品", "同款"],
        )

    def test_catalog_image_gate_and_image_only_refresh_preserve_workflow(self):
        catalog_app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        pending = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_url = '', image_gallery_json = '[]' WHERE id = ?",
                (pending["id"],),
            )
        response = self.wsgi_request(
            catalog_app,
            "/api/internal/planning/products",
            authorization="Bearer planning-secret",
        )
        payload = json.loads(response["body"])
        self.assertTrue(payload["image_gate"])
        self.assertNotIn(pending["id"], {item["id"] for item in payload["items"]})
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_gallery_json = ?, image_url = '' WHERE id = ?",
                (json.dumps(["https://example.com/images/gallery-only.jpg"]), pending["id"]),
            )
        response = self.wsgi_request(
            catalog_app,
            "/api/internal/planning/products",
            authorization="Bearer planning-secret",
        )
        payload = json.loads(response["body"])
        gallery_only = next(item for item in payload["items"] if item["id"] == pending["id"])
        self.assertEqual(gallery_only["image_url"], "https://example.com/images/gallery-only.jpg")

        completed = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "published"
        )
        before = catalog_db.get_product(self.catalog_db_path, completed["id"])
        b_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "b_editor")
        changed = dict(before)
        changed["image_url"] = "https://example.com/images/professional-replacement.jpg"
        changed["image_gallery_json"] = json.dumps([changed["image_url"]])
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            catalog_db.update_product(connection, completed["id"], changed, b_user["id"])
        after = catalog_db.get_product(self.catalog_db_path, completed["id"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["current_version_no"], before["current_version_no"])
        self.assertEqual(after["c_published_version_no"], before["c_published_version_no"])
        self.assertEqual(after["revision_flag"], before["revision_flag"])
        self.assertEqual(after["image_version_no"], before["image_version_no"] + 1)
        c_formal_after_image = catalog_db.products_for_c_published_versions(self.catalog_db_path, [after])[0]
        self.assertEqual(c_formal_after_image["image_url"], changed["image_url"])

        response = self.wsgi_request(
            catalog_app,
            f"/api/internal/planning/products?known_ids={completed['id']}",
            authorization="Bearer planning-secret",
        )
        payload = json.loads(response["body"])
        update = next(item for item in payload["image_updates"] if item["id"] == completed["id"])
        self.assertEqual(update["image_url"], changed["image_url"])
        self.assertEqual(update["image_version_no"], after["image_version_no"])

        replacement_form = {
            "image_url": "https://example.com/images/professional-main.jpg",
            "image_gallery_existing__0": "https://example.com/images/snapshot.jpg",
            "image_gallery_manual__0": "https://example.com/images/snapshot.jpg",
        }
        catalog_app.apply_image_upload(
            replacement_form,
            {},
            existing_image_url="https://example.com/images/snapshot.jpg",
        )
        self.assertEqual(
            json.loads(replacement_form["image_gallery_json"]),
            ["https://example.com/images/professional-main.jpg"],
        )
        preserved_form = {}
        catalog_app.apply_image_upload(
            preserved_form,
            {},
            existing_image_url="https://example.com/images/professional-main.jpg",
            existing_image_gallery=json.dumps(
                [
                    "https://example.com/images/professional-main.jpg",
                    "https://example.com/images/detail.jpg",
                ]
            ),
        )
        self.assertEqual(
            json.loads(preserved_form["image_gallery_json"]),
            [
                "https://example.com/images/professional-main.jpg",
                "https://example.com/images/detail.jpg",
            ],
        )

        forbidden = dict(after, launch_price=999)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            with self.assertRaisesRegex(PermissionError, "上新价格只能由商品企划中心"):
                catalog_db.update_product(connection, completed["id"], forbidden, b_user["id"])

        a_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["username"] == "a_editor")
        forbidden_image = dict(after, image_url="https://example.com/images/a-cannot-replace.jpg")
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            with self.assertRaisesRegex(PermissionError, "图片只能由商品部"):
                catalog_db.update_product(connection, completed["id"], forbidden_image, a_user["id"])
        self.assertEqual(
            editable_field_keys_for_user(b_user, {**after, "status": "received"}),
            ("image_url",),
        )

    def test_catalog_planning_source_requires_positive_tax_included_price(self):
        app = CatalogApplication(
            self.catalog_db_path,
            Path(self.temp.name) / "uploads",
            planning_api_token="planning-secret",
        )
        pending = next(
            item for item in catalog_db.list_products(self.catalog_db_path) if item["status"] == "pending"
        )
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET image_url = ?, image_gallery_json = ?, tax_included_price = ? WHERE id = ?",
                ("https://example.com/images/cost-gate.jpg", "[]", 0, pending["id"]),
            )
        response = self.wsgi_request(
            app,
            f"/api/internal/planning/products?known_ids={pending['id']}",
            authorization="Bearer planning-secret",
        )
        payload = json.loads(response["body"])
        self.assertNotIn(pending["id"], {item["id"] for item in payload["items"]})
        self.assertIn(pending["id"], payload["withdrawn_ids"])
        self.assertTrue(payload["cost_gate"])
        rejected_publication = self.wsgi_request(
            app,
            f"/api/internal/planning/products/{pending['id']}/price-publication",
            method="POST",
            body=json.dumps(
                self.planning_publication_payload(
                    {**pending, "tax_included_price": 0},
                    publication_id="PC-COST-GATE-REJECTED",
                    category="其他",
                )
            ).encode(),
            content_type="application/json",
            authorization="Bearer planning-secret",
        )
        self.assertTrue(rejected_publication["status"].startswith("400"))
        self.assertIn("有效的含税采购成本", rejected_publication["body"].decode("utf-8"))

        with catalog_db.get_connection(self.catalog_db_path) as connection:
            connection.execute(
                "UPDATE products SET tax_included_price = ? WHERE id = ?",
                (188, pending["id"]),
            )
        response = self.wsgi_request(
            app,
            "/api/internal/planning/products",
            authorization="Bearer planning-secret",
        )
        payload = json.loads(response["body"])
        self.assertIn(pending["id"], {item["id"] for item in payload["items"]})

    def test_sync_requires_valid_catalog_cost_and_cleans_legacy_missing_cost(self):
        invalid = {
            "id": 4101,
            "style_code": "COST-GATE-INVALID",
            "style_color": "COST-GATE-INVALID-黑",
            "product_name": "缺少含税价款",
            "season_year": "2027秋冬",
            "supplier": "成本门槛供应商",
            "actual_cost": None,
            "tax_included_price": None,
            "image_url": "https://example.com/images/cost-gate-invalid.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        valid_tax_fallback = dict(
            invalid,
            id=4102,
            style_code="COST-GATE-FALLBACK",
            product_name="只有藏宝阁含税价款",
            tax_included_price=188,
        )
        planning_db.upsert_source_products(self.planning_db_path, [invalid])
        result = planning_db.synchronize_source_products(
            self.planning_db_path,
            [invalid, valid_tax_fallback],
        )
        self.assertEqual(result["synced"], 1)
        self.assertEqual(result["removed"], 1)
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, invalid["id"]))
        fallback = planning_db.get_source_product(self.planning_db_path, valid_tax_fallback["id"])
        self.assertEqual(fallback["actual_cost"], 188)

        actual_cost_only = dict(
            valid_tax_fallback,
            id=4103,
            style_code="COST-GATE-ACTUAL-ONLY",
            actual_cost=188,
            tax_included_price=None,
        )
        result = planning_db.synchronize_source_products(self.planning_db_path, [actual_cost_only])
        self.assertEqual(result["synced"], 0)
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, actual_cost_only["id"]))

        for invalid_cost in (0, -1, "not-a-number", "NaN", "Infinity"):
            item = dict(valid_tax_fallback, id=4200 + len(str(invalid_cost)), actual_cost=invalid_cost, tax_included_price=invalid_cost)
            self.assertFalse(planning_db.has_valid_source_cost(item))

    def test_sync_rechecks_every_admission_condition_before_insert(self):
        valid = {
            "id": 4300,
            "style_code": "STRICT-SYNC-VALID",
            "style_color": "STRICT-SYNC-VALID-黑",
            "product_name": "严格同步有效款",
            "season_year": "2026秋冬",
            "supplier": "严格同步供应商",
            "actual_cost": 188,
            "tax_included_price": 188,
            "image_url": "https://example.com/images/strict-sync.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        candidates = [
            valid,
            dict(valid, id=4302, style_code="STRICT-SYNC-NO-IMAGE", image_url="", image_gallery_json="[]"),
            dict(valid, id=4303, style_code="STRICT-SYNC-NO-COST", tax_included_price=None),
            dict(valid, id=4304, style_code="STRICT-SYNC-WRONG-STATUS", status="published"),
            dict(valid, id=4305, style_code="STRICT-SYNC-INACTIVE", lifecycle_status="withdrawn"),
            dict(valid, id=4306, style_code="STRICT-SYNC-RECALL-UNDECIDED", planning_reentry_state="decision_pending"),
            dict(valid, id=4307, season_year=""),
            dict(valid, id=4308, style_code=""),
            dict(valid, id=4309, style_color=""),
            dict(valid, id=4310, product_name=""),
            dict(valid, id=4311, supplier=""),
        ]

        result = planning_db.synchronize_source_products(self.planning_db_path, candidates)

        self.assertEqual(result["synced"], 1)
        self.assertEqual(result["rejected"], 10)
        self.assertEqual(
            [item["id"] for item in planning_db.list_source_products(self.planning_db_path)],
            [valid["id"]],
        )

    def test_large_strict_sync_is_idempotent_for_one_thousand_items(self):
        items = [
            {
                "id": 10000 + index,
                "style_code": f"BULK-{index:04d}",
                "style_color": f"BULK-{index:04d}-黑",
                "product_name": f"千条同步测试款 {index}",
                "season_year": "2026秋冬",
                "supplier": "批量同步供应商",
                "tax_included_price": 100 + (index % 50),
                "image_url": f"https://example.com/bulk/{index}.jpg",
                "status": "pending",
                "lifecycle_status": "active",
                "source_version_no": 1,
            }
            for index in range(1000)
        ]

        first = planning_db.synchronize_source_products(self.planning_db_path, items)
        second = planning_db.synchronize_source_products(self.planning_db_path, items)

        self.assertEqual(first, {"synced": 1000, "removed": 0, "withdrawn": 0})
        self.assertEqual(second, {"synced": 1000, "removed": 0, "withdrawn": 0})
        self.assertEqual(len(planning_db.list_source_products(self.planning_db_path)), 1000)
        self.assertEqual(planning_db.list_pricing_records(self.planning_db_path), [])

    def test_resync_rebases_active_pricing_record_when_only_source_version_changed(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4390,
            "style_code": "REBASE-4390",
            "style_color": "REBASE-4390-黑",
            "product_name": "版本对齐测试款",
            "season_year": "2026秋冬",
            "supplier": "对齐供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/rebase.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "image_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed' WHERE id = ?",
                (record["id"],),
            )

        refreshed = dict(
            source,
            source_version_no=2,
            image_version_no=2,
            image_url="https://example.com/rebase-professional.jpg",
            product_name="静默更新后的商品名称",
            season_year="2027春夏",
            supplier="静默更新后的供应商",
            updated_at="2026-09-21T10:00:00Z",
        )
        result = planning_db.synchronize_source_products(self.planning_db_path, [refreshed])

        self.assertEqual(result["rebased"], 1)
        unchanged_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(unchanged_record["source_version_no"], 2)
        self.assertEqual(unchanged_record["status"], "confirmed")
        self.assertEqual(unchanged_record["product_name"], source["product_name"])
        self.assertEqual(unchanged_record["season_year"], source["season_year"])
        self.assertEqual(unchanged_record["supplier"], source["supplier"])
        current_source = planning_db.get_source_product(self.planning_db_path, source["id"])
        self.assertEqual(current_source["product_name"], refreshed["product_name"])
        self.assertEqual(current_source["season_year"], refreshed["season_year"])
        self.assertEqual(current_source["supplier"], refreshed["supplier"])
        self.assertEqual(current_source["image_url"], refreshed["image_url"])
        exported = planning_db.list_pricing_export_rows(self.planning_db_path, season_year=refreshed["season_year"])
        self.assertEqual(len(exported), 1)
        for field in ("season_year", "product_name", "supplier"):
            self.assertEqual(exported[0][field], refreshed[field])

    def renamed_style_fixture(self):
        """Two colors were priced before correction, one after correction."""
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        a_user = next(user for user in catalog_db.list_users(self.catalog_db_path) if user["department"] == "A")
        product_ids = []
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            for color in ("220", "990", "770"):
                product_id = catalog_db.create_product(
                    connection,
                    {
                        "season_year": "2026秋冬",
                        "style_code": "VEAK19SKHH",
                        "style_color": f"VEAK19SKHH{color}",
                        "product_name": "半裙",
                        "supplier": "款号修正供应商",
                        "tax_included_price": 150,
                        "image_url": f"https://example.com/{color}.jpg",
                    },
                    int(a_user["id"]),
                    "A",
                )
                connection.execute("UPDATE products SET status = 'pending' WHERE id = ?", (product_id,))
                product_ids.append(product_id)
        originals = [catalog_db.planning_source_payloads(self.catalog_db_path, product_id)[0] for product_id in product_ids]
        planning_db.synchronize_source_products(self.planning_db_path, originals)
        records = [planning_db.create_pricing_record(self.planning_db_path, source, "初审员") for source in originals[:2]]
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            for source, color in zip(originals, ("220", "990", "770")):
                catalog_db.update_product(
                    connection,
                    source["id"],
                    {"style_code": "VEAK19SKH0", "style_color": f"VEAK19SKH0{color}"},
                    int(a_user["id"]),
                )
        refreshed = [catalog_db.planning_source_payloads(self.catalog_db_path, product_id)[0] for product_id in product_ids]
        planning_db.synchronize_source_products(self.planning_db_path, refreshed)
        records.append(planning_db.create_pricing_record(self.planning_db_path, refreshed[2], "初审员"))
        return refreshed, records

    def test_style_correction_updates_page_and_every_excel_export_without_rewriting_snapshots(self):
        sources, records = self.renamed_style_fixture()
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        page = self.wsgi_request(app, "/workbench?search=VEAK19SKH0", cookie=cookie)
        self.assertTrue(page["status"].startswith("200"))
        self.assertIn("VEAK19SKH0", page["body"].decode())
        for query in (
            {"search": "VEAK19SKH0", "status": "suggested"},
            {"selection_scope": "selected", "selected": ",".join(str(record["id"]) for record in records)},
            {"season_year": "2026秋冬", "status": "suggested"},
        ):
            with self.subTest(query=query):
                exported = self.wsgi_request(app, "/pricing/export.xlsx?" + urlencode(query), cookie=cookie)
                self.assertTrue(exported["status"].startswith("200"))
                workbook = load_workbook(io.BytesIO(exported["body"]))
                sheet = workbook.worksheets[0]
                self.assertEqual({sheet.cell(row, 6).value for row in range(2, 5)}, {"VEAK19SKH0"})
                self.assertEqual({sheet.cell(row, 7).value for row in range(2, 5)}, {source["style_color"] for source in sources})
                self.assertFalse(sheet.protection.sheet)
        # Import still resolves fixed record/product IDs and accepts only the
        # three editable fields, regardless of edits to source text columns.
        for row in range(2, 5):
            sheet.cell(row, 6).value = "EXCEL-MUST-NOT-RENAME"
            sheet.cell(row, 7).value = "EXCEL-MUST-NOT-CHANGE-COLOR"
            sheet.cell(row, 15).value = "其他"
            sheet.cell(row, 16).value = 609
            sheet.cell(row, 17).value = "天猫"
        buffer = io.BytesIO()
        workbook.save(buffer)
        body, content_type = self.workbook_multipart(buffer.getvalue())
        imported = self.wsgi_request(app, "/pricing/import", method="POST", body=body, content_type=content_type, cookie=cookie)
        self.assertTrue(imported["status"].startswith("302"))
        for source, record in zip(sources, records):
            current = planning_db.get_source_product(self.planning_db_path, source["id"])
            self.assertEqual(current["style_code"], "VEAK19SKH0")
            self.assertEqual(current["style_color"], source["style_color"])
            saved = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual(saved["publication_id"], record["publication_id"])
            self.assertEqual(saved["style_code"], record["style_code"])
            self.assertEqual(saved["launch_price"], 609)
        sheet["D2"] = 1
        buffer = io.BytesIO()
        workbook.save(buffer)
        body, content_type = self.workbook_multipart(buffer.getvalue())
        stale_import = self.wsgi_request(app, "/pricing/import", method="POST", body=body, content_type=content_type, cookie=cookie)
        self.assertTrue(stale_import["status"].startswith("400"))
        self.assertIn("来源版本已变化", stale_import["body"].decode())

    def test_style_correction_review_uses_current_siblings_and_keeps_excel_edits_per_color(self):
        sources, records = self.renamed_style_fixture()
        unrelated = {**sources[0], "id": 9999, "style_code": "VEAK19SKHH", "style_color": "UNRELATED"}
        planning_db.upsert_source_products(self.planning_db_path, [unrelated])
        unrelated_record = planning_db.create_pricing_record(self.planning_db_path, unrelated, "初审员")
        planning_db.upsert_source_image_updates(self.planning_db_path, [{**unrelated, "style_code": "OTHER-STYLE"}])
        for record in [*records, unrelated_record]:
            planning_db.submit_pricing_for_review(self.planning_db_path, record["id"], 599, "初审员", "其他", "天猫")
        planning_db.import_review_edits(
            self.planning_db_path,
            [{**records[0], "record_id": records[0]["id"], "row_number": 2, "source_version_no": sources[0]["source_version_no"], "launch_price": 609, "channel": "唯品"}],
            "企划管理员",
        )
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[1]["id"])["launch_price"], 599)
        saved = planning_db.save_review_price(self.planning_db_path, records[0]["id"], 699, "唯品", "企划管理员")
        self.assertEqual(saved["_style_sync_count"], 3)
        for record in records:
            current = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual((current["launch_price"], current["channel"]), (699, "唯品"))
            self.assertEqual(current["style_code"], record["style_code"])
        untouched = planning_db.get_pricing_record(self.planning_db_path, unrelated_record["id"])
        self.assertEqual((untouched["launch_price"], untouched["channel"]), (599, "天猫"))
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        admin_cookie = self.login_cookie(app, "planning_admin")
        # Batch approval must deduplicate by current style, even though the
        # third color's original pricing snapshot has a different style code.
        approved = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode({"batch_action": "approve", "selection_scope": "filtered", "status": "review_pending", "search": "VEAK19SKH0"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(approved["status"].startswith("302"), approved["body"].decode())
        self.assertTrue(all(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"] == "confirmed" for record in records))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, unrelated_record["id"])["status"], "review_pending")

    def test_style_correction_can_publish_all_colors_to_catalog_by_fixed_source_id(self):
        sources, records = self.renamed_style_fixture()
        for record in records:
            planning_db.submit_pricing_for_review(self.planning_db_path, record["id"], 599, "初审员", "其他", "天猫")
        planning_db.approve_pricing_record(self.planning_db_path, records[0]["id"], 599, "天猫", "企划管理员")
        catalog_app = CatalogApplication(self.catalog_db_path, Path(self.temp.name) / "uploads", planning_api_token="planning-secret")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        cookie = self.login_cookie(app, "planner")
        before = {source["id"]: catalog_db.get_product(self.catalog_db_path, source["id"]) for source in sources}

        def catalog_publication(request, timeout):
            payload = json.loads(request.data)
            self.assertEqual(payload["style_code"], "VEAK19SKH0")
            self.assertEqual({item["source_product_id"] for item in payload["publications"]}, set(before))
            response = self.wsgi_request(
                catalog_app,
                "/api/internal/planning/style-publications",
                method="POST",
                body=request.data,
                content_type="application/json",
                authorization="Bearer planning-secret",
            )
            self.assertTrue(response["status"].startswith("200"), response["body"].decode())
            return io.BytesIO(response["body"])

        with patch("planning_center.web.urlopen", side_effect=catalog_publication) as mocked_urlopen:
            published = self.wsgi_request(app, f"/pricing/{records[0]['id']}/publish", method="POST", cookie=cookie)
        self.assertTrue(published["status"].startswith("302"), published["body"].decode())
        self.assertEqual(mocked_urlopen.call_count, 1)
        # A batch selecting all colors must still send one atomic request,
        # even with a mixture of old/new style snapshots. Catalog retries
        # are idempotent and must not create duplicate publications.
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET status = 'confirmed'")
        with patch("planning_center.web.urlopen", side_effect=catalog_publication) as mocked_urlopen:
            published = self.wsgi_request(
                app,
                "/pricing/batch",
                method="POST",
                body=urlencode({"batch_action": "publish", "selection_scope": "filtered", "status": "confirmed", "search": "VEAK19SKH0"}).encode(),
                cookie=cookie,
            )
        self.assertTrue(published["status"].startswith("302"), published["body"].decode())
        self.assertEqual(mocked_urlopen.call_count, 1)
        with catalog_db.get_connection(self.catalog_db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM planning_publications").fetchone()[0], 3)
        for source, record in zip(sources, records):
            after = catalog_db.get_product(self.catalog_db_path, source["id"])
            self.assertEqual((after["launch_price"], after["launch_channel"], after["category"]), (599, "天猫", "其他"))
            for field in catalog_db.PRODUCT_FIELDS:
                if field.key not in catalog_db.PLANNING_PRODUCT_MUTABLE_FIELD_KEYS:
                    self.assertEqual(after[field.key], before[source["id"]][field.key], field.key)
            snapshot = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual(snapshot["style_code"], record["style_code"])
            self.assertEqual(snapshot["status"], "published")
        # Subsequent silent corrections update current exports while the
        # published calculation snapshots and workflow remain unchanged.
        updated_sources = [{**source, "style_code": "VEAK19SKH1", "style_color": source["style_color"].replace("SKH0", "SKH1"), "source_version_no": source["source_version_no"] + 2, "status": "published"} for source in sources]
        planning_db.synchronize_source_products(self.planning_db_path, [], image_updates=updated_sources)
        exported = planning_db.list_pricing_export_rows(self.planning_db_path, status="published")
        self.assertEqual({row["style_code"] for row in exported}, {"VEAK19SKH1"})
        self.assertEqual({row["status"] for row in exported}, {"published"})
        self.assertEqual(len(planning_db.list_all_source_products(self.planning_db_path)), 3)

    def test_resync_marks_cost_change_until_planner_recalculates(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4391,
            "style_code": "REBASE-4391",
            "style_color": "REBASE-4391-黑",
            "product_name": "成本变化测试款",
            "season_year": "2026秋冬",
            "supplier": "对齐供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/rebase-cost.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "image_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed' WHERE id = ?",
                (record["id"],),
            )

        # Synchronization updates the authoritative source cost but must not
        # silently discard an operator's review decision.
        refreshed = dict(source, actual_cost=180, tax_included_price=180)
        result = planning_db.synchronize_source_products(self.planning_db_path, [refreshed])

        self.assertNotIn("rebased", result)
        unchanged = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(unchanged["status"], "confirmed")
        self.assertEqual(unchanged["cost"], 150)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_page = self.wsgi_request(
            app,
            "/workbench?status=confirmed",
            cookie=self.login_cookie(app, "planner"),
        )["body"].decode("utf-8")
        self.assertIn("按新成本重新测算", planner_page)
        self.assertIn("保留原上新价", planner_page)
        self.assertNotIn(f"name='publish_ids' value='{record['id']}'", planner_page)
        admin_page = self.wsgi_request(
            app,
            "/workbench?status=confirmed",
            cookie=self.login_cookie(app, "planning_admin"),
        )["body"].decode("utf-8")
        self.assertIn("等待商品部初审人员处理", admin_page)
        with planning_db.get_connection(self.planning_db_path) as connection:
            current_record = connection.execute(
                "SELECT * FROM pricing_records WHERE id = ?",
                (record["id"],),
            ).fetchone()
            with self.assertRaisesRegex(ValueError, "含税成本有变动"):
                planning_db.ensure_pricing_record_cost_current(connection, current_record)

        replacement = planning_db.restart_pricing_after_cost_change(
            self.planning_db_path,
            record["id"],
            "recalculate",
            "商品部初审员",
        )
        superseded = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(superseded["status"], "superseded")
        self.assertIn("含税成本已变化", superseded["error_message"])
        self.assertEqual(replacement["status"], "suggested")
        self.assertEqual(replacement["source_version_no"], 1)
        self.assertEqual(replacement["cost"], 180)
        self.assertEqual(replacement["raw_price"], 720)
        self.assertEqual(replacement["calculated_price"], 719)
        self.assertEqual(replacement["launch_price"], 719)

        second_result = planning_db.synchronize_source_products(self.planning_db_path, [refreshed])
        self.assertEqual(len(planning_db.list_pricing_records(self.planning_db_path)), 2)

    def test_cost_change_can_keep_existing_launch_price_for_new_review_cycle(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4395,
            "style_code": "KEEP-4395",
            "style_color": "KEEP-4395-黑",
            "product_name": "成本变化保留原价测试款",
            "season_year": "2026秋冬",
            "supplier": "保留原价供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/keep-price.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部初审员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET launch_price = 639, status = 'review_pending' WHERE id = ?",
                (record["id"],),
            )
        planning_db.synchronize_source_products(
            self.planning_db_path,
            [dict(source, actual_cost=180, tax_included_price=180)],
        )

        replacement = planning_db.restart_pricing_after_cost_change(
            self.planning_db_path,
            record["id"],
            "keep_price",
            "商品部初审员",
        )

        self.assertEqual(replacement["status"], "suggested")
        self.assertEqual(replacement["cost"], 180)
        self.assertEqual(replacement["calculated_price"], 719)
        self.assertEqual(replacement["launch_price"], 639)
        self.assertEqual(
            planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"],
            "superseded",
        )

    def test_image_only_resync_rebases_active_pricing_record_version(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4393,
            "style_code": "REBASE-4393",
            "product_name": "专业图替换测试款",
            "season_year": "2026秋冬",
            "supplier": "图片供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/rebase-hand.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "image_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed' WHERE id = ?",
                (record["id"],),
            )

        professional_image = dict(
            source,
            image_url="https://example.com/rebase-professional.jpg",
            image_version_no=2,
            source_version_no=2,
            updated_at="2026-09-21T10:00:00Z",
        )
        result = planning_db.synchronize_source_products(
            self.planning_db_path,
            [],
            image_updates=[professional_image],
        )

        self.assertEqual(result["image_updated"], 1)
        self.assertEqual(result["rebased"], 1)
        refreshed_source = planning_db.get_source_product(self.planning_db_path, source["id"])
        self.assertEqual(refreshed_source["image_url"], professional_image["image_url"])
        self.assertEqual(refreshed_source["source_version_no"], 2)
        self.assertEqual(
            planning_db.get_pricing_record(self.planning_db_path, record["id"])["source_version_no"],
            2,
        )

    def test_single_publish_version_error_returns_to_workbench_with_detail(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4392,
            "style_code": "PUBLISH-4392",
            "product_name": "回传错误测试款",
            "season_year": "2026秋冬",
            "supplier": "回传供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/publish.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 2,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed', source_version_no = 1 WHERE id = ?",
                (record["id"],),
            )
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "token")
        planner_cookie = self.login_cookie(app, "planner")

        response = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/publish",
            method="POST",
            cookie=planner_cookie,
        )

        self.assertTrue(response["status"].startswith("302"))
        location = dict(response["headers"])["Location"]
        self.assertIn("status=confirmed", location)
        self.assertIn("%E6%9D%A5%E6%BA%90%E8%B5%84%E6%96%99%E7%89%88%E6%9C%AC%E5%B7%B2%E5%8F%98%E5%8C%96", location)

    def test_batch_publish_cost_conflict_returns_to_workbench_and_marks_record(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 4394,
            "style_code": "PUBLISH-4394",
            "product_name": "批量回传成本变化测试款",
            "season_year": "2026秋冬",
            "supplier": "回传供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/publish-cost.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET status = 'confirmed' WHERE id = ?",
                (record["id"],),
            )
            connection.execute(
                "UPDATE source_products SET actual_cost = 180, tax_included_price = 180 WHERE id = ?",
                (source["id"],),
            )
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "token")
        planner_cookie = self.login_cookie(app, "planner")

        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "publish",
                    "publish_ids": str(record["id"]),
                }
            ).encode("utf-8"),
            cookie=planner_cookie,
        )

        self.assertTrue(response["status"].startswith("302"))
        location = unquote(dict(response["headers"])["Location"]).replace("+", " ")
        self.assertIn("有 1 个款号整款回传失败", location)
        failed_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(failed_record["status"], "confirmed")
        self.assertIn("含税成本未发生变化", failed_record["error_message"])

    def test_planning_revision_must_be_requested_in_catalog_and_reuses_same_source(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        source = {
            "id": 901,
            "style_code": "REV-901",
            "style_color": "REV-901-黑",
            "product_name": "修订测试毛衣",
            "season_year": "2026秋冬",
            "supplier": "修订供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/images/rev-901.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 2,
            "image_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        first = planning_db.create_pricing_record(self.planning_db_path, source, "商品部企划员")
        planning_db.mark_record_published(self.planning_db_path, first["id"], {"status": "published"})
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE source_products SET lifecycle_status = 'withdrawn' WHERE id = ?",
                (source["id"],),
            )

        history = planning_db.list_published_source_products(self.planning_db_path)
        self.assertEqual([item["id"] for item in history], [source["id"]])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        page = self.wsgi_request(app, "/workbench?status=published", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertNotIn("发起同款修订", page)
        self.assertIn("请先在藏宝阁发起二次企划", page)

        response = self.wsgi_request(
            app,
            f"/pricing/{source['id']}/revise",
            method="POST",
            cookie=planner_cookie,
        )
        self.assertTrue(response["status"].startswith("400"))
        self.assertIn("必须先在藏宝阁", response["body"].decode("utf-8"))
        self.assertEqual(len(planning_db.list_pricing_records(self.planning_db_path)), 1)

        approved = dict(
            source,
            status="pending",
            lifecycle_status="active",
            planning_reentry_state="approved",
            planning_reentry_reason="manual_revision",
            planning_request_no=1,
        )
        sync_result = planning_db.synchronize_source_products(self.planning_db_path, [approved])
        self.assertEqual(sync_result["revisions_started"], 1)
        records = planning_db.list_pricing_records(self.planning_db_path)
        self.assertEqual(len(records), 2)
        self.assertEqual({record["source_product_id"] for record in records}, {source["id"]})
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, source["id"])["lifecycle_status"], "active")
        withdrawn_result = planning_db.synchronize_source_products(
            self.planning_db_path,
            [],
            withdrawn_ids=[source["id"]],
        )
        self.assertEqual(withdrawn_result, {"synced": 0, "removed": 0, "withdrawn": 0})
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, source["id"])["lifecycle_status"], "active")

    def test_planning_image_proxy_uses_internal_catalog_endpoint(self):
        source = {
            "id": 77,
            "style_code": "IMG-077",
            "product_name": "图片代理测试款",
            "image_url": "/media/planning-test.png",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 2,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        cookie = self.login_cookie(app, "planner")
        image_bytes = b"\x89PNG\r\n\x1a\nplanning-image"

        with patch("planning_center.web.urlopen", return_value=io.BytesIO(image_bytes)) as mocked_urlopen:
            response = self.wsgi_request(
                app,
                "/source-products/77/image?v=2",
                cookie=cookie,
            )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], image_bytes)
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/png")
        self.assertEqual(
            dict(response["headers"])["Cache-Control"],
            "private, max-age=86400, immutable",
        )
        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://catalog.test/api/internal/planning/products/77/image")
        self.assertEqual(request.get_header("Authorization"), "Bearer planning-secret")
        self.assertEqual(request.get_header("X-planning-image-source"), "%2Fmedia%2Fplanning-test.png")

    def test_planning_image_proxy_sniffs_opaque_external_jpeg(self):
        source = {
            "id": 78,
            "style_code": "IMG-078",
            "product_name": "无后缀图片代理测试款",
            "image_url": "https://image-host.test/asset?id=professional-002",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "planning-secret")
        cookie = self.login_cookie(app, "planner")
        image_bytes = b"\xff\xd8\xffopaque-jpeg"

        response_headers = {"Content-Type": "application/octet-stream"}
        image_response = io.BytesIO(image_bytes)
        image_response.headers = response_headers
        with patch("planning_center.web.urlopen", return_value=image_response):
            response = self.wsgi_request(
                app,
                "/source-products/78/image?v=1",
                cookie=cookie,
            )

        self.assertTrue(response["status"].startswith("200"))
        self.assertEqual(response["body"], image_bytes)
        self.assertEqual(dict(response["headers"])["Content-Type"], "image/jpeg")

    def test_pricing_formula_rounds_down_to_9_and_snapshots_rules(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋", None, 600, 4)
        product = {
            "id": 7, "style_code": "M001", "product_name": "测试毛衣", "season_year": "2026秋",
            "supplier": "供应商 A", "category": "其他", "actual_cost": 150, "source_version_no": 3,
        }
        record = planning_db.create_pricing_record(self.planning_db_path, product, "测试企划员")
        self.assertEqual(record["raw_price"], 600)
        self.assertEqual(record["launch_price"], 599)
        self.assertEqual(record["fixed_multiplier"], 4)

    def test_missing_category_rule_blocks_pricing(self):
        product = {
            "id": 8, "style_code": "M008", "product_name": "未配置品类", "season_year": "2026秋",
            "supplier": "供应商 A", "category": "外套", "actual_cost": 150, "source_version_no": 1,
        }
        with self.assertRaisesRegex(ValueError, "尚未落入成本区间倍率规则"):
            planning_db.create_pricing_record(self.planning_db_path, product, "测试企划员")

    def test_idempotent_publication_is_marked_published(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋", None, 600, 4)
        product = {
            "id": 10, "style_code": "M010", "product_name": "幂等测试", "season_year": "2026秋",
            "supplier": "供应商 A", "category": "其他", "actual_cost": 150, "source_version_no": 1,
        }
        record = planning_db.create_pricing_record(self.planning_db_path, product, "测试企划员")
        updated = planning_db.mark_record_published(
            self.planning_db_path,
            record["id"],
            {"status": "already_published"},
        )
        self.assertEqual(updated["status"], "published")

    def test_catalog_launch_price_input_and_validation_require_integer(self):
        app = CatalogApplication(self.catalog_db_path, Path(self.temp.name) / "uploads")
        markup = app.render_input(catalog_db.PRODUCT_FIELD_MAP["launch_price"], {"launch_price": 2539.0})
        self.assertIn('min="1" step="1" inputmode="numeric"', markup)
        self.assertIn('value="2539"', markup)
        self.assertNotIn('value="2539.0"', markup)

        valid_errors = app.validate_product_form(
            {"product_name": "整数价格测试", "style_code": "INTEGER-PRICE", "launch_price": "2539"}
        )
        self.assertEqual(valid_errors, [])
        fractional_errors = app.validate_product_form(
            {"product_name": "小数价格测试", "style_code": "FRACTION-PRICE", "launch_price": "2539.5"}
        )
        self.assertIn("上新价格必须是大于 0 的整数，不保留小数位。", fractional_errors)

    def test_dress_uses_fixed_multiplier_regardless_of_cost(self):
        planning_db.save_category_rule(self.planning_db_path, "", "连衣裙", 4.2)
        for product_id, cost in ((20, 150), (21, 900)):
            product = {
                "id": product_id,
                "style_code": f"D{product_id}",
                "product_name": "测试连衣裙",
                "season_year": "2026秋",
                "supplier": "供应商 A",
                "category": "连衣裙",
                "actual_cost": cost,
                "source_version_no": 1,
            }
            record = planning_db.create_pricing_record(self.planning_db_path, product, "测试企划员")
            self.assertEqual(record["fixed_multiplier"], 4.2)
            self.assertEqual(record["raw_price"], cost * 4.2)

    def test_other_category_cost_ranges_use_inclusive_lower_exclusive_upper(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4)
        planning_db.save_category_cost_rule(self.planning_db_path, "", 600, 791, 3.9)
        planning_db.save_category_cost_rule(self.planning_db_path, "", 791, 1001, 3.8)
        planning_db.save_category_cost_rule(self.planning_db_path, "", 1001, None, 3.7)

        cases = ((599.99, 4), (600, 3.9), (790, 3.9), (791, 3.8), (1000, 3.8), (1001, 3.7))
        for cost, expected in cases:
            fixed, coefficient = planning_db.resolve_rules(
                self.planning_db_path,
                "2026秋",
                "其他",
                "供应商 A",
                cost,
            )
            self.assertEqual(fixed, expected)
            self.assertEqual(coefficient, 1)

    def test_every_non_dress_category_uses_the_shared_cost_range_rules(self):
        planning_db.save_category_option(self.planning_db_path, "上衣", "上衣", 20)
        planning_db.save_category_option(self.planning_db_path, "裤装", "裤装", 30)
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4)
        planning_db.save_category_cost_rule(self.planning_db_path, "", 600, None, 3.8)

        for category in ("其他", "上衣", "裤装"):
            fixed, coefficient = planning_db.resolve_rules(
                self.planning_db_path,
                "2026秋",
                category,
                "供应商 A",
                620,
            )
            self.assertEqual(fixed, 3.8, category)
            self.assertEqual(coefficient, 1, category)

        planning_db.save_category_rule(self.planning_db_path, "", "连衣裙", 4.2)
        fixed, _ = planning_db.resolve_rules(self.planning_db_path, "2026秋", "连衣裙", "供应商 A", 620)
        self.assertEqual(fixed, 4.2)

    def test_legacy_category_and_cost_rule_labels_are_migrated(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4)
        legacy_product = {
            "id": 9901,
            "style_code": "LEGACY-9901",
            "product_name": "历史兜底分类资料",
            "season_year": "2026秋",
            "supplier": "历史供应商",
            "category": planning_db.CATEGORY_FALLBACK_OPTION,
            "actual_cost": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [legacy_product])
        legacy_record = planning_db.create_pricing_record(self.planning_db_path, legacy_product, "测试企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE category_cost_rules SET category = ?",
                (planning_db.LEGACY_CATEGORY_FALLBACK_OPTION,),
            )
            connection.execute(
                "UPDATE category_options SET name = ?, note = ? WHERE name = ?",
                (
                    planning_db.LEGACY_CATEGORY_FALLBACK_OPTION,
                    "未命中其他关键词时的默认品类；使用成本区间倍率。",
                    planning_db.CATEGORY_FALLBACK_OPTION,
                ),
            )
            connection.executemany(
                "INSERT INTO category_options (name, keywords, pricing_group, sort_order, note, updated_at) VALUES (?, ?, 'other', ?, '', ?)",
                [
                    (name, keywords, sort_order, planning_db.utc_now())
                    for name, (keywords, sort_order) in planning_db.LEGACY_DEFAULT_CATEGORY_OPTIONS.items()
                ],
            )
            connection.execute(
                "UPDATE source_products SET category = ?, category_suggestion = ? WHERE id = ?",
                (
                    planning_db.LEGACY_CATEGORY_FALLBACK_OPTION,
                    planning_db.LEGACY_CATEGORY_FALLBACK_OPTION,
                    legacy_product["id"],
                ),
            )
            connection.execute(
                "UPDATE pricing_records SET category = ? WHERE id = ?",
                (planning_db.LEGACY_CATEGORY_FALLBACK_OPTION, legacy_record["id"]),
            )

        planning_db.init_db(self.planning_db_path)
        option_names = [item["name"] for item in planning_db.list_category_options(self.planning_db_path)]
        self.assertIn(planning_db.CATEGORY_FALLBACK_OPTION, option_names)
        self.assertNotIn(planning_db.LEGACY_CATEGORY_FALLBACK_OPTION, option_names)
        self.assertNotIn("毛衣", option_names)
        self.assertNotIn("衬衫", option_names)
        self.assertNotIn("外套", option_names)
        self.assertNotIn("半身裙", option_names)
        self.assertNotIn("裤装", option_names)
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, legacy_product["id"])["category"], "其他")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, legacy_record["id"])["category"], "其他")
        cost_rules = planning_db.list_category_cost_rules(self.planning_db_path)
        self.assertEqual([item["category"] for item in cost_rules], [planning_db.NON_DRESS_PRICING_CATEGORY])
        fixed, _ = planning_db.resolve_rules(self.planning_db_path, "2026秋", "其他", "供应商 A", 150)
        self.assertEqual(fixed, 4)

    def test_other_category_cost_ranges_reject_overlap_and_allow_season_override(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4)
        with self.assertRaisesRegex(ValueError, "区间.*重叠"):
            planning_db.save_category_cost_rule(self.planning_db_path, "", 500, 700, 3.9)

        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋", None, 600, 4.1)
        fixed, _ = planning_db.resolve_rules(
            self.planning_db_path,
            "2026秋",
            "外套",
            "供应商 A",
            500,
        )
        self.assertEqual(fixed, 4.1)

    def test_all_pricing_rule_types_can_be_edited_and_deleted(self):
        planning_db.save_category_rule(self.planning_db_path, "", "连衣裙", 4.2, "默认")
        dress = planning_db.list_category_rules(self.planning_db_path)[0]
        planning_db.save_category_rule(
            self.planning_db_path,
            "2026秋冬",
            "连衣裙",
            4.3,
            "秋冬调整",
            dress["id"],
        )
        edited_dress = planning_db.list_category_rules(self.planning_db_path)[0]
        self.assertEqual(edited_dress["season_year"], "2026秋冬")
        self.assertEqual(edited_dress["multiplier"], 4.3)

        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4, "首档")
        cost_rule = planning_db.list_category_cost_rules(self.planning_db_path)[0]
        planning_db.save_category_cost_rule(
            self.planning_db_path,
            "",
            None,
            650,
            4.1,
            "调整首档",
            cost_rule["id"],
        )
        fixed, _ = planning_db.resolve_rules(self.planning_db_path, "2026秋冬", "其他", "供应商 A", 620)
        self.assertEqual(fixed, 4.1)

        planning_db.save_supplier_coefficient(self.planning_db_path, "", "供应商 A", 1.0, "默认")
        supplier_rule = planning_db.list_supplier_coefficients(self.planning_db_path)[0]
        planning_db.save_supplier_coefficient(
            self.planning_db_path,
            "2026秋冬",
            "供应商 A",
            1.05,
            "秋冬调整",
            supplier_rule["id"],
        )
        _, coefficient = planning_db.resolve_rules(self.planning_db_path, "2026秋冬", "连衣裙", "供应商 A", 300)
        self.assertEqual(coefficient, 1.05)

        planning_db.delete_category_rule(self.planning_db_path, dress["id"])
        planning_db.delete_category_cost_rule(self.planning_db_path, cost_rule["id"])
        planning_db.delete_supplier_coefficient(self.planning_db_path, supplier_rule["id"])
        self.assertEqual(planning_db.list_category_rules(self.planning_db_path), [])
        self.assertEqual(planning_db.list_category_cost_rules(self.planning_db_path), [])
        self.assertEqual(planning_db.list_supplier_coefficients(self.planning_db_path), [])

    def test_rule_page_explains_category_and_cost_logic(self):
        category_names = [item["name"] for item in planning_db.list_category_options(self.planning_db_path)]
        self.assertEqual(category_names, ["连衣裙", "其他"])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planning_admin", "password": "demo123"}).encode(),
        )
        cookie = dict(login["headers"])["Set-Cookie"].split(";", 1)[0]
        response = self.wsgi_request(app, "/rules", cookie=cookie)
        page = response["body"].decode("utf-8")
        self.assertIn("连衣裙固定倍率", page)
        self.assertIn("非连衣裙品类倍率", page)
        self.assertIn("下限包含，上限不包含", page)
        self.assertIn("可按实际业务新增任意数量的成本区间", page)
        self.assertIn("规则维护账号", page)
        self.assertIn("<h1>规则</h1>", page)
        self.assertIn("class='active' href='/rules'>商品规则</a>", page)
        self.assertIn("品类选项", page)
        self.assertIn("渠道选项", page)
        self.assertNotIn("<h1>定价规则</h1>", page)

    def test_only_admin_can_maintain_pricing_rules(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planner", "password": "demo123"}).encode(),
        )
        planner_cookie = dict(planner_login["headers"])["Set-Cookie"].split(";", 1)[0]
        readonly_page = self.wsgi_request(app, "/rules", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertIn("规则只读账号", readonly_page)
        self.assertNotIn("action='/rules/category-cost'", readonly_page)
        denied = self.wsgi_request(
            app,
            "/rules/category-cost",
            method="POST",
            body=urlencode({"upper_cost": "500", "multiplier": "4"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(denied["status"].startswith("403"))

        admin_login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planning_admin", "password": "demo123"}).encode(),
        )
        admin_cookie = dict(admin_login["headers"])["Set-Cookie"].split(";", 1)[0]
        created = self.wsgi_request(
            app,
            "/rules/category-cost",
            method="POST",
            body=urlencode({"upper_cost": "600", "multiplier": "4", "note": "首档"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(created["status"].startswith("302"))
        cost_rule = planning_db.list_category_cost_rules(self.planning_db_path)[0]
        edit_page = self.wsgi_request(app, f"/rules?edit_cost={cost_rule['id']}", cookie=admin_cookie)["body"].decode("utf-8")
        self.assertIn("保存修改", edit_page)
        self.assertIn("编辑", edit_page)
        self.assertIn("删除", edit_page)

        updated = self.wsgi_request(
            app,
            "/rules/category-cost",
            method="POST",
            body=urlencode({"rule_id": str(cost_rule["id"]), "upper_cost": "650", "multiplier": "4.1", "note": "调整后"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(updated["status"].startswith("302"))
        edited = planning_db.list_category_cost_rules(self.planning_db_path)[0]
        self.assertEqual(edited["upper_cost"], 650)
        self.assertEqual(edited["multiplier"], 4.1)

    def test_category_and_channel_options_are_configurable_by_admin_only(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        denied = self.wsgi_request(
            app,
            "/rules/category-option",
            method="POST",
            body=urlencode({"name": "西装", "keywords": "西服,西装外套", "sort_order": "35"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(denied["status"].startswith("403"))

        created_category = self.wsgi_request(
            app,
            "/rules/category-option",
            method="POST",
            body=urlencode({"name": "西装", "keywords": "西服,西装外套", "sort_order": "35", "note": "测试"}).encode(),
            cookie=admin_cookie,
        )
        created_channel = self.wsgi_request(
            app,
            "/rules/channel-option",
            method="POST",
            body=urlencode({"name": "抖音", "sort_order": "40"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(created_category["status"].startswith("302"))
        self.assertTrue(created_channel["status"].startswith("302"))
        category = next(item for item in planning_db.list_category_options(self.planning_db_path) if item["name"] == "西装")
        channel = next(item for item in planning_db.list_channel_options(self.planning_db_path) if item["name"] == "抖音")

        updated = self.wsgi_request(
            app,
            "/rules/category-option",
            method="POST",
            body=urlencode({"option_id": str(category["id"]), "name": "西装", "keywords": "西服,西装外套,套装", "sort_order": "34"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(updated["status"].startswith("302"))
        self.assertIn("套装", next(item for item in planning_db.list_category_options(self.planning_db_path) if item["id"] == category["id"])["keywords"])

        deleted = self.wsgi_request(
            app,
            f"/rules/channel-option/{channel['id']}/delete",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(deleted["status"].startswith("302"))
        self.assertNotIn("抖音", [item["name"] for item in planning_db.list_channel_options(self.planning_db_path)])

    def test_sync_infers_category_from_product_name_with_longest_keyword(self):
        planning_db.save_category_option(self.planning_db_path, "西装", "西服,西装外套", 35)
        products = [
            {"id": 61, "product_name": "通勤西装外套", "actual_cost": 300, "status": "pending", "lifecycle_status": "active", "source_version_no": 1},
            {"id": 62, "product_name": "法式连衣裙", "actual_cost": 300, "status": "pending", "lifecycle_status": "active", "source_version_no": 1},
            {"id": 63, "product_name": "基础测试款", "actual_cost": 300, "status": "pending", "lifecycle_status": "active", "source_version_no": 1},
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 61)["category_suggestion"], "西装")
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 62)["category"], "连衣裙")
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 63)["category"], "其他")

    def test_initial_review_can_change_category_recalculate_and_select_channel(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        planning_db.save_category_rule(self.planning_db_path, "2026秋冬", "连衣裙", 4.2)
        product = {
            "id": 64,
            "style_code": "R064",
            "product_name": "基础毛衣",
            "season_year": "2026秋冬",
            "supplier": "测试供应商",
            "category": "其他",
            "actual_cost": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
        self.assertEqual(record["calculated_price"], 599)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")

        missing_channel = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"launch_price": "599", "category": "连衣裙"}).encode(),
            cookie=cookie,
        )
        self.assertTrue(missing_channel["status"].startswith("400"))

        submitted = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"launch_price": "599", "category": "连衣裙", "channel": "唯品"}).encode(),
            cookie=cookie,
        )
        self.assertTrue(submitted["status"].startswith("302"))
        updated = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(updated["category"], "连衣裙")
        self.assertEqual(updated["channel"], "唯品")
        self.assertEqual(updated["fixed_multiplier"], 4.2)
        self.assertEqual(updated["calculated_price"], 629)
        self.assertEqual(updated["launch_price"], 629)
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 64)["category"], "连衣裙")

    def test_initial_review_and_recalculation_preserve_workbench_view(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        products = [
            {
                "id": 7000 + index,
                "style_code": f"VIEW-{index:03d}",
                "style_color": f"VIEW-{index:03d}-黑",
                "product_name": "初审返回测试款",
                "season_year": "2026秋冬",
                "supplier": "测试供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(54)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "初审员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        views = (
            {"season_year": "2026秋冬", "status": "suggested", "search": "VIEW-,黑", "page": "2"},
            {"search": "VIEW-,黑", "page": "2"},
            {"page": "2"},
        )
        for view in views:
            with self.subTest(view=view):
                entries = app.workbench_entries(view.get("season_year", ""), view.get("status", ""), view.get("search", ""))
                source, record, _ = next(entry for entry in entries[50:] if entry[2] == "suggested")
                markup = self.wsgi_request(app, "/workbench?" + urlencode(view), cookie=cookie)["body"].decode("utf-8")
                fields = self.hidden_form_values(markup, f"initial-review-form-{record['id']}")
                self.assertEqual(fields, {f"return_{key}": value for key, value in view.items()})
                for action in ("recalculate", "submit-review"):
                    response = self.wsgi_request(
                        app,
                        f"/pricing/{record['id']}/{action}",
                        method="POST",
                        body=urlencode({**fields, "launch_price": "639", "category": "其他", "channel": "唯品"}).encode(),
                        cookie=cookie,
                    )
                    self.assertTrue(response["status"].startswith("302"), response["body"])
                    location = urlsplit(dict(response["headers"])["Location"])
                    query = parse_qs(location.query)
                    self.assertEqual(location.path, "/workbench")
                    self.assertEqual(location.fragment, f"pricing-row-{source['id']}")
                    self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, view)
                    returned = self.wsgi_request(app, location.path + "?" + location.query, cookie=cookie)
                    self.assertTrue(returned["status"].startswith("200"))
                updated = planning_db.get_pricing_record(self.planning_db_path, record["id"])
                self.assertEqual(updated["status"], "review_pending")
                self.assertEqual(updated["launch_price"], 639)
                self.assertEqual(updated["channel"], "唯品")

    def test_batch_initial_review_preserves_selected_and_filtered_workbench_view(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        products = [
            {
                "id": 7100 + index,
                "style_code": f"BATCH-VIEW-{index:03d}",
                "style_color": f"BATCH-VIEW-{index:03d}-黑",
                "product_name": "批量初审返回测试款",
                "season_year": "2026秋冬",
                "supplier": "测试供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(54)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "初审员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET channel = '天猫'")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "status": "suggested", "search": "BATCH-VIEW-,黑", "page": "2"}
        for scope in ("selected", "filtered"):
            with self.subTest(scope=scope):
                entries = app.workbench_entries(view["season_year"], view["status"], view["search"])
                record = entries[50][1]
                markup = self.wsgi_request(app, "/workbench?" + urlencode(view), cookie=cookie)["body"].decode("utf-8")
                fields = self.hidden_form_values(markup, "pricing-batch-form")
                self.assertEqual({key: fields[key] for key in view}, view)
                response = self.wsgi_request(
                    app,
                    "/pricing/batch",
                    method="POST",
                    body=urlencode({
                        **fields,
                        "batch_action": "submit-review",
                        "selection_scope": scope,
                        "submit_review_ids": record["id"],
                        f"launch_price_{record['id']}": "639",
                        f"category_{record['id']}": "其他",
                        f"channel_{record['id']}": "唯品",
                    }).encode(),
                    cookie=cookie,
                )
                self.assertTrue(response["status"].startswith("302"), response["body"])
                location = urlsplit(dict(response["headers"])["Location"])
                query = parse_qs(location.query)
                self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, view)
                returned = self.wsgi_request(app, location.path + "?" + location.query, cookie=cookie)
                self.assertTrue(returned["status"].startswith("200"))
        self.assertTrue(all(record["status"] == "review_pending" for record in planning_db.list_pricing_records(self.planning_db_path)))

    def test_formal_database_can_bootstrap_first_admin(self):
        formal_path = Path(self.temp.name) / "formal-planning.db"
        planning_db.init_db(
            formal_path,
            seed_demo=False,
            bootstrap_admin={"username": "owner", "password": "ChangeMe123", "display_name": "正式管理员"},
        )
        user = planning_db.authenticate_user(formal_path, "owner", "ChangeMe123")
        self.assertEqual(user["role"], "admin")

    def test_account_management_and_password_workflows(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        denied = self.wsgi_request(app, "/accounts", cookie=planner_cookie)
        self.assertTrue(denied["status"].startswith("403"))
        self.assertIn("只有企划管理员可以管理账号", denied["body"].decode("utf-8"))

        account_page = self.wsgi_request(app, "/accounts", cookie=admin_cookie)
        account_markup = account_page["body"].decode("utf-8")
        self.assertTrue(account_page["status"].startswith("200"))
        self.assertIn("账号管理", account_markup)
        self.assertIn("新增账号", account_markup)
        self.assertIn("修改我的密码", account_markup)

        mismatch = self.wsgi_request(
            app,
            "/accounts",
            method="POST",
            cookie=admin_cookie,
            body=urlencode(
                {
                    "username": "merch_f",
                    "display_name": "商品部同事 F",
                    "role": "planner",
                    "password": "StartPass88",
                    "confirm_password": "Different88",
                }
            ).encode(),
        )
        self.assertTrue(mismatch["status"].startswith("400"))
        self.assertIn("两次输入的初始密码不一致", mismatch["body"].decode("utf-8"))

        weak_password = self.wsgi_request(
            app,
            "/accounts",
            method="POST",
            cookie=admin_cookie,
            body=urlencode(
                {
                    "username": "merch_f",
                    "display_name": "商品部同事 F",
                    "role": "planner",
                    "password": "short",
                    "confirm_password": "short",
                }
            ).encode(),
        )
        self.assertTrue(weak_password["status"].startswith("400"))
        self.assertIn("密码至少需要 8 位", weak_password["body"].decode("utf-8"))

        created_response = self.wsgi_request(
            app,
            "/accounts",
            method="POST",
            cookie=admin_cookie,
            body=urlencode(
                {
                    "username": "merch_f",
                    "display_name": "商品部同事 F",
                    "role": "planner",
                    "password": "StartPass88",
                    "confirm_password": "StartPass88",
                }
            ).encode(),
        )
        self.assertTrue(created_response["status"].startswith("302"))
        managed_user = next(item for item in planning_db.list_users(self.planning_db_path) if item["username"] == "merch_f")
        self.assertEqual(managed_user["role"], "planner")
        self.assertIsNotNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "StartPass88"))

        duplicate = self.wsgi_request(
            app,
            "/accounts",
            method="POST",
            cookie=admin_cookie,
            body=urlencode(
                {
                    "username": "MERCH_F",
                    "display_name": "重复账号",
                    "role": "planner",
                    "password": "AnotherPass88",
                    "confirm_password": "AnotherPass88",
                }
            ).encode(),
        )
        self.assertTrue(duplicate["status"].startswith("400"))
        self.assertIn("该登录账号已存在", duplicate["body"].decode("utf-8"))

        login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "merch_f", "password": "StartPass88"}).encode(),
        )
        managed_cookie = dict(login["headers"])["Set-Cookie"].split(";", 1)[0]
        wrong_current_password = self.wsgi_request(
            app,
            "/profile/password",
            method="POST",
            cookie=managed_cookie,
            body=urlencode(
                {
                    "current_password": "WrongPass88",
                    "new_password": "PersonalPass99",
                    "confirm_password": "PersonalPass99",
                }
            ).encode(),
        )
        self.assertTrue(wrong_current_password["status"].startswith("400"))
        self.assertIn("当前密码不正确", wrong_current_password["body"].decode("utf-8"))

        changed = self.wsgi_request(
            app,
            "/profile/password",
            method="POST",
            cookie=managed_cookie,
            body=urlencode(
                {
                    "current_password": "StartPass88",
                    "new_password": "PersonalPass99",
                    "confirm_password": "PersonalPass99",
                }
            ).encode(),
        )
        self.assertTrue(changed["status"].startswith("302"))
        self.assertIsNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "StartPass88"))
        self.assertIsNotNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "PersonalPass99"))
        self.assertTrue(self.wsgi_request(app, "/dashboard", cookie=managed_cookie)["status"].startswith("200"))

        reset = self.wsgi_request(
            app,
            f"/accounts/{managed_user['id']}/reset-password",
            method="POST",
            cookie=admin_cookie,
            body=urlencode({"new_password": "ResetPass101", "confirm_password": "ResetPass101"}).encode(),
        )
        self.assertTrue(reset["status"].startswith("302"))
        self.assertIsNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "PersonalPass99"))
        self.assertIsNotNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "ResetPass101"))
        invalidated_session = self.wsgi_request(app, "/dashboard", cookie=managed_cookie)
        self.assertEqual(dict(invalidated_session["headers"])["Location"], "/login")

        disabled = self.wsgi_request(
            app,
            f"/accounts/{managed_user['id']}/toggle",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(disabled["status"].startswith("302"))
        self.assertIsNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "ResetPass101"))
        self.assertFalse(planning_db.get_user(self.planning_db_path, managed_user["id"])["is_active"])

        enabled = self.wsgi_request(
            app,
            f"/accounts/{managed_user['id']}/toggle",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(enabled["status"].startswith("302"))
        self.assertIsNotNone(planning_db.authenticate_user(self.planning_db_path, "merch_f", "ResetPass101"))

        self_toggle = self.wsgi_request(
            app,
            f"/accounts/{planning_db.authenticate_user(self.planning_db_path, 'planning_admin', 'demo123')['id']}/toggle",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(self_toggle["status"].startswith("400"))
        self.assertIn("不能停用当前登录", self_toggle["body"].decode("utf-8"))

    def test_last_active_planning_admin_cannot_be_disabled(self):
        admin = planning_db.authenticate_user(self.planning_db_path, "planning_admin", "demo123")
        with self.assertRaisesRegex(ValueError, "最后一个有效的企划管理员"):
            planning_db.set_user_active(self.planning_db_path, admin["id"], False)
        self.assertTrue(planning_db.get_user(self.planning_db_path, admin["id"])["is_active"])

    def test_planning_workbench_login_and_sync(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "token")
        login = self.wsgi_request(app, "/login", method="POST", body=urlencode({"username": "planner", "password": "demo123"}).encode())
        self.assertTrue(login["status"].startswith("302"))
        cookie = dict(login["headers"])["Set-Cookie"].split(";", 1)[0]
        source = {"id": 9, "style_code": "M009", "style_color": "M009-黑", "product_name": "测试款", "season_year": "2026秋", "supplier": "供应商", "category": "其他", "actual_cost": 150, "tax_included_price": 150, "image_url": "https://example.com/images/m009.jpg", "status": "pending", "lifecycle_status": "active", "source_version_no": 1, "updated_at": "", "creator_name": "跟单员"}
        withdrawn_source = dict(source, id=10, style_code="M010", product_name="误同步的已完成款")
        planning_db.upsert_source_products(self.planning_db_path, [withdrawn_source])
        with patch.object(app, "fetch_catalog_products", return_value={"source": "cangbaoge", "items": [source]}):
            rejected = self.wsgi_request(app, "/sync", method="POST", cookie=cookie)
        self.assertTrue(rejected["status"].startswith("400"))
        self.assertIn("未完成流程、图片和含税价准入校验", rejected["body"].decode("utf-8"))
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, source["id"]))
        catalog_payload = {
            "source": "cangbaoge",
            "items": [source],
            "withdrawn_ids": [10],
            "image_updates": [],
            "workflow_gate": True,
            "workflow_gate_status": "pending",
            "image_gate": True,
            "cost_gate": True,
            "required_source_fields": ["season_year", "style_code", "style_color", "product_name", "supplier"],
            "eligibility_gate_version": 3,
        }
        with patch.object(app, "fetch_catalog_products", return_value=catalog_payload):
            response = self.wsgi_request(app, "/sync", method="POST", cookie=cookie)
        self.assertTrue(response["status"].startswith("302"))
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 9)["style_code"], "M009")
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, 10))

        # Exercise the automatic path independently from the just-completed
        # manual sync, which normally suppresses a redundant immediate retry.
        app._automatic_sync_last_started_at = None
        with patch.object(app, "fetch_catalog_products", return_value=catalog_payload) as fetch_mock:
            first_workbench = self.wsgi_request(app, "/workbench", cookie=cookie)["body"].decode("utf-8")
            app.wait_for_automatic_sync()
            workbench = self.wsgi_request(app, "/workbench", cookie=cookie)["body"].decode("utf-8")
        self.assertIn("正在后台同步藏宝阁资料", first_workbench)
        fetch_mock.assert_called_once_with([9], timeout=3)
        sync_message = "已自动同步 1 条藏宝阁“A/B协作中”资料。"
        self.assertEqual(workbench.count(sync_message), 1)
        self.assertNotIn("当前结果", workbench)
        self.assertLess(workbench.index(sync_message), workbench.index("<form class='workbench-filter'"))

    def test_automatic_sync_does_not_block_or_duplicate_workbench_reads(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test", "token")
        user = planning_db.authenticate_user(self.planning_db_path, "planner", "demo123")
        started = Event()
        release = Event()
        payload = {
            "source": "cangbaoge",
            "items": [],
            "withdrawn_ids": [],
            "image_updates": [],
            "workflow_gate": True,
            "workflow_gate_status": "pending",
            "image_gate": True,
            "cost_gate": True,
            "required_source_fields": ["season_year", "style_code", "style_color", "product_name", "supplier"],
            "eligibility_gate_version": 3,
        }

        def delayed_fetch(*args, **kwargs):
            started.set()
            release.wait(timeout=2)
            return payload

        with patch.object(app, "fetch_catalog_products", side_effect=delayed_fetch) as fetch_mock:
            first_page = app.render_workbench(user, {})
            self.assertTrue(started.wait(timeout=1))
            second_page = app.render_workbench(user, {"status": "waiting"})
            self.assertEqual(fetch_mock.call_count, 1)
            self.assertIn("正在后台同步藏宝阁资料", first_page)
            self.assertIn("正在后台同步藏宝阁资料", second_page)
            release.set()
            app.wait_for_automatic_sync()
            completed_page = app.render_workbench(user, {})

        self.assertIn("已自动同步 0 条藏宝阁“A/B协作中”资料。", completed_page)

    def test_planning_database_uses_wal_and_reads_during_batch_write(self):
        with planning_db.get_connection(self.planning_db_path) as connection:
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(str(journal_mode).lower(), "wal")
        self.assertEqual(busy_timeout, planning_db.SQLITE_BUSY_TIMEOUT_MS)

        with planning_db.get_connection(self.planning_db_path) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            writer.execute(
                "UPDATE users SET display_name = display_name WHERE username = ?",
                ("planner",),
            )
            user = planning_db.authenticate_user(self.planning_db_path, "planner", "demo123")
            self.assertEqual(user["username"], "planner")
            writer.rollback()

    def test_workbench_rematches_stale_categories_without_per_row_database_queries(self):
        source = {
            "id": 991,
            "style_code": "FAST-991",
            "product_name": "新款连衣裙",
            "season_year": "2026秋冬",
            "supplier": "供应商",
            "category": "已删除品类",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/fast.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                """
                INSERT INTO pricing_records (
                    publication_id, source_product_id, source_version_no,
                    season_year, style_code, product_name, supplier, category,
                    channel, cost, fixed_multiplier, supplier_coefficient,
                    raw_price, calculated_price, launch_price, status,
                    operator_name, created_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, '', 150, 4.2, 1, 630, 629, 629, 'suggested', 'F', ?)
                """,
                (
                    "PC-FAST-991",
                    991,
                    "2026秋冬",
                    "FAST-991",
                    "新款连衣裙",
                    "供应商",
                    "已删除品类",
                    planning_db.utc_now(),
                ),
            )
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        with patch.object(
            planning_db,
            "validate_category_option",
            side_effect=AssertionError("工作台不应按条查询品类"),
        ), patch.object(
            planning_db,
            "resolve_product_category",
            side_effect=AssertionError("工作台不应按条重新打开数据库"),
        ):
            entries = app.workbench_entries("2026秋冬", "suggested")

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]["category"], "连衣裙")

    def test_sync_withdraws_completed_sources_and_preserves_pricing_audit(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        pending = {
            "id": 201,
            "style_code": "SYNC-201",
            "style_color": "SYNC-201-黑",
            "product_name": "A/B协作中的针织款",
            "season_year": "2026秋冬",
            "supplier": "同步供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "image_url": "https://example.com/images/sync-201.jpg",
            "source_version_no": 1,
        }
        completed_unworked = dict(pending, id=202, style_code="SYNC-202", product_name="误同步已完成款")
        completed_worked = dict(pending, id=203, style_code="SYNC-203", product_name="已测算后完成款")
        planning_db.upsert_source_products(
            self.planning_db_path,
            [pending, completed_unworked, completed_worked],
        )
        pricing_record = planning_db.create_pricing_record(
            self.planning_db_path,
            completed_worked,
            "测试企划员",
        )
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE source_products SET status = 'published' WHERE id IN (202, 203)"
            )

        result = planning_db.synchronize_source_products(
            self.planning_db_path,
            [pending],
            withdrawn_ids=[202, 203],
        )

        self.assertEqual(result, {"synced": 1, "removed": 1, "withdrawn": 1})
        self.assertIsNone(planning_db.get_source_product(self.planning_db_path, 202))
        self.assertEqual(planning_db.get_source_product(self.planning_db_path, 203)["lifecycle_status"], "withdrawn")
        self.assertIsNotNone(planning_db.get_pricing_record(self.planning_db_path, pricing_record["id"]))
        self.assertEqual([item["id"] for item in planning_db.list_source_products(self.planning_db_path)], [201])

        second_result = planning_db.synchronize_source_products(self.planning_db_path, [pending])
        self.assertEqual(second_result, {"synced": 1, "removed": 0, "withdrawn": 0})

    def test_sync_does_not_withdraw_pending_source_only_because_response_omits_it(self):
        source = {
            "id": 204,
            "style_code": "SYNC-204",
            "product_name": "仍在A/B协作中的款式",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])

        result = planning_db.synchronize_source_products(self.planning_db_path, [])

        self.assertEqual(result, {"synced": 0, "removed": 0, "withdrawn": 0})
        self.assertIsNotNone(planning_db.get_source_product(self.planning_db_path, 204))

    def test_workbench_paginates_50_items_and_merges_filter_toolbar(self):
        products = [
            {
                "id": product_id,
                "style_code": f"PAGE-{product_id}",
                "style_color": f"PAGE-{product_id}-黑",
                "product_name": f"分页测试毛衣 {product_id}",
                "season_year": "2026秋冬",
                "supplier": "分页测试供应商",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            }
            for product_id in range(1001, 1052)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")

        page_one = self.wsgi_request(
            app,
            "/workbench?season_year=2026%E7%A7%8B%E5%86%AC&status=waiting&page=1",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertEqual(page_one.count("id='pricing-row-"), 50)
        self.assertEqual(page_one.count("name='suggest_ids'"), 50)
        self.assertNotIn("当前结果", page_one)
        self.assertNotIn("商品资料已加载，可按条件筛选。", page_one)
        self.assertNotIn("<div class='workbench-toolbar-summary'>", page_one)
        self.assertIn("class='workbench-search'", page_one)
        self.assertIn("class='catalog-sync-form'", page_one)
        self.assertIn(".sync-condition-note", page_one)
        self.assertIn("每页 50 款 · 第 1 / 2 页 · 共 51 款", page_one)
        self.assertEqual(page_one.count("aria-label='列表顶部分页'"), 1)
        self.assertEqual(page_one.count("aria-label='列表底部分页'"), 1)
        self.assertIn("<a class='button pagination-link pagination-number", page_one)
        self.assertIn("<span>第 1 / 2 页</span>", page_one)
        self.assertIn("class='pricing-batch-form pricing-batch-inline'", page_one)
        self.assertLess(page_one.index("<form id='pricing-batch-form'"), page_one.index("aria-label='列表顶部分页'"))
        self.assertNotIn("pricing-batch-actions-row", page_one)
        self.assertLess(page_one.index("批量测算上新价"), page_one.index("<div class='pricing-selection-toolbar'>"))
        self.assertLess(page_one.index("<div class='pricing-selection-toolbar'>"), page_one.index("class='table-wrap pricing-table-wrap'"))
        self.assertIn("<button class='primary' type='submit'>筛选</button>", page_one)
        self.assertIn("导出Excel", page_one)
        self.assertNotIn("导出Excel（", page_one)
        self.assertNotIn("id='pricing-import-form'", page_one)
        self.assertNotIn("导入并保存初审资料", page_one)
        self.assertNotIn("待初审 Excel 请仅修改黄色列", page_one)
        self.assertNotIn("管理员可导出查看", page_one)
        self.assertIn("href='/workbench?season_year=2026%E7%A7%8B%E5%86%AC&amp;status=waiting&amp;page=2'", page_one)
        self.assertLess(page_one.index("<form class='workbench-search'"), page_one.index("<form class='workbench-filter'"))
        self.assertNotIn("<section class='filter-bar'>", page_one)

        search_page = self.wsgi_request(
            app,
            "/workbench?season_year=2026%E7%A7%8B%E5%86%AC&status=waiting&search=PAGE-1001%2CPAGE-1051",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertEqual(search_page.count("id='pricing-row-"), 2)
        self.assertIn("value='PAGE-1001,PAGE-1051'", search_page)
        self.assertIn("PAGE-1001-黑", search_page)
        self.assertIn("PAGE-1051-黑", search_page)
        self.assertNotIn("id='pricing-row-1002'", search_page)
        self.assertIn("每页 50 款 · 第 1 / 1 页 · 共 2 款", search_page)

        page_two = self.wsgi_request(
            app,
            "/workbench?season_year=2026%E7%A7%8B%E5%86%AC&status=waiting&page=2",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertEqual(page_two.count("id='pricing-row-"), 1)
        self.assertEqual(page_two.count("name='suggest_ids'"), 1)
        self.assertIn("每页 50 款 · 第 2 / 2 页 · 共 51 款", page_two)
        self.assertIn("id='pricing-row-1001'", page_two)

        clamped_page = self.wsgi_request(
            app,
            "/workbench?season_year=2026%E7%A7%8B%E5%86%AC&status=waiting&page=999",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn("每页 50 款 · 第 2 / 2 页 · 共 51 款", clamped_page)

    def test_cross_page_selection_prices_all_waiting_items_without_posting_every_id(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027春夏", None, 600, 4)
        products = [
            {
                "id": 3000 + index,
                "style_code": f"ALL-{index:03d}",
                "style_color": f"ALL-{index:03d}-黑",
                "product_name": f"跨页批量毛衣 {index}",
                "season_year": "2027春夏",
                "supplier": "跨页测试供应商",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(101)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")

        page = self.wsgi_request(
            app,
            "/workbench?season_year=2027%E6%98%A5%E5%A4%8F&status=waiting",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（101）", page)
        self.assertIn("id='pricing-selection-scope'", page)
        self.assertIn("const filteredActionCounts = {\"suggest\": 101", page)
        self.assertEqual(page.count("name='suggest_ids'"), 50)

        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "suggest",
                    "selection_scope": "filtered",
                    "season_year": "2027春夏",
                }
            ).encode("utf-8"),
            cookie=planner_cookie,
        )
        self.assertTrue(response["status"].startswith("302"))
        self.assertIn("status=suggested", dict(response["headers"])["Location"])
        records = planning_db.list_pricing_records(self.planning_db_path, season_year="2027春夏")
        self.assertEqual(len(records), 101)
        self.assertEqual({record["calculated_price"] for record in records}, {399})

    def test_filtered_batch_suggest_skips_waiting_items_without_valid_cost(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027秋冬", None, 600, 4)
        products = [
            {
                "id": 3090,
                "style_code": "FILTERED-COST-OK",
                "product_name": "筛选批量有效成本款",
                "season_year": "2027秋冬",
                "supplier": "筛选测试供应商",
                "category": "其他",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 3091,
                "style_code": "FILTERED-COST-MISSING",
                "product_name": "筛选批量缺少成本款",
                "season_year": "2027秋冬",
                "supplier": "筛选测试供应商",
                "category": "其他",
                "actual_cost": None,
                "status": "pending",
                "source_version_no": 1,
            },
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")

        page = self.wsgi_request(
            app,
            "/workbench?season_year=2027%E7%A7%8B%E5%86%AC&status=waiting",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（1）", page)
        self.assertIn('"suggest": 1', page)

        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "suggest",
                    "selection_scope": "filtered",
                    "season_year": "2027秋冬",
                    "status": "waiting",
                }
            ).encode("utf-8"),
            cookie=planner_cookie,
        )
        self.assertTrue(response["status"].startswith("302"))
        records = planning_db.list_pricing_records(self.planning_db_path, season_year="2027秋冬")
        self.assertEqual([record["source_product_id"] for record in records], [3090])

    def test_batch_suggest_reinfers_stale_category_after_rule_options_change(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027春夏", None, 600, 4)
        product = {
            "id": 3099,
            "style_code": "STALE-CATEGORY-3099",
            "style_color": "STALE-CATEGORY-3099-黑",
            "product_name": "历史同步毛衣资料",
            "season_year": "2027春夏",
            "supplier": "历史品类供应商",
            "category": "其他",
            "actual_cost": 100,
            "status": "pending",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        planning_db.save_category_option(self.planning_db_path, "历史品类", "历史同步毛衣", 80)
        product["category"] = "历史品类"
        planning_db.upsert_source_products(self.planning_db_path, [product])
        old_option = next(item for item in planning_db.list_category_options(self.planning_db_path) if item["name"] == "历史品类")
        planning_db.delete_category_option(self.planning_db_path, old_option["id"])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")

        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode({"batch_action": "suggest", "selection_scope": "selected", "suggest_ids": "3099"}).encode("utf-8"),
            cookie=planner_cookie,
        )

        self.assertTrue(response["status"].startswith("302"))
        record = planning_db.list_pricing_records(self.planning_db_path, season_year="2027春夏")[0]
        self.assertEqual(record["category"], "其他")
        self.assertEqual(record["calculated_price"], 399)

    def test_filtered_batch_initial_review_rematches_deleted_category(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027春夏", None, 600, 4)
        planning_db.save_category_option(self.planning_db_path, "临时旧品类", "临时测试", 80)
        product = {
            "id": 3100,
            "style_code": "FILTERED-REVIEW-STALE-CATEGORY",
            "product_name": "临时测试款",
            "season_year": "2027春夏",
            "supplier": "跨页初审供应商",
            "category": "临时旧品类",
            "actual_cost": 100,
            "status": "pending",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute(
                "UPDATE pricing_records SET channel = '天猫' WHERE id = ?",
                (record["id"],),
            )
        old_option = next(
            option
            for option in planning_db.list_category_options(self.planning_db_path)
            if option["name"] == "临时旧品类"
        )
        planning_db.delete_category_option(self.planning_db_path, old_option["id"])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "submit-review",
                    "selection_scope": "filtered",
                    "season_year": "2027春夏",
                    "status": "suggested",
                }
            ).encode("utf-8"),
            cookie=self.login_cookie(app, "planner"),
        )
        self.assertTrue(response["status"].startswith("302"))
        updated = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(updated["status"], "review_pending")
        self.assertEqual(updated["category"], "其他")

    def test_filtered_batch_initial_review_reports_unsaved_channels_atomically(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027春夏", None, 600, 4)
        products = [
            {
                "id": product_id,
                "style_code": f"FILTERED-CHANNEL-{product_id}",
                "product_name": f"待填写渠道款 {product_id}",
                "season_year": "2027春夏",
                "supplier": "跨页初审供应商",
                "category": "其他",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            }
            for product_id in (3110, 3111)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "商品部企划员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")

        response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "submit-review",
                    "selection_scope": "filtered",
                    "season_year": "2027春夏",
                    "status": "suggested",
                }
            ).encode("utf-8"),
            cookie=self.login_cookie(app, "planner"),
        )

        self.assertTrue(response["status"].startswith("400"))
        self.assertIn("有 2 款尚未填写渠道划分", response["body"].decode("utf-8"))
        self.assertEqual(
            {record["status"] for record in planning_db.list_pricing_records(self.planning_db_path)},
            {"suggested"},
        )

    def test_filtered_selection_runs_each_later_stage_across_pages_and_exports_history(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2028春夏", None, 600, 4)
        products = [
            {
                "id": 3200 + index,
                "style_code": f"FLOW-{index:03d}",
                "style_color": f"FLOW-{index:03d}-黑",
                "product_name": f"全流程跨页毛衣 {index}",
                "season_year": "2028春夏",
                "supplier": "全流程测试供应商",
                "category": "其他",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(101)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "商品部企划员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        suggested_page = self.wsgi_request(
            app,
            "/workbench?season_year=2028%E6%98%A5%E5%A4%8F&status=suggested",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（101）", suggested_page)
        self.assertIn('"submit-review": 101', suggested_page)
        self.assertEqual(suggested_page.count("name='submit_review_ids'"), 50)
        suggested_export = self.wsgi_request(
            app,
            "/pricing/export.xlsx?season_year=2028%E6%98%A5%E5%A4%8F&status=suggested&selection_scope=filtered",
            cookie=planner_cookie,
        )
        suggested_sheet = load_workbook(io.BytesIO(suggested_export["body"])).active
        self.assertEqual(suggested_sheet.max_row, 102)
        self.assertFalse(suggested_sheet["O2"].protection.locked)
        for row_number in range(2, suggested_sheet.max_row + 1):
            suggested_sheet.cell(row_number, 17).value = "天猫"
        edited_workbook = io.BytesIO()
        suggested_sheet.parent.save(edited_workbook)
        import_body, import_content_type = self.workbook_multipart(edited_workbook.getvalue())
        import_response = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=import_body,
            content_type=import_content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(import_response["status"].startswith("302"))
        self.assertEqual(
            {record["channel"] for record in planning_db.list_pricing_records(self.planning_db_path)},
            {"天猫"},
        )
        initial_response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "submit-review",
                    "selection_scope": "filtered",
                    "season_year": "2028春夏",
                    "status": "suggested",
                }
            ).encode("utf-8"),
            cookie=planner_cookie,
        )
        self.assertTrue(initial_response["status"].startswith("302"))
        self.assertEqual(
            sum(record["status"] == "review_pending" for record in planning_db.list_pricing_records(self.planning_db_path)),
            101,
        )

        review_page = self.wsgi_request(
            app,
            "/workbench?season_year=2028%E6%98%A5%E5%A4%8F&status=review_pending",
            cookie=admin_cookie,
        )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（101）", review_page)
        self.assertIn('"approve": 101', review_page)
        self.assertEqual(review_page.count("name='approve_ids'"), 50)
        approval_response = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                {
                    "batch_action": "approve",
                    "selection_scope": "filtered",
                    "season_year": "2028春夏",
                    "status": "review_pending",
                }
            ).encode("utf-8"),
            cookie=admin_cookie,
        )
        self.assertTrue(approval_response["status"].startswith("302"))
        self.assertEqual(
            sum(record["status"] == "confirmed" for record in planning_db.list_pricing_records(self.planning_db_path)),
            101,
        )

        confirmed_page = self.wsgi_request(
            app,
            "/workbench?season_year=2028%E6%98%A5%E5%A4%8F&status=confirmed",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（101）", confirmed_page)
        self.assertIn('"publish": 101', confirmed_page)
        self.assertEqual(confirmed_page.count("name='publish_ids'"), 50)
        app.catalog_api_token = "planning-secret"
        publication_result = json.dumps({"status": "published"}).encode("utf-8")
        with patch("planning_center.web.urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(publication_result)) as mocked_urlopen:
            publish_response = self.wsgi_request(
                app,
                "/pricing/batch",
                method="POST",
                body=urlencode(
                    {
                        "batch_action": "publish",
                        "selection_scope": "filtered",
                        "season_year": "2028春夏",
                        "status": "confirmed",
                    }
                ).encode("utf-8"),
                cookie=planner_cookie,
            )
        self.assertTrue(publish_response["status"].startswith("302"))
        self.assertEqual(mocked_urlopen.call_count, 101)
        self.assertEqual(
            sum(record["status"] == "published" for record in planning_db.list_pricing_records(self.planning_db_path)),
            101,
        )

        with patch.object(app, "fetch_catalog_products", return_value=[]):
            published_page = self.wsgi_request(
                app,
                "/workbench?season_year=2028%E6%98%A5%E5%A4%8F&status=published",
                cookie=planner_cookie,
            )["body"].decode("utf-8")
        self.assertIn("选择全部筛选资料（101）", published_page)
        self.assertEqual(published_page.count("name='export_ids'"), 50)
        published_export = self.wsgi_request(
            app,
            "/pricing/export.xlsx?season_year=2028%E6%98%A5%E5%A4%8F&status=published&selection_scope=filtered",
            cookie=planner_cookie,
        )
        published_sheet = load_workbook(io.BytesIO(published_export["body"])).active
        self.assertEqual(published_sheet.max_row, 102)
        self.assertEqual(published_sheet["R2"].value, "已回传")
        self.assertFalse(published_sheet["A2"].protection.locked)
        self.assertFalse(published_sheet["O2"].protection.locked)
        self.assertFalse(published_sheet["R2"].protection.locked)
        self.assertFalse(published_sheet.protection.sheet)
        with ZipFile(io.BytesIO(published_export["body"])) as archive:
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet1.xml"))

    def test_initial_review_excel_export_and_import_save_drafts_without_advancing(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027秋冬", None, 600, 4)
        planning_db.save_category_rule(self.planning_db_path, "2027秋冬", "连衣裙", 4.2)
        products = [
            {
                "id": 4101,
                "style_code": "XLSX-001",
                "style_color": "XLSX-001-黑",
                "product_name": "Excel 测试毛衣",
                "season_year": "2027秋冬",
                "supplier": "Excel 测试供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 3,
            },
            {
                "id": 4102,
                "style_code": "XLSX-002",
                "style_color": "XLSX-002-白",
                "product_name": "Excel 测试开衫",
                "season_year": "2027秋冬",
                "supplier": "Excel 测试供应商",
                "category": "其他",
                "actual_cost": 120,
                "status": "pending",
                "source_version_no": 1,
            },
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "商品部企划员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")

        export_response = self.wsgi_request(
            app,
            "/pricing/export.xlsx?season_year=2027%E7%A7%8B%E5%86%AC",
            cookie=planner_cookie,
        )
        self.assertTrue(export_response["status"].startswith("200"))
        self.assertIn("planning-initial-review.xlsx", dict(export_response["headers"])["Content-Disposition"])
        workbook = load_workbook(io.BytesIO(export_response["body"]))
        self.assertEqual(workbook.sheetnames, ["待初审资料", "填写说明"])
        sheet = workbook["待初审资料"]
        self.assertEqual(sheet.freeze_panes, "E2")
        self.assertEqual(sheet.auto_filter.ref, "A1:R3")
        self.assertEqual(sheet["A1"].value, "定价记录ID")
        self.assertEqual(sheet["O1"].value, "初审品类")
        self.assertEqual(sheet["P1"].value, "初审上新价")
        self.assertEqual(sheet["Q1"].value, "渠道划分")
        self.assertFalse(sheet["O2"].protection.locked)
        self.assertFalse(sheet["P2"].protection.locked)
        self.assertFalse(sheet["Q2"].protection.locked)
        self.assertFalse(sheet["N2"].protection.locked)
        self.assertFalse(sheet["R2"].protection.locked)
        # Initial-review exports must remain editable in both WPS and
        # LibreOffice.  The yellow columns identify the only fields imported
        # back into the system; the gray source columns are informational.
        self.assertFalse(sheet.protection.sheet)
        with ZipFile(io.BytesIO(export_response["body"])) as archive:
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet1.xml"))
        self.assertEqual(sheet.sheet_view.selection[0].activeCell, "O2")
        self.assertIn("可修改字段：品类、上新价、渠道划分", workbook["填写说明"]["C2"].value)
        self.assertIn("兼容 WPS 和 LibreOffice", workbook["填写说明"]["C2"].value)
        instructions = [
            row[0].value
            for row in workbook["填写说明"].iter_rows(min_row=2, min_col=3, max_col=3)
            if row[0].value
        ]
        self.assertTrue(any("不要整行粘贴" in value for value in instructions))
        self.assertEqual(len(sheet.data_validations.dataValidation), 2)

        row_by_style = {sheet.cell(row, 6).value: row for row in range(2, sheet.max_row + 1)}
        target_row = row_by_style["XLSX-001"]
        sheet.cell(target_row, 15).value = "连衣裙"
        sheet.cell(target_row, 16).value = 639
        sheet.cell(target_row, 17).value = "天猫"
        second_row = row_by_style["XLSX-002"]
        sheet.cell(second_row, 17).value = "唯品"
        buffer = io.BytesIO()
        workbook.save(buffer)
        body, content_type = self.workbook_multipart(buffer.getvalue())
        import_response = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(import_response["status"].startswith("302"))
        self.assertIn("status=suggested", dict(import_response["headers"])["Location"])

        records = {
            record["style_code"]: record
            for record in planning_db.list_pricing_records(self.planning_db_path, season_year="2027秋冬")
        }
        self.assertEqual(records["XLSX-001"]["category"], "连衣裙")
        self.assertEqual(records["XLSX-001"]["calculated_price"], 629)
        self.assertEqual(records["XLSX-001"]["launch_price"], 639)
        self.assertEqual(records["XLSX-001"]["channel"], "天猫")
        self.assertEqual(records["XLSX-001"]["status"], "suggested")
        self.assertEqual(records["XLSX-002"]["channel"], "唯品")
        self.assertEqual(records["XLSX-002"]["status"], "suggested")

    def test_review_save_and_approve_sync_same_style_colors(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027秋冬", None, 600, 4)
        products = [
            {
                "id": 4141,
                "style_code": "STYLE-SYNC-001",
                "style_color": "STYLE-SYNC-001-黑",
                "product_name": "同款联动测试款黑",
                "season_year": "2027秋冬",
                "supplier": "同款联动供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 4142,
                "style_code": "STYLE-SYNC-001",
                "style_color": "STYLE-SYNC-001-白",
                "product_name": "同款联动测试款白",
                "season_year": "2027秋冬",
                "supplier": "同款联动供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 4143,
                "style_code": "STYLE-SYNC-002",
                "style_color": "STYLE-SYNC-002-黑",
                "product_name": "不同款号测试款",
                "season_year": "2027秋冬",
                "supplier": "同款联动供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            },
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        records = [planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员") for product in products]
        for record, price, channel in zip(records, (609, 619, 629), ("天猫", "唯品", "天猫")):
            planning_db.submit_pricing_for_review(
                self.planning_db_path,
                record["id"],
                price,
                "商品部企划员",
                "其他",
                channel,
            )

        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        admin_cookie = self.login_cookie(app, "planning_admin")
        saved = self.wsgi_request(
            app,
            f"/pricing/{records[0]['id']}/review-save",
            method="POST",
            body=urlencode({"launch_price": "699", "channel": "唯品"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(saved["status"].startswith("302"))
        self.assertIn("同款 2 个款色已同步", unquote(dict(saved["headers"])["Location"]).replace("+", " "))
        synced_records = {
            int(record["id"]): record
            for record in planning_db.list_pricing_records(self.planning_db_path)
        }
        self.assertEqual(synced_records[records[0]["id"]]["launch_price"], 699)
        self.assertEqual(synced_records[records[0]["id"]]["channel"], "唯品")
        self.assertEqual(synced_records[records[1]["id"]]["launch_price"], 699)
        self.assertEqual(synced_records[records[1]["id"]]["channel"], "唯品")
        self.assertEqual(synced_records[records[2]["id"]]["launch_price"], 629)
        self.assertEqual(synced_records[records[2]["id"]]["channel"], "天猫")

        approved = self.wsgi_request(
            app,
            f"/pricing/{records[0]['id']}/approve",
            method="POST",
            body=urlencode({"launch_price": "699", "channel": "唯品"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(approved["status"].startswith("302"))
        self.assertIn("同款 2 个款色一并完成复核", unquote(dict(approved["headers"])["Location"]).replace("+", " "))
        final_records = {
            int(record["id"]): record
            for record in planning_db.list_pricing_records(self.planning_db_path)
        }
        self.assertEqual(final_records[records[0]["id"]]["status"], "confirmed")
        self.assertEqual(final_records[records[1]["id"]]["status"], "confirmed")
        self.assertEqual(final_records[records[2]["id"]]["status"], "review_pending")

    def test_batch_approve_handles_same_style_colors_without_duplicate_failure(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027秋冬", None, 600, 4)
        products = [
            {
                "id": 4151 + offset,
                "style_code": "STYLE-BATCH-SYNC",
                "style_color": f"STYLE-BATCH-SYNC-{color}",
                "product_name": f"同款批量测试款{color}",
                "season_year": "2027秋冬",
                "supplier": "同款批量供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for offset, color in enumerate(("黑", "白"))
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        records = [planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员") for product in products]
        for record in records:
            planning_db.submit_pricing_for_review(
                self.planning_db_path,
                record["id"],
                599,
                "商品部企划员",
                "其他",
                "天猫",
            )

        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        admin_cookie = self.login_cookie(app, "planning_admin")
        body_values = [
            ("batch_action", "approve"),
            ("approve_ids", str(records[0]["id"])),
            ("approve_ids", str(records[1]["id"])),
            (f"review_price_{records[0]['id']}", "599"),
            (f"review_price_{records[1]['id']}", "599"),
            (f"review_channel_{records[0]['id']}", "天猫"),
            (f"review_channel_{records[1]['id']}", "天猫"),
        ]
        approved = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(body_values).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(approved["status"].startswith("302"))
        self.assertIn("status=confirmed", dict(approved["headers"])["Location"])
        self.assertTrue(all(record["status"] == "confirmed" for record in planning_db.list_pricing_records(self.planning_db_path)))

    def test_review_excel_export_and_import_is_editable_for_admin_only(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027秋冬", None, 600, 4)
        product = {
            "id": 4151,
            "style_code": "XLSX-REVIEW-001",
            "style_color": "XLSX-REVIEW-001-黑",
            "product_name": "Excel 复核测试款",
            "season_year": "2027秋冬",
            "supplier": "Excel 复核测试供应商",
            "category": "其他",
            "actual_cost": 150,
            "status": "pending",
            "source_version_no": 2,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
        submitted = planning_db.submit_pricing_for_review(
            self.planning_db_path,
            record["id"],
            609,
            "商品部企划员",
            "其他",
            "天猫",
        )
        mixed_product = {**product, "id": 4152, "style_code": "XLSX-REVIEW-002", "style_color": "XLSX-REVIEW-002-白"}
        planning_db.upsert_source_products(self.planning_db_path, [mixed_product])
        planning_db.create_pricing_record(self.planning_db_path, mixed_product, "商品部企划员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        admin_cookie = self.login_cookie(app, "planning_admin")
        planner_cookie = self.login_cookie(app, "planner")

        admin_page = self.wsgi_request(
            app,
            "/workbench?season_year=2027%E7%A7%8B%E5%86%AC&status=review_pending",
            cookie=admin_cookie,
        )["body"].decode("utf-8")
        self.assertIn("id='pricing-import-form'", admin_page)
        self.assertIn("导入并保存复核资料", admin_page)
        self.assertNotIn("导入并保存初审资料", admin_page)

        planner_page = self.wsgi_request(
            app,
            "/workbench?season_year=2027%E7%A7%8B%E5%86%AC&status=review_pending",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertNotIn("id='pricing-import-form'", planner_page)

        mixed_admin_page = self.wsgi_request(
            app,
            "/workbench?search=XLSX-REVIEW-001%2CXLSX-REVIEW-002",
            cookie=admin_cookie,
        )["body"].decode("utf-8")
        self.assertNotIn("id='pricing-import-form'", mixed_admin_page)

        exported = self.wsgi_request(
            app,
            "/pricing/export.xlsx?season_year=2027%E7%A7%8B%E5%86%AC&status=review_pending&selection_scope=filtered",
            cookie=admin_cookie,
        )
        self.assertTrue(exported["status"].startswith("200"))
        workbook = load_workbook(io.BytesIO(exported["body"]))
        self.assertEqual(workbook.sheetnames, ["待复核资料", "填写说明"])
        sheet = workbook["待复核资料"]
        self.assertEqual(sheet.max_row, 2)
        self.assertFalse(sheet["O2"].protection.locked)
        self.assertFalse(sheet["P2"].protection.locked)
        self.assertFalse(sheet["Q2"].protection.locked)
        self.assertFalse(sheet.protection.sheet)
        self.assertIn("可修改字段：上新价、渠道划分", workbook["填写说明"]["C2"].value)
        self.assertIn("导入只保存复核资料，不会自动通过复核", workbook["填写说明"]["C2"].value)
        for worksheet in workbook.worksheets:
            for row in worksheet.iter_rows():
                self.assertTrue(all(not cell.protection.locked for cell in row))
            self.assertFalse(worksheet.protection.sheet)
        with ZipFile(io.BytesIO(exported["body"])) as archive:
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet1.xml"))
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet2.xml"))

        sheet["F2"] = "不可修改款号"
        sheet["J2"] = 999
        sheet["O2"] = "连衣裙"
        sheet["P2"] = 619
        sheet["Q2"] = "唯品"
        edited = io.BytesIO()
        workbook.save(edited)
        body, content_type = self.workbook_multipart(edited.getvalue(), filename="review.xlsx")
        imported = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=admin_cookie,
        )
        self.assertTrue(imported["status"].startswith("302"))
        self.assertIn("status=review_pending", dict(imported["headers"])["Location"])
        updated = planning_db.get_pricing_record(self.planning_db_path, submitted["id"])
        self.assertEqual(updated["style_code"], "XLSX-REVIEW-001")
        self.assertEqual(updated["cost"], 150)
        self.assertEqual(updated["category"], "其他")
        self.assertEqual(updated["launch_price"], 619)
        self.assertEqual(updated["channel"], "唯品")
        self.assertEqual(updated["status"], "review_pending")

        # A planner cannot use the review-stage workbook, even when the
        # workbook itself is a valid, fully editable xlsx file.
        body, content_type = self.workbook_multipart(edited.getvalue(), filename="review-for-planner.xlsx")
        rejected = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(rejected["status"].startswith("400"))
        self.assertIn("不属于待初审权限", rejected["body"].decode("utf-8"))

    def test_initial_review_excel_import_rejects_stale_source_version_atomically(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2027春", None, 600, 4)
        products = [
            {
                "id": 4201 + index,
                "style_code": f"STALE-{index}",
                "product_name": f"版本测试毛衣 {index}",
                "season_year": "2027春",
                "supplier": "版本测试供应商",
            "category": "其他",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(2)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        planning_db.create_pricing_records(self.planning_db_path, products, "商品部企划员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        exported = self.wsgi_request(app, "/pricing/export.xlsx", cookie=planner_cookie)
        workbook = load_workbook(io.BytesIO(exported["body"]))
        sheet = workbook["待初审资料"]
        for row_number in range(2, 4):
            sheet.cell(row_number, 16).value = 459
            sheet.cell(row_number, 17).value = "天猫"
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE source_products SET source_version_no = 2 WHERE id = 4202")
        buffer = io.BytesIO()
        workbook.save(buffer)
        body, content_type = self.workbook_multipart(buffer.getvalue())

        response = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(response["status"].startswith("400"))
        self.assertIn("来源版本已变化", response["body"].decode("utf-8"))
        records = planning_db.list_pricing_records(self.planning_db_path, season_year="2027春")
        self.assertEqual({record["launch_price"] for record in records}, {399})
        self.assertEqual({record["channel"] for record in records}, {""})

    def test_dashboard_uses_new_arrival_review_card_title(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")

        dashboard = self.wsgi_request(app, "/dashboard", cookie=cookie)["body"].decode("utf-8")

        self.assertIn("<h2>上新审核</h2>", dashboard)
        self.assertNotIn("<h2>上新定价</h2>", dashboard)

    def test_pricing_workbench_uses_one_card_and_requires_admin_review(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        planning_db.save_category_rule(self.planning_db_path, "2026秋冬", "连衣裙", 4.2)
        source = {
            "id": 31,
            "style_code": "M031",
            "style_color": "M031-黑",
            "image_url": "https://example.com/m031.jpg",
            "product_name": "审核测试款",
            "season_year": "2026秋冬",
            "supplier": "供应商审核",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
            "updated_at": "",
            "creator_name": "跟单员",
        }
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planner", "password": "demo123"}).encode(),
        )
        planner_cookie = dict(planner_login["headers"])["Set-Cookie"].split(";", 1)[0]
        with patch.object(
            app,
            "fetch_catalog_products",
            return_value={
                "source": "cangbaoge",
                "items": [source],
                "withdrawn_ids": [],
                "image_updates": [],
                "workflow_gate": True,
                "workflow_gate_status": "pending",
                "image_gate": True,
                "cost_gate": True,
                "required_source_fields": ["season_year", "style_code", "style_color", "product_name", "supplier"],
                "eligibility_gate_version": 3,
            },
        ):
            self.wsgi_request(app, "/sync", method="POST", cookie=planner_cookie)
        suggest = self.wsgi_request(
            app,
            "/pricing/suggest",
            method="POST",
            body=urlencode({"product_id": "31", "category": "其他"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(suggest["status"].startswith("302"))
        self.assertTrue(dict(suggest["headers"])["Location"].endswith("#pricing-row-31"))
        record = planning_db.list_pricing_records(self.planning_db_path)[0]
        self.assertEqual(record["status"], "suggested")
        workbench = self.wsgi_request(app, "/workbench", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertEqual(workbench.count("<section class='panel pricing-board'>"), 1)
        self.assertEqual(workbench.count("data-resizable-columns='pricing-v1'"), 1)
        self.assertEqual(workbench.count("class='column-resize-handle'"), 15)
        self.assertEqual(workbench.count("role='separator'"), 15)
        self.assertIn("['ArrowLeft', 'ArrowRight']", workbench)
        self.assertNotIn("id='pricing-reset-columns'", workbench)
        self.assertNotIn("恢复默认列宽", workbench)
        self.assertNotIn("本页 50 款", workbench)
        self.assertIn("planning-workbench-column-widths-v1", workbench)
        self.assertIn("table-layout:fixed", workbench)
        self.assertNotIn("<article class='product-card'>", workbench)
        self.assertIn("系统按商品名称自动判定", workbench)
        self.assertNotIn("name='category' value", workbench)
        headers = [
            ("image", "图片"),
            ("season", "年份季节"),
            ("style", "款号"),
            ("color", "款色"),
            ("product", "商品名称"),
            ("supplier", "供应商"),
            ("cost", "含税成本"),
            ("source-status", "来源状态"),
        ]
        header_positions = [workbench.index(f"data-column-key='{key}'>{header}") for key, header in headers]
        self.assertEqual(header_positions, sorted(header_positions))
        self.assertIn("data-column-key='category'>品类", workbench)
        self.assertIn("data-column-key='rule'>规则计算", workbench)
        self.assertIn("<span class='rule-expression'>4 × 1</span><span class='rule-raw-price'>= 600.0 原始</span>", workbench)
        self.assertIn("data-column-key='price'>上新价", workbench)
        self.assertIn("data-column-key='actual-multiplier'>实际倍率", workbench)
        self.assertLess(workbench.index("data-column-key='price'>"), workbench.index("data-column-key='actual-multiplier'>"))
        self.assertLess(workbench.index("data-column-key='actual-multiplier'>"), workbench.index("data-column-key='channel'>"))
        self.assertIn("data-column-key='channel'>渠道划分", workbench)
        self.assertIn("data-column-key='workflow'>流程状态与操作", workbench)
        self.assertNotIn("<th>定价状态</th>", workbench)
        self.assertNotIn("<th>初审 / 复核 / 回传</th>", workbench)
        self.assertIn("上新审核工作台", workbench)
        self.assertIn("初审与复核", workbench)
        self.assertNotIn("定价初审与复核", workbench)
        self.assertIn("测算上新价", workbench)
        self.assertIn("class='price final-price'>599</span><small class='calculated-price'>测算价599</small>", workbench)
        self.assertIn(".pricing-table .price-cell .final-price", workbench)
        self.assertIn("初审上新价", workbench)
        self.assertNotIn("待初审 Excel 请仅修改黄色列", workbench)
        self.assertIn("category-edit-button", workbench)
        self.assertIn(">修改</button>", workbench)
        self.assertIn("class='initial-review-category'", workbench)
        self.assertIn("aria-expanded='false'", workbench)
        self.assertIn("min='1' step='1' inputmode='numeric'", workbench)
        self.assertIn("待初审", workbench)
        self.assertIn("确认并提交复核", workbench)
        self.assertIn("id='pricing-row-31'", workbench)
        self.assertIn("src='/source-products/31/image?v=1'", workbench)
        self.assertIn("loading='lazy'", workbench)
        self.assertIn("class='product-image-zoom'", workbench)
        self.assertIn("data-image-src='/source-products/31/image?v=1'", workbench)
        self.assertIn("class='pricing-source-image'", workbench)
        self.assertIn("data-fallback-src='https://example.com/m031.jpg'", workbench)
        self.assertIn("referrerpolicy='no-referrer'", workbench)
        self.assertIn("aria-label='查看 M031-黑 大图'", workbench)
        self.assertIn("aria-haspopup='dialog'", workbench)
        self.assertEqual(workbench.count("id='product-image-dialog'"), 1)
        self.assertIn("imageDialog.showModal()", workbench)
        self.assertIn("imageDialogClose?.addEventListener('click'", workbench)
        self.assertIn("if (event.target === imageDialog) imageDialog.close()", workbench)
        self.assertIn("if (event.key === 'Escape' && imageDialog?.open) imageDialog.close()", workbench)
        self.assertIn("image.dataset.fallbackTried = '1'", workbench)
        self.assertIn("cursor:zoom-in", workbench)
        self.assertIn(".product-image-dialog::backdrop", workbench)
        self.assertIn("planning-workbench-scroll", workbench)
        self.assertIn("tableWrap.scrollLeft", workbench)
        self.assertIn("history.replaceState", workbench)
        self.assertIn("setTimeout(restoreScroll, 150)", workbench)
        self.assertNotIn("PRICING RECORDS", workbench)

        rejected_fractional = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"launch_price": "589.5", "category": "其他", "channel": "天猫"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(rejected_fractional["status"].startswith("400"))
        self.assertIn("必须是大于 0 的整数", rejected_fractional["body"].decode("utf-8"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "suggested")

        submitted = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"launch_price": "2539", "category": "其他", "channel": "天猫"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(submitted["status"].startswith("302"))
        self.assertTrue(dict(submitted["headers"])["Location"].endswith("#pricing-row-31"))
        submitted_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(submitted_record["status"], "review_pending")
        self.assertEqual(submitted_record["calculated_price"], 599)
        self.assertEqual(submitted_record["launch_price"], 2539)
        self.assertEqual(submitted_record["channel"], "天猫")
        denied = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/approve",
            method="POST",
            body=urlencode({"launch_price": "579"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(denied["status"].startswith("403"))

        admin_login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planning_admin", "password": "demo123"}).encode(),
        )
        admin_cookie = dict(admin_login["headers"])["Set-Cookie"].split(";", 1)[0]
        review_page = self.wsgi_request(app, "/workbench?status=review_pending", cookie=admin_cookie)["body"].decode("utf-8")
        self.assertEqual(review_page.count("复核上新价"), 1)
        self.assertEqual(review_page.count("复核渠道"), 1)
        self.assertEqual(review_page.count("<input name='launch_price'"), 1)
        self.assertEqual(review_page.count("<select name='channel'"), 1)
        self.assertIn("min='1' step='1' inputmode='numeric'", review_page)
        self.assertIn("data-saved-value='2539'", review_page)
        self.assertIn("data-saved-value='天猫'", review_page)
        self.assertIn("修改保存", review_page)
        self.assertIn("复核通过", review_page)
        self.assertIn("grid-template-columns:max-content max-content", review_page)
        self.assertIn(".review-approve-button{grid-column:2;justify-self:end}", review_page)
        self.assertIn("name='return_status' value='review_pending'", review_page)
        rejected_review_fractional = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/approve",
            method="POST",
            body=urlencode({"launch_price": "2539.5"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(rejected_review_fractional["status"].startswith("400"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "review_pending")

        rejected_unsaved_review = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/approve",
            method="POST",
            body=urlencode({"launch_price": "579", "channel": "天猫"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(rejected_unsaved_review["status"].startswith("400"))
        self.assertIn("请先点击“修改保存”", rejected_unsaved_review["body"].decode("utf-8"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "review_pending")
        rejected_unsaved_channel = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/approve",
            method="POST",
            body=urlencode({"launch_price": "2539", "channel": "唯品"}).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(rejected_unsaved_channel["status"].startswith("400"))
        self.assertIn("上新价或渠道已修改", rejected_unsaved_channel["body"].decode("utf-8"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["channel"], "天猫")
        saved_review = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/review-save",
            method="POST",
            body=urlencode(
                {
                    "launch_price": "579",
                    "channel": "唯品",
                    "return_season_year": "2026秋冬",
                    "return_status": "review_pending",
                    "return_search": "M031,黑",
                    "return_page": "2",
                }
            ).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(saved_review["status"].startswith("302"))
        saved_location = dict(saved_review["headers"])["Location"]
        self.assertIn("season_year=2026%E7%A7%8B%E5%86%AC", saved_location)
        self.assertIn("status=review_pending", saved_location)
        self.assertIn("search=M031%2C%E9%BB%91", saved_location)
        self.assertIn("page=2", saved_location)
        self.assertTrue(saved_location.endswith("#pricing-row-31"))
        saved_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(saved_record["status"], "review_pending")
        self.assertEqual(saved_record["launch_price"], 579)
        self.assertEqual(saved_record["channel"], "唯品")
        approved = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/approve",
            method="POST",
            body=urlencode(
                {
                    "launch_price": "579",
                    "channel": "唯品",
                    "return_season_year": "2026秋冬",
                    "return_status": "review_pending",
                    "return_search": "M031,黑",
                    "return_page": "2",
                }
            ).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(approved["status"].startswith("302"))
        approved_location = dict(approved["headers"])["Location"]
        self.assertIn("season_year=2026%E7%A7%8B%E5%86%AC", approved_location)
        self.assertIn("status=review_pending", approved_location)
        self.assertIn("search=M031%2C%E9%BB%91", approved_location)
        self.assertIn("page=2", approved_location)
        self.assertTrue(approved_location.endswith("#pricing-row-31"))
        approved_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(approved_record["status"], "confirmed")
        self.assertEqual(approved_record["launch_price"], 579)
        self.assertEqual(approved_record["channel"], "唯品")

        app.catalog_api_token = "token"
        admin_confirmed_page = self.wsgi_request(
            app,
            "/workbench?status=confirmed",
            cookie=admin_cookie,
        )["body"].decode("utf-8")
        self.assertIn("复核已通过，待商品部回传", admin_confirmed_page)
        self.assertNotIn(f"action='/pricing/{record['id']}/publish'", admin_confirmed_page)
        self.assertNotIn("action='/sync'", admin_confirmed_page)
        denied_publish = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/publish",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(denied_publish["status"].startswith("403"))
        denied_sync = self.wsgi_request(app, "/sync", method="POST", cookie=admin_cookie)
        self.assertTrue(denied_sync["status"].startswith("403"))

        with patch.object(app, "fetch_catalog_products", return_value=[]):
            planner_confirmed_page = self.wsgi_request(
                app,
                "/workbench?status=confirmed",
                cookie=planner_cookie,
            )["body"].decode("utf-8")
        self.assertIn(f"action='/pricing/{record['id']}/publish'", planner_confirmed_page)
        self.assertIn("回传藏宝阁", planner_confirmed_page)
        self.assertIn("action='/sync'", planner_confirmed_page)
        publication_result = io.BytesIO(json.dumps({"status": "published"}).encode("utf-8"))
        with patch("planning_center.web.urlopen", return_value=publication_result) as mocked_urlopen:
            published = self.wsgi_request(
                app,
                f"/pricing/{record['id']}/publish",
                method="POST",
                cookie=planner_cookie,
            )
        self.assertTrue(published["status"].startswith("302"))
        style_payload = json.loads(mocked_urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(style_payload["style_code"], "M031")
        self.assertEqual(len(style_payload["publications"]), 1)
        publication_payload = style_payload["publications"][0]
        self.assertEqual(publication_payload["operator_name"], "商品部企划员")
        self.assertEqual(publication_payload["launch_channel"], "唯品")
        product_field_keys = {field.key for field in catalog_db.PRODUCT_FIELDS}
        self.assertEqual(
            set(publication_payload) & product_field_keys,
            catalog_db.PLANNING_PRODUCT_MUTABLE_FIELD_KEYS,
        )
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "published")

    def test_planner_can_withdraw_pending_review_before_admin_approval(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        product = {
            "id": 35,
            "style_code": "WITHDRAW-035",
            "style_color": "WITHDRAW-035-黑",
            "product_name": "撤回测试款",
            "season_year": "2026秋冬",
            "supplier": "撤回测试供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
        planning_db.submit_pricing_for_review(
            self.planning_db_path,
            record["id"],
            599,
            "商品部企划员",
            "其他",
            "天猫",
        )
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        planner_page = self.wsgi_request(
            app,
            "/workbench?status=review_pending",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertIn(f"action='/pricing/{record['id']}/withdraw-review'", planner_page)
        self.assertIn("确认撤回该款式的复核申请吗？撤回后可修改并再次提交。", planner_page)
        self.assertIn(">撤回</button>", planner_page)
        admin_page = self.wsgi_request(
            app,
            "/workbench?status=review_pending",
            cookie=admin_cookie,
        )["body"].decode("utf-8")
        self.assertNotIn(f"action='/pricing/{record['id']}/withdraw-review'", admin_page)

        denied = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/withdraw-review",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(denied["status"].startswith("403"))

        withdrawn = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/withdraw-review",
            method="POST",
            cookie=planner_cookie,
        )
        self.assertTrue(withdrawn["status"].startswith("302"))
        self.assertIn("status=suggested", dict(withdrawn["headers"])["Location"])
        self.assertIn("可修改后再次提交", unquote(dict(withdrawn["headers"])["Location"]))
        withdrawn_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(withdrawn_record["status"], "suggested")
        self.assertEqual(withdrawn_record["launch_price"], 599)
        self.assertEqual(withdrawn_record["channel"], "天猫")

        resubmitted = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"launch_price": "609", "category": "其他", "channel": "唯品"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(resubmitted["status"].startswith("302"))
        resubmitted_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(resubmitted_record["status"], "review_pending")
        self.assertEqual(resubmitted_record["launch_price"], 609)
        self.assertEqual(resubmitted_record["channel"], "唯品")

        planning_db.approve_pricing_record(
            self.planning_db_path,
            record["id"],
            609,
            "唯品",
            "企划管理员",
        )
        rejected_after_approval = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/withdraw-review",
            method="POST",
            cookie=planner_cookie,
        )
        self.assertTrue(rejected_after_approval["status"].startswith("400"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "confirmed")

    def pending_review_batch_records(self, count=3):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        products = [
            {
                "id": 7200 + index,
                "style_code": f"WITHDRAW-BATCH-{index:03d}",
                "style_color": f"WITHDRAW-BATCH-{index:03d}-黑",
                "product_name": "批量撤回测试款",
                "season_year": "2026秋冬",
                "supplier": "测试供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(count)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        records = planning_db.create_pricing_records(self.planning_db_path, products, "商品部企划员")
        return [
            planning_db.submit_pricing_for_review(self.planning_db_path, record["id"], 639, "商品部企划员", "其他", "唯品")
            for record in records
        ]

    def column_filter_products(self, count=54):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        planning_db.save_category_option(self.planning_db_path, "针织衫", "针织衫", 20)
        products = [
            {
                "id": 7600 + index,
                "style_code": f"COLUMN-{index:03d}",
                "style_color": f"COLUMN-{index:03d}-黑",
                "product_name": "表头筛选测试款" if index <= count else "表头筛选针织衫",
                "season_year": "2026秋冬",
                "supplier": "供应商乙" if index == count else "供应商甲",
                "category": "针织衫" if index > count else "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for index in range(count + 2)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        return products

    def test_workbench_column_filters_use_live_supplier_and_displayed_category(self):
        products = self.column_filter_products(2)
        records = planning_db.create_pricing_records(self.planning_db_path, products, "初审员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE source_products SET supplier = '最新供应商' WHERE id = ?", (products[0]["id"],))
            connection.execute("UPDATE pricing_records SET category = '针织衫' WHERE id = ?", (records[1]["id"],))
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        source_ids = lambda **filters: {item["id"] for item, _, _ in app.workbench_entries(**filters)}
        self.assertEqual(source_ids(supplier="最新供应商"), {products[0]["id"]})
        self.assertEqual(source_ids(supplier="供应商甲", filter_category="其他"), set())
        self.assertEqual(source_ids(supplier="供应商甲", filter_category="针织衫"), {products[1]["id"], products[3]["id"]})
        self.assertEqual(source_ids(filter_category="其他"), {products[0]["id"], products[2]["id"]})
        self.assertEqual(source_ids(supplier="不存在"), set())
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["supplier"], "供应商甲")

    def test_workbench_column_filters_preserve_forms_pagination_and_empty_results(self):
        products = self.column_filter_products()
        planning_db.create_pricing_records(self.planning_db_path, products, "初审员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "status": "suggested", "search": "COLUMN-", "supplier": "供应商甲", "filter_category": "其他"}
        page = self.wsgi_request(app, "/workbench?" + urlencode({**view, "page": 2}), cookie=cookie)["body"].decode()
        self.assertEqual(page.count("id='pricing-row-"), 4)
        self.assertIn("共 54 款", page)
        self.assertIn("选择全部筛选资料（54）", page)
        self.assertIn("name='supplier' form='pricing-column-filter-form' aria-label='筛选供应商'", page)
        self.assertIn("name='filter_category' form='pricing-column-filter-form' aria-label='筛选品类'", page)
        self.assertIn("class='pricing-column-filter is-filtered'", page)
        fields = self.hidden_form_values(page, "pricing-column-filter-form")
        self.assertEqual(fields, {key: view[key] for key in ("season_year", "status", "search")})
        self.assertEqual(self.hidden_form_values(page, "pricing-batch-form"), {**view, "page": "2", "selection_scope": "selected"})
        self.assertEqual(self.hidden_form_values(page, "pricing-import-form"), {f"return_{key}": str(value) for key, value in {**view, "page": 2}.items()})
        self.assertIn(("href='/workbench?" + urlencode(view) + "'").replace("&", "&amp;"), page)
        clear_view = {key: value for key, value in view.items() if key != "search"}
        self.assertIn(("href='/workbench?" + urlencode(clear_view) + "'").replace("&", "&amp;"), page)
        supplier_markup = page.split("aria-label='筛选供应商'>", 1)[1].split("</select>", 1)[0]
        self.assertIn("供应商乙", supplier_markup)
        category_markup = page.split("aria-label='筛选品类'>", 1)[1].split("</select>", 1)[0]
        for option in planning_db.list_category_options(self.planning_db_path, enabled_only=True):
            self.assertIn(f"value='{option['name']}'", category_markup)
        empty = self.wsgi_request(app, "/workbench?" + urlencode({**view, "supplier": "不存在"}), cookie=cookie)["body"].decode()
        self.assertNotIn("id='pricing-row-", empty)
        self.assertIn("<option value=''>全部供应商</option>", empty)
        self.assertIn("value='不存在' selected", empty)

    def test_column_filtered_cross_page_calculation_and_initial_submission(self):
        products = self.column_filter_products()
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "status": "waiting", "search": "COLUMN-", "supplier": "供应商甲", "filter_category": "其他"}
        denied = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "batch_action": "suggest", "suggest_ids": products[-1]["id"]}).encode(), cookie=cookie)
        self.assertTrue(denied["status"].startswith("400"))
        response = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "batch_action": "suggest", "selection_scope": "filtered"}).encode(), cookie=cookie)
        self.assertTrue(response["status"].startswith("302"), response["body"])
        query = parse_qs(urlsplit(dict(response["headers"])["Location"]).query)
        self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, {**view, "status": "suggested"})
        records = planning_db.list_pricing_records(self.planning_db_path)
        self.assertEqual(len(records), 54)
        self.assertEqual({record["source_product_id"] for record in records}, {product["id"] for product in products[:54]})
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET channel = '唯品'")
        planning_db.create_pricing_records(self.planning_db_path, products[54:], "初审员")
        response = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "status": "suggested", "batch_action": "submit-review", "selection_scope": "filtered"}).encode(), cookie=cookie)
        self.assertTrue(response["status"].startswith("302"), response["body"])
        records = planning_db.list_pricing_records(self.planning_db_path)
        self.assertEqual(sum(record["status"] == "review_pending" for record in records), 54)
        self.assertEqual(sum(record["status"] == "suggested" for record in records), 2)

    def test_column_filtered_review_save_and_approval_keep_view(self):
        records = self.pending_review_batch_records()
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planning_admin")
        view = {"season_year": "2026秋冬", "status": "review_pending", "search": "WITHDRAW-BATCH-", "supplier": "测试供应商", "filter_category": "其他"}
        page = self.wsgi_request(app, "/workbench?" + urlencode(view), cookie=cookie)["body"].decode()
        self.assertIn("name='return_supplier' value='测试供应商'", page)
        self.assertIn("name='return_filter_category' value='其他'", page)
        fields = {f"return_{key}": value for key, value in view.items()}
        for action in ("review-save", "approve"):
            response = self.wsgi_request(app, f"/pricing/{records[0]['id']}/{action}", method="POST", body=urlencode({**fields, "launch_price": 649, "channel": "天猫"}).encode(), cookie=cookie)
            self.assertTrue(response["status"].startswith("302"), response["body"])
            location = urlsplit(dict(response["headers"])["Location"])
            self.assertEqual({key: values[0] for key, values in parse_qs(location.query).items() if key != "notice"}, view)
            self.assertEqual(location.fragment, f"pricing-row-{records[0]['source_product_id']}")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["status"], "confirmed")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[1]["id"])["status"], "review_pending")

    def test_column_filtered_batch_approval_and_withdrawal_exclude_other_suppliers(self):
        records = self.pending_review_batch_records(54)
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE source_products SET supplier = '其他供应商' WHERE id = ?", (records[-1]["source_product_id"],))
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        admin_cookie = self.login_cookie(app, "planning_admin")
        planner_cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "status": "review_pending", "supplier": "测试供应商", "filter_category": "其他"}
        rejected = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "batch_action": "approve", "approve_ids": records[-1]["id"]}).encode(), cookie=admin_cookie)
        self.assertTrue(rejected["status"].startswith("400"))
        withdrawn = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "batch_action": "withdraw-review", "withdraw_review_ids": records[0]["id"]}).encode(), cookie=planner_cookie)
        self.assertTrue(withdrawn["status"].startswith("302"), withdrawn["body"])
        approved = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({**view, "batch_action": "approve", "selection_scope": "filtered"}).encode(), cookie=admin_cookie)
        self.assertTrue(approved["status"].startswith("302"), approved["body"])
        states = {record["id"]: record["status"] for record in planning_db.list_pricing_records(self.planning_db_path)}
        self.assertEqual(states[records[0]["id"]], "suggested")
        self.assertEqual(states[records[-1]["id"]], "review_pending")
        self.assertEqual(sum(status == "confirmed" for status in states.values()), 52)

    def test_column_filtered_excel_export_is_editable_and_import_keeps_filters(self):
        products = self.column_filter_products(2)
        records = planning_db.create_pricing_records(self.planning_db_path, products, "初审员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "status": "suggested", "search": "COLUMN-", "supplier": "供应商甲", "filter_category": "其他"}
        for scope in ("filtered", "selected"):
            query = {**view, "selection_scope": scope, "selected": ",".join(str(record["id"]) for record in records)}
            exported = self.wsgi_request(app, "/pricing/export.xlsx?" + urlencode(query), cookie=cookie)
            self.assertTrue(exported["status"].startswith("200"), exported["body"][:200])
            workbook = load_workbook(io.BytesIO(exported["body"]))
            sheet = workbook.active
            self.assertEqual(sheet.max_row, 3)
            self.assertEqual({sheet.cell(row, 6).value for row in (2, 3)}, {products[0]["style_code"], products[1]["style_code"]})
            for worksheet in workbook.worksheets:
                self.assertFalse(worksheet.protection.sheet)
                self.assertTrue(all(not cell.protection.locked for row in worksheet.iter_rows() for cell in row))
        for row in (2, 3):
            sheet.cell(row, 16).value = 649
            sheet.cell(row, 17).value = "天猫官"
        edited = io.BytesIO()
        workbook.save(edited)
        fields = {f"return_{key}": value for key, value in view.items()}
        body, content_type = self.workbook_multipart(edited.getvalue(), fields=fields)
        imported = self.wsgi_request(app, "/pricing/import", method="POST", body=body, content_type=content_type, cookie=cookie)
        self.assertTrue(imported["status"].startswith("302"), imported["body"])
        query = parse_qs(urlsplit(dict(imported["headers"])["Location"]).query)
        self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, view)
        for index, record in enumerate(records):
            saved = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual(saved["channel"], "天猫官" if index < 2 else "")
            self.assertEqual(saved["launch_price"], 649 if index < 2 else 599)

    def test_column_filtered_selected_export_matches_rematched_category(self):
        products = self.column_filter_products(1)
        record = planning_db.create_pricing_record(self.planning_db_path, products[0], "初审员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE pricing_records SET category = '已删除品类' WHERE id = ?", (record["id"],))
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        query = {"status": "suggested", "supplier": "供应商甲", "filter_category": "其他", "selection_scope": "selected", "selected": record["id"]}
        exported = self.wsgi_request(app, "/pricing/export.xlsx?" + urlencode(query), cookie=self.login_cookie(app, "planner"))
        self.assertTrue(exported["status"].startswith("200"), exported["body"][:200])
        self.assertEqual(load_workbook(io.BytesIO(exported["body"])).active["O2"].value, "其他")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["category"], "已删除品类")

    def test_selected_batch_withdrawal_preserves_prices_permissions_and_view(self):
        records = self.pending_review_batch_records()
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")
        view = {"season_year": "2026秋冬", "status": "review_pending", "search": "WITHDRAW-BATCH-", "page": "2"}
        page = self.wsgi_request(app, "/workbench?" + urlencode(view), cookie=planner_cookie)["body"].decode("utf-8")
        self.assertIn("data-label='批量撤回'", page)
        self.assertEqual(page.count("name='withdraw_review_ids'"), 3)
        self.assertIn("'withdraw-review': 'withdraw_review_ids'", page)
        self.assertIn("确认撤回已选的", page)
        self.assertIn(f"data-export-record-id='{records[0]['id']}'", page)
        admin_page = self.wsgi_request(app, "/workbench?status=review_pending", cookie=admin_cookie)["body"].decode("utf-8")
        self.assertNotIn("data-label='批量撤回'", admin_page)
        self.assertNotIn("name='withdraw_review_ids'", admin_page)
        fields = {**view, "batch_action": "withdraw-review", "withdraw_review_ids": [records[0]["id"], records[1]["id"], records[0]["id"]]}
        denied = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode(fields, doseq=True).encode(), cookie=admin_cookie)
        self.assertTrue(denied["status"].startswith("403"))
        empty = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode({"batch_action": "withdraw-review"}).encode(), cookie=planner_cookie)
        self.assertTrue(empty["status"].startswith("400"))
        response = self.wsgi_request(app, "/pricing/batch", method="POST", body=urlencode(fields, doseq=True).encode(), cookie=planner_cookie)
        self.assertTrue(response["status"].startswith("302"), response["body"])
        location = urlsplit(dict(response["headers"])["Location"])
        query = parse_qs(location.query)
        self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, view)
        self.assertIn("已批量撤回 2 个款色", query["notice"][0])
        unchanged_fields = ("source_product_id", "source_version_no", "publication_id", "category", "cost", "calculated_price", "launch_price", "channel")
        for index, record in enumerate(records):
            updated = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual(updated["status"], "suggested" if index < 2 else "review_pending")
            self.assertEqual({key: updated[key] for key in unchanged_fields}, {key: record[key] for key in unchanged_fields})
        resubmitted = self.wsgi_request(
            app, f"/pricing/{records[0]['id']}/submit-review", method="POST",
            body=urlencode({"launch_price": "649", "category": "其他", "channel": "天猫"}).encode(), cookie=planner_cookie,
        )
        self.assertTrue(resubmitted["status"].startswith("302"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["launch_price"], 649)

    def test_filtered_batch_withdrawal_crosses_pages_and_respects_filters(self):
        records = self.pending_review_batch_records(54)
        planning_db.approve_pricing_record(self.planning_db_path, records[0]["id"], 639, "唯品", "企划管理员")
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE source_products SET season_year = '2027春夏' WHERE id = ?", (records[1]["source_product_id"],))
            connection.execute("UPDATE source_products SET style_code = 'OUTSIDE-SEARCH', style_color = 'OUTSIDE-SEARCH-黑' WHERE id = ?", (records[2]["source_product_id"],))
            connection.execute("UPDATE source_products SET actual_cost = 160 WHERE id = ?", (records[3]["source_product_id"],))
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        view = {"season_year": "2026秋冬", "search": "WITHDRAW-BATCH-"}
        page = self.wsgi_request(app, "/workbench?" + urlencode(view), cookie=cookie)["body"].decode("utf-8")
        self.assertIn('"withdraw-review": 51', page)
        self.assertIn("选择全部筛选资料（52）", page)
        self.assertEqual(page.count("name='withdraw_review_ids'"), 50)
        response = self.wsgi_request(
            app, "/pricing/batch", method="POST",
            body=urlencode({**view, "batch_action": "withdraw-review", "selection_scope": "filtered"}).encode(), cookie=cookie,
        )
        self.assertTrue(response["status"].startswith("302"), response["body"])
        query = parse_qs(urlsplit(dict(response["headers"])["Location"]).query)
        self.assertEqual({key: values[0] for key, values in query.items() if key != "notice"}, view)
        self.assertIn("已批量撤回 51 个款色", query["notice"][0])
        for index, record in enumerate(records):
            updated = planning_db.get_pricing_record(self.planning_db_path, record["id"])
            self.assertEqual(updated["status"], "confirmed" if index == 0 else "review_pending" if index < 3 else "suggested")
            self.assertEqual(updated["launch_price"], 639)
            self.assertEqual(updated["channel"], "唯品")
        empty = self.wsgi_request(
            app, "/pricing/batch", method="POST",
            body=urlencode({**view, "batch_action": "withdraw-review", "selection_scope": "filtered", "status": "review_pending"}).encode(), cookie=cookie,
        )
        self.assertTrue(empty["status"].startswith("400"))

    def test_batch_withdrawal_rejects_invalid_or_approved_selection_atomically(self):
        records = self.pending_review_batch_records()
        planning_db.approve_pricing_record(self.planning_db_path, records[1]["id"], 639, "唯品", "企划管理员")
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        for invalid_id in (records[1]["id"], 999999):
            with self.subTest(invalid_id=invalid_id):
                response = self.wsgi_request(
                    app, "/pricing/batch", method="POST",
                    body=urlencode({"batch_action": "withdraw-review", "withdraw_review_ids": [records[0]["id"], invalid_id]}, doseq=True).encode(), cookie=cookie,
                )
                self.assertTrue(response["status"].startswith("400"))
                self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["status"], "review_pending")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[1]["id"])["status"], "confirmed")

    def test_filtered_batch_withdrawal_rechecks_review_completed_after_selection(self):
        records = self.pending_review_batch_records(2)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        original_entries = app.workbench_entries

        def approve_after_selection(*args, **kwargs):
            entries = original_entries(*args, **kwargs)
            planning_db.approve_pricing_record(self.planning_db_path, records[1]["id"], 639, "唯品", "企划管理员")
            return entries

        with patch.object(app, "workbench_entries", side_effect=approve_after_selection):
            response = self.wsgi_request(
                app, "/pricing/batch", method="POST",
                body=urlencode({"batch_action": "withdraw-review", "selection_scope": "filtered", "status": "review_pending"}).encode(), cookie=cookie,
            )
        self.assertTrue(response["status"].startswith("400"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[0]["id"])["status"], "review_pending")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, records[1]["id"])["status"], "confirmed")

    def test_batch_withdrawal_serializes_with_review_save_and_approval(self):
        records = self.pending_review_batch_records(2)
        original_connection = planning_db.get_connection
        for action, record in zip((planning_db.save_review_price, planning_db.approve_pricing_record), records):
            with self.subTest(action=action.__name__):
                withdrawal_locked = Event()
                review_started = Event()
                finish_withdrawal = Event()
                errors = []

                def traced_connection(path):
                    connection = original_connection(path)

                    def trace(statement):
                        if current_thread().name == "withdraw-test" and statement.startswith("SELECT * FROM pricing_records WHERE id"):
                            withdrawal_locked.set()
                            finish_withdrawal.wait(5)
                        elif current_thread().name == "review-test" and statement == "BEGIN IMMEDIATE":
                            review_started.set()

                    connection.set_trace_callback(trace)
                    return connection

                def withdraw():
                    try:
                        planning_db.withdraw_pricing_records_from_review(self.planning_db_path, [record["id"]], "商品部企划员")
                    except Exception as error:
                        errors.append(error)

                def review():
                    try:
                        action(self.planning_db_path, record["id"], 639, "唯品", "企划管理员")
                    except Exception as error:
                        errors.append(error)

                with patch.object(planning_db, "get_connection", side_effect=traced_connection):
                    withdrawal_thread = Thread(target=withdraw, name="withdraw-test")
                    review_thread = Thread(target=review, name="review-test")
                    withdrawal_thread.start()
                    try:
                        self.assertTrue(withdrawal_locked.wait(5))
                        review_thread.start()
                        self.assertTrue(review_started.wait(5))
                    finally:
                        finish_withdrawal.set()
                        withdrawal_thread.join(5)
                        if review_thread.ident is not None:
                            review_thread.join(5)
                self.assertFalse(withdrawal_thread.is_alive())
                self.assertFalse(review_thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["status"], "suggested")

    def test_confirmed_stage_is_export_only_and_can_reopen_for_new_review(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        product = {
            "id": 61,
            "style_code": "PREPUBLISH-061",
            "style_color": "PREPUBLISH-061-黑",
            "image_url": "https://example.com/prepublish-061.jpg",
            "product_name": "回传前修改测试款",
            "season_year": "2026秋冬",
            "supplier": "回传前修改供应商",
            "category": "其他",
            "actual_cost": 150,
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")
        record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
        submitted = planning_db.submit_pricing_for_review(
            self.planning_db_path,
            record["id"],
            599,
            "商品部企划员",
            "其他",
            "天猫",
        )
        planning_db.approve_pricing_record(
            self.planning_db_path,
            submitted["id"],
            599,
            "天猫",
            "企划管理员",
        )

        with patch.object(app, "fetch_catalog_products", return_value=[]):
            confirmed_page = self.wsgi_request(
                app,
                "/workbench?status=confirmed",
                cookie=planner_cookie,
            )["body"].decode("utf-8")
        self.assertIn(f"action='/pricing/{record['id']}/reopen'", confirmed_page)
        self.assertIn(f"action='/pricing/{record['id']}/publish'", confirmed_page)
        self.assertNotIn("复核通过阶段支持导出可编辑检查副本", confirmed_page)
        self.assertNotIn("action='/pricing/import'", confirmed_page)
        self.assertIn("pricing-excel-toolbar-only", confirmed_page)
        self.assertIn(".pricing-excel-toolbar-only>a{grid-column:3}", confirmed_page)
        self.assertNotIn("导出已选资料", confirmed_page)
        self.assertNotIn("导出Excel（", confirmed_page)

        exported = self.wsgi_request(
            app,
            "/pricing/export.xlsx?status=confirmed&selection_scope=filtered",
            cookie=planner_cookie,
        )
        self.assertTrue(exported["status"].startswith("200"))
        workbook = load_workbook(io.BytesIO(exported["body"]))
        sheet = workbook.active
        self.assertEqual(workbook.sheetnames, ["上新审核资料", "填写说明"])
        self.assertEqual(sheet["R2"].value, "复核通过，待回传")
        self.assertFalse(sheet["A2"].protection.locked)
        self.assertFalse(sheet["O2"].protection.locked)
        self.assertFalse(sheet["P2"].protection.locked)
        self.assertFalse(sheet["Q2"].protection.locked)
        self.assertFalse(sheet["R2"].protection.locked)
        self.assertFalse(sheet.protection.sheet)
        self.assertIn("可编辑检查副本", workbook["填写说明"]["C2"].value)

        # A confirmed workbook cannot be imported, even if a caller bypasses
        # the hidden UI and posts a valid .xlsx directly.
        body, content_type = self.workbook_multipart(exported["body"])
        rejected_import = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(rejected_import["status"].startswith("400"))
        self.assertIn("不属于待初审权限", rejected_import["body"].decode("utf-8"))

        denied_reopen = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/reopen",
            method="POST",
            cookie=admin_cookie,
        )
        self.assertTrue(denied_reopen["status"].startswith("403"))
        reopened = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/reopen",
            method="POST",
            cookie=planner_cookie,
        )
        self.assertTrue(reopened["status"].startswith("302"))
        self.assertIn("status=suggested", dict(reopened["headers"])["Location"])
        reopened_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(reopened_record["status"], "suggested")
        self.assertIsNone(reopened_record["confirmed_at"])
        self.assertEqual(len(planning_db.list_pricing_records(self.planning_db_path)), 1)

    def test_mixed_status_search_export_is_editable_but_import_is_rejected_atomically(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        products = [
            {
                "id": product_id,
                "style_code": f"MIX-{product_id}",
                "style_color": f"MIX-{product_id}-黑",
                "product_name": f"混合状态测试款 {product_id}",
                "season_year": "2026秋冬",
                "supplier": "混合状态供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for product_id in (62, 63)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        suggested = planning_db.create_pricing_record(self.planning_db_path, products[0], "商品部企划员")
        confirmed = planning_db.create_pricing_record(self.planning_db_path, products[1], "商品部企划员")
        planning_db.submit_pricing_for_review(
            self.planning_db_path,
            confirmed["id"],
            599,
            "商品部企划员",
            "其他",
            "天猫",
        )
        planning_db.approve_pricing_record(
            self.planning_db_path,
            confirmed["id"],
            599,
            "天猫",
            "企划管理员",
        )
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        search_query = "search=MIX-62%2CMIX-63"

        search_page = self.wsgi_request(
            app,
            f"/workbench?{search_query}",
            cookie=planner_cookie,
        )["body"].decode("utf-8")
        self.assertNotIn("id='pricing-import-form'", search_page)

        exported = self.wsgi_request(
            app,
            f"/pricing/export.xlsx?{search_query}&selection_scope=filtered",
            cookie=planner_cookie,
        )
        self.assertTrue(exported["status"].startswith("200"))
        workbook = load_workbook(io.BytesIO(exported["body"]))
        sheet = workbook.active
        self.assertEqual(sheet.max_row, 3)
        for worksheet in workbook.worksheets:
            for row in worksheet.iter_rows():
                self.assertTrue(all(not cell.protection.locked for cell in row))
            self.assertFalse(worksheet.protection.sheet)
        with ZipFile(io.BytesIO(exported["body"])) as archive:
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet1.xml"))
            self.assertNotIn(b"<sheetProtection", archive.read("xl/worksheets/sheet2.xml"))

        row_by_style = {sheet.cell(row, 6).value: row for row in range(2, sheet.max_row + 1)}
        suggested_row = row_by_style["MIX-62"]
        sheet.cell(suggested_row, 6).value = "不应写回的款号"
        sheet.cell(suggested_row, 10).value = 999
        sheet.cell(suggested_row, 15).value = "其他"
        sheet.cell(suggested_row, 16).value = 499
        sheet.cell(suggested_row, 17).value = "唯品"
        confirmed_row = row_by_style["MIX-63"]
        sheet.cell(confirmed_row, 15).value = "连衣裙"
        sheet.cell(confirmed_row, 16).value = 899
        sheet.cell(confirmed_row, 17).value = "唯品"
        edited = io.BytesIO()
        workbook.save(edited)
        body, content_type = self.workbook_multipart(edited.getvalue())

        imported = self.wsgi_request(
            app,
            "/pricing/import",
            method="POST",
            body=body,
            content_type=content_type,
            cookie=planner_cookie,
        )
        self.assertTrue(imported["status"].startswith("400"))
        self.assertIn("不属于待初审权限", imported["body"].decode("utf-8"))
        updated_suggested = planning_db.get_pricing_record(self.planning_db_path, suggested["id"])
        unchanged_confirmed = planning_db.get_pricing_record(self.planning_db_path, confirmed["id"])
        self.assertEqual(updated_suggested["style_code"], "MIX-62")
        self.assertEqual(updated_suggested["cost"], 150)
        self.assertEqual(updated_suggested["category"], "其他")
        self.assertEqual(updated_suggested["launch_price"], 599)
        self.assertEqual(updated_suggested["channel"], "")
        self.assertEqual(unchanged_confirmed["category"], "其他")
        self.assertEqual(unchanged_confirmed["launch_price"], 599)
        self.assertEqual(unchanged_confirmed["channel"], "天猫")

    def test_batch_initial_review_approval_and_publication(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        products = [
            {
                "id": product_id,
                "style_code": f"B{product_id}",
                "style_color": f"B{product_id}-黑",
                "product_name": f"批量测试款 {product_id}",
                "season_year": "2026秋冬",
                "supplier": "批量供应商",
                "category": "其他",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            }
            for product_id in (71, 72)
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        waiting_page = self.wsgi_request(app, "/workbench?status=waiting", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertIn("批量测算上新价", waiting_page)
        self.assertNotIn("批量生成测算上新价", waiting_page)
        self.assertEqual(waiting_page.count("name='suggest_ids'"), 2)
        self.assertEqual(waiting_page.count(">生成测算上新价</button>"), 2)
        no_suggest_selection = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode({"batch_action": "suggest"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(no_suggest_selection["status"].startswith("400"))
        denied_suggest = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode([("batch_action", "suggest"), ("suggest_ids", "71")]).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(denied_suggest["status"].startswith("403"))
        batch_suggest = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                [
                    ("batch_action", "suggest"),
                    ("suggest_ids", "71"),
                    ("suggest_ids", "72"),
                ]
            ).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(batch_suggest["status"].startswith("302"))
        self.assertIn("status=suggested", dict(batch_suggest["headers"])["Location"])
        records_by_source = {
            int(record["source_product_id"]): record
            for record in planning_db.list_pricing_records(self.planning_db_path)
        }
        first, second = records_by_source[71], records_by_source[72]
        self.assertEqual(first["calculated_price"], 599)
        self.assertEqual(second["calculated_price"], 599)

        initial_page = self.wsgi_request(app, "/workbench?status=suggested", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertIn("pricing-select-all", initial_page)
        self.assertIn("批量测算上新价", initial_page)
        self.assertIn("批量初审提交", initial_page)
        self.assertIn("批量回传藏宝阁", initial_page)
        self.assertIn(".pricing-select-cell{position:sticky;left:0", initial_page)
        self.assertIn(".pricing-table thead .pricing-select-cell{z-index:2", initial_page)
        self.assertIn(".pricing-table .pricing-image-cell{position:sticky;left:44px", initial_page)
        self.assertIn(".pricing-table thead th:nth-child(2){position:sticky;left:44px;z-index:3", initial_page)
        self.assertIn(".pricing-table .pricing-workflow-cell{vertical-align:middle}", initial_page)
        self.assertIn(".pricing-table .workflow-actions>form:only-child{margin-bottom:0}", initial_page)
        self.assertEqual(initial_page.count("name='submit_review_ids'"), 2)
        no_selection = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode({"batch_action": "submit-review"}).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(no_selection["status"].startswith("400"))
        batch_initial = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                [
                    ("batch_action", "submit-review"),
                    ("status", "suggested"),
                    ("submit_review_ids", str(first["id"])),
                    ("submit_review_ids", str(second["id"])),
                    (f"launch_price_{first['id']}", "609"),
                    (f"launch_price_{second['id']}", "619"),
                    (f"category_{first['id']}", "其他"),
                    (f"category_{second['id']}", "其他"),
                    (f"channel_{first['id']}", "天猫"),
                    (f"channel_{second['id']}", "唯品"),
                ]
            ).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(batch_initial["status"].startswith("302"))
        self.assertIn("status=suggested", dict(batch_initial["headers"])["Location"])
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["launch_price"], 609)
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, second["id"])["launch_price"], 619)
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["channel"], "天猫")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, second["id"])["channel"], "唯品")

        denied_approval = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode([("batch_action", "approve"), ("approve_ids", str(first["id"])), (f"review_price_{first['id']}", "609")]).encode(),
            cookie=planner_cookie,
        )
        self.assertTrue(denied_approval["status"].startswith("403"))
        review_page = self.wsgi_request(app, "/workbench?status=review_pending", cookie=admin_cookie)["body"].decode("utf-8")
        self.assertIn("批量复核通过", review_page)
        self.assertEqual(review_page.count("name='approve_ids'"), 2)
        missing_price = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode([("batch_action", "approve"), ("approve_ids", str(first["id"]))]).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(missing_price["status"].startswith("400"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["status"], "review_pending")
        unsaved_price = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                [
                    ("batch_action", "approve"),
                    ("approve_ids", str(first["id"])),
                    (f"review_price_{first['id']}", "629"),
                    (f"review_channel_{first['id']}", "天猫"),
                ]
            ).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(unsaved_price["status"].startswith("400"))
        self.assertIn("请先点击“修改保存”", unsaved_price["body"].decode("utf-8"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["status"], "review_pending")
        unsaved_channel = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                [
                    ("batch_action", "approve"),
                    ("approve_ids", str(first["id"])),
                    (f"review_price_{first['id']}", "609"),
                    (f"review_channel_{first['id']}", "唯品"),
                ]
            ).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(unsaved_channel["status"].startswith("400"))
        self.assertIn("上新价或渠道已修改", unsaved_channel["body"].decode("utf-8"))
        batch_approval = self.wsgi_request(
            app,
            "/pricing/batch",
            method="POST",
            body=urlencode(
                [
                    ("batch_action", "approve"),
                    ("approve_ids", str(first["id"])),
                    ("approve_ids", str(second["id"])),
                    (f"review_price_{first['id']}", "609"),
                    (f"review_price_{second['id']}", "619"),
                    (f"review_channel_{first['id']}", "天猫"),
                    (f"review_channel_{second['id']}", "唯品"),
                ]
            ).encode(),
            cookie=admin_cookie,
        )
        self.assertTrue(batch_approval["status"].startswith("302"))
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["status"], "confirmed")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, second["id"])["status"], "confirmed")

        app.catalog_api_token = "token"
        with patch.object(app, "fetch_catalog_products", return_value=[]):
            publish_page = self.wsgi_request(app, "/workbench?status=confirmed", cookie=planner_cookie)["body"].decode("utf-8")
        self.assertEqual(publish_page.count("name='publish_ids'"), 2)
        publication_responses = [
            io.BytesIO(json.dumps({"status": "published"}).encode("utf-8")),
            io.BytesIO(json.dumps({"status": "published"}).encode("utf-8")),
        ]
        with patch("planning_center.web.urlopen", side_effect=publication_responses) as mocked_urlopen:
            batch_publish = self.wsgi_request(
                app,
                "/pricing/batch",
                method="POST",
                body=urlencode(
                    [
                        ("batch_action", "publish"),
                        ("publish_ids", str(first["id"])),
                        ("publish_ids", str(second["id"])),
                    ]
                ).encode(),
                cookie=planner_cookie,
            )
        self.assertTrue(batch_publish["status"].startswith("302"))
        self.assertEqual(mocked_urlopen.call_count, 2)
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, first["id"])["status"], "published")
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, second["id"])["status"], "published")

    def test_initial_review_defaults_to_calculated_price_when_price_is_omitted(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 700, 4)
        product = {
            "id": 35,
            "style_code": "M035",
            "style_color": "M035-黑",
            "product_name": "默认测算价",
            "season_year": "2026秋冬",
            "supplier": "供应商",
            "category": "其他",
            "actual_cost": 150,
            "tax_included_price": 150,
            "image_url": "https://example.com/m035.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [product])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        user = planning_db.authenticate_user(self.planning_db_path, "planner", "demo123")
        record = planning_db.create_pricing_record(self.planning_db_path, product, user["display_name"])
        response = self.wsgi_request(
            app,
            f"/pricing/{record['id']}/submit-review",
            method="POST",
            body=urlencode({"category": "其他", "channel": "同款"}).encode(),
            cookie=self.login_cookie(app, "planner"),
        )
        self.assertTrue(response["status"].startswith("302"))
        submitted = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(submitted["calculated_price"], 599)
        self.assertEqual(submitted["launch_price"], 599)

    def test_pricing_workbench_keeps_multiple_styles_in_one_board(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        products = [
            {
                "id": 41,
                "style_code": "M041",
                "style_color": "M041-黑",
                "product_name": "多款测试一",
                "season_year": "2026秋冬",
                "supplier": "供应商一",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 42,
                "style_code": "M042",
                "style_color": "M042-白",
                "product_name": "多款测试二",
                "season_year": "2026秋冬",
                "supplier": "供应商二",
                "actual_cost": 620,
                "status": "pending",
                "source_version_no": 1,
            },
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        user = planning_db.authenticate_user(self.planning_db_path, "planner", "demo123")
        workbench = app.render_workbench(user, {})
        self.assertEqual(workbench.count("<section class='panel pricing-board'>"), 1)
        self.assertEqual(workbench.count("<tr"), 3)
        self.assertIn("M041", workbench)
        self.assertIn("M042", workbench)

    def test_merchandise_planning_readonly_entry(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        login = self.wsgi_request(
            app,
            "/login",
            method="POST",
            body=urlencode({"username": "planner", "password": "demo123"}).encode(),
        )
        cookie = dict(login["headers"])["Set-Cookie"].split(";", 1)[0]

        dashboard = self.wsgi_request(app, "/dashboard", cookie=cookie)
        dashboard_html = dashboard["body"].decode("utf-8")
        self.assertIn("进入商品企划", dashboard_html)
        self.assertIn("进入上新审核", dashboard_html)
        self.assertIn("/workbench?status=confirmed", dashboard_html)
        self.assertIn("/workbench?status=published", dashboard_html)
        for obsolete in ("当前可用", "今天从这里开始", "成本以藏宝阁为准"):
            self.assertNotIn(obsolete, dashboard_html)
        self.assertIn("/category-planning", dashboard_html)

        category_planning = self.wsgi_request(app, "/category-planning", cookie=cookie)
        category_html = category_planning["body"].decode("utf-8")
        self.assertTrue(category_planning["status"].startswith("200"))
        self.assertIn("年度店铺目标", category_html)
        self.assertIn("merch-workspace", category_html)
        self.assertNotIn("merch-workspace", dashboard_html)
        self.assertNotIn("href='/stats'", dashboard_html)
        self.assertIn("href='/category-planning?view=tracking'", dashboard_html)
        tracking = self.wsgi_request(app, "/category-planning?view=tracking", cookie=cookie)["body"].decode()
        self.assertIn("对比各品类上新价格带占比", tracking)
        self.assertIn("href='/stats", tracking)
        self.assertIn("品类企划和上新计划", category_html)
        self.assertIn("执行追踪", category_html)
        self.assertNotIn("新建季节企划", category_html)

    def test_system_rules_page_documents_cross_system_boundaries(self):
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        planner_cookie = self.login_cookie(app, "planner")
        admin_cookie = self.login_cookie(app, "planning_admin")

        for cookie in (planner_cookie, admin_cookie):
            dashboard = self.wsgi_request(app, "/dashboard", cookie=cookie)
            dashboard_html = dashboard["body"].decode("utf-8")
            self.assertIn("href='/system-rules'>系统规则</a>", dashboard_html)

            response = self.wsgi_request(app, "/system-rules", cookie=cookie)
            page = response["body"].decode("utf-8")
            self.assertTrue(response["status"].startswith("200"))
            self.assertIn("<h1>系统规则</h1>", page)
            self.assertIn("class='active' href='/system-rules'>系统规则</a>", page)
            self.assertIn("首次同步准入条件", page)
            for required_field in (
                "A/B协作中",
                "已上传图片",
                "有效含税成本",
                "年份季节",
                "款号",
                "款色",
                "商品名称",
                "供应商",
            ):
                self.assertIn(required_field, page)
            self.assertIn("首次定价时用于匹配倍率和供应商系数", page)
            self.assertIn("静默同步，不撤回、不自动重新测算", page)
            self.assertIn("标记“成本有变动”", page)
            self.assertIn("上新价格</strong><strong>上新渠道</strong><strong>品类", page)
            self.assertIn("历史保留", page)
            self.assertEqual(page.count("<form"), 1)
            self.assertIn("action='/logout'", page)

        unauthenticated = self.wsgi_request(app, "/system-rules")
        self.assertTrue(unauthenticated["status"].startswith("302"))
        self.assertEqual(dict(unauthenticated["headers"])["Location"], "/login")

    def test_stats_defaults_to_latest_season_and_uses_rule_category_options(self):
        planning_db.save_category_option(self.planning_db_path, "针织上衣", "针织上衣", 20)
        planning_db.save_category_option(self.planning_db_path, "半身裙", "半身裙", 30)
        planning_db.save_category_option(self.planning_db_path, "T恤", "T恤", 40)
        planning_db.save_category_cost_rule(self.planning_db_path, "2026春夏", None, 600, 4)
        planning_db.save_category_cost_rule(self.planning_db_path, "2026秋冬", None, 600, 4)
        planning_db.save_category_rule(self.planning_db_path, "2026秋冬", "连衣裙", 4.2)
        products = [
            {
                "id": 5101,
                "style_code": "STATS-SS-001",
                "style_color": "STATS-SS-001-黑",
                "product_name": "半身裙春夏款",
                "season_year": "2026春夏",
                "supplier": "统计供应商",
                "category": "半身裙",
                "actual_cost": 100,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 5102,
                "style_code": "STATS-AW-001",
                "style_color": "STATS-AW-001-黑",
                "product_name": "针织上衣秋冬款",
                "season_year": "2026秋冬",
                "supplier": "统计供应商",
                "category": "针织上衣",
                "actual_cost": 150,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 5103,
                "style_code": "STATS-AW-002",
                "style_color": "STATS-AW-002-白",
                "product_name": "连衣裙秋冬款",
                "season_year": "2026秋冬",
                "supplier": "统计供应商",
                "category": "连衣裙",
                "actual_cost": 200,
                "status": "pending",
                "source_version_no": 1,
            },
            {
                "id": 5104,
                "style_code": "STATS-AW-003",
                "style_color": "STATS-AW-003-灰",
                "product_name": "T恤秋冬款",
                "season_year": "2026秋冬",
                "supplier": "统计供应商",
                "category": "T恤",
                "actual_cost": 75,
                "status": "pending",
                "source_version_no": 1,
            },
        ]
        planning_db.upsert_source_products(self.planning_db_path, products)
        for product in products:
            record = planning_db.create_pricing_record(self.planning_db_path, product, "商品部企划员")
            planning_db.submit_pricing_for_review(
                self.planning_db_path,
                record["id"],
                record["calculated_price"],
                "商品部企划员",
                product["category"],
                "天猫",
            )
            if product['season_year'] == '2026秋冬':
                continue  # Newest season has only pending reviews.
            planning_db.approve_pricing_record(
                self.planning_db_path,
                record["id"],
                record["calculated_price"],
                "天猫",
                "企划管理员",
            )

        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        cookie = self.login_cookie(app, "planner")
        default_page = self.wsgi_request(app, "/stats", cookie=cookie)
        default_html = default_page["body"].decode("utf-8")
        rules_html = self.wsgi_request(app, "/rules", cookie=cookie)["body"].decode("utf-8")
        self.assertTrue(default_page["status"].startswith("200"))
        self.assertIn("<option value='2026秋冬' selected>2026秋冬</option>", default_html)
        self.assertNotIn("<option value='2026春夏' selected>", default_html)
        self.assertIn("data-stats-category-all checked", default_html)
        self.assertIn("name='category' value='针织上衣'", default_html)
        self.assertIn("name='category' value='半身裙'", default_html)
        self.assertIn("name='category' value='T恤'", default_html)
        for option in planning_db.list_category_options(self.planning_db_path, enabled_only=True):
            self.assertIn(f"<strong>{option['name']}</strong>", rules_html)
            self.assertIn(f"name='category' value='{option['name']}'", default_html)
        self.assertIn(".filter-bar .stats-category-option input{flex:0 0 16px;width:16px;min-width:16px", default_html)
        self.assertIn("cursor:pointer;white-space:nowrap", default_html)
        self.assertIn("合计 3 款色", default_html)
        self.assertNotIn("合计 3 款</span>", default_html)
        self.assertIn("款色数", default_html)
        self.assertNotIn("统计款式", default_html)
        self.assertNotIn("最低价格带", default_html)
        self.assertNotIn("最高价格带", default_html)

        all_seasons_page = self.wsgi_request(app, "/stats?season_year=", cookie=cookie)
        all_seasons_html = all_seasons_page["body"].decode("utf-8")
        self.assertIn("<option value='' selected>全部季节</option>", all_seasons_html)
        self.assertIn("合计 4 款色", all_seasons_html)

        category_page = self.wsgi_request(app, "/stats?season_year=2026%E7%A7%8B%E5%86%AC&category=%E9%92%88%E7%BB%87%E4%B8%8A%E8%A1%A3", cookie=cookie)
        category_html = category_page["body"].decode("utf-8")
        self.assertIn("name='category' value='针织上衣' data-stats-category-option checked", category_html)
        self.assertIn("合计 1 款色", category_html)
        self.assertIn("<h2>针织上衣</h2>", category_html)

        multi_category_page = self.wsgi_request(
            app,
            "/stats?season_year=2026%E7%A7%8B%E5%86%AC&category=%E8%BF%9E%E8%A1%A3%E8%A3%99&category=%E9%92%88%E7%BB%87%E4%B8%8A%E8%A1%A3&category=T%E6%81%A4",
            cookie=cookie,
        )
        multi_category_html = multi_category_page["body"].decode("utf-8")
        self.assertTrue(multi_category_page["status"].startswith("200"))
        self.assertEqual(multi_category_html.count("class='panel stats-band-card'"), 3)
        self.assertIn("<h2>连衣裙</h2>", multi_category_html)
        self.assertIn("<h2>针织上衣</h2>", multi_category_html)
        self.assertIn("<h2>T恤</h2>", multi_category_html)
        self.assertEqual(multi_category_html.count("合计 1 款色"), 3)
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", multi_category_html)
        self.assertIn("@media(max-width:900px){.stats-band-grid{grid-template-columns:1fr}", multi_category_html)
        self.assertIn("summary data-stats-category-summary>已选 3 个品类</summary>", multi_category_html)

    def test_planning_healthz_identifies_loaded_release_without_login(self):
        from planning_center.release import PLANNING_RELEASE_COMMIT, PLANNING_RELEASE_GENERATION, PLANNING_SOURCE_FINGERPRINT

        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        response = self.wsgi_request(app, "/healthz")
        self.assertTrue(response["status"].startswith("200"))
        payload = json.loads(response["body"])
        self.assertEqual(payload["application"], "planning_center")
        self.assertTrue(payload["db_exists"])
        self.assertEqual(payload["release_commit"], PLANNING_RELEASE_COMMIT)
        self.assertEqual(payload["release_generation"], PLANNING_RELEASE_GENERATION)
        self.assertEqual(payload["source_fingerprint"], PLANNING_SOURCE_FINGERPRINT)
        self.assertGreater(payload["worker_pid"], 0)

    def test_actual_multiplier_uses_review_price_and_current_tax_cost(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 700, 4)
        source = {
            "id": 5301,
            "style_code": "ACTUAL-5301",
            "style_color": "ACTUAL-5301-黑",
            "product_name": "实际倍率测试款",
            "season_year": "2026秋冬",
            "supplier": "测试供应商",
            "tax_included_price": 150,
            "image_url": "https://example.com/actual.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 1,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source])
        app = PlanningApplication(self.planning_db_path, "http://catalog.test")
        user = planning_db.authenticate_user(self.planning_db_path, "planning_admin", "demo123")
        waiting_html = app.render_workbench(user, {"status": "waiting"})
        self.assertIn("title='上新价 ÷ 含税成本'>—</output>", waiting_html)

        source = planning_db.get_source_product(self.planning_db_path, source["id"])
        record = planning_db.create_pricing_record(self.planning_db_path, source, "初审员")
        planning_db.submit_pricing_for_review(self.planning_db_path, record["id"], 649, "初审员", "其他", "天猫")
        review_html = app.render_workbench(user, {"status": "review_pending"})
        self.assertIn("data-cost='150.0' aria-live='polite' title='上新价 ÷ 含税成本'>4.3</output>", review_html)
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["calculated_price"], 599)

        planning_db.save_review_price(self.planning_db_path, record["id"], 679, "天猫", "企划管理员")
        saved_html = app.render_workbench(user, {"status": "review_pending"})
        self.assertIn("title='上新价 ÷ 含税成本'>4.5</output>", saved_html)
        planning_db.approve_pricing_record(self.planning_db_path, record["id"], 679, "天猫", "企划管理员")
        confirmed_html = app.render_workbench(user, {"status": "confirmed"})
        self.assertIn("title='上新价 ÷ 含税成本'>4.5</output>", confirmed_html)
        app.catalog_api_token = "planning-test-token"
        payload = app.pricing_publication_payload(planning_db.get_pricing_record(self.planning_db_path, record["id"]), user)
        self.assertNotIn("actual_multiplier", payload)

        # A silent source refresh can change the displayed current cost without
        # changing the frozen pricing snapshot used for the original estimate.
        planning_db.upsert_source_image_updates(self.planning_db_path, [dict(source, tax_included_price=200)])
        changed_html = app.render_workbench(user, {"status": "confirmed"})
        self.assertIn("data-cost='200.0' aria-live='polite' title='上新价 ÷ 含税成本'>3.4</output>", changed_html)
        self.assertEqual(planning_db.get_pricing_record(self.planning_db_path, record["id"])["cost"], 150)

        for price, cost, expected in (
            (599, 150, "4.0"),
            (405, 100, "4.1"),
            (649, "150.5", "4.3"),
            (649, 0, "—"),
            (649, None, "—"),
            ("invalid", 150, "—"),
        ):
            with self.subTest(price=price, cost=cost):
                self.assertEqual(app.actual_multiplier_label(price, cost), expected)

    def test_season_typo_is_normalized_for_sync_migration_and_stats(self):
        planning_db.save_category_cost_rule(self.planning_db_path, "", None, 600, 4)
        source = {
            "id": 5201,
            "style_code": "SEASON-TYPO-001",
            "style_color": "SEASON-TYPO-001-黑",
            "product_name": "季节规范化测试",
            "season_year": "2026年秋冬",
            "supplier": "统计供应商",
            "tax_included_price": 100,
            "image_url": "https://example.com/season-typo.jpg",
            "status": "pending",
            "lifecycle_status": "active",
            "source_version_no": 7,
        }
        planning_db.upsert_source_products(self.planning_db_path, [source], require_image=True, require_cost=True)
        synced_source = planning_db.get_source_product(self.planning_db_path, source["id"])
        self.assertEqual(synced_source["season_year"], "2026秋冬")
        record = planning_db.create_pricing_record(self.planning_db_path, synced_source, "商品部企划员")
        planning_db.submit_pricing_for_review(
            self.planning_db_path,
            record["id"],
            record["calculated_price"],
            "商品部企划员",
            synced_source["category"],
            "天猫",
        )
        planning_db.approve_pricing_record(
            self.planning_db_path,
            record["id"],
            record["calculated_price"],
            "天猫",
            "企划管理员",
        )
        with planning_db.get_connection(self.planning_db_path) as connection:
            connection.execute("UPDATE source_products SET season_year = '2026年秋冬' WHERE id = ?", (source["id"],))
            connection.execute("UPDATE pricing_records SET season_year = '2026年秋冬' WHERE id = ?", (record["id"],))

        # Startup migration repairs existing rows without changing their ids or
        # workflow state, and is safe to run repeatedly.
        planning_db.init_db(self.planning_db_path)
        migrated_source = planning_db.get_source_product(self.planning_db_path, source["id"])
        migrated_record = planning_db.get_pricing_record(self.planning_db_path, record["id"])
        self.assertEqual(migrated_source["season_year"], "2026秋冬")
        self.assertEqual(migrated_record["season_year"], "2026秋冬")
        self.assertEqual(migrated_record["status"], "confirmed")
        self.assertEqual(planning_db.list_pricing_statistic_seasons(self.planning_db_path), ["2026秋冬"])
        stats = planning_db.pricing_stats(self.planning_db_path, "2026秋冬")
        self.assertEqual(sum(item["count"] for item in stats), 1)
        planning_db.init_db(self.planning_db_path)
        self.assertEqual(planning_db.list_pricing_statistic_seasons(self.planning_db_path), ["2026秋冬"])


if __name__ == "__main__":
    unittest.main()
