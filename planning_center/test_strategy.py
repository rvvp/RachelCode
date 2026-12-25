"""Tests for the private strategy notebook and its independent persistence."""
from __future__ import annotations

import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

from planning_center import PlanningApplication, init_db
from planning_center import strategy


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.planning_db = root / "planning.db"
        init_db(self.planning_db)
        self.app = PlanningApplication(self.planning_db, "http://catalog.invalid")
        self.store = Path(self.planning_db).with_name("product-strategies.db")

    def request(self, path, method="GET", body=b"", cookie=""):
        environ = {}
        setup_testing_defaults(environ)
        if "?" in path:
            path, environ["QUERY_STRING"] = path.split("?", 1)
        environ.update({"PATH_INFO": path, "REQUEST_METHOD": method,
                        "CONTENT_LENGTH": str(len(body)),
                        "CONTENT_TYPE": "application/x-www-form-urlencoded",
                        "wsgi.input": io.BytesIO(body)})
        if cookie:
            environ["HTTP_COOKIE"] = cookie
        response = {}

        def start_response(status, headers):
            response["status"] = status
            response["headers"] = headers

        response["body"] = b"".join(self.app(environ, start_response)).decode("utf-8")
        return response

    def login(self, username):
        response = self.request("/login", "POST", urlencode({"username": username, "password": "demo123"}).encode())
        return dict(response["headers"])["Set-Cookie"].split(";", 1)[0]

    def test_strategy_store_is_separate_and_admin_only(self):
        planner = self.login("planner")
        denied = self.request("/strategies", cookie=planner)
        self.assertEqual(denied["status"], "403 Forbidden")
        self.assertIn("仅对企划管理员开放", denied["body"])
        denied_write = self.request("/strategies/save", "POST",
                                    urlencode({"title": "越权记录"}).encode(), planner)
        self.assertEqual(denied_write["status"], "403 Forbidden")
        self.assertFalse(self.store.exists())

        admin = self.login("planning_admin")
        allowed = self.request("/strategies", cookie=admin)
        self.assertEqual(allowed["status"], "200 OK")
        self.assertIn("商品策略", allowed["body"])
        self.assertIn("不读取或联动其他业务资料", allowed["body"])
        self.assertTrue(self.store.exists())
        with sqlite3.connect(self.planning_db) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("strategy_entries", tables)

        planner_home = self.request("/dashboard", cookie=planner)["body"]
        admin_home = self.request("/dashboard", cookie=admin)["body"]
        self.assertNotIn("href='/strategies'", planner_home)
        self.assertIn("href='/strategies'", admin_home)

    def test_capture_revise_tasks_archive_and_history(self):
        admin = self.login("planning_admin")
        values = {
            "title": "秋冬调价想法", "strategy_type": "调价策略", "validity_scope": "当季有效",
            "validity_note": "2027秋冬 / 天猫", "valid_from": "", "valid_until": "",
            "state": "待整理", "tags": "调价,测试", "content": "先观察活动节奏\n品类\t动作\n连衣裙\t分批检查",
            "task_lines": "核对平台活动\n整理成本影响",
        }
        created = self.request("/strategies/save", "POST", urlencode(values).encode(), admin)
        self.assertEqual(created["status"], "302 Found")
        entry_id = int(dict(created["headers"])["Location"].split("focus=")[-1])
        record = strategy.get_entry(self.store, entry_id)
        self.assertEqual(record["validity_scope"], "当季有效")
        self.assertEqual([task["title"] for task in record["tasks"]], ["核对平台活动", "整理成本影响"])

        page = self.request(f"/strategies/{entry_id}", cookie=admin)
        self.assertEqual(page["status"], "200 OK")
        self.assertIn("品类\t动作", page["body"])
        self.assertIn("创建记录", page["body"])
        self.assertIn("先观察活动节奏", page["body"])
        self.assertIn("核对平台活动", page["body"])

        task_id = record["tasks"][0]["id"]
        self.request("/strategies/task/update", "POST", urlencode({"task_id": task_id, "state": "进行中"}).encode(), admin)
        current = strategy.get_entry(self.store, entry_id)
        edit = {**values, "id": str(entry_id), "revision": str(current["revision"]),
                "title": "秋冬调价策略（整理后）", "content": "观察活动后再分批调整。"}
        self.request("/strategies/save", "POST", urlencode(edit).encode(), admin)
        updated = strategy.get_entry(self.store, entry_id)
        self.assertEqual(updated["title"], "秋冬调价策略（整理后）")
        self.assertEqual(updated["tasks"][0]["state"], "进行中")
        self.assertGreaterEqual(len(updated["history"]), 3)

        self.request(f"/strategies/{entry_id}/archive", "POST", cookie=admin)
        archived = strategy.get_entry(self.store, entry_id)
        self.assertEqual(archived["state"], "已归档")
        self.request(f"/strategies/{entry_id}/restore", "POST", cookie=admin)
        restored = strategy.get_entry(self.store, entry_id)
        self.assertEqual(restored["state"], "待整理")
        self.assertEqual(restored["content"], "观察活动后再分批调整。")

    def test_validation_and_optimistic_revision(self):
        strategy.ensure_schema(self.store)
        base = {"title": "策略", "strategy_type": "灵感", "validity_scope": "限时有效",
                "valid_from": "2027-03-02", "valid_until": "2027-03-01", "state": "待整理"}
        with self.assertRaisesRegex(ValueError, "结束日期不能早于开始日期"):
            strategy.create_entry(self.store, base, "企划管理员")
        base["valid_until"] = "2027-03-31"
        entry_id = strategy.create_entry(self.store, base, "企划管理员")
        strategy.update_entry(self.store, entry_id, 1, {**base, "title": "新标题"}, "企划管理员")
        with self.assertRaisesRegex(ValueError, "已被其他操作更新"):
            strategy.update_entry(self.store, entry_id, 1, {**base, "title": "旧版本覆盖"}, "企划管理员")
        self.assertEqual(strategy.get_entry(self.store, entry_id)["title"], "新标题")

    def test_filters_do_not_require_business_data(self):
        strategy.ensure_schema(self.store)
        strategy.create_entry(self.store, {"title": "大促节奏", "strategy_type": "平台大促策略",
                                           "validity_scope": "长期有效", "tags": "天猫"}, "企划管理员")
        strategy.create_entry(self.store, {"title": "临时想法", "strategy_type": "灵感",
                                           "validity_scope": "不确定"}, "企划管理员")
        rows = strategy.list_entries(self.store, {"strategy_type": "平台大促策略", "validity_scope": "长期有效"})
        self.assertEqual([row["title"] for row in rows], ["大促节奏"])
        rows = strategy.list_entries(self.store, {"q": "天猫"})
        self.assertEqual([row["title"] for row in rows], ["大促节奏"])


if __name__ == "__main__":
    unittest.main()
