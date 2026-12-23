from __future__ import annotations

import cgi
import html
import io
import json
import logging
import os
import re
import secrets
from decimal import ROUND_HALF_UP, localcontext
from http import cookies
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from urllib.parse import parse_qs, quote, urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from planning_center import db
from planning_center.excel import initial_review_workbook_bytes, parse_initial_review_workbook
from planning_center.publication import current_style_publication_records
from planning_center.release import PLANNING_RELEASE_COMMIT, PLANNING_RELEASE_GENERATION, PLANNING_SOURCE_FINGERPRINT
from catalog_backend.uploads import detect_image_content_type
from planning_center.rotation_web import RotationViews

SESSIONS: dict[str, int] = {}
MAX_PLANNING_IMAGE_BYTES = 20 * 1024 * 1024
AUTOMATIC_SYNC_INTERVAL_SECONDS = 60
AUTOMATIC_SYNC_TIMEOUT_SECONDS = 3
LOGGER = logging.getLogger(__name__)
WORKBENCH_FILTER_KEYS = ("season_year", "status", "search", "supplier", "filter_category")


class PlanningApplication(RotationViews):
    def __init__(self, db_path: str | Path, catalog_api_url: str, catalog_api_token: str = ""):
        self.db_path = str(db_path)
        self.catalog_api_url = str(catalog_api_url or "http://127.0.0.1:8765").rstrip("/")
        self.catalog_api_token = str(catalog_api_token or "").strip()
        self._automatic_sync_run_lock = Lock()
        self._automatic_sync_state_lock = Lock()
        self._automatic_sync_last_started_at: float | None = None
        self._automatic_sync_notice = ""
        self._automatic_sync_error = ""
        self._automatic_sync_thread: Thread | None = None

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        parsed_query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
        query = {key: values[0] for key, values in parsed_query.items()}
        # Most pages use scalar query values, while the stats page accepts
        # repeated category parameters for its multi-select filter.
        if "category" in parsed_query:
            query["categories"] = tuple(parsed_query["category"])
        user = self.current_user(environ)
        try:
            if path == "/healthz" and method == "GET":
                return self.json_response(start_response, {
                    "status": "ok",
                    "application": "planning_center",
                    "db_exists": Path(self.db_path).exists(),
                    "release_commit": PLANNING_RELEASE_COMMIT,
                    "release_generation": PLANNING_RELEASE_GENERATION,
                    "source_fingerprint": PLANNING_SOURCE_FINGERPRINT,
                    "worker_pid": os.getpid(),
                    "features": {"rotation_phase1": True},
                    "rotation": self.rotation_readiness(),
                })
            if path == "/login":
                if method == "GET":
                    return self.html_response(start_response, self.render_login(query.get("error", "")))
                return self.handle_login(environ, start_response)
            if path == "/logout" and method == "POST":
                return self.handle_logout(environ, start_response)
            if not user:
                return self.redirect(start_response, "/login")
            if path == "/rotation" or path.startswith("/rotation/"):
                return self.handle_rotation(environ, start_response, user, path, method, parsed_query)
            if path == "/profile/password":
                if method == "GET":
                    return self.html_response(start_response, self.render_password_change(user, query))
                if method == "POST":
                    return self.handle_password_change(environ, start_response, user)
            if path == "/accounts" and method == "GET":
                self.require_account_manager(user)
                return self.html_response(start_response, self.render_accounts(user, query))
            if path == "/accounts" and method == "POST":
                return self.handle_account_create(environ, start_response, user)
            if path.startswith("/accounts/") and path.endswith("/toggle") and method == "POST":
                return self.handle_account_toggle(
                    start_response,
                    user,
                    self.path_id(path, "/accounts/", "/toggle"),
                )
            if path.startswith("/accounts/") and path.endswith("/reset-password") and method == "POST":
                return self.handle_account_reset_password(
                    environ,
                    start_response,
                    user,
                    self.path_id(path, "/accounts/", "/reset-password"),
                )
            if path == "/":
                return self.redirect(start_response, "/dashboard")
            if path == "/dashboard" and method == "GET":
                return self.html_response(start_response, self.render_dashboard(user))
            if path == "/category-planning" and method == "GET":
                from planning_center.merchandise_web import handle_merchandise_request
                return handle_merchandise_request(self, environ, start_response, user, query, path, method)
            if path.startswith("/category-planning/"):
                from planning_center.merchandise_web import handle_merchandise_request
                return handle_merchandise_request(self, environ, start_response, user, query, path, method)
            if path == "/system-rules" and method == "GET":
                return self.html_response(start_response, self.render_system_rules(user))
            if path == "/sync" and method == "POST":
                return self.handle_sync(start_response, user)
            if path == "/workbench" and method == "GET":
                return self.html_response(start_response, self.render_workbench(user, query))
            if path.startswith("/source-products/") and path.endswith("/image") and method == "GET":
                return self.handle_source_product_image(
                    start_response,
                    self.path_id(path, "/source-products/", "/image"),
                )
            if path == "/pricing/suggest" and method == "POST":
                return self.handle_suggest(environ, start_response, user)
            if path == "/pricing/batch" and method == "POST":
                return self.handle_pricing_batch(environ, start_response, user)
            if path == "/pricing/export.xlsx" and method == "GET":
                return self.handle_pricing_export(start_response, user, query)
            if path == "/pricing/import" and method == "POST":
                return self.handle_pricing_import(environ, start_response, user)
            if path.startswith("/pricing/") and path.endswith("/confirm") and method == "POST":
                return self.handle_confirm(start_response, user, self.path_id(path, "/pricing/", "/confirm"))
            if path.startswith("/pricing/") and path.endswith("/recalculate") and method == "POST":
                return self.handle_recalculate(environ, start_response, user, self.path_id(path, "/pricing/", "/recalculate"))
            if path.startswith("/pricing/") and path.endswith("/cost-change") and method == "POST":
                return self.handle_cost_change(environ, start_response, user, self.path_id(path, "/pricing/", "/cost-change"))
            if path.startswith("/pricing/") and path.endswith("/revise") and method == "POST":
                return self.handle_revision(start_response, user, self.path_id(path, "/pricing/", "/revise"))
            if path.startswith("/pricing/") and path.endswith("/reopen") and method == "POST":
                return self.handle_reopen(start_response, user, self.path_id(path, "/pricing/", "/reopen"))
            if path.startswith("/pricing/") and path.endswith("/submit-review") and method == "POST":
                return self.handle_submit_review(environ, start_response, user, self.path_id(path, "/pricing/", "/submit-review"))
            if path.startswith("/pricing/") and path.endswith("/withdraw-review") and method == "POST":
                return self.handle_withdraw_review(start_response, user, self.path_id(path, "/pricing/", "/withdraw-review"))
            if path.startswith("/pricing/") and path.endswith("/review-save") and method == "POST":
                return self.handle_review_save(environ, start_response, user, self.path_id(path, "/pricing/", "/review-save"))
            if path.startswith("/pricing/") and path.endswith("/approve") and method == "POST":
                return self.handle_approve(environ, start_response, user, self.path_id(path, "/pricing/", "/approve"))
            if path.startswith("/pricing/") and path.endswith("/publish") and method == "POST":
                return self.handle_publish(start_response, user, self.path_id(path, "/pricing/", "/publish"))
            if path == "/rules" and method == "GET":
                return self.html_response(start_response, self.render_rules(user, query))
            if path == "/rules/category-option" and method == "POST":
                return self.handle_category_option(environ, start_response, user)
            if path.startswith("/rules/category-option/") and path.endswith("/delete") and method == "POST":
                return self.handle_category_option_delete(
                    start_response,
                    user,
                    self.path_id(path, "/rules/category-option/", "/delete"),
                )
            if path == "/rules/channel-option" and method == "POST":
                return self.handle_channel_option(environ, start_response, user)
            if path.startswith("/rules/channel-option/") and path.endswith("/delete") and method == "POST":
                return self.handle_channel_option_delete(
                    start_response,
                    user,
                    self.path_id(path, "/rules/channel-option/", "/delete"),
                )
            if path == "/rules/category" and method == "POST":
                return self.handle_category_rule(environ, start_response, user)
            if path.startswith("/rules/category/") and path.endswith("/delete") and method == "POST":
                return self.handle_category_rule_delete(
                    start_response,
                    user,
                    self.path_id(path, "/rules/category/", "/delete"),
                )
            if path == "/rules/category-cost" and method == "POST":
                return self.handle_category_cost_rule(environ, start_response, user)
            if path.startswith("/rules/category-cost/") and path.endswith("/delete") and method == "POST":
                return self.handle_category_cost_rule_delete(
                    start_response,
                    user,
                    self.path_id(path, "/rules/category-cost/", "/delete"),
                )
            if path == "/rules/supplier" and method == "POST":
                return self.handle_supplier_rule(environ, start_response, user)
            if path.startswith("/rules/supplier/") and path.endswith("/delete") and method == "POST":
                return self.handle_supplier_rule_delete(
                    start_response,
                    user,
                    self.path_id(path, "/rules/supplier/", "/delete"),
                )
            if path == "/stats" and method == "GET":
                return self.html_response(start_response, self.render_stats(user, query))
            if path == "/settings" and method == "GET":
                return self.html_response(start_response, self.render_settings(user))
            return self.html_response(start_response, self.render_message("页面不存在", "没有找到你要访问的页面。"), status="404 Not Found")
        except (ValueError, LookupError) as error:
            return self.html_response(start_response, self.render_message("操作失败", str(error)), status="400 Bad Request")
        except PermissionError as error:
            return self.html_response(start_response, self.render_message("权限不足", str(error)), status="403 Forbidden")
        except Exception as error:
            return self.html_response(start_response, self.render_message("服务暂时不可用", str(error)), status="500 Internal Server Error")

    def path_id(self, path: str, prefix: str, suffix: str) -> int:
        value = path[len(prefix) : -len(suffix)].strip("/")
        if not value.isdigit():
            raise ValueError("记录编号不正确。")
        return int(value)

    def workbench_redirect_location(self, form: dict, message: str, record: dict | None = None) -> str:
        """Return to the workbench view that submitted an inline workflow action."""
        query = {}
        for key in WORKBENCH_FILTER_KEYS:
            value = str(form.get(f"return_{key}") or "").strip()
            if value:
                query[key] = value
        try:
            page = max(1, int(str(form.get("return_page") or "1").strip()))
        except (TypeError, ValueError):
            page = 1
        if page > 1:
            query["page"] = str(page)
        query["notice"] = message
        location = "/workbench?" + urlencode(query)
        if record:
            location += f"#pricing-row-{int(record['source_product_id'])}"
        return location

    def current_user(self, environ):
        parsed = cookies.SimpleCookie(environ.get("HTTP_COOKIE", ""))
        token = parsed.get("planning_session")
        if not token or token.value not in SESSIONS:
            return None
        with db.get_connection(self.db_path) as connection:
            row = connection.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (SESSIONS[token.value],)).fetchone()
        return dict(row) if row else None

    def parse_form(self, environ) -> dict:
        return {key: values[0] for key, values in self.parse_form_values(environ).items()}

    def parse_form_values(self, environ) -> dict[str, list[str]]:
        length = int(environ.get("CONTENT_LENGTH") or "0")
        raw = environ["wsgi.input"].read(length).decode("utf-8")
        return parse_qs(raw, keep_blank_values=True)

    def handle_login(self, environ, start_response):
        form = self.parse_form(environ)
        user = db.authenticate_user(self.db_path, form.get("username", ""), form.get("password", ""))
        if not user:
            return self.html_response(start_response, self.render_login("账号或密码不正确。"), status="401 Unauthorized")
        token = secrets.token_urlsafe(24)
        SESSIONS[token] = user["id"]
        start_response("302 Found", [("Location", "/dashboard"), ("Set-Cookie", f"planning_session={token}; Path=/; HttpOnly; SameSite=Lax")])
        return [b""]

    def handle_logout(self, environ, start_response):
        parsed = cookies.SimpleCookie(environ.get("HTTP_COOKIE", ""))
        token = parsed.get("planning_session")
        if token:
            SESSIONS.pop(token.value, None)
        start_response("302 Found", [("Location", "/login"), ("Set-Cookie", "planning_session=deleted; Path=/; Max-Age=0")])
        return [b""]

    def handle_account_create(self, environ, start_response, user):
        self.require_account_manager(user)
        form = self.parse_form(environ)
        password = form.get("password", "")
        if password != form.get("confirm_password", ""):
            return self.html_response(
                start_response,
                self.render_accounts(user, {}, error="两次输入的初始密码不一致。", form_values=form),
                status="400 Bad Request",
            )
        try:
            created = db.create_user(
                self.db_path,
                form.get("username", ""),
                form.get("display_name", ""),
                form.get("role", "planner"),
                password,
            )
        except (ValueError, LookupError) as error:
            return self.html_response(
                start_response,
                self.render_accounts(user, {}, error=str(error), form_values=form),
                status="400 Bad Request",
            )
        return self.redirect(
            start_response,
            "/accounts?notice=" + self.q(f"账号 {created['username']} 已新增。"),
        )

    def handle_account_toggle(self, start_response, user, managed_user_id: int):
        self.require_account_manager(user)
        managed_user = db.get_user(self.db_path, managed_user_id)
        if not managed_user:
            raise LookupError("账号不存在。")
        target_active = not bool(managed_user.get("is_active"))
        if managed_user_id == int(user["id"]) and not target_active:
            raise ValueError("不能停用当前登录的企划管理员账号。")
        updated = db.set_user_active(self.db_path, managed_user_id, target_active)
        if not target_active:
            self.revoke_user_sessions(managed_user_id)
        action = "启用" if target_active else "停用"
        return self.redirect(
            start_response,
            "/accounts?notice=" + self.q(f"账号 {updated['username']} 已{action}。"),
        )

    def handle_account_reset_password(self, environ, start_response, user, managed_user_id: int):
        self.require_account_manager(user)
        managed_user = db.get_user(self.db_path, managed_user_id)
        if not managed_user:
            raise LookupError("账号不存在。")
        if managed_user_id == int(user["id"]):
            raise ValueError("当前账号请使用“修改我的密码”，管理员重置只用于其他账号。")
        form = self.parse_form(environ)
        password = form.get("new_password", "")
        if password != form.get("confirm_password", ""):
            raise ValueError("两次输入的新密码不一致。")
        db.reset_user_password(self.db_path, managed_user_id, password)
        self.revoke_user_sessions(managed_user_id)
        return self.redirect(
            start_response,
            "/accounts?notice=" + self.q(f"账号 {managed_user['username']} 的密码已重置，原登录已失效。"),
        )

    def handle_password_change(self, environ, start_response, user):
        form = self.parse_form(environ)
        new_password = form.get("new_password", "")
        if new_password != form.get("confirm_password", ""):
            return self.html_response(
                start_response,
                self.render_password_change(user, {}, error="两次输入的新密码不一致。"),
                status="400 Bad Request",
            )
        try:
            db.change_user_password(
                self.db_path,
                int(user["id"]),
                form.get("current_password", ""),
                new_password,
            )
        except (ValueError, LookupError) as error:
            return self.html_response(
                start_response,
                self.render_password_change(user, {}, error=str(error)),
                status="400 Bad Request",
            )
        current_token = self.session_token(environ)
        self.revoke_user_sessions(int(user["id"]), keep_token=current_token)
        return self.redirect(start_response, "/profile/password?notice=" + self.q("密码已修改。"))

    def session_token(self, environ) -> str:
        parsed = cookies.SimpleCookie(environ.get("HTTP_COOKIE", ""))
        token = parsed.get("planning_session")
        return token.value if token else ""

    def revoke_user_sessions(self, user_id: int, *, keep_token: str = "") -> None:
        for token, session_user_id in list(SESSIONS.items()):
            if int(session_user_id) == int(user_id) and token != keep_token:
                SESSIONS.pop(token, None)

    def handle_sync(self, start_response, user):
        self.require_catalog_operator(user)
        if not self._automatic_sync_run_lock.acquire(blocking=False):
            return self.redirect(
                start_response,
                "/workbench?notice=" + self.q("藏宝阁资料正在后台同步，无需重复提交。"),
            )
        try:
            payload = self.fetch_catalog_products(self.known_source_product_ids())
            items, withdrawn_ids, image_updates = self.catalog_sync_details(payload)
            result = db.synchronize_source_products(
                self.db_path,
                items,
                withdrawn_ids=withdrawn_ids,
                image_updates=image_updates,
            )
            with self._automatic_sync_state_lock:
                self._automatic_sync_last_started_at = monotonic()
                self._automatic_sync_notice = ""
                self._automatic_sync_error = ""
        finally:
            self._automatic_sync_run_lock.release()
        return self.redirect(start_response, "/workbench?notice=" + self.q(self.source_sync_message(result)))

    def source_sync_message(self, result: dict, *, automatic: bool = False) -> str:
        prefix = "已自动同步" if automatic else "已同步"
        message = f"{prefix} {int(result.get('synced') or 0)} 条藏宝阁“A/B协作中”资料。"
        cleanup = []
        if result.get("removed"):
            cleanup.append(f"撤销 {int(result['removed'])} 条未定价资料")
        if result.get("withdrawn"):
            cleanup.append(f"另有 {int(result['withdrawn'])} 条已产生定价记录的资料退出工作台并保留记录")
        if result.get("rejected"):
            cleanup.append(f"拦截 {int(result['rejected'])} 条不符合准入条件的资料")
        if result.get("rebased"):
            cleanup.append(f"同时对齐 {int(result['rebased'])} 条未回传定价的来源版本")
        if result.get("revisions_started"):
            cleanup.append(f"其中 {int(result['revisions_started'])} 条召回资料已生成新的待初审周期")
        if result.get("publications_acknowledged"):
            cleanup.append(f"修复 {int(result['publications_acknowledged'])} 条已由藏宝阁接收的历史回传状态")
        if result.get("publication_requests_rebased"):
            cleanup.append(f"放行 {int(result['publication_requests_rebased'])} 条已批准企划批次的历史待回传资料")
        if cleanup:
            message += "；".join(cleanup) + "。"
        return message

    def known_source_product_ids(self) -> list[int]:
        return db.list_source_product_ids(self.db_path)

    def fetch_catalog_products(
        self,
        known_ids: list[int] | tuple[int, ...] = (),
        *,
        timeout: int = 10,
    ) -> dict:
        if not self.catalog_api_token:
            raise ValueError("尚未配置藏宝阁内部 Token，请在启动环境变量中设置 PLANNING_CATALOG_API_TOKEN。")
        clean_ids = [int(item_id) for item_id in known_ids if str(item_id).isdigit()]
        request_headers = {
            "Authorization": f"Bearer {self.catalog_api_token}",
            "Accept": "application/json",
        }
        # Keep small requests compatible with earlier catalog deployments.
        # Large histories use JSON so thousands of ids do not overflow the
        # proxy/server request-line limit.
        if len(clean_ids) > 500:
            request_headers["Content-Type"] = "application/json"
            request = Request(
                f"{self.catalog_api_url}/api/internal/planning/products",
                data=json.dumps({"known_ids": clean_ids}).encode("utf-8"),
                headers=request_headers,
                method="POST",
            )
        else:
            query = "?" + urlencode({"known_ids": ",".join(map(str, clean_ids))}) if clean_ids else ""
            request = Request(
                f"{self.catalog_api_url}/api/internal/planning/products{query}",
                headers=request_headers,
            )
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception as error:
            raise ValueError(f"读取藏宝阁失败：{error}")
        if not isinstance(payload, dict) or payload.get("error"):
            raise ValueError(payload.get("message") if isinstance(payload, dict) else "藏宝阁返回内容异常。")
        return payload

    def automatic_sync_worker(self) -> None:
        notice = ""
        error = ""
        try:
            payload = self.fetch_catalog_products(
                self.known_source_product_ids(),
                timeout=AUTOMATIC_SYNC_TIMEOUT_SECONDS,
            )
            items, withdrawn_ids, image_updates = self.catalog_sync_details(payload)
            result = db.synchronize_source_products(
                self.db_path,
                items,
                withdrawn_ids=withdrawn_ids,
                image_updates=image_updates,
            )
            notice = self.source_sync_message(result, automatic=True)
        except ValueError as sync_error:
            error = f"自动同步暂未完成：{sync_error}"
        except Exception:
            LOGGER.exception("Planning center automatic catalog sync failed")
            error = "自动同步暂未完成，请使用“同步藏宝阁”重试。"
        finally:
            with self._automatic_sync_state_lock:
                self._automatic_sync_notice = notice
                self._automatic_sync_error = error
            self._automatic_sync_run_lock.release()

    def start_automatic_sync_if_due(self) -> tuple[str, str, bool]:
        """Start a bounded background sync and return completed status once."""
        with self._automatic_sync_state_lock:
            notice = self._automatic_sync_notice
            error = self._automatic_sync_error
            self._automatic_sync_notice = ""
            self._automatic_sync_error = ""
            last_started_at = self._automatic_sync_last_started_at
        now = monotonic()
        due = last_started_at is None or now - last_started_at >= AUTOMATIC_SYNC_INTERVAL_SECONDS
        if not due or not self._automatic_sync_run_lock.acquire(blocking=False):
            running = bool(self._automatic_sync_thread and self._automatic_sync_thread.is_alive())
            return notice, error, running
        with self._automatic_sync_state_lock:
            self._automatic_sync_last_started_at = now
        sync_thread = Thread(
            target=self.automatic_sync_worker,
            name="planning-catalog-auto-sync",
            daemon=True,
        )
        self._automatic_sync_thread = sync_thread
        try:
            sync_thread.start()
        except Exception:
            self._automatic_sync_run_lock.release()
            raise
        return notice, error, True

    def wait_for_automatic_sync(self, timeout: float = 5) -> None:
        sync_thread = self._automatic_sync_thread
        if sync_thread is not None:
            sync_thread.join(timeout=timeout)

    def catalog_sync_items(self, payload: dict | list[dict]) -> tuple[list[dict], list[int]]:
        items, withdrawn_ids, _ = self.catalog_sync_details(payload)
        return items, withdrawn_ids

    def catalog_sync_details(self, payload: dict | list[dict]) -> tuple[list[dict], list[int], list[dict]]:
        if not isinstance(payload, dict):
            raise ValueError("藏宝阁同步接口版本过旧，未提供严格准入校验结果，已停止同步。")
        if payload.get("source") != "cangbaoge":
            raise ValueError("同步资料来源标识无效，已停止同步。")
        required_gates = ("workflow_gate", "image_gate", "cost_gate")
        if any(payload.get(gate) is not True for gate in required_gates):
            raise ValueError("藏宝阁未完成流程、图片和含税价准入校验，已停止同步。")
        if payload.get("workflow_gate_status") != "pending":
            raise ValueError("藏宝阁同步接口未按“A/B协作中”状态筛选资料，已停止同步。")
        try:
            eligibility_gate_version = int(payload.get("eligibility_gate_version") or 0)
        except (TypeError, ValueError):
            eligibility_gate_version = 0
        if eligibility_gate_version < 3:
            raise ValueError("藏宝阁同步准入协议版本无效，已停止同步。")
        required_source_fields = payload.get("required_source_fields")
        if required_source_fields != ["season_year", "style_code", "style_color", "product_name", "supplier"]:
            raise ValueError("藏宝阁同步接口未声明完整的必填来源字段，已停止同步。")
        items = payload.get("items") or []
        withdrawn_ids = payload.get("withdrawn_ids") or []
        image_updates = payload.get("image_updates") or []
        if not isinstance(items, list) or not isinstance(withdrawn_ids, list) or not isinstance(image_updates, list):
            raise ValueError("藏宝阁同步资料格式不正确。")
        if any(not isinstance(item, dict) for item in items + image_updates):
            raise ValueError("藏宝阁同步资料条目格式不正确。")
        return items, withdrawn_ids, image_updates

    def handle_source_product_image(self, start_response, product_id: int):
        product = db.get_source_product(self.db_path, product_id)
        # Completed source rows remain available in the history filter so a
        # planner can inspect the current image before starting a same-style
        # revision. The catalog API still enforces the internal token.
        if not product:
            raise LookupError("同步商品不存在或已退出工作台。")
        image_url = str(product.get("image_url") or "").strip()
        if not image_url:
            raise LookupError("当前商品没有图片。")
        if not self.catalog_api_token:
            raise ValueError("尚未配置藏宝阁内部 Token，无法读取商品图片。")
        request = Request(
            f"{self.catalog_api_url}/api/internal/planning/products/{product_id}/image",
            headers={
                "Authorization": f"Bearer {self.catalog_api_token}",
                "Accept": "image/*",
                # The catalog remains authoritative when the product exists.
                # This hint lets it recover a retained image for a stale source
                # row whose catalog record is no longer queryable.
                "X-Planning-Image-Source": quote(image_url, safe=""),
            },
        )
        try:
            with urlopen(request, timeout=10) as response:
                body = response.read(MAX_PLANNING_IMAGE_BYTES + 1)
                response_headers = getattr(response, "headers", None)
                content_type = (
                    str(response_headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if response_headers is not None
                    else ""
                )
        except Exception as error:
            raise ValueError(f"读取藏宝阁图片失败：{error}")
        if not body or len(body) > MAX_PLANNING_IMAGE_BYTES:
            raise ValueError("藏宝阁图片为空或超过 20MB。")
        content_type = detect_image_content_type(body, content_type, image_url) or "application/octet-stream"
        if not content_type.startswith("image/"):
            raise ValueError("藏宝阁返回的文件不是可支持的图片。")
        start_response(
            "200 OK",
            [
                ("Content-Type", content_type),
                ("Content-Length", str(len(body))),
                # The workbench image URL contains image_version_no, so a
                # replacement receives a new URL and the old version is safe
                # to cache across page changes.
                ("Cache-Control", "private, max-age=86400, immutable"),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return [body]

    def handle_suggest(self, environ, start_response, user):
        self.require_catalog_operator(user)
        form = self.parse_form(environ)
        product_id = int(form.get("product_id") or 0)
        product = db.get_source_product(self.db_path, product_id)
        if not product:
            raise LookupError("同步商品不存在，请先同步藏宝阁。")
        category = str(form.get("category") or "").strip()
        category = (
            db.validate_category_option(self.db_path, category)
            if category
            else db.resolve_product_category(self.db_path, product)
        )
        with db.get_connection(self.db_path) as connection:
            connection.execute("UPDATE source_products SET category = ? WHERE id = ?", (category, product_id))
        product["category"] = category
        record = db.create_pricing_record(self.db_path, product, user.get("display_name", "商品企划中心"))
        return self.redirect(
            start_response,
            "/workbench?notice="
            + self.q(f"已生成 {self.current_pricing_style_code(record) or record['product_name']} 的测算上新价 {record['calculated_price']:g}。")
            + f"#pricing-row-{int(record['source_product_id'])}",
        )

    def handle_revision(self, start_response, user, source_product_id: int):
        self.require_catalog_operator(user)
        raise ValueError(
            "二次企划必须先在藏宝阁由商品部明确发起，再同步到商品企划中心。"
        )

    def handle_cost_change(self, environ, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        form = self.parse_form(environ)
        record = db.restart_pricing_after_cost_change(
            self.db_path,
            record_id,
            form.get("decision", ""),
            user.get("display_name", "商品部初审人员"),
        )
        action = "按最新成本重新测算" if form.get("decision") == "recalculate" else "保留原上新价"
        return self.redirect(
            start_response,
            "/workbench?status=suggested&notice="
            + self.q(f"{self.current_pricing_style_code(record) or record['product_name']} 已{action}并重新进入待初审。")
            + f"#pricing-row-{int(record['source_product_id'])}",
        )

    def handle_reopen(self, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        record = db.reopen_confirmed_pricing_record(
            self.db_path,
            record_id,
            user.get("display_name", "商品部企划员"),
        )
        return self.redirect(
            start_response,
            "/workbench?status=suggested&notice="
            + self.q(f"{self.current_pricing_style_code(record) or record['product_name']} 已退回待初审，请重新确认后提交复核。")
            + f"#pricing-row-{int(record['source_product_id'])}",
        )

    def handle_confirm(self, start_response, user, record_id: int):
        record = db.get_pricing_record(self.db_path, record_id)
        if not record:
            raise LookupError("定价记录不存在。")
        if user.get("role") == "admin":
            record = db.approve_pricing_record(
                self.db_path,
                record_id,
                record["launch_price"],
                record["channel"],
                user.get("display_name", "企划管理员"),
            )
            sync_count = int(record.get("_style_sync_count") or 1)
            message = f"定价记录 {record['publication_id']} 已复核通过"
            if sync_count > 1:
                message += f"，同款 {sync_count} 个款色一并完成复核"
            message += "。"
        else:
            record = db.submit_pricing_for_review(self.db_path, record_id, record["launch_price"], user.get("display_name", "商品部企划员"))
            message = f"定价记录 {record['publication_id']} 已提交复核。"
        return self.redirect(start_response, "/workbench?notice=" + self.q(message))

    def handle_submit_review(self, environ, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        form = self.parse_form(environ)
        existing = db.get_pricing_record(self.db_path, record_id)
        if not existing:
            raise LookupError("定价记录不存在。")
        record = db.submit_pricing_for_review(
            self.db_path,
            record_id,
            form.get("launch_price") or existing.get("calculated_price") or existing.get("launch_price"),
            user.get("display_name", "商品部企划员"),
            form.get("category"),
            form.get("channel"),
        )
        return self.redirect(
            start_response,
            self.workbench_redirect_location(
                form,
                f"{self.current_pricing_style_code(record) or record['product_name']} 已提交企划管理员复核。",
                record,
            ),
        )

    def handle_withdraw_review(self, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        record = db.withdraw_pricing_from_review(
            self.db_path,
            record_id,
            user.get("display_name", "商品部企划员"),
        )
        return self.redirect(
            start_response,
            "/workbench?status=suggested&notice="
            + self.q(f"{self.current_pricing_style_code(record) or record['product_name']} 已撤回待复核，可修改后再次提交。")
            + f"#pricing-row-{int(record['source_product_id'])}",
        )

    def handle_recalculate(self, environ, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        form = self.parse_form(environ)
        record = db.recalculate_pricing_record(
            self.db_path,
            record_id,
            form.get("category", ""),
            user.get("display_name", "商品部企划员"),
        )
        return self.redirect(
            start_response,
            self.workbench_redirect_location(
                form,
                f"{self.current_pricing_style_code(record) or record['product_name']} 已按所选品类重新测算，上新价为 {record['calculated_price']:g}。",
                record,
            ),
        )

    def handle_review_save(self, environ, start_response, user, record_id: int):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        record = db.save_review_price(
            self.db_path,
            record_id,
            form.get("launch_price", ""),
            form.get("channel", ""),
            user.get("display_name", "企划管理员"),
        )
        sync_count = int(record.get("_style_sync_count") or 1)
        sync_note = f"，同款 {sync_count} 个款色已同步" if sync_count > 1 else ""
        return self.redirect(
            start_response,
            self.workbench_redirect_location(
                form,
                f"{self.current_pricing_style_code(record) or record['product_name']} 的复核上新价与渠道已保存{sync_note}。",
                record,
            ),
        )

    def handle_approve(self, environ, start_response, user, record_id: int):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        record = db.approve_pricing_record(
            self.db_path,
            record_id,
            form.get("launch_price", ""),
            form.get("channel", ""),
            user.get("display_name", "企划管理员"),
        )
        sync_count = int(record.get("_style_sync_count") or 1)
        sync_note = f"，同款 {sync_count} 个款色一并完成复核" if sync_count > 1 else ""
        return self.redirect(
            start_response,
            self.workbench_redirect_location(
                form,
                f"{self.current_pricing_style_code(record) or record['product_name']} 已复核通过{sync_note}，可回传藏宝阁。",
                record,
            ),
        )

    def handle_pricing_export(self, start_response, user, query: dict):
        self.require_export_access(user)
        season = str(query.get("season_year") or "").strip()
        status = str(query.get("status") or "").strip()
        search = str(query.get("search") or "").strip()
        supplier = str(query.get("supplier") or "").strip()
        filter_category = str(query.get("filter_category") or "").strip()
        selection_scope = str(query.get("selection_scope") or "filtered").strip()
        if selection_scope not in {"selected", "filtered"}:
            raise ValueError("导出选择范围不正确。")
        selected_ids = self.parse_export_record_ids(query.get("selected", ""))
        entries = None
        if selection_scope == "filtered" or supplier or filter_category:
            entries = self.workbench_entries(
                season, status, search, supplier=supplier, filter_category=filter_category
            )
        if selection_scope == "selected":
            if not selected_ids:
                raise ValueError("请先选择要导出的资料。")
            if entries is not None:
                visible_ids = {int(record["id"]) for _, record, _ in entries if record}
                selected_ids = [record_id for record_id in selected_ids if record_id in visible_ids]
            rows = db.list_pricing_export_rows(
                self.db_path,
                season_year=season,
                status=status,
                record_ids=selected_ids,
            ) if selected_ids else []
        else:
            # The workbench may contain several historical revisions for one
            # source product. Export only the latest row currently visible in
            # the selected season/status filter.
            visible_record_ids = [int(record["id"]) for _, record, _ in entries if record]
            if len(visible_record_ids) > 5000:
                raise ValueError("当前筛选范围超过 5000 款，请增加年份季节或定价状态筛选后再导出。")
            rows = db.list_pricing_export_rows(
                self.db_path,
                season_year=season,
                status=status,
                record_ids=visible_record_ids,
            ) if visible_record_ids else []
        if entries is not None and (supplier or filter_category):
            displayed_categories = {int(record["id"]): record["category"] for _, record, _ in entries if record}
            rows = [{**row, "category": displayed_categories[int(row["id"])]} for row in rows]
        if not rows:
            raise ValueError("当前筛选范围没有可导出的定价资料。")
        categories = [item["name"] for item in db.list_category_options(self.db_path, enabled_only=True)]
        channels = [item["name"] for item in db.list_channel_options(self.db_path, enabled_only=True)]
        initial_review_export = bool(rows) and all(str(row.get("status") or "") == "suggested" for row in rows)
        review_export = bool(rows) and all(str(row.get("status") or "") == "review_pending" for row in rows)
        confirmed_export = all(str(row.get("status") or "") == "confirmed" for row in rows)
        if initial_review_export:
            editable_statuses = {"suggested"}
            editable_headers = {"初审品类", "初审上新价", "渠道划分"}
            worksheet_title = "待初审资料"
        elif review_export:
            editable_statuses = {"review_pending"}
            editable_headers = {"初审上新价", "渠道划分"}
            worksheet_title = "待复核资料"
        else:
            editable_statuses = set()
            editable_headers = set()
            worksheet_title = "上新审核资料"
        body = initial_review_workbook_bytes(
            rows,
            categories,
            channels,
            editable_statuses=editable_statuses,
            editable_headers=editable_headers,
            worksheet_title=worksheet_title,
            allow_manual_edit=confirmed_export,
        )
        filename = "planning-initial-review.xlsx" if initial_review_export else "planning-pricing-export.xlsx"
        start_response(
            "200 OK",
            [
                ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                ("Content-Disposition", f'attachment; filename="{filename}"'),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
            ],
        )
        return [body]

    def parse_export_record_ids(self, value: str | list[str] | tuple[str, ...]) -> list[int]:
        raw = value[0] if isinstance(value, (list, tuple)) and value else value
        ids: list[int] = []
        for part in str(raw or "").split(","):
            text = part.strip()
            if not text:
                continue
            if not text.isdigit() or int(text) <= 0:
                raise ValueError("导出资料中包含无效的定价记录。")
            record_id = int(text)
            if record_id not in ids:
                ids.append(record_id)
        if len(ids) > 5000:
            raise ValueError("单次导出最多处理 5000 款。")
        return ids

    def handle_pricing_import(self, environ, start_response, user):
        self.require_excel_import_access(user)
        content_type = str(environ.get("CONTENT_TYPE") or "")
        content_length = int(environ.get("CONTENT_LENGTH") or 0)
        if not content_type.startswith("multipart/form-data"):
            raise ValueError("请上传系统导出的 .xlsx 文件。")
        if content_length <= 0 or content_length > 12 * 1024 * 1024:
            raise ValueError("Excel 文件为空或超过 12MB。")
        storage = cgi.FieldStorage(
            fp=environ["wsgi.input"],
            environ=environ,
            keep_blank_values=True,
        )
        upload = storage["workbook"] if "workbook" in storage else None
        if isinstance(upload, list):
            upload = upload[0] if upload else None
        if upload is None or not getattr(upload, "filename", "") or not getattr(upload, "file", None):
            raise ValueError("请选择要导入的 Excel 文件。")
        if not str(upload.filename).lower().endswith(".xlsx"):
            raise ValueError("只支持导入 .xlsx 文件。")
        content = upload.file.read(10 * 1024 * 1024 + 1)
        if not content or len(content) > 10 * 1024 * 1024:
            raise ValueError("Excel 文件为空或超过 10MB。")
        rows = parse_initial_review_workbook(io.BytesIO(content))
        allowed_status = "suggested" if user.get("role") == "planner" else "review_pending"
        allowed_status_label = "待初审" if allowed_status == "suggested" else "待复核"
        for row in rows:
            record = db.get_pricing_record(self.db_path, int(row.get("record_id") or 0))
            if not record:
                raise ValueError(f"第 {int(row.get('row_number') or 0)} 行对应的定价记录不存在。")
            if str(record.get("status") or "") != allowed_status:
                raise ValueError(
                    f"当前 Excel 包含不属于{allowed_status_label}权限的资料，不能导入。"
                    f"{allowed_status_label} Excel 只能全部由对应岗位处理；请按岗位和状态分别导出。"
                )
        if allowed_status == "suggested":
            updated = db.import_initial_review_edits(
                self.db_path,
                rows,
                user.get("display_name", "商品部企划员"),
            )
            notice = f"已从 Excel 导入并保存 {updated} 款初审资料。"
        else:
            updated = db.import_review_edits(
                self.db_path,
                rows,
                user.get("display_name", "企划管理员"),
            )
            notice = f"已从 Excel 导入并保存 {updated} 款复核资料。"
        return self.redirect(
            start_response,
            self.workbench_redirect_location(
                {
                    **{f"return_{key}": storage.getfirst(f"return_{key}", "") for key in (*WORKBENCH_FILTER_KEYS, "page")},
                    "return_status": storage.getfirst("return_status", allowed_status),
                },
                notice,
            ),
        )

    @staticmethod
    def actual_multiplier_label(launch_price, cost) -> str:
        price_value = db.positive_decimal_value(launch_price)
        cost_value = db.positive_decimal_value(cost)
        if price_value is None or cost_value is None:
            return "—"
        with localcontext() as context:
            context.rounding = ROUND_HALF_UP
            return f"{price_value / cost_value:.1f}"

    @staticmethod
    def workbench_search_terms(value: str) -> tuple[str, ...]:
        return tuple(
            term.casefold()
            for term in re.split(r"[\s,，、;；]+", str(value or "").strip())
            if term.strip()
        )

    @classmethod
    def workbench_item_matches_search(cls, item: dict, search_terms: tuple[str, ...]) -> bool:
        if not search_terms:
            return True
        searchable = " ".join(
            str(item.get(field) or "").casefold()
            for field in ("style_code", "style_color", "color_name")
        )
        return any(term in searchable for term in search_terms)

    @staticmethod
    def workbench_entry_matches_columns(item: dict, record: dict | None, supplier: str, category: str) -> bool:
        displayed_category = str((record or {}).get("category") or item.get("category_suggestion") or item.get("category") or "").strip()
        return (
            (not supplier or str(item.get("supplier") or "").strip() == supplier)
            and (not category or displayed_category == category)
        )

    def workbench_entries(
        self,
        season_year: str = "",
        status: str = "",
        search: str = "",
        category_options: list[dict] | None = None,
        *,
        supplier: str = "",
        filter_category: str = "",
    ) -> list[tuple[dict, dict | None, str]]:
        """Return the same filtered source/record rows used by the workbench and batch APIs."""
        season = str(season_year or "").strip()
        requested_status = str(status or "").strip()
        requested_supplier = str(supplier or "").strip()
        requested_category = str(filter_category or "").strip()
        search_terms = self.workbench_search_terms(search)
        active_category_options = category_options or db.list_category_options(
            self.db_path,
            enabled_only=True,
        )
        enabled_category_names = {
            str(option.get("name") or "").strip()
            for option in active_category_options
            if str(option.get("name") or "").strip()
        }
        products = db.list_source_products(self.db_path, season_year=season)
        if not requested_status or requested_status == "published":
            known_product_ids = {int(item["id"]) for item in products}
            products.extend(
                item
                for item in db.list_published_source_products(self.db_path, season_year=season)
                if int(item["id"]) not in known_product_ids
            )
        # Season and supplier changes are silently synchronized source data.
        # Pricing rows keep their original calculation snapshot, so match the
        # latest record by source id instead of requiring the snapshot season
        # to equal the source's current season.
        records = db.list_latest_pricing_records(self.db_path)
        latest_records: dict[int, dict] = {}
        for record in records:
            latest_records.setdefault(int(record["source_product_id"]), record)
        entries: list[tuple[dict, dict | None, str]] = []
        for item in products:
            if not self.workbench_item_matches_search(item, search_terms):
                continue
            record = latest_records.get(int(item["id"]))
            if record:
                # The catalog owns the current business identity. Keep the
                # pricing snapshot's calculation fields, but expose the live
                # style code to every workbench action and label.
                record = {
                    **record,
                    "current_style_code": str(item.get("style_code") or "").strip(),
                    "style_code": str(item.get("style_code") or "").strip(),
                }
            workflow_status = str(record.get("status") if record else "waiting")
            if record and workflow_status in {"suggested", "conflict"}:
                if str(record.get("category") or "").strip() not in enabled_category_names:
                    # Pricing records may outlive a renamed or removed rule
                    # option. Rematch in memory rather than reopening SQLite
                    # once for every row in a large workbench.
                    rematched_category = next(
                        (
                            str(value).strip()
                            for value in (item.get("category"), item.get("category_suggestion"))
                            if str(value or "").strip() in enabled_category_names
                        ),
                        "",
                    )
                    if not rematched_category:
                        rematched_category = db.infer_category(
                            str(item.get("product_name") or ""),
                            active_category_options,
                        )
                    if rematched_category:
                        record = {**record, "category": rematched_category}
            if requested_status and workflow_status != requested_status:
                continue
            if not self.workbench_entry_matches_columns(item, record, requested_supplier, requested_category):
                continue
            entries.append((item, record, workflow_status))
        return entries

    @staticmethod
    def has_valid_source_cost(item: dict) -> bool:
        return db.has_valid_source_cost(item)

    @staticmethod
    def record_has_cost_change(item: dict, record: dict | None) -> bool:
        if not record or str(record.get("status") or "") not in {"suggested", "review_pending", "confirmed", "conflict"}:
            return False
        source_cost = db.source_cost_value(item)
        record_cost = db.source_cost_value({"actual_cost": record.get("cost")})
        return bool(source_cost is not None and record_cost is not None and source_cost != record_cost)

    def handle_pricing_batch(self, environ, start_response, user):
        form = self.parse_form_values(environ)
        action = (form.get("batch_action") or [""])[0]
        field_names = {
            "suggest": "suggest_ids",
            "submit-review": "submit_review_ids",
            "withdraw-review": "withdraw_review_ids",
            "approve": "approve_ids",
            "publish": "publish_ids",
        }
        field_name = field_names.get(action)
        if not field_name:
            raise ValueError("请选择要执行的批量操作。")
        if action == "approve":
            self.require_rule_manager(user)
        else:
            self.require_catalog_operator(user)
        selection_scope = (form.get("selection_scope") or ["selected"])[0]
        if selection_scope not in {"selected", "filtered"}:
            raise ValueError("批量选择范围不正确。")
        season = str((form.get("season_year") or [""])[0]).strip()
        status_filter = str((form.get("status") or [""])[0]).strip()
        search_filter = str((form.get("search") or [""])[0]).strip()
        column_filters = {key: str((form.get(key) or [""])[0]).strip() for key in ("supplier", "filter_category")}
        item_ids = [] if selection_scope == "filtered" else self.batch_record_ids(form.get(field_name, []))
        if selection_scope == "selected" and not item_ids:
            raise ValueError("请先勾选要处理的款式。")

        if action == "suggest":
            if selection_scope == "filtered":
                entries = self.workbench_entries(season, status_filter, search_filter, **column_filters)
                # Match the page's disabled-checkbox rule: a filtered batch
                # only includes waiting products with a positive catalog cost.
                products = [
                    item
                    for item, record, workflow_status in entries
                    if workflow_status == "waiting"
                    and self.has_valid_source_cost(item)
                ]
                if not products:
                    raise ValueError("当前筛选范围没有待测算资料。")
            else:
                if any(column_filters.values()):
                    visible_ids = {
                        int(product["id"])
                        for product, _, _ in self.workbench_entries(season, status_filter, search_filter, **column_filters)
                    }
                    if any(product_id not in visible_ids for product_id in item_ids):
                        raise ValueError("所选资料已不在当前供应商或品类筛选范围，请刷新后重新选择。")
                latest_records = {}
                for record in db.list_pricing_records(self.db_path):
                    latest_records.setdefault(int(record["source_product_id"]), record)
                products = []
                for product_id in item_ids:
                    product = db.get_source_product(self.db_path, product_id)
                    if not product:
                        raise LookupError(f"同步商品 {product_id} 不存在。")
                    if product_id in latest_records:
                        raise ValueError(f"{product['style_code'] or product['product_name']} 已有测算记录，无需重复生成。")
                    products.append(product)
            for product in products:
                product["category"] = db.resolve_product_category(self.db_path, product)
            created = db.create_pricing_records(
                self.db_path,
                products,
                user.get("display_name", "商品部企划员"),
            )
            return self.redirect(
                start_response,
                "/workbench?" + urlencode(
                    {
                        key: value
                        for key, value in (
                            ("status", "suggested"),
                            ("season_year", season),
                            ("search", search_filter),
                            *column_filters.items(),
                            ("notice", f"已批量生成 {len(created)} 款测算上新价。"),
                        )
                        if value
                    }
                ),
            )

        if selection_scope == "filtered":
            entries = self.workbench_entries(season, status_filter, search_filter, **column_filters)
            action_statuses = {
                "submit-review": {"suggested", "conflict"},
                "withdraw-review": {"review_pending"},
                "approve": {"review_pending"},
                "publish": {"confirmed"},
            }
            allowed_statuses = action_statuses.get(action, set())
            records = [
                record
                for item, record, workflow_status in entries
                if record
                and workflow_status in allowed_statuses
                and (action == "withdraw-review" or not self.record_has_cost_change(item, record))
            ]
            if not records:
                raise ValueError("当前筛选范围没有可执行该批量操作的资料。")
        else:
            records = []
            for record_id in item_ids:
                record = db.get_pricing_record(self.db_path, record_id)
                if not record:
                    raise LookupError(f"定价记录 {record_id} 不存在。")
                records.append(record)
            if any(column_filters.values()):
                visible_ids = {
                    int(record["id"])
                    for _, record, _ in self.workbench_entries(season, status_filter, search_filter, **column_filters)
                    if record
                }
                if any(int(record["id"]) not in visible_ids for record in records):
                    raise ValueError("所选资料已不在当前供应商或品类筛选范围，请刷新后重新选择。")

        if action == "withdraw-review":
            withdrawn = db.withdraw_pricing_records_from_review(
                self.db_path,
                [int(record["id"]) for record in records],
                user.get("display_name", "商品部企划员"),
            )
            return self.redirect(
                start_response,
                self.workbench_redirect_location(
                    {
                        f"return_{key}": (form.get(key) or [""])[0]
                        for key in (*WORKBENCH_FILTER_KEYS, "page")
                    },
                    f"已批量撤回 {len(withdrawn)} 个款色至待初审，可修改后再次提交复核。",
                ),
            )

        if action == "submit-review":
            if selection_scope == "filtered":
                missing_channels = [
                    record
                    for record in records
                    if not str(record.get("channel") or "").strip()
                ]
                if missing_channels:
                    raise ValueError(
                        f"当前筛选范围有 {len(missing_channels)} 款尚未填写渠道划分；"
                        "请先导出 Excel、填写后导入，再执行全部初审提交。"
                    )
            pending = []
            for record in records:
                if record["status"] not in {"suggested", "conflict"}:
                    raise ValueError(f"{record['style_code'] or record['product_name']} 不在初审阶段。")
                price_values = form.get(f"launch_price_{record['id']}") or []
                category_values = form.get(f"category_{record['id']}") or []
                channel_values = form.get(f"channel_{record['id']}") or []
                if selection_scope == "selected" and (not price_values or not category_values or not channel_values):
                    raise ValueError(f"{record['style_code'] or record['product_name']} 缺少初审价格、品类或渠道，请先在当前页面填写。")
                price = (price_values or [record.get("launch_price")])[0]
                category = (category_values or [record.get("category")])[0]
                channel = (channel_values or [record.get("channel")])[0]
                try:
                    validated_category = db.validate_category_option(self.db_path, category)
                except ValueError:
                    if selection_scope != "filtered" or category_values:
                        raise
                    source = db.get_source_product(self.db_path, int(record["source_product_id"]))
                    if not source:
                        raise LookupError(f"{record['style_code'] or record['product_name']} 的来源商品不存在。")
                    validated_category = db.resolve_product_category(self.db_path, source)
                validated_channel = db.validate_channel_option(self.db_path, channel)
                db.calculate_pricing(
                    self.db_path,
                    record["season_year"],
                    validated_category,
                    record["supplier"],
                    record["cost"],
                )
                pending.append(
                    (
                        record,
                        db.validated_launch_price(price),
                        validated_category,
                        validated_channel,
                    )
                )
            for record, price, category, channel in pending:
                db.submit_pricing_for_review(
                    self.db_path,
                    record["id"],
                    price,
                    user.get("display_name", "商品部企划员"),
                    category,
                    channel,
                )
            return self.redirect(
                start_response,
                self.workbench_redirect_location(
                    {
                        f"return_{key}": (form.get(key) or [""])[0]
                        for key in (*WORKBENCH_FILTER_KEYS, "page")
                    },
                    f"已批量提交 {len(pending)} 款上新定价进入复核。",
                ),
            )

        if action == "approve":
            for record in records:
                if record["status"] != "review_pending":
                    raise ValueError(f"{record['style_code'] or record['product_name']} 不在复核阶段。")
                price_values = form.get(f"review_price_{record['id']}") or []
                channel_values = form.get(f"review_channel_{record['id']}") or []
                if selection_scope == "selected" and (not price_values or not channel_values):
                    raise ValueError(f"{record['style_code'] or record['product_name']} 缺少复核上新价或渠道，请先在当前页面填写。")
                submitted_price = (price_values or [record.get("launch_price")])[0]
                submitted_channel = (channel_values or [record.get("channel")])[0]
                clean_channel = db.validate_channel_option(self.db_path, submitted_channel)
                if (
                    db.validated_launch_price(submitted_price) != db.validated_launch_price(record["launch_price"])
                    or clean_channel != record["channel"]
                ):
                    raise ValueError(f"{record['style_code'] or record['product_name']} 的复核上新价或渠道已修改，请先点击“修改保存”。")
            approved_style_keys = set()
            approved_count = 0
            for record in records:
                style_code = self.current_pricing_style_code(record)
                approval_key = (str(record.get("current_season_year") or ""), style_code) if style_code else ("record", int(record["id"]))
                if approval_key in approved_style_keys:
                    continue
                approved_record = db.approve_pricing_record(
                    self.db_path,
                    record["id"],
                    record["launch_price"],
                    record["channel"],
                    user.get("display_name", "企划管理员"),
                )
                approved_count += int(approved_record.get("_style_sync_count") or 1)
                approved_style_keys.add(approval_key)
            return self.redirect(
                start_response,
                "/workbench?"
                + urlencode(
                    {
                        key: value
                        for key, value in (
                            ("status", "confirmed"),
                            ("season_year", season),
                            ("search", search_filter),
                            *column_filters.items(),
                            ("notice", f"已批量复核通过 {approved_count} 个款色。"),
                        )
                        if value
                    }
                ),
            )

        for record in records:
            if record["status"] not in {"confirmed", "conflict"}:
                raise ValueError(f"{record['style_code'] or record['product_name']} 尚未完成复核。")
        published = []
        failed_styles = []
        handled_style_keys = set()
        for record in records:
            style_code = self.current_pricing_style_code(record)
            style_key = style_code or f"record:{int(record['id'])}"
            if style_key in handled_style_keys:
                continue
            handled_style_keys.add(style_key)
            try:
                published.extend(self.publish_pricing_style(record, user))
            except (LookupError, ValueError) as error:
                failed_styles.append((style_code or record["product_name"], str(error)))
        query = {"notice": f"已批量回传 {len(published)} 个款色，均按款号整款提交。"}
        query.update({key: value for key, value in {"season_year": season, **column_filters}.items() if value})
        if search_filter:
            query["search"] = search_filter
        if failed_styles:
            query["error"] = f"有 {len(failed_styles)} 个款号整款回传失败，已保持全部待回传状态。"
        return self.redirect(start_response, "/workbench?" + urlencode(query))

    def handle_publish(self, start_response, user, record_id: int):
        self.require_catalog_operator(user)
        record = db.get_pricing_record(self.db_path, record_id)
        if not record:
            raise LookupError("定价记录不存在。")
        if record["status"] not in {"confirmed", "conflict"}:
            raise ValueError("请先完成复核后再回传。")
        try:
            updated_records = self.publish_pricing_style(record, user)
        except (LookupError, ValueError) as error:
            return self.redirect(
                start_response,
                "/workbench?status=confirmed&error="
                + self.q(str(error))
                + f"#pricing-row-{int(record['source_product_id'])}",
            )
        return self.redirect(
            start_response,
            "/workbench?notice="
            + self.q(f"{self.current_pricing_style_code(record)} 已整款回传藏宝阁，共 {len(updated_records)} 个款色。"),
        )

    def current_pricing_style_code(self, record: dict) -> str:
        """Use catalog identity for current operations, retaining audit snapshots."""
        if "current_style_code" in record:
            return str(record["current_style_code"] or "").strip()
        source = db.get_source_product(self.db_path, int(record["source_product_id"]))
        if not source:
            raise LookupError("对应的藏宝阁来源资料不存在。")
        return str(source.get("style_code") or "").strip()

    def pricing_publication_payload(self, record: dict, user: dict) -> dict:
        if not self.catalog_api_token:
            raise ValueError("尚未配置藏宝阁内部 Token。")
        source = db.get_source_product(self.db_path, int(record["source_product_id"])) or {}
        if not source:
            raise LookupError("回传前找不到对应的藏宝阁来源资料。")
        self.require_active_publication_source(source)
        if int(source.get("source_version_no") or 0) != int(record.get("source_version_no") or 0):
            raise ValueError("来源资料版本已变化，请先重新同步藏宝阁后再回传。")
        source_cost = db.source_cost_value(source)
        try:
            record_cost = db.source_cost_value({"actual_cost": record.get("cost")})
        except (TypeError, ValueError):
            record_cost = None
        if source_cost is None or record_cost is None or source_cost != record_cost:
            raise ValueError("回传前请重新同步并确认藏宝阁含税成本未发生变化。")
        category = db.validate_category_option(self.db_path, record.get("category", ""))
        channel = db.validate_channel_option(self.db_path, record.get("channel", ""))
        launch_price = db.validated_launch_price(record.get("launch_price"))
        source_request_no = int(source.get("planning_request_no") or 0)
        record_request_no = int(record.get("planning_request_no") or 0)
        effective_request_no = record_request_no
        if (
            str(source.get("planning_reentry_state") or "initial") == "approved"
            and source_request_no > record_request_no
        ):
            # Compatibility for reviewed records stranded by the former
            # per-color callback. Catalog approval is still required; this
            # only binds the reviewed row to that already-approved batch.
            effective_request_no = source_request_no
        return {
            "publication_id": record["publication_id"],
            "source_product_id": int(record["source_product_id"]),
            "source_version_no": record["source_version_no"],
            "source_style_code": str(source.get("style_code") or ""),
            "source_style_color": str(source.get("style_color") or ""),
            "source_cost": source_cost,
            "planning_request_no": effective_request_no,
            "category": category,
            "launch_channel": channel,
            "launch_price": launch_price,
            "fixed_multiplier": record["fixed_multiplier"],
            "supplier_coefficient": record["supplier_coefficient"],
            "raw_price": record["raw_price"],
            "operator_name": user.get("display_name", "商品企划中心"),
        }

    @staticmethod
    def require_active_publication_source(source: dict) -> None:
        if source.get("lifecycle_status") != "active" or source.get("status") != "pending":
            raise ValueError("该款色已退出当前上新审核范围，不能回传；历史审核记录保留。请刷新工作台后操作当前有效款色。")

    def publish_pricing_style(self, record: dict, user: dict) -> list[dict]:
        source = db.get_source_product(self.db_path, int(record["source_product_id"]))
        if not source:
            raise LookupError("对应的藏宝阁来源资料不存在。")
        self.require_active_publication_source(source)
        style_code = str(source.get("style_code") or "").strip()
        if not style_code:
            raise ValueError("当前资料缺少款号，不能执行整款回传。")
        style_records, source_count = current_style_publication_records(self.db_path, style_code)
        if len(style_records) != source_count:
            raise ValueError("同款仍有款色尚未生成定价记录，请先完成全部款色的测算、初审和复核。")
        unfinished = [
            item
            for item in style_records
            if str(item.get("status") or "") not in {"confirmed", "conflict", "published"}
        ]
        if unfinished:
            raise ValueError(f"同款仍有 {len(unfinished)} 个款色尚未完成复核，整款暂不回传。")
        pending_records = [
            item
            for item in style_records
            if str(item.get("status") or "") in {"confirmed", "conflict"}
        ]
        if not pending_records:
            return []
        style_values = {
            (
                str(item.get("category") or "").strip(),
                str(item.get("channel") or "").strip(),
                db.validated_launch_price(item.get("launch_price")),
            )
            for item in pending_records
        }
        if len(style_values) != 1:
            raise ValueError("同款各颜色的品类、渠道或上新价不一致，请先统一复核结果后再整款回传。")
        try:
            payloads = [self.pricing_publication_payload(item, user) for item in pending_records]
        except (LookupError, ValueError) as error:
            db.mark_style_publish_failed(self.db_path, pending_records, str(error))
            raise
        request = Request(
            f"{self.catalog_api_url}/api/internal/planning/style-publications",
            data=json.dumps(
                {"style_code": style_code, "publications": payloads},
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.catalog_api_token}", "Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            try:
                error_payload = json.loads(error.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                error_payload = {}
            message = error_payload.get("message") or f"回传藏宝阁失败：HTTP {error.code}"
            db.mark_style_publish_failed(self.db_path, pending_records, message)
            raise ValueError(message)
        except Exception as error:
            message = f"回传藏宝阁失败：{error}"
            db.mark_style_publish_failed(self.db_path, pending_records, message)
            raise ValueError(message)
        response_results = result.get("results") if isinstance(result, dict) else None
        if not isinstance(response_results, list):
            if len(pending_records) == 1 and isinstance(result, dict) and result.get("status") in {"published", "already_published"}:
                response_results = [{**result, "source_product_id": int(pending_records[0]["source_product_id"])}]
            else:
                message = "藏宝阁整款回传返回内容不完整。"
                db.mark_style_publish_failed(self.db_path, pending_records, message)
                raise ValueError(message)
        results_by_source_id = {
            int(item.get("source_product_id") or item.get("product_id") or 0): item
            for item in response_results
            if isinstance(item, dict)
        }
        try:
            return db.mark_style_records_published(
                self.db_path,
                pending_records,
                results_by_source_id,
            )
        except ValueError as error:
            db.mark_style_publish_failed(self.db_path, pending_records, str(error))
            raise

    def publish_pricing_record(self, record: dict, user: dict) -> dict:
        """Backward-compatible wrapper; publication is now always style-atomic."""
        updated = self.publish_pricing_style(record, user)
        return next(
            (item for item in updated if int(item["id"]) == int(record["id"])),
            record,
        )

    def handle_category_option(self, environ, start_response, user):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        option_id = self.optional_id(form.get("option_id"))
        db.save_category_option(
            self.db_path,
            form.get("name", ""),
            form.get("keywords", ""),
            form.get("sort_order", "0"),
            form.get("note", ""),
            option_id,
        )
        message = "品类选项已修改。" if option_id else "品类选项已新增。"
        return self.redirect(start_response, "/rules?notice=" + self.q(message) + "#category-options")

    def handle_category_option_delete(self, start_response, user, option_id: int):
        self.require_rule_manager(user)
        db.delete_category_option(self.db_path, option_id)
        return self.redirect(start_response, "/rules?notice=" + self.q("品类选项已删除。") + "#category-options")

    def handle_channel_option(self, environ, start_response, user):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        option_id = self.optional_id(form.get("option_id"))
        db.save_channel_option(
            self.db_path,
            form.get("name", ""),
            form.get("sort_order", "0"),
            form.get("note", ""),
            option_id,
        )
        message = "渠道选项已修改。" if option_id else "渠道选项已新增。"
        return self.redirect(start_response, "/rules?notice=" + self.q(message) + "#channel-options")

    def handle_channel_option_delete(self, start_response, user, option_id: int):
        self.require_rule_manager(user)
        db.delete_channel_option(self.db_path, option_id)
        return self.redirect(start_response, "/rules?notice=" + self.q("渠道选项已删除。") + "#channel-options")

    def handle_category_rule(self, environ, start_response, user):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        rule_id = self.optional_id(form.get("rule_id"))
        db.save_category_rule(
            self.db_path,
            form.get("season_year", ""),
            "连衣裙",
            float(form.get("multiplier") or 0),
            form.get("note", ""),
            rule_id,
        )
        message = "连衣裙固定倍率已修改。" if rule_id else "连衣裙固定倍率已新增。"
        return self.redirect(start_response, "/rules?notice=" + self.q(message) + "#dress-rules")

    def handle_category_rule_delete(self, start_response, user, rule_id: int):
        self.require_rule_manager(user)
        db.delete_category_rule(self.db_path, rule_id)
        return self.redirect(start_response, "/rules?notice=" + self.q("连衣裙固定倍率已删除。") + "#dress-rules")

    def handle_category_cost_rule(self, environ, start_response, user):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        rule_id = self.optional_id(form.get("rule_id"))
        db.save_category_cost_rule(
            self.db_path,
            form.get("season_year", ""),
            form.get("lower_cost", ""),
            form.get("upper_cost", ""),
            float(form.get("multiplier") or 0),
            form.get("note", ""),
            rule_id,
        )
        message = "非连衣裙品类倍率已修改。" if rule_id else "非连衣裙品类倍率已新增。"
        return self.redirect(start_response, "/rules?notice=" + self.q(message) + "#cost-rules")

    def handle_category_cost_rule_delete(self, start_response, user, rule_id: int):
        self.require_rule_manager(user)
        db.delete_category_cost_rule(self.db_path, rule_id)
        return self.redirect(start_response, "/rules?notice=" + self.q("成本区间规则已删除。") + "#cost-rules")

    def handle_supplier_rule(self, environ, start_response, user):
        self.require_rule_manager(user)
        form = self.parse_form(environ)
        rule_id = self.optional_id(form.get("rule_id"))
        db.save_supplier_coefficient(
            self.db_path,
            form.get("season_year", ""),
            form.get("supplier", ""),
            float(form.get("coefficient") or 0),
            form.get("note", ""),
            rule_id,
        )
        message = "供应商浮动系数已修改。" if rule_id else "供应商浮动系数已新增。"
        return self.redirect(start_response, "/rules?notice=" + self.q(message) + "#supplier-rules")

    def handle_supplier_rule_delete(self, start_response, user, rule_id: int):
        self.require_rule_manager(user)
        db.delete_supplier_coefficient(self.db_path, rule_id)
        return self.redirect(start_response, "/rules?notice=" + self.q("供应商浮动系数已删除。") + "#supplier-rules")

    def require_rule_manager(self, user: dict) -> None:
        if user.get("role") != "admin":
            raise PermissionError("只有企划管理员可以维护规则。")

    def require_account_manager(self, user: dict) -> None:
        if user.get("role") != "admin":
            raise PermissionError("只有企划管理员可以管理账号。")

    def require_catalog_operator(self, user: dict) -> None:
        if user.get("role") != "planner":
            raise PermissionError("藏宝阁同步、初审提交和回传由商品部初审人员执行。")

    def require_export_access(self, user: dict) -> None:
        if user.get("role") not in {"planner", "admin"}:
            raise PermissionError("只有商品部初审人员或企划管理员可以导出定价资料。")

    def require_excel_import_access(self, user: dict) -> None:
        if user.get("role") not in {"planner", "admin"}:
            raise PermissionError("只有商品部初审人员或企划管理员可以导入定价资料。")

    def optional_id(self, value) -> int | None:
        if value in (None, ""):
            return None
        text = str(value).strip()
        if not text.isdigit():
            raise ValueError("规则编号不正确。")
        return int(text)

    def batch_record_ids(self, values: list[str]) -> list[int]:
        record_ids = []
        for value in values:
            text = str(value).strip()
            if not text.isdigit() or int(text) <= 0:
                raise ValueError("批量操作中包含无效的定价记录。")
            record_id = int(text)
            if record_id not in record_ids:
                record_ids.append(record_id)
        if len(record_ids) > 200:
            raise ValueError("单次批量操作最多处理 200 款。")
        return record_ids

    def render_login(self, error: str = "") -> str:
        content = f"""
        <main class='login'><div class='login-mark'>PC / MERCHANDISE PLANNING</div><h1>商品企划中心</h1><p class='muted'>面向新季品类结构与上新价格决策的商品部企划工作台。</p>
        {self.alert(error, 'error') if error else ''}
        <form method='post' action='/login'><label>账号<input name='username' autofocus required></label><label>密码<input name='password' type='password' required></label><button class='primary' type='submit'>进入企划中心</button></form>
        </main>"""
        return self.page("登录 - 商品企划中心", content, None)

    def render_dashboard(self, user: dict) -> str:
        counts = db.dashboard_counts(self.db_path)
        pending = counts["pending"]
        confirmed = counts["confirmed"]
        published = counts["published"]
        content = """
        <style>
        .app-shell:has(.overview) header nav{min-width:0;max-width:100%;overflow-x:auto;justify-content:flex-start}
        .app-shell:has(.overview) header nav a{flex:none;white-space:nowrap}
        .overview{color:#203e35;padding:12px 0}
        .overview h1,.overview h2,.overview p{margin:0}
        .overview h1{font-size:32px;letter-spacing:.06em;margin-bottom:24px}
        .home-entries,.home-counts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:22px}
        .home-entries>a{position:relative;isolation:isolate;overflow:hidden;padding:clamp(24px,3vw,52px);background:#f4eee5;color:#634635;border:1px solid #e6dbcd;border-radius:12px;display:flex;flex-direction:column;align-items:start}
        .home-entries>a+a{background:#e3eee8;color:#254e40;border-color:#d1e2d9}
        .home-entries svg{position:absolute;width:34%;height:84%;right:2%;top:8%;z-index:-1;opacity:.52}
        .home-entries small{font-size:11px;letter-spacing:.15em;font-weight:700;color:inherit}
        .home-entries h2{font-size:clamp(26px,2vw,36px);margin:20px 0 10px;color:inherit}
        .home-entries p{line-height:1.8;max-width:68%;font-size:15px;margin-bottom:32px}
        .home-entries span{margin-top:auto;background:#315447;color:white;padding:11px 18px;border-radius:6px;font-weight:600}
        .home-entries span:after,.home-counts span:after{content:"→";margin-left:20px}
        .home-entries>a:hover span{background:#183a2d}
        .home-caption{display:flex;align-items:center;justify-content:space-between;margin:38px 0 16px}
        .home-caption h2{font-size:21px}.home-caption a{color:#315447;font-weight:600}
        .home-counts{grid-template-columns:repeat(3,minmax(0,1fr));background:white;border:1px solid #dae3db;border-radius:12px;padding:24px 0;gap:0}
        .home-counts a{padding:0 32px;color:inherit}.home-counts a+a{border-left:1px solid #dae3db}
        .home-counts span{display:flex;justify-content:space-between;font-weight:600}
        .home-counts strong{display:block;font-size:34px;margin-top:10px;font-variant-numeric:tabular-nums}
        .home-counts a:hover,.home-caption a:hover{color:#a44a23}
        @media(max-width:900px){.home-entries{grid-template-columns:1fr;gap:14px}.home-entries p{margin-bottom:18px}}
        @media(max-width:640px){.home-counts a{padding:0 4px;text-align:center}.home-counts span{display:block;font-size:13px}.home-counts span:after{content:none}.home-counts strong{font-size:24px}.home-entries small{letter-spacing:.05em}.home-caption h2{font-size:18px}}
        </style>
        <div class="overview"><h1>企划总览</h1>
        <section class="home-entries" aria-label="企划板块">
          <a href='/category-planning'>
            <svg aria-hidden="true" viewBox="0 0 200 220" stroke="currentColor" fill="none" stroke-width="1.6" stroke-linejoin="round">
              <circle cx="100" cy="110" r="87" fill="#fff" opacity=".62" stroke="none"/>
              <path d="M75 30Q100 64 125 30L162 51 145 83 130 75 123 105Q141 139 164 184Q100 206 36 184Q59 139 77 105L70 75 55 83 38 51Z"/>
              <path d="M77 105H123M75 110H125M75 30Q63 55 70 75M125 30Q137 55 130 75M87 110L66 190M113 110L134 190"/>
              <path stroke-dasharray="3 4" d="M100 47V195M40 177Q100 197 160 177M22 30H72M22 184H36M26 30V184"/>
            </svg>
            <small>01　MERCHANDISE PLANNING</small><h2>商品企划</h2>
            <p>制定店铺目标与品类计划，追踪每月上新进度。</p><span>进入商品企划</span>
          </a>
          <a href='/workbench'>
            <svg aria-hidden="true" viewBox="0 0 200 220" stroke="currentColor" fill="none" stroke-width="1.6" stroke-linejoin="round">
              <circle cx="100" cy="110" r="87" fill="#fff" opacity=".62" stroke="none"/>
              <path d="M85 52a15 15 0 1 1 22 13q-7 4-7 14L16 124q-10 9 3 9h162q13 0 3-9L100 79"/>
              <path d="M100 79Q142 65 134 122"/>
              <g transform="rotate(18 133 120)"><path fill="#e3eee8" d="M108 127l16-17h18l16 17v65h-50Z"/><circle cx="133" cy="121" r="3"/><path d="M121 139l12 16 12-16M121 155h24m-24 8h24m-12-8v20"/></g>
            </svg>
            <small>02　NEW ARRIVAL REVIEW</small><h2>上新审核</h2>
            <p>同步藏宝阁新款，确认品类、渠道和上新价，复核后回传。</p><span>进入上新审核</span>
          </a>
        </section>
        """ + f"""
        <div class="home-caption"><h2>上新审核概况</h2><a href='/category-planning?view=tracking'>查看执行追踪 →</a></div>
        <section class="home-counts" aria-label="上新审核概况">
          <a href='/workbench'><span>待定价商品</span><strong>{pending:,}</strong></a>
          <a href='/workbench?status=confirmed'><span>待回传</span><strong>{confirmed:,}</strong></a>
          <a href='/workbench?status=published'><span>已回传</span><strong>{published:,}</strong></a>
        </section></div>
        """
        return self.shell("企划总览", content, user, "dashboard")

    def render_system_rules(self, user: dict) -> str:
        # Rotation has a separate detailed policy page so initial review rules
        # stay intact and each workflow remains explicitly scoped.
        content = """
        <section class='page-heading system-rules-heading'><div><div class='eyebrow'>SYSTEM WORKFLOW RULES</div><h1>系统规则</h1><p>统一说明藏宝阁与商品企划中心之间的同步、审核、变更和回传边界。</p></div><span class='system-rules-readonly'>只读说明</span></section>
        <section class='system-rules-intro' aria-label='系统边界概览'>
          <div><span>01</span><strong>藏宝阁是资料源</strong><p>图片、含税成本和商品基础资料以藏宝阁为准。</p></div>
          <div><span>02</span><strong>企划中心负责审核</strong><p>商品部在企划中心完成上新价格、上新渠道和品类的初审与复核。</p></div>
          <div><span>03</span><strong>只回传三个字段</strong><p>回传仅更新上新价格、上新渠道和品类，其他来源字段不得覆盖。</p></div>
        </section>
        <nav class='system-rules-index' aria-label='系统规则目录'>
          <a href='/rotation/rules'>货品轮转规则</a>
          <a href='#initial-sync'>首次同步</a><a href='#review-flow'>审核流程</a><a href='#source-changes'>资料变动</a><a href='#second-planning'>二次企划</a><a href='#image-rule'>图片替换</a><a href='#publication-rule'>回传校验</a><a href='#history-rule'>版本与历史</a>
        </nav>
        <section class='panel system-rule-section' id='initial-sync'>
          <div class='system-rule-title'><span>01</span><div><div class='eyebrow'>ADMISSION</div><h2>首次同步准入条件</h2></div></div>
          <p>藏宝阁条目必须同时满足以下条件，才进入商品企划中心。缺少任一项时不建立企划资料，也不等到价格测算阶段再补做校验。</p>
          <div class='system-rule-chip-grid'><span>A/B协作中</span><span>已上传图片</span><span>有效含税成本</span><span>年份季节</span><span>款号</span><span>款色</span><span>商品名称</span><span>供应商</span></div>
          <p class='system-rule-note'>系统还会校验条目处于正常有效状态。已经回传过或被召回的条目，不因重新满足以上条件而自动生成第二次企划，必须经过商品部人工判断。</p>
        </section>
        <section class='panel system-rule-section' id='review-flow'>
          <div class='system-rule-title'><span>02</span><div><div class='eyebrow'>WORKFLOW</div><h2>上新审核流程与岗位</h2></div></div>
          <div class='system-rule-flow' aria-label='上新审核流程'><span>同步准入</span><i>→</i><span>测算上新价</span><i>→</i><span>商品部初审</span><i>→</i><span>企划管理员复核</span><i>→</i><span>商品部回传</span></div>
          <ul class='system-rule-list'>
            <li><strong>商品部初审人员：</strong>同步资料、测算价格、确认或修改价格/品类/渠道、提交复核、复核前单条或批量撤回，以及复核通过后的人工回传。撤回保留已有价格、品类和渠道。</li>
            <li><strong>企划管理员：</strong>复核上新价格和上新渠道，可先保存修改再复核通过；不负责与藏宝阁之间的传输动作。渠道标准选项为天猫、天猫官、天猫奥、唯品、同款；回传后由藏宝阁按运营账号渠道属性分配可见范围。</li>
            <li><strong>同款多款色：</strong>价格和渠道按款号统一，页面保存和复核通过时同步处理同款号的全部款色；回传时也按款号整款提交，全部款色要么同时成功、要么全部不写入。Excel 导入导出仍按款色逐行核对。</li>
          </ul>
        </section>
        <section class='panel system-rule-section' id='source-changes'>
          <div class='system-rule-title'><span>03</span><div><div class='eyebrow'>SOURCE CHANGES</div><h2>藏宝阁资料变动处理</h2></div></div>
          <div class='table-wrap'><table class='system-rule-table'><thead><tr><th>变化字段</th><th>首次回传前</th><th>已经回传后</th><th>是否自动重走企划</th></tr></thead><tbody>
            <tr><td><strong>图片</strong></td><td>静默替换为藏宝阁最新图片</td><td>静默替换为藏宝阁最新图片</td><td>否</td></tr>
            <tr><td><strong>商品名称</strong></td><td>静默同步，不改变当前节点和已确认结果</td><td>静默同步，不发起二次企划</td><td>否</td></tr>
            <tr><td><strong>年份季节、供应商</strong></td><td>首次定价时用于匹配倍率和供应商系数；之后发生变化时静默同步，不撤回、不自动重新测算</td><td>静默同步，原上新价格、渠道和品类保持不变</td><td>否</td></tr>
            <tr><td><strong>含税成本</strong></td><td>标记“成本有变动”，由初审人员判断是否重新测算并重走初审、复核</td><td>不强制二次企划，由商品部判断维持原结果或发起二次企划</td><td>否，由商品部决定</td></tr>
            <tr><td><strong>上新价格、上新渠道、品类</strong></td><td colspan='2'>只能在商品企划中心按权限修改，再回传藏宝阁；藏宝阁端不作为日常修改入口</td><td>需要重新审核</td></tr>
          </tbody></table></div>
          <p class='system-rule-note'>主动点击重新测算或明确发起二次企划时，系统才使用当时最新的年份季节、供应商、含税成本和有效定价规则重新计算。</p>
        </section>
        <section class='panel system-rule-section' id='second-planning'>
          <div class='system-rule-title'><span>04</span><div><div class='eyebrow'>REVISION</div><h2>二次企划的人工入口</h2></div></div>
          <div class='system-rule-scenarios'>
            <article><strong>A/B协作中需要修改</strong><p>条目已经完成过企划回传但仍在“A/B协作中”时，由商品部在藏宝阁主动“发起二次企划”；未发起时系统维持原结果，不自动生成新流程。</p></article>
            <article><strong>运营阶段召回</strong><p>“待运营接收”或“已接收”的条目先召回到“A/B协作中”，再由商品部在“重回企划判断”中选择“批量重回企划”或“批量不回企划”。</p></article>
          </div>
          <ul class='system-rule-list'>
            <li>二次企划的目的，是修改上新价格、上新渠道或品类中的至少一项。</li>
            <li>藏宝阁为每次人工发起分配递增的企划请求批次号；企划中心按“内部商品 ID + 批次号”幂等建单，同一商品同一时间只允许一个进行中的企划批次。</li>
            <li>进入二次企划后使用藏宝阁最新有效资料和最新含税成本。</li>
            <li>新批次完成回传后覆盖藏宝阁主资料中的三个企划字段，旧批次保留在历史记录中，不覆盖、不删除。</li>
          </ul>
        </section>
        <section class='panel system-rule-section' id='image-rule'>
          <div class='system-rule-title'><span>05</span><div><div class='eyebrow'>IMAGE</div><h2>手拍图与专业图</h2></div></div>
          <p>首次上传手拍图后，只要其他准入条件齐全，资料即可进入企划中心。后续藏宝阁用专业图或平台网址图覆盖手拍图时，企划中心按图片版本更新现有图片，但不新建款式、不改变流程状态、不撤销既有判断，也不产生额外提示。</p>
        </section>
        <section class='panel system-rule-section' id='publication-rule'>
          <div class='system-rule-title'><span>06</span><div><div class='eyebrow'>PUBLICATION</div><h2>回传范围与二次校验</h2></div></div>
          <div class='system-rule-publication'><div><span>允许回传</span><strong>上新价格</strong><strong>上新渠道</strong><strong>品类</strong></div><div><span>禁止覆盖</span><p>款号、款色、图片、商品名称、年份季节、供应商、含税成本及其他藏宝阁来源字段。</p></div></div>
          <ul class='system-rule-list'>
            <li>系统以藏宝阁内部商品 ID 作为稳定主键，款号、款色用于展示和回传前的二次核对，不使用名称文本代替主键。</li>
            <li>回传时校验来源版本和当前企划批次，使用唯一回传记录号保证重复点击不会重复写入。</li>
            <li>同款号当前有效颜色使用一个事务回传；任一有效颜色缺少资料、尚未复核或校验失败时，藏宝阁不会写入该款任何新结果。已在藏宝阁删除、归档或退出审核范围的颜色，同步确认后不再参与整款回传，也不阻挡其他有效颜色；其历史审核记录仍然保留。</li>
            <li>发现来源版本、商品身份或批次不一致时停止回传，保留当前资料并显示明确错误，不用旧资料覆盖藏宝阁新资料。</li>
          </ul>
        </section>
        <section class='panel system-rule-section' id='history-rule'>
          <div class='system-rule-title'><span>07</span><div><div class='eyebrow'>AUDIT</div><h2>测算快照、版本与历史</h2></div></div>
          <ul class='system-rule-list'>
            <li><strong>当前来源资料：</strong>展示藏宝阁最近一次同步的图片、年份季节、商品名称、供应商和含税成本。</li>
            <li><strong>本次测算快照：</strong>保存实际测算采用的季节、供应商、成本、倍率、浮动系数和测算价格，用于解释价格依据。</li>
            <li><strong>企划批次：</strong>首次企划和每次人工发起的二次企划分别记录初审、复核、回传人员与时间。</li>
            <li><strong>历史保留：</strong>现阶段全部版本、召回记录、修改记录和企划批次永久保留，不执行自动删除。</li>
          </ul>
        </section>
        """
        return self.shell("系统规则", content, user, "system-rules")

    def render_workbench(self, user: dict, query: dict) -> str:
        notice, error = query.get("notice", ""), query.get("error", "")
        sync_message = ""
        season = query.get("season_year", "")
        status = query.get("status", "")
        search = str(query.get("search") or "").strip()
        supplier = str(query.get("supplier") or "").strip()
        filter_category = str(query.get("filter_category") or "").strip()
        try:
            requested_page = max(1, int(query.get("page") or 1))
        except ValueError:
            requested_page = 1
        if self.catalog_api_token and user.get("role") == "planner":
            sync_notice, sync_error, sync_running = self.start_automatic_sync_if_due()
            sync_message = sync_notice or (
                "正在后台同步藏宝阁资料，当前页面先显示已同步数据。"
                if sync_running
                else ""
            )
            if sync_error and not error:
                error = sync_error
        category_options = db.list_category_options(self.db_path, enabled_only=True)
        base_products = self.workbench_entries(
            season,
            status,
            search,
            category_options=category_options,
        )
        filtered_products = [
            entry for entry in base_products
            if self.workbench_entry_matches_columns(entry[0], entry[1], supplier, filter_category)
        ]
        supplier_options = sorted(
            {str(item.get("supplier") or "").strip() for item, _, _ in base_products if str(item.get("supplier") or "").strip()}
            | ({supplier} if supplier else set())
        )
        category_filter_options = [option["name"] for option in category_options]
        if filter_category and filter_category not in category_filter_options:
            category_filter_options.append(filter_category)
        column_filter_context = "".join(
            f"<input type='hidden' name='{key}' value='{html.escape(value, quote=True)}'>"
            for key, value in (("supplier", supplier), ("filter_category", filter_category)) if value
        )
        channel_options = db.list_channel_options(self.db_path, enabled_only=True)
        workflow_labels = {
            "waiting": "待计算",
            "suggested": "待初审",
            "review_pending": "待复核",
            "confirmed": "复核通过，待回传",
            "published": "已回传",
            "conflict": "版本冲突",
        }
        workflow_classes = {
            "waiting": "waiting",
            "suggested": "suggested",
            "review_pending": "review-pending",
            "confirmed": "confirmed",
            "published": "published",
            "conflict": "conflict",
        }
        filtered_action_counts = {
            "suggest": sum(
                1
                for item, record, workflow_status in filtered_products
                if record is None
                and workflow_status == "waiting"
                and self.has_valid_source_cost(item)
            ),
            "submit-review": sum(1 for item, record, workflow_status in filtered_products if record and workflow_status in {"suggested", "conflict"} and not self.record_has_cost_change(item, record)),
            "withdraw-review": sum(1 for _, record, workflow_status in filtered_products if record and workflow_status == "review_pending"),
            "approve": sum(1 for item, record, workflow_status in filtered_products if record and workflow_status == "review_pending" and not self.record_has_cost_change(item, record)),
            "publish": sum(1 for item, record, workflow_status in filtered_products if record and workflow_status == "confirmed" and not self.record_has_cost_change(item, record)),
        }
        exportable_count = sum(1 for _, record, _ in filtered_products if record)
        filtered_selectable_count = sum(
            1
            for item, record, workflow_status in filtered_products
            if (user.get("role") == "planner" and (record is not None or (
                workflow_status == "waiting"
                and self.has_valid_source_cost(item)
            )))
            or (user.get("role") == "admin" and record is not None)
        )
        page_size = 50
        total_products = len(filtered_products)
        total_pages = max(1, (total_products + page_size - 1) // page_size)
        current_page = min(requested_page, total_pages)
        page_start = (current_page - 1) * page_size
        page_products = filtered_products[page_start : page_start + page_size]
        workbench_return_context = "".join(
            f"<input type='hidden' name='return_{key}' value='{html.escape(str(value), quote=True)}'>"
            for key, value in (
                ("season_year", season),
                ("status", status),
                ("search", search),
                ("supplier", supplier),
                ("filter_category", filter_category),
                ("page", current_page if current_page > 1 else ""),
            )
            if str(value)
        )
        toolbar_message = notice or sync_message
        seasons = sorted({item.get("season_year", "") for item in db.list_source_products(self.db_path) if item.get("season_year")}, reverse=True)
        catalog_sync_action = (
            "<form class='catalog-sync-form' method='post' action='/sync'><button class='primary' type='submit'>同步藏宝阁</button><small class='sync-condition-note'>同步条件：A/B协作中、正常有效、已有图片和有效含税成本，并具备年份季节、款号、款色、商品名称、供应商；二次企划须由商品部明确发起</small></form>"
            if user.get("role") == "planner"
            else "<span class='review-note'>同步与回传由商品部初审人员执行</span>"
        )
        batch_buttons = (
            "<button type='submit' name='batch_action' value='suggest' data-label='批量测算上新价' disabled>批量测算上新价</button>"
            "<button type='submit' name='batch_action' value='submit-review' data-label='批量初审提交' disabled>批量初审提交</button>"
            "<button type='submit' name='batch_action' value='withdraw-review' data-label='批量撤回' disabled>批量撤回</button>"
            "<button class='primary' type='submit' name='batch_action' value='publish' data-label='批量回传藏宝阁' disabled>批量回传藏宝阁</button>"
            if user.get("role") == "planner"
            else "<button class='primary' type='submit' name='batch_action' value='approve' data-label='批量复核通过' disabled>批量复核通过</button>"
        )
        batch_toolbar = f"""
        <form id='pricing-batch-form' class='pricing-batch-form pricing-batch-inline' method='post' action='/pricing/batch'>
          <input id='pricing-selection-scope' type='hidden' name='selection_scope' value='selected'>
          <input type='hidden' name='season_year' value='{html.escape(season, quote=True)}'>
          <input type='hidden' name='status' value='{html.escape(status, quote=True)}'>
          <input type='hidden' name='search' value='{html.escape(search, quote=True)}'>
          <input type='hidden' name='page' value='{current_page}'>
          {column_filter_context}
          <div class='pricing-batch-actions'>{batch_buttons}</div>
        </form>"""
        export_params = {
            key: value
            for key, value in (("season_year", season), ("status", status), ("search", search), ("supplier", supplier), ("filter_category", filter_category))
            if value
        }
        export_query = urlencode(export_params)
        export_url = "/pricing/export.xlsx" + ("?" + export_query if export_query else "")
        import_status = "suggested" if user.get("role") == "planner" else "review_pending"
        can_import_filtered_excel = bool(filtered_products) and all(
            record is not None and workflow_status == import_status
            for _, record, workflow_status in filtered_products
        )
        import_button_label = "导入并保存初审资料" if import_status == "suggested" else "导入并保存复核资料"
        excel_import_form = (
            "<form id='pricing-import-form' method='post' action='/pricing/import' enctype='multipart/form-data'>"
            f"{workbench_return_context}<label class='pricing-excel-file'><span>选择文件</span><input type='file' name='workbook' accept='.xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' required></label>"
            f"<button type='submit'>{import_button_label}</button></form>"
            if user.get("role") in {"planner", "admin"} and can_import_filtered_excel
            else ""
        )
        excel_toolbar_class = "pricing-excel-toolbar" if excel_import_form else "pricing-excel-toolbar pricing-excel-toolbar-only"
        excel_toolbar = (
            f"""
            <div class='{excel_toolbar_class}'>
              <a id='pricing-export-link' class='button compact-button {'disabled' if not exportable_count else ''}' data-export-selected='1' data-base-href='{html.escape("/pricing/export.xlsx" + ("?" + export_query if export_query else ""), quote=True)}' href='{html.escape(export_url, quote=True)}' {'aria-disabled="true" tabindex="-1"' if not exportable_count else ''}>导出Excel</a>
              {excel_import_form}
            </div>"""
            if user.get("role") in {"planner", "admin"}
            else ""
        )
        selection_toolbar = f"""
        <div class='pricing-selection-toolbar'>
          <div class='pricing-selection-controls'>
            <label><input id='pricing-select-all' type='checkbox'>勾选本页</label>
            <button class='compact-button' id='pricing-select-all-filtered' type='button' {' ' if filtered_selectable_count else 'disabled'}>选择全部筛选资料（{filtered_selectable_count}）</button>
            <button class='compact-button' id='pricing-clear-selection' type='button' hidden>清除选择</button>
            <span id='pricing-selected-count'>已选 0 款</span>
          </div>
          {excel_toolbar}
        </div>"""
        def select_options(options: list[dict], selected_value: str, placeholder: str) -> str:
            return (
                f"<option value='' {'selected' if not selected_value else ''} disabled>{html.escape(placeholder)}</option>"
                + "".join(
                    f"<option value='{html.escape(option['name'], quote=True)}' {'selected' if option['name'] == selected_value else ''}>{html.escape(option['name'])}</option>"
                    for option in options
                )
            )

        pricing_columns = [
            ("select", "选择", "pricing-select-cell"),
            ("image", "图片", ""),
            ("season", "年份季节", ""),
            ("style", "款号", ""),
            ("color", "款色", ""),
            ("product", "商品名称", ""),
            ("supplier", "供应商", ""),
            ("cost", "含税成本", ""),
            ("source-status", "来源状态", ""),
            ("category", "品类", ""),
            ("rule", "规则计算", ""),
            ("price", "上新价", ""),
            ("actual-multiplier", "实际倍率", ""),
            ("channel", "渠道划分", ""),
            ("workflow", "流程状态与操作", ""),
        ]
        pricing_colgroup = "<colgroup>" + "".join(
            f"<col data-column-key='{key}'>" for key, _, _ in pricing_columns
        ) + "</colgroup>"
        pricing_header_cells = []
        for key, label, classes in pricing_columns:
            class_attr = f" class='{html.escape(classes, quote=True)}'" if classes else ""
            label_markup = "<span class='visually-hidden'>选择</span>" if key == "select" else html.escape(label)
            if key in {"supplier", "category"}:
                field_name, selected, options = (
                    ("supplier", supplier, supplier_options) if key == "supplier"
                    else ("filter_category", filter_category, category_filter_options)
                )
                label_markup += (
                    f"<select class='pricing-column-filter{' is-filtered' if selected else ''}' name='{field_name}' form='pricing-column-filter-form' aria-label='筛选{label}'>"
                    f"<option value=''>全部{label}</option>"
                    + "".join(
                        f"<option value='{html.escape(value, quote=True)}' {'selected' if value == selected else ''}>{html.escape(value)}</option>"
                        for value in options
                    )
                    + "</select>"
                )
            pricing_header_cells.append(
                f"<th{class_attr} data-column-key='{key}'>{label_markup}"
                f"<span class='column-resize-handle' title='拖动调整列宽' role='separator' "
                f"aria-label='调整{html.escape(label, quote=True)}列宽' aria-orientation='vertical' tabindex='0'></span></th>"
            )
        pricing_header = "".join(pricing_header_cells)

        rows = []
        for item, record, workflow_status in page_products:
            cost = item.get("actual_cost")
            cost_changed = self.record_has_cost_change(item, record)
            can_price = user.get("role") == "planner" and self.has_valid_source_cost(item)
            source_status_label = {"pending": "A/B协作中", "published": "待运营接收", "received": "已接收"}.get(item.get("status"), item.get("status") or "未知")
            image_url = str(item.get("image_url") or "").strip()
            display_image_url = f"/source-products/{int(item['id'])}/image?v={int(item.get('image_version_no') or 1)}"
            image_label = str(item.get("style_color") or item.get("style_code") or "商品图片")
            image_title = " ".join(
                part for part in (str(item.get("style_code") or "").strip(), str(item.get("product_name") or "").strip()) if part
            ) or image_label
            fallback_image_attr = (
                f" data-fallback-src='{html.escape(image_url, quote=True)}'"
                if image_url.lower().startswith(("http://", "https://"))
                else ""
            )
            image = (
                f"<button class='product-image-zoom' type='button' "
                f"data-image-src='{html.escape(display_image_url, quote=True)}' "
                f"data-image-title='{html.escape(image_title, quote=True)}' "
                f"aria-label='查看 {html.escape(image_label, quote=True)} 大图' aria-haspopup='dialog' title='查看大图'>"
                f"<img class='pricing-source-image' src='{html.escape(display_image_url, quote=True)}' alt='{html.escape(image_label, quote=True)}' loading='lazy' referrerpolicy='no-referrer'"
                f"{fallback_image_attr}>"
                f"</button>"
                if image_url
                else "<div class='product-image-empty'>暂无图片</div>"
            )
            source_version = f"<small>来源 V{int(item.get('source_version_no') or 1)}</small>"
            category_cell = ""
            rule_cell = ""
            channel_cell = "<span class='muted'>初审时选择</span>"
            price_cell = "<span class='muted'>—</span>"
            multiplier_label = self.actual_multiplier_label(record.get("launch_price") if record else None, cost)
            multiplier_cell = (
                f"<output class='actual-multiplier' data-actual-multiplier "
                f"data-cost='{html.escape(str(cost if cost is not None else ''), quote=True)}' "
                f"aria-live='polite' title='上新价 ÷ 含税成本'>{multiplier_label}</output>"
            )
            status_cell = "<span class='status status-waiting'>待计算</span>"
            action_cell = "<span class='review-note'>先匹配品类并生成测算上新价</span>"
            selection_cell = "<span class='muted'>—</span>"
            if not record:
                category_value = str(item.get("category_suggestion") or item.get("category") or "")
                if user.get("role") == "planner" and not cost_changed:
                    selection_cell = (
                        f"<input class='pricing-batch-checkbox' type='checkbox' name='suggest_ids' value='{item['id']}' data-export-record-id='' form='pricing-batch-form' aria-label='选择 {html.escape(item.get('style_code') or item.get('product_name') or str(item['id']), quote=True)} 批量测算上新价' {' ' if can_price else 'disabled'}>"
                    )
                    category_cell = f"""
                      <form id='pricing-calc-{item['id']}' class='table-action-form pricing-calc-form' method='post' action='/pricing/suggest'>
                        <input type='hidden' name='product_id' value='{item['id']}'>
                        <strong>{html.escape(category_value or '品类待匹配')}</strong>
                      </form>
                      <small>根据商品名称自动判定，初审阶段可确认或修正。</small>
                    """
                    rule_cell = f"<button class='primary' type='submit' form='pricing-calc-{item['id']}' {' ' if can_price else 'disabled'}>生成测算上新价</button><small>连衣裙用固定倍率，其余品类按成本区间。</small>"
                else:
                    category_cell = f"<strong>{html.escape(category_value or '品类待匹配')}</strong><small>系统按商品名称自动判定</small>"
                    rule_cell = "<span class='review-note'>由商品部初审人员生成测算上新价</span>"
            else:
                record_status = str(record.get("status") or "")
                status_label = workflow_labels.get(record_status, record_status)
                if record_status == "published":
                    source_status_label = "已完成"
                status_class = workflow_classes.get(record_status, "waiting")
                record_error = f"<small class='error-text'>{html.escape(record['error_message'])}</small>" if record.get("error_message") else ""
                calculated_price = float(record.get("calculated_price") or record["launch_price"])
                calculated_price_value = html.escape(f"{calculated_price:g}", quote=True)
                price_value = html.escape(f"{float(record['launch_price']):g}", quote=True)
                rule_expression = f"{record['fixed_multiplier']:g} × {record['supplier_coefficient']:g}"
                rule_raw_price = f"= {record['raw_price']:.1f} 原始"
                category_cell = f"<strong>{html.escape(record['category'])}</strong>"
                rule_cell = f"<span class='rule-summary'><span class='rule-expression'>{html.escape(rule_expression)}</span><span class='rule-raw-price'>{html.escape(rule_raw_price)}</span></span>{record_error}"
                channel_label = record.get("channel") or ("待初审选择" if record_status in {"suggested", "conflict"} else "历史记录未划分")
                channel_cell = f"<strong>{html.escape(channel_label)}</strong>"
                price_cell = f"<span class='price final-price'>{price_value}</span><small class='calculated-price'>测算价{calculated_price_value}</small><small>{html.escape(record['publication_id'])}</small>"
                status_cell = f"<span class='status status-{status_class}'>{html.escape(status_label)}</span>"
                controls = ""
                if user.get("role") == "planner" and record_status == "review_pending":
                    selection_cell = f"<input class='pricing-batch-checkbox' type='checkbox' name='withdraw_review_ids' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 进行批量撤回或导出'>"
                elif user.get("role") == "planner" and not cost_changed:
                    if record_status in {"suggested", "conflict"}:
                        selection_cell = f"<input class='pricing-batch-checkbox' type='checkbox' name='submit_review_ids' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 进行批量初审'>"
                    elif record_status == "confirmed":
                        selection_cell = f"<input class='pricing-batch-checkbox' type='checkbox' name='publish_ids' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 批量回传藏宝阁'>"
                    elif record_status == "published":
                        selection_cell = f"<input class='pricing-batch-checkbox' type='checkbox' name='export_ids' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 导出定价资料'>"
                elif user.get("role") == "admin" and not cost_changed:
                    selection_name = "approve_ids" if record_status == "review_pending" else "export_ids"
                    selection_cell = f"<input class='pricing-batch-checkbox' type='checkbox' name='{selection_name}' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 导出定价资料'>"
                if cost_changed and user.get("role") == "planner":
                    snapshot_cost = float(record.get("cost") or 0)
                    controls = f"""
                    <div class='cost-change-controls'>
                      <strong>含税成本有变动</strong>
                      <small>测算时 {snapshot_cost:g}，当前 {float(cost):g}。请先决定如何重新进入初审。</small>
                      <form class='table-action-form' method='post' action='/pricing/{record['id']}/cost-change'>
                        <button class='primary' type='submit' name='decision' value='recalculate'>按新成本重新测算</button>
                        <button type='submit' name='decision' value='keep_price'>保留原上新价</button>
                      </form>
                    </div>"""
                elif cost_changed:
                    controls = "<span class='review-note cost-change-review-note'>含税成本有变动，等待商品部初审人员处理后重新提交复核。</span>"
                elif record_status in {"suggested", "conflict"} and user.get("role") == "planner":
                    category_cell = f"""
                    <div class='category-review-control'>
                      <strong class='category-current' data-category-current='{record['id']}'>{html.escape(record['category'] or '品类待匹配')}</strong>
                      <button type='button' class='compact-button category-edit-button' data-category-target='initial-category-{record['id']}' aria-controls='initial-category-{record['id']}' aria-expanded='false'>修改</button>
                      <select id='initial-category-{record['id']}' class='initial-review-category' name='category' form='initial-review-form-{record['id']}' required hidden>{select_options(category_options, record['category'], '请选择品类')}</select>
                    </div>
                    <small>系统按商品名称自动判定；需要调整时点击“修改”，选项来自规则中的品类。</small>"""
                    rule_cell += f"<button class='compact-button recalculate-button' type='submit' form='initial-review-form-{record['id']}' formaction='/pricing/{record['id']}/recalculate' formnovalidate>按所选品类重新测算</button>"
                    channel_cell = f"<label class='cell-field'>渠道<select id='initial-channel-{record['id']}' class='initial-review-channel' name='channel' form='initial-review-form-{record['id']}' required>{select_options(channel_options, record.get('channel') or '', '请选择渠道')}</select></label>"
                    controls = f"""
                    <form id='initial-review-form-{record['id']}' class='table-action-form price-review-form initial-review-form' method='post' action='/pricing/{record['id']}/submit-review'>
                      {workbench_return_context}
                      <label>初审上新价<input id='initial-price-{record['id']}' class='initial-review-price' name='launch_price' type='number' min='1' step='1' inputmode='numeric' value='{price_value}' data-calculated-value='{calculated_price_value}' required></label>
                      <button class='primary' type='submit'>确认并提交复核</button>
                    </form>
                    <small>默认使用测算上新价；如需调整，可直接修改初审上新价。</small>"""
                elif record_status == "review_pending" and user.get("role") == "admin":
                    selection_cell = f"<input class='pricing-batch-checkbox review-batch-checkbox' type='checkbox' name='approve_ids' value='{record['id']}' data-export-record-id='{record['id']}' form='pricing-batch-form' aria-label='选择 {html.escape(record['style_code'] or record['product_name'], quote=True)} 进行批量复核'>"
                    controls = f"""
                    <div class='review-controls'><span class='review-note'>商品部初审已提交，请进行复核</span>
                      <form class='table-action-form price-review-form review-approval-form' method='post' action='/pricing/{record['id']}/review-save'>
                        {workbench_return_context}
                        <label>复核上新价<input name='launch_price' type='number' min='1' step='1' inputmode='numeric' value='{price_value}' data-saved-value='{price_value}' required></label>
                        <button type='submit'>修改保存</button>
                        <label>复核渠道<select name='channel' data-saved-value='{html.escape(record.get('channel') or '', quote=True)}' required>{select_options(channel_options, record.get('channel') or '', '请选择渠道')}</select></label>
                        <button class='primary review-approve-button' type='submit' formaction='/pricing/{record['id']}/approve'>复核通过</button>
                      </form>
                    </div>"""
                elif record_status == "review_pending" and user.get("role") == "planner":
                    controls = f"<form class='table-action-form' method='post' action='/pricing/{record['id']}/withdraw-review' onsubmit=\"return confirm('确认撤回该款式的复核申请吗？撤回后可修改并再次提交。');\"><button type='submit'>撤回</button></form>"
                elif record_status == "confirmed" and user.get("role") == "planner":
                    controls = f"<div class='prepublish-controls'><form class='table-action-form' method='post' action='/pricing/{record['id']}/reopen'><button type='submit'>修改</button></form><form class='table-action-form' method='post' action='/pricing/{record['id']}/publish'><button class='primary' type='submit' title='自动提交同款号全部已复核款色'>整款回传藏宝阁</button></form></div>"
                elif record_status == "confirmed" and user.get("role") == "admin":
                    controls = "<span class='review-note'>复核已通过，待商品部回传</span>"
                elif record_status == "published" and user.get("role") == "planner":
                    controls = "<span class='review-note'>已完成回传；如需修改价格、渠道或品类，请先在藏宝阁发起二次企划。</span>"
                elif record_status == "published":
                    controls = "<span class='review-note'>已完成回传</span>"
                else:
                    controls = "<span class='review-note'>等待下一处理环节</span>"
                action_cell = controls
            workflow_cell = f"<div class='workflow-status'>{status_cell}</div><div class='workflow-actions'>{action_cell}</div>"
            cost_change_label = (
                f"<small class='cost-change-label'>有变动 · 测算时 {float(record.get('cost') or 0):g}</small>"
                if cost_changed and record
                else ""
            )
            rows.append(f"""
              <tr id='pricing-row-{int(item['id'])}'>
                <td class='pricing-select-cell'>{selection_cell}</td>
                <td class='pricing-image-cell image-cell'>{image}</td>
                <td><strong>{html.escape(item.get('season_year') or '未提供')}</strong>{source_version}</td>
                <td><strong>{html.escape(item.get('style_code') or '未提供')}</strong></td>
                <td>{html.escape(item.get('style_color') or item.get('color_name') or '未提供')}</td>
                <td>{html.escape(item.get('product_name') or '未提供')}</td>
                <td>{html.escape(item.get('supplier') or '未提供')}</td>
                <td><strong class='cost-value'>{html.escape(f"{float(cost):g}" if cost is not None else '未提供')}</strong>{cost_change_label}</td>
                <td><span class='status status-source'>{html.escape(source_status_label)}</span></td>
                <td class='pricing-category-cell'>{category_cell}</td>
                <td class='pricing-rule-cell'>{rule_cell}</td>
                <td class='price-cell'>{price_cell}</td>
                <td class='actual-multiplier-cell'>{multiplier_cell}</td>
                <td class='pricing-channel-cell'>{channel_cell}</td>
                <td class='pricing-workflow-cell'>{workflow_cell}</td>
              </tr>""")

        def page_url(target_page: int) -> str:
            params = {}
            if season:
                params["season_year"] = season
            if status:
                params["status"] = status
            if search:
                params["search"] = search
            if supplier:
                params["supplier"] = supplier
            if filter_category:
                params["filter_category"] = filter_category
            if target_page > 1:
                params["page"] = target_page
            return "/workbench" + ("?" + urlencode(params) if params else "")

        previous_page = (
            f"<a class='button pagination-link' href='{html.escape(page_url(current_page - 1), quote=True)}'>上一页</a>"
            if current_page > 1
            else "<span class='button pagination-link disabled' aria-disabled='true'>上一页</span>"
        )
        next_page = (
            f"<a class='button pagination-link' href='{html.escape(page_url(current_page + 1), quote=True)}'>下一页</a>"
            if current_page < total_pages
            else "<span class='button pagination-link disabled' aria-disabled='true'>下一页</span>"
        )
        visible_page_numbers = {1, total_pages, current_page}
        visible_page_numbers.update(
            page_number
            for page_number in range(current_page - 2, current_page + 3)
            if 1 <= page_number <= total_pages
        )
        pagination_numbers_parts = []
        previous_page_number = 0
        for page_number in sorted(visible_page_numbers):
            if previous_page_number and page_number - previous_page_number > 1:
                pagination_numbers_parts.append("<span class='pagination-ellipsis' aria-hidden='true'>...</span>")
            if page_number == current_page:
                pagination_numbers_parts.append(
                    f"<span class='button pagination-link pagination-current' aria-current='page'>{page_number}</span>"
                )
            else:
                pagination_numbers_parts.append(
                    f"<a class='button pagination-link pagination-number' href='{html.escape(page_url(page_number), quote=True)}'>{page_number}</a>"
                )
            previous_page_number = page_number
        pagination_numbers = "".join(pagination_numbers_parts)
        pagination_top = f"""
        <nav class='pricing-pagination pricing-pagination-top' aria-label='列表顶部分页'>
          {previous_page}
          {pagination_numbers}
          <span>第 {current_page} / {total_pages} 页</span>
          {next_page}
        </nav>"""
        pagination_bottom = f"""
        <nav class='pricing-pagination pricing-pagination-bottom' aria-label='列表底部分页'>
          {previous_page}
          {pagination_numbers}
          <span>每页 50 款 · 第 {current_page} / {total_pages} 页 · 共 {total_products} 款</span>
          {next_page}
        </nav>"""
        clear_search_params = {
            key: value
            for key, value in (("season_year", season), ("status", status), ("supplier", supplier), ("filter_category", filter_category))
            if value
        }
        clear_search_href = "/workbench" + (
            "?" + urlencode(clear_search_params) if clear_search_params else ""
        )
        clear_search_link = (
            f"<a class='button compact-button' href='{html.escape(clear_search_href, quote=True)}'>清除搜索</a>"
            if search
            else ""
        )
        search_form = f"""
          <form class='workbench-search' method='get' action='/workbench'>
            <label><span>搜索款号 / 款色</span><input type='search' name='search' value='{html.escape(search, quote=True)}' placeholder='可输入多个，逗号、空格或换行分隔' autocomplete='off'></label>
            <input type='hidden' name='season_year' value='{html.escape(season, quote=True)}'>
            <input type='hidden' name='status' value='{html.escape(status, quote=True)}'>
            {column_filter_context}
            <button class='primary' type='submit'>搜索</button>
            {clear_search_link}
          </form>
        """
        filter_search_hidden = f"<input type='hidden' name='search' value='{html.escape(search, quote=True)}'>" + column_filter_context
        column_filter_form = (
            "<form id='pricing-column-filter-form' method='get' action='/workbench' hidden>"
            + "".join(
                f"<input type='hidden' name='{key}' value='{html.escape(value, quote=True)}'>"
                for key, value in (("season_year", season), ("status", status), ("search", search)) if value
            )
            + "</form>"
        )
        content = f"""
        <section class='page-heading'><div><div class='eyebrow'>NEW ARRIVAL PRICING</div><h1>上新审核工作台</h1><p>所有款色集中在一张定价资料与审核卡片中，按条目完成规则匹配、初审、复核和回传。</p></div>{catalog_sync_action}</section>
        {self.alert(error, 'error') if error else ''}
        {self.alert(toolbar_message, 'success') if toolbar_message else ''}
        {column_filter_form}
        <section class='workbench-toolbar'>
          <div class='workbench-search-wrap'>{search_form}</div>
          <form class='workbench-filter' method='get' action='/workbench'>{filter_search_hidden}<label>年份季节<select name='season_year'><option value=''>全部季节</option>{''.join(f"<option value='{html.escape(value, quote=True)}' {'selected' if value == season else ''}>{html.escape(value)}</option>" for value in seasons)}</select></label><label>定价状态<select name='status'><option value=''>全部状态</option><option value='waiting' {'selected' if status == 'waiting' else ''}>待计算</option><option value='suggested' {'selected' if status == 'suggested' else ''}>待初审</option><option value='review_pending' {'selected' if status == 'review_pending' else ''}>待复核</option><option value='confirmed' {'selected' if status == 'confirmed' else ''}>复核通过，待回传</option><option value='published' {'selected' if status == 'published' else ''}>已回传</option><option value='conflict' {'selected' if status == 'conflict' else ''}>版本冲突</option></select></label><button class='primary' type='submit'>筛选</button></form>
        </section>
        <section class='panel pricing-board'><div class='panel-head'><div><div class='eyebrow'>PRICING BOARD</div><h2>初审与复核</h2><p class='hint'>来源资料、测算结果和流程操作在同一行展示，每页最多 50 款。</p></div><div class='pricing-board-tools'>{batch_toolbar}</div></div>{pagination_top}{selection_toolbar}<div class='table-wrap pricing-table-wrap'><table class='pricing-table' data-resizable-columns='pricing-v1'>{pricing_colgroup}<thead><tr>{pricing_header}</tr></thead><tbody>{''.join(rows) if rows else f'<tr><td colspan="{len(pricing_columns)}" class="empty">暂无符合条件的款色。请同步藏宝阁或调整筛选条件。</td></tr>'}</tbody></table></div>{pagination_bottom}</section>
        <dialog id='product-image-dialog' class='product-image-dialog' aria-labelledby='product-image-dialog-title'>
          <div class='product-image-dialog-frame'>
            <div class='product-image-dialog-head'><div><span>STYLE IMAGE</span><strong id='product-image-dialog-title'>款式图片</strong></div><button class='product-image-dialog-close' type='button' aria-label='关闭大图' title='关闭'>&times;</button></div>
            <div class='product-image-dialog-canvas'><img id='product-image-dialog-image' src='' alt=''></div>
          </div>
        </dialog>
        <script>
        (() => {{
          const storageKey = 'planning-workbench-scroll';
          const tableWrap = document.querySelector('.pricing-table-wrap');
          const pricingTable = document.querySelector('.pricing-table[data-resizable-columns]');
          const resizeStorageKey = 'planning-workbench-column-widths-v1';
          const resizeHeaders = pricingTable ? Array.from(pricingTable.querySelectorAll('thead th[data-column-key]')) : [];
          const resizeColumns = pricingTable ? Array.from(pricingTable.querySelectorAll('col[data-column-key]')) : [];
          const defaultColumnWidths = {{
            select: 44, image: 78, season: 105, style: 88, color: 92, product: 130,
            supplier: 110, cost: 88, 'source-status': 112, category: 170, rule: 180,
            price: 112, 'actual-multiplier': 100, channel: 135, workflow: 270
          }};
          const minimumColumnWidths = {{
            select: 44, image: 68, season: 84, style: 72, color: 72, product: 100,
            supplier: 90, cost: 72, 'source-status': 92, category: 130, rule: 150,
            price: 96, 'actual-multiplier': 88, channel: 110, workflow: 220
          }};
          const maximumColumnWidth = 640;
          const readColumnWidths = () => {{
            const widths = {{...defaultColumnWidths}};
            try {{
              const saved = JSON.parse(localStorage.getItem(resizeStorageKey) || 'null');
              if (saved && typeof saved === 'object') {{
                for (const key of Object.keys(widths)) {{
                  const value = Number(saved[key]);
                  if (Number.isFinite(value)) widths[key] = value;
                }}
              }}
            }} catch (error) {{}}
            return widths;
          }};
          const clampColumnWidth = (key, value) => Math.min(
            maximumColumnWidth,
            Math.max(minimumColumnWidths[key] || 72, Math.round(Number(value) || defaultColumnWidths[key] || 72))
          );
          const applyColumnWidth = (header, width) => {{
            const key = header.dataset.columnKey;
            const safeWidth = clampColumnWidth(key, width);
            const column = resizeColumns.find((item) => item.dataset.columnKey === key);
            if (column) column.style.width = `${{safeWidth}}px`;
            header.style.width = `${{safeWidth}}px`;
            if (key === 'select') pricingTable.style.setProperty('--select-column-width', `${{safeWidth}}px`);
            if (key === 'image') pricingTable.style.setProperty('--image-column-width', `${{safeWidth}}px`);
            return safeWidth;
          }};
          const saveColumnWidths = () => {{
            const widths = {{}};
            resizeHeaders.forEach((header) => {{
              widths[header.dataset.columnKey] = Math.round(header.getBoundingClientRect().width);
            }});
            try {{ localStorage.setItem(resizeStorageKey, JSON.stringify(widths)); }} catch (error) {{}}
          }};
          if (pricingTable) {{
            const widths = readColumnWidths();
            resizeHeaders.forEach((header) => applyColumnWidth(header, widths[header.dataset.columnKey]));
            let resizeState = null;
            const stopResize = () => {{
              if (!resizeState) return;
              resizeState = null;
              document.body.classList.remove('column-resizing');
              saveColumnWidths();
            }};
            resizeHeaders.forEach((header) => {{
              const handle = header.querySelector('.column-resize-handle');
              if (!handle) return;
              handle.addEventListener('pointerdown', (event) => {{
                if (event.button !== 0) return;
                event.preventDefault();
                resizeState = {{
                  header,
                  startX: event.clientX,
                  startWidth: header.getBoundingClientRect().width
                }};
                document.body.classList.add('column-resizing');
                handle.setPointerCapture?.(event.pointerId);
              }});
              handle.addEventListener('pointerup', stopResize);
              handle.addEventListener('pointercancel', stopResize);
              handle.addEventListener('keydown', (event) => {{
                if (!['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
                event.preventDefault();
                const direction = event.key === 'ArrowRight' ? 1 : -1;
                applyColumnWidth(header, header.getBoundingClientRect().width + direction * 10);
                saveColumnWidths();
              }});
            }});
            document.addEventListener('pointermove', (event) => {{
              if (!resizeState) return;
              applyColumnWidth(
                resizeState.header,
                resizeState.startWidth + event.clientX - resizeState.startX
              );
            }});
            document.addEventListener('pointerup', stopResize);
            document.addEventListener('pointercancel', stopResize);
          }}
          const batchForm = document.querySelector('#pricing-batch-form');
          document.querySelectorAll('.pricing-column-filter').forEach((select) => {{
            select.addEventListener('change', () => select.form?.requestSubmit());
          }});
          const imageDialog = document.querySelector('#product-image-dialog');
          const imageDialogImage = document.querySelector('#product-image-dialog-image');
          const imageDialogTitle = document.querySelector('#product-image-dialog-title');
          const imageDialogClose = document.querySelector('.product-image-dialog-close');
          document.querySelectorAll('.product-image-zoom').forEach((button) => {{
            button.addEventListener('click', () => {{
              if (!imageDialog || !imageDialogImage || !imageDialogTitle) return;
              imageDialogImage.src = button.dataset.imageSrc || '';
              imageDialogImage.alt = button.dataset.imageTitle || '款式大图';
              imageDialogTitle.textContent = button.dataset.imageTitle || '款式图片';
              if (!imageDialog.open) imageDialog.showModal();
            }});
          }});
          document.querySelectorAll('.pricing-source-image').forEach((image) => {{
            image.addEventListener('error', () => {{
              const fallbackSrc = image.dataset.fallbackSrc || '';
              if (!fallbackSrc || image.dataset.fallbackTried === '1') return;
              image.dataset.fallbackTried = '1';
              image.src = fallbackSrc;
              const zoomButton = image.closest('.product-image-zoom');
              if (zoomButton) zoomButton.dataset.imageSrc = fallbackSrc;
            }});
          }});
          imageDialogClose?.addEventListener('click', () => imageDialog?.close());
          imageDialog?.addEventListener('click', (event) => {{
            if (event.target === imageDialog) imageDialog.close();
          }});
          document.addEventListener('keydown', (event) => {{
            if (event.key === 'Escape' && imageDialog?.open) imageDialog.close();
          }});
          const selectAll = document.querySelector('#pricing-select-all');
          const selectAllFiltered = document.querySelector('#pricing-select-all-filtered');
          const clearSelection = document.querySelector('#pricing-clear-selection');
          const selectionScope = document.querySelector('#pricing-selection-scope');
          const selectedCount = document.querySelector('#pricing-selected-count');
          const batchChecks = Array.from(document.querySelectorAll('.pricing-batch-checkbox'));
          const batchButtons = Array.from(document.querySelectorAll("#pricing-batch-form button[name='batch_action']"));
          const exportLink = document.querySelector('#pricing-export-link');
          const filteredActionCounts = {json.dumps(filtered_action_counts, ensure_ascii=False)};
          const filteredSelectableCount = {filtered_selectable_count};
          const exportableCount = {exportable_count};
          const batchFieldByAction = {{'suggest': 'suggest_ids', 'submit-review': 'submit_review_ids', 'withdraw-review': 'withdraw_review_ids', 'approve': 'approve_ids', 'publish': 'publish_ids'}};
          const updateBatchControls = () => {{
            const enabled = batchChecks.filter((checkbox) => !checkbox.disabled);
            const selected = enabled.filter((checkbox) => checkbox.checked);
            const allFilteredSelected = selectionScope?.value === 'filtered';
            if (selectedCount) selectedCount.textContent = allFilteredSelected
              ? `已选择全部筛选资料 ${{filteredSelectableCount}} 款`
              : `已选 ${{selected.length}} 款`;
            if (selectAll) {{
              selectAll.disabled = enabled.length === 0;
              selectAll.checked = !allFilteredSelected && enabled.length > 0 && selected.length === enabled.length;
              selectAll.indeterminate = !allFilteredSelected && selected.length > 0 && selected.length < enabled.length;
            }}
            if (selectAllFiltered) selectAllFiltered.hidden = allFilteredSelected;
            if (clearSelection) clearSelection.hidden = !allFilteredSelected && selected.length === 0;
            batchButtons.forEach((button) => {{
              const fieldName = batchFieldByAction[button.value];
              const actionCount = allFilteredSelected
                ? Number(filteredActionCounts[button.value] || 0)
                : selected.filter((checkbox) => checkbox.name === fieldName).length;
              button.disabled = actionCount === 0;
              button.textContent = actionCount > 0 ? `${{button.dataset.label}}（${{actionCount}}）` : button.dataset.label;
            }});
            const selectedExportIds = selected
              .map((checkbox) => checkbox.dataset.exportRecordId || '')
              .filter((recordId) => recordId);
            if (exportLink) {{
              const baseHref = exportLink.dataset.baseHref || '/pricing/export.xlsx';
              const separator = baseHref.includes('?') ? '&' : '?';
              const canExport = allFilteredSelected ? exportableCount > 0 : selectedExportIds.length > 0;
              if (canExport) {{
                const suffix = allFilteredSelected
                  ? `${{separator}}selection_scope=filtered`
                  : `${{separator}}selection_scope=selected&selected=${{encodeURIComponent(selectedExportIds.join(','))}}`;
                exportLink.href = `${{baseHref}}${{suffix}}`;
                exportLink.classList.remove('disabled');
                exportLink.removeAttribute('aria-disabled');
                exportLink.removeAttribute('tabindex');
                exportLink.textContent = '导出Excel';
              }} else {{
                exportLink.href = baseHref;
                exportLink.classList.add('disabled');
                exportLink.setAttribute('aria-disabled', 'true');
                exportLink.setAttribute('tabindex', '-1');
                exportLink.textContent = '导出Excel';
              }}
            }}
          }};
          if (selectAll) selectAll.addEventListener('change', () => {{
            if (selectionScope) selectionScope.value = 'selected';
            batchChecks.forEach((checkbox) => {{ if (!checkbox.disabled) checkbox.checked = selectAll.checked; }});
            updateBatchControls();
          }});
          selectAllFiltered?.addEventListener('click', () => {{
            if (selectionScope) selectionScope.value = 'filtered';
            batchChecks.forEach((checkbox) => {{
              checkbox.checked = !checkbox.disabled;
            }});
            updateBatchControls();
          }});
          clearSelection?.addEventListener('click', () => {{
            if (selectionScope) selectionScope.value = 'selected';
            batchChecks.forEach((checkbox) => {{ checkbox.checked = false; }});
            updateBatchControls();
          }});
          batchChecks.forEach((checkbox) => checkbox.addEventListener('change', () => {{
            if (selectionScope) selectionScope.value = 'selected';
            updateBatchControls();
          }}));
          document.querySelectorAll('.category-edit-button').forEach((button) => {{
            button.addEventListener('click', () => {{
              const select = document.getElementById(button.dataset.categoryTarget);
              if (!select) return;
              select.hidden = !select.hidden;
              button.setAttribute('aria-expanded', String(!select.hidden));
              if (!select.hidden) select.focus();
            }});
          }});
          document.querySelectorAll('.initial-review-category').forEach((select) => {{
            select.addEventListener('change', () => {{
              const current = document.querySelector(`[data-category-current="${{select.id.replace('initial-category-', '')}}"]`);
              if (current && select.selectedOptions[0]) current.textContent = select.selectedOptions[0].textContent;
            }});
          }});
          if (batchForm) batchForm.addEventListener('submit', (event) => {{
            batchForm.querySelectorAll('.batch-row-value').forEach((input) => input.remove());
            const action = event.submitter?.value;
            if (action === 'withdraw-review' && selectionScope?.value !== 'filtered') {{
              const count = batchChecks.filter((checkbox) => checkbox.name === 'withdraw_review_ids' && checkbox.checked && !checkbox.disabled).length;
              if (!count || !window.confirm(`确认撤回已选的 ${{count}} 个待复核款色吗？撤回后可修改并再次提交。`)) {{
                event.preventDefault();
                return;
              }}
            }}
            if (selectionScope?.value === 'filtered') {{
              const actionCount = Number(filteredActionCounts[action] || 0);
              const actionLabel = event.submitter?.dataset.label || '批量操作';
              if (!actionCount) {{
                event.preventDefault();
                return;
              }}
              if (!window.confirm(`将对当前筛选范围中可执行“${{actionLabel}}”的全部 ${{actionCount}} 款资料执行操作，确认继续吗？`)) {{
                event.preventDefault();
              }}
              if (event.defaultPrevented) return;
            }}
            // Cross-page operations use values already saved in the database
            // (including Excel imports). Unsaved fields on the visible page are
            // submitted only for explicit page/row selections.
            if (selectionScope?.value === 'filtered') return;
            if (!['submit-review', 'approve'].includes(action)) return;
            const checkboxName = action === 'submit-review' ? 'submit_review_ids' : 'approve_ids';
            const inputSelector = action === 'submit-review' ? '#initial-price-' : '#pricing-row-';
            const selectedForPricing = batchChecks.filter((checkbox) => checkbox.name === checkboxName && checkbox.checked);
            for (const checkbox of selectedForPricing) {{
              const priceInput = action === 'submit-review'
                ? document.querySelector(`${{inputSelector}}${{checkbox.value}}`)
                : checkbox.closest('tr')?.querySelector(".review-approval-form input[name='launch_price']");
              if (!priceInput || !priceInput.reportValidity()) {{
                event.preventDefault();
                return;
              }}
              const hidden = document.createElement('input');
              hidden.type = 'hidden';
              hidden.className = 'batch-row-value';
              hidden.name = `${{action === 'submit-review' ? 'launch_price' : 'review_price'}}_${{checkbox.value}}`;
              hidden.value = priceInput.value;
              batchForm.appendChild(hidden);
              const row = checkbox.closest('tr');
              if (action === 'submit-review') {{
                for (const [field, selector] of [['category', '.initial-review-category'], ['channel', '.initial-review-channel']]) {{
                  const select = row?.querySelector(selector);
                  if (!select || !select.reportValidity()) {{
                    event.preventDefault();
                    return;
                  }}
                  const optionHidden = document.createElement('input');
                  optionHidden.type = 'hidden';
                  optionHidden.className = 'batch-row-value';
                  optionHidden.name = `${{field}}_${{checkbox.value}}`;
                  optionHidden.value = select.value;
                  batchForm.appendChild(optionHidden);
                }}
              }} else {{
                const channelSelect = row?.querySelector(".review-approval-form select[name='channel']");
                if (!channelSelect || !channelSelect.reportValidity()) {{
                  event.preventDefault();
                  return;
                }}
                const channelHidden = document.createElement('input');
                channelHidden.type = 'hidden';
                channelHidden.className = 'batch-row-value';
                channelHidden.name = `review_channel_${{checkbox.value}}`;
                channelHidden.value = channelSelect.value;
                batchForm.appendChild(channelHidden);
              }}
            }}
          }});
          document.querySelectorAll('.price-review-form input[name="launch_price"]').forEach((input) => {{
            const multiplier = input.closest('tr')?.querySelector('[data-actual-multiplier]');
            if (!multiplier) return;
            const updateMultiplier = () => {{
              const price = Number(input.value);
              const cost = Number(multiplier.dataset.cost);
              const tenths = price * 10 / cost;
              multiplier.textContent = input.validity.valid && price > 0 && cost > 0 && Number.isFinite(tenths)
                ? (Math.round(tenths + Number.EPSILON * Math.abs(tenths)) / 10).toFixed(1)
                : '—';
            }};
            input.addEventListener('input', updateMultiplier);
            input.addEventListener('change', updateMultiplier);
            updateMultiplier();
          }});
          document.querySelectorAll('.review-approval-form').forEach((form) => {{
            const input = form.querySelector("input[name='launch_price']");
            const channel = form.querySelector("select[name='channel']");
            const approveButton = form.querySelector('.review-approve-button');
            const batchCheckbox = form.closest('tr')?.querySelector('.review-batch-checkbox');
            if (!input || !channel || !approveButton) return;
            const syncApprovalState = () => {{
              const savedValue = Number(input.dataset.savedValue);
              const currentValue = Number(input.value);
              const priceChanged = !input.validity.valid || !input.value.trim() || currentValue !== savedValue;
              const channelChanged = !channel.validity.valid || !channel.value || channel.value !== channel.dataset.savedValue;
              const reviewChanged = priceChanged || channelChanged;
              approveButton.disabled = reviewChanged;
              if (batchCheckbox) {{
                batchCheckbox.disabled = reviewChanged;
                if (reviewChanged) batchCheckbox.checked = false;
              }}
              updateBatchControls();
            }};
            input.addEventListener('input', syncApprovalState);
            input.addEventListener('change', syncApprovalState);
            channel.addEventListener('change', syncApprovalState);
            syncApprovalState();
          }});
          updateBatchControls();
          document.querySelectorAll('.pricing-table form, #pricing-batch-form, #pricing-column-filter-form').forEach((form) => {{
            form.addEventListener('submit', () => {{
              sessionStorage.setItem(storageKey, JSON.stringify({{
                pageX: window.scrollX,
                pageY: window.scrollY,
                tableX: tableWrap ? tableWrap.scrollLeft : 0,
                savedAt: Date.now()
              }}));
            }});
          }});
          try {{
            const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
            sessionStorage.removeItem(storageKey);
            if (saved && Date.now() - Number(saved.savedAt || 0) < 30000) {{
              history.replaceState(null, '', window.location.pathname + window.location.search);
              const restoreScroll = () => {{
                if (tableWrap) tableWrap.scrollLeft = Number(saved.tableX || 0);
                window.scrollTo(Number(saved.pageX || 0), Number(saved.pageY || 0));
              }};
              requestAnimationFrame(() => {{
                requestAnimationFrame(restoreScroll);
              }});
              setTimeout(restoreScroll, 150);
            }}
          }} catch (error) {{
            sessionStorage.removeItem(storageKey);
          }}
        }})();
        </script>
        """
        return self.shell("上新审核工作台", content, user, "workbench")

    def render_rules(self, user: dict, query: dict | None = None) -> str:
        query = query or {}
        # Keep this table and every category selector on the same active
        # option set, with the rules page as the source of truth.
        categories = db.list_category_options(self.db_path, enabled_only=True)
        channels = db.list_channel_options(self.db_path)
        dress_rules = db.list_category_rules(self.db_path)
        cost_rules = db.list_category_cost_rules(self.db_path)
        suppliers = db.list_supplier_coefficients(self.db_path)
        can_manage = user.get("role") == "admin"

        def selected(items: list[dict], query_key: str) -> dict | None:
            try:
                selected_id = int(query.get(query_key) or 0)
            except (TypeError, ValueError):
                return None
            return next((item for item in items if int(item["id"]) == selected_id), None)

        def field(item: dict | None, key: str) -> str:
            value = item.get(key) if item else ""
            if value is None:
                return ""
            if isinstance(value, float):
                value = f"{value:g}"
            return html.escape(str(value), quote=True)

        category_edit = selected(categories, "edit_category_option") if can_manage else None
        channel_edit = selected(channels, "edit_channel_option") if can_manage else None
        dress_edit = selected(dress_rules, "edit_dress") if can_manage else None
        cost_edit = selected(cost_rules, "edit_cost") if can_manage else None
        supplier_edit = selected(suppliers, "edit_supplier") if can_manage else None

        category_option_rows = "".join(
            f"<tr><td><strong>{html.escape(item['name'])}</strong><small>{'连衣裙固定倍率' if item['pricing_group'] == 'dress' else '非连衣裙品类倍率'}</small></td><td>{html.escape(item['keywords'] or '未配置，作为人工选项')}</td><td>{int(item['sort_order'])}</td><td>{html.escape(item['note'])}</td>"
            + (
                f"<td><div class='rule-actions'><a class='button compact-button' href='/rules?edit_category_option={item['id']}#category-options'>编辑</a><form method='post' action='/rules/category-option/{item['id']}/delete' onsubmit=\"return confirm('确定删除这个品类选项吗？');\"><button class='danger-button' type='submit'>删除</button></form></div></td>"
                if can_manage
                else ""
            )
            + "</tr>"
            for item in categories
        )
        channel_option_rows = "".join(
            f"<tr><td><strong>{html.escape(item['name'])}</strong></td><td>{int(item['sort_order'])}</td><td>{html.escape(item['note'])}</td>"
            + (
                f"<td><div class='rule-actions'><a class='button compact-button' href='/rules?edit_channel_option={item['id']}#channel-options'>编辑</a><form method='post' action='/rules/channel-option/{item['id']}/delete' onsubmit=\"return confirm('确定删除这个渠道选项吗？');\"><button class='danger-button' type='submit'>删除</button></form></div></td>"
                if can_manage
                else ""
            )
            + "</tr>"
            for item in channels
        )
        dress_rows = "".join(
            f"<tr><td>{html.escape(item['season_year'] or '默认')}</td><td>{item['multiplier']:g}</td><td>{html.escape(item['note'])}</td>"
            + (
                f"<td><div class='rule-actions'><a class='button compact-button' href='/rules?edit_dress={item['id']}#dress-rules'>编辑</a><form method='post' action='/rules/category/{item['id']}/delete' onsubmit=\"return confirm('确定删除这条连衣裙倍率规则吗？');\"><button class='danger-button' type='submit'>删除</button></form></div></td>"
                if can_manage
                else ""
            )
            + "</tr>"
            for item in dress_rules
        )
        cost_rows = ''.join(
            f"<tr><td>{html.escape(item['season_year'] or '默认')}</td><td>{html.escape(self.cost_range_label(item.get('lower_cost'), item.get('upper_cost')))}</td><td>{item['multiplier']:g}</td><td>{html.escape(item['note'])}</td>"
            + (
                f"<td><div class='rule-actions'><a class='button compact-button' href='/rules?edit_cost={item['id']}#cost-rules'>编辑</a><form method='post' action='/rules/category-cost/{item['id']}/delete' onsubmit=\"return confirm('确定删除这条成本区间规则吗？');\"><button class='danger-button' type='submit'>删除</button></form></div></td>"
                if can_manage
                else ""
            )
            + "</tr>"
            for item in cost_rules
        )
        supplier_rows = "".join(
            f"<tr><td>{html.escape(item['season_year'] or '默认')}</td><td>{html.escape(item['supplier'])}</td><td>{item['coefficient']:g}</td><td>{html.escape(item['note'])}</td>"
            + (
                f"<td><div class='rule-actions'><a class='button compact-button' href='/rules?edit_supplier={item['id']}#supplier-rules'>编辑</a><form method='post' action='/rules/supplier/{item['id']}/delete' onsubmit=\"return confirm('确定删除这条供应商系数规则吗？');\"><button class='danger-button' type='submit'>删除</button></form></div></td>"
                if can_manage
                else ""
            )
            + "</tr>"
            for item in suppliers
        )

        category_option_form = ""
        channel_option_form = ""
        dress_form = ""
        cost_form = ""
        supplier_form = ""
        if can_manage:
            category_option_form = f"""
            <form class='rule-form option-rule-form' method='post' action='/rules/category-option'>
              <input type='hidden' name='option_id' value='{field(category_edit, 'id')}'>
              <label><span>品类名称</span><input name='name' value='{field(category_edit, 'name')}' placeholder='例如 针织衫' required></label>
              <label><span>商品名匹配词</span><input name='keywords' value='{field(category_edit, 'keywords')}' placeholder='多个词用逗号分隔'></label>
              <label><span>排序</span><input name='sort_order' value='{field(category_edit, 'sort_order') or '0'}' type='number' min='0' max='9999' step='1' required></label>
              <label><span>备注</span><input name='note' value='{field(category_edit, 'note')}' placeholder='选填'></label>
              <div class='form-actions'><button class='primary' type='submit'>{'保存修改' if category_edit else '新增品类'}</button>{"<a class='button' href='/rules#category-options'>取消</a>" if category_edit else ''}</div>
            </form>"""
            channel_option_form = f"""
            <form class='rule-form option-rule-form' method='post' action='/rules/channel-option'>
              <input type='hidden' name='option_id' value='{field(channel_edit, 'id')}'>
              <label><span>渠道名称</span><input name='name' value='{field(channel_edit, 'name')}' placeholder='例如 天猫' required></label>
              <label><span>排序</span><input name='sort_order' value='{field(channel_edit, 'sort_order') or '0'}' type='number' min='0' max='9999' step='1' required></label>
              <label><span>备注</span><input name='note' value='{field(channel_edit, 'note')}' placeholder='选填'></label>
              <div class='form-actions'><button class='primary' type='submit'>{'保存修改' if channel_edit else '新增渠道'}</button>{"<a class='button' href='/rules#channel-options'>取消</a>" if channel_edit else ''}</div>
            </form>"""
            dress_form = f"""
            <form class='rule-form dress-rule-form' method='post' action='/rules/category'>
              <input type='hidden' name='rule_id' value='{field(dress_edit, 'id')}'>
              <label><span>适用季节</span><input name='season_year' value='{field(dress_edit, 'season_year')}' placeholder='留空为默认'></label>
              <label><span>固定倍率</span><input name='multiplier' value='{field(dress_edit, 'multiplier')}' type='number' min='0.01' step='0.01' placeholder='例如 4.20' required></label>
              <label><span>备注</span><input name='note' value='{field(dress_edit, 'note')}' placeholder='选填'></label>
              <div class='form-actions'><button class='primary' type='submit'>{'保存修改' if dress_edit else '新增规则'}</button>{"<a class='button' href='/rules#dress-rules'>取消</a>" if dress_edit else ''}</div>
            </form>"""
            cost_form = f"""
            <form class='rule-form cost-rule-form' method='post' action='/rules/category-cost'>
              <input type='hidden' name='rule_id' value='{field(cost_edit, 'id')}'>
              <label><span>适用季节</span><input name='season_year' value='{field(cost_edit, 'season_year')}' placeholder='留空为默认'></label>
              <label><span>成本下限（包含）</span><input name='lower_cost' value='{field(cost_edit, 'lower_cost')}' type='number' min='0' step='0.01' placeholder='不填表示无下限'></label>
              <label><span>成本上限（不包含）</span><input name='upper_cost' value='{field(cost_edit, 'upper_cost')}' type='number' min='0' step='0.01' placeholder='不填表示无上限'></label>
              <label><span>倍率</span><input name='multiplier' value='{field(cost_edit, 'multiplier')}' type='number' min='0.01' step='0.01' placeholder='例如 3.90' required></label>
              <label><span>备注</span><input name='note' value='{field(cost_edit, 'note')}' placeholder='选填'></label>
              <div class='form-actions'><button class='primary' type='submit'>{'保存修改' if cost_edit else '新增区间'}</button>{"<a class='button' href='/rules#cost-rules'>取消</a>" if cost_edit else ''}</div>
            </form>"""
            supplier_form = f"""
            <form class='rule-form supplier-rule-form' method='post' action='/rules/supplier'>
              <input type='hidden' name='rule_id' value='{field(supplier_edit, 'id')}'>
              <label><span>适用季节</span><input name='season_year' value='{field(supplier_edit, 'season_year')}' placeholder='留空为默认'></label>
              <label><span>供应商</span><input name='supplier' value='{field(supplier_edit, 'supplier')}' placeholder='供应商名称' required></label>
              <label><span>浮动系数</span><input name='coefficient' value='{field(supplier_edit, 'coefficient')}' type='number' min='0.01' step='0.01' placeholder='例如 1.00' required></label>
              <label><span>备注</span><input name='note' value='{field(supplier_edit, 'note')}' placeholder='选填'></label>
              <div class='form-actions'><button class='primary' type='submit'>{'保存修改' if supplier_edit else '新增规则'}</button>{"<a class='button' href='/rules#supplier-rules'>取消</a>" if supplier_edit else ''}</div>
            </form>"""

        access_text = (
            "当前账号具有规则维护权限，可以新增、编辑和删除全部规则及业务选项。"
            if can_manage
            else "当前账号为只读权限，可以查看规则但不能新增、编辑或删除。"
        )
        access_class = "access-write" if can_manage else "access-readonly"
        content = f"""
        <section class='page-heading'><div><div class='eyebrow'>RULES & ASSUMPTIONS</div><h1>规则</h1><p>统一维护品类、渠道和定价计算规则。定价规则调整后只影响新生成或初审时重新测算的价格。</p></div></section>
        {self.alert(query.get('notice', ''), 'success') if query.get('notice') else ''}
        <section class='rule-access {access_class}'><div><strong>{'规则维护账号' if can_manage else '规则只读账号'}</strong><span>{access_text}</span></div><small>维护权限：企划管理员</small></section>
        <section class='rule-logic'><div><span>01</span><strong>商品名判定品类</strong><p>同步时按当前启用的品类匹配词自动判定，初审人员可以确认或修改。</p></div><div><span>02</span><strong>规则计算</strong><p>连衣裙使用固定倍率；除连衣裙外的所有品类按照“非连衣裙品类倍率”匹配含税成本区间。</p></div><div><span>03</span><strong>渠道划分</strong><p>渠道选项提前维护，由商品部初审人员人工选择。</p></div></section>
        <section class='panel' id='category-options'><div class='panel-head'><div><div class='eyebrow'>CATEGORY OPTIONS</div><h2>品类选项</h2></div><span class='hint'>用于自动判定与初审选择</span></div>{category_option_form}<p class='range-help'>系统按商品名称匹配关键词，多个关键词可用逗号或换行分隔；同时命中时优先采用更长的关键词。“其他”是未命中这些品类关键词时的默认分类。</p><div class='table-wrap'><table><thead><tr><th>品类</th><th>商品名匹配词</th><th>排序</th><th>备注</th>{'<th>操作</th>' if can_manage else ''}</tr></thead><tbody>{category_option_rows or f'<tr><td colspan="{5 if can_manage else 4}" class="empty">尚未配置品类选项。</td></tr>'}</tbody></table></div></section>
        <section class='panel' id='channel-options'><div class='panel-head'><div><div class='eyebrow'>CHANNEL OPTIONS</div><h2>渠道选项</h2></div><span class='hint'>标准渠道：天猫、天猫官、天猫奥、唯品、同款；由商品部初审人员人工判断</span></div>{channel_option_form}<div class='table-wrap'><table><thead><tr><th>渠道</th><th>排序</th><th>备注</th>{'<th>操作</th>' if can_manage else ''}</tr></thead><tbody>{channel_option_rows or f'<tr><td colspan="{4 if can_manage else 3}" class="empty">尚未配置渠道选项。</td></tr>'}</tbody></table></div></section>
        <section class='panel' id='dress-rules'><div class='panel-head'><div><div class='eyebrow'>DRESS</div><h2>连衣裙固定倍率</h2></div><span class='hint'>不区分成本金额</span></div>{dress_form}<div class='table-wrap'><table><thead><tr><th>适用季节</th><th>固定倍率</th><th>备注</th>{'<th>操作</th>' if can_manage else ''}</tr></thead><tbody>{dress_rows or f'<tr><td colspan="{4 if can_manage else 3}" class="empty">尚未配置连衣裙固定倍率。</td></tr>'}</tbody></table></div></section>
        <section class='panel' id='cost-rules'><div class='panel-head'><div><div class='eyebrow'>NON-DRESS CATEGORIES</div><h2>非连衣裙品类倍率</h2></div><span class='hint'>除连衣裙外的所有品类；下限包含，上限不包含</span></div>{cost_form}<p class='range-help'>除连衣裙外的所有品类（包括品类选项“其他”）都使用这里的成本区间倍率。可按实际业务新增任意数量的成本区间，也可随时编辑区间边界和倍率。上限填 600 表示成本小于 600；最后一档可不填上限。同一季节的区间不能重叠。</p><div class='table-wrap'><table><thead><tr><th>适用季节</th><th>含税成本区间</th><th>倍率</th><th>备注</th>{'<th>操作</th>' if can_manage else ''}</tr></thead><tbody>{cost_rows or f'<tr><td colspan="{5 if can_manage else 4}" class="empty">尚未配置非连衣裙品类成本区间；未命中区间时不能生成测算上新价。</td></tr>'}</tbody></table></div></section>
        <section class='panel' id='supplier-rules'><div class='panel-head'><div><div class='eyebrow'>SUPPLIER ADJUSTMENT</div><h2>供应商浮动系数</h2></div><span class='hint'>未配置时为 1.00</span></div>{supplier_form}<div class='table-wrap'><table><thead><tr><th>适用季节</th><th>供应商</th><th>系数</th><th>备注</th>{'<th>操作</th>' if can_manage else ''}</tr></thead><tbody>{supplier_rows or f'<tr><td colspan="{5 if can_manage else 4}" class="empty">尚未配置，系统默认使用 1.00。</td></tr>'}</tbody></table></div></section>
        """
        return self.shell("规则", content, user, "rules")

    def cost_range_label(self, lower, upper) -> str:
        if lower is None:
            return f"小于 {float(upper):g}"
        if upper is None:
            return f"{float(lower):g} 及以上"
        return f"{float(lower):g} ≤ 成本 < {float(upper):g}"

    def render_stats(self, user: dict, query: dict) -> str:
        requested_season = query.get("season_year")
        raw_categories = query.get("categories")
        if raw_categories is None:
            raw_categories = [query.get("category", "")]
        elif isinstance(raw_categories, str):
            raw_categories = [raw_categories]
        requested_categories = []
        for raw_category in raw_categories:
            requested_categories.extend(
                part.strip()
                for part in re.split(r"[,，]", str(raw_category or ""))
                if part.strip()
            )
        requested_categories = list(dict.fromkeys(requested_categories))
        # Statistics only include confirmed/published records. Use the newest
        # season represented by that dataset on first entry, while retaining
        # an explicit empty value as the user's intentional "all seasons"
        # selection.
        seasons = db.list_pricing_statistic_seasons(self.db_path)
        season = seasons[0] if requested_season is None and seasons else str(requested_season or "").strip()
        category_options = [
            str(item["name"])
            for item in db.list_category_options(self.db_path, enabled_only=True)
            if str(item.get("name") or "").strip()
        ]
        category_options = list(dict.fromkeys(category_options))
        selected_categories = [category for category in requested_categories if category in category_options]
        category_picker_label = (
            "全部品类"
            if not selected_categories
            else selected_categories[0]
            if len(selected_categories) == 1
            else f"已选 {len(selected_categories)} 个品类"
        )
        category_checkboxes = (
            f"<label class='stats-category-option stats-category-option-all'><input type='checkbox' name='category' value='' data-stats-category-all {'checked' if not selected_categories else ''}><span>全部品类</span></label>"
            + "".join(
                f"<label class='stats-category-option'><input type='checkbox' name='category' value='{html.escape(option, quote=True)}' data-stats-category-option {'checked' if option in selected_categories else ''}><span>{html.escape(option)}</span></label>"
                for option in category_options
            )
        )

        def band_card(title: str, stats: list[dict]) -> str:
            total = sum(item["count"] for item in stats)
            bars = "".join(
                f"<div class='band-row'><div class='band-label'><span>{html.escape(item['label'])}</span><strong>{item['count']} 款色 · {item['share']:.1f}%</strong></div><div class='bar'><i style='width:{min(100, item['share'])}%'></i></div></div>"
                for item in stats
            )
            card_body = bars or '<p class="empty">暂无已确认款色。</p>'
            return (
                f"<section class='panel stats-band-card'><div class='panel-head'><div><div class='eyebrow'>CURRENT MIX</div><h2>{html.escape(title)}</h2></div><span class='count'>合计 {total} 款色</span></div>"
                f"{card_body}</section>"
            )

        if selected_categories:
            stats_by_category = db.pricing_stats_many(
                self.db_path,
                season,
                selected_categories,
            )
            band_cards = "".join(
                band_card(category, stats_by_category[category])
                for category in selected_categories
            )
        else:
            band_cards = band_card("价格带分布", db.pricing_stats(self.db_path, season, ""))
        content = f"""
        <section class='page-heading'><div><div class='eyebrow'>PRICE ARCHITECTURE</div><h1>复核通过价格带对比</h1><p>仅统计复核通过待回传、已回传的款色数，不含待复核。</p></div><a class='button' href='/category-planning?view=tracking{("&amp;season=" + quote(season)) if season else ""}'>返回执行追踪</a></section>
        <section class='filter-bar'><form method='get' action='/stats'><label>年份季节<select name='season_year'><option value='' {'selected' if not season else ''}>全部季节</option>{''.join(f"<option value='{html.escape(value, quote=True)}' {'selected' if value == season else ''}>{html.escape(value)}</option>" for value in seasons)}</select></label><div class='stats-category-filter'><span>品类（可多选）</span><details class='stats-category-picker'><summary data-stats-category-summary>{html.escape(category_picker_label)}</summary><div class='stats-category-options'>{category_checkboxes}</div></details></div><button type='submit'>刷新统计</button></form></section>
        <div class='stats-band-grid'>{band_cards}</div>
        <script>
        (() => {{
          const allOption = document.querySelector('[data-stats-category-all]');
          const categoryOptions = Array.from(document.querySelectorAll('[data-stats-category-option]'));
          const summary = document.querySelector('[data-stats-category-summary]');
          const updateSummary = () => {{
            const checked = categoryOptions.filter((option) => option.checked);
            if (!checked.length) {{
              allOption.checked = true;
              summary.textContent = '全部品类';
            }} else {{
              allOption.checked = false;
              summary.textContent = checked.length === 1 ? checked[0].nextElementSibling.textContent : `已选 ${{checked.length}} 个品类`;
            }}
          }};
          allOption?.addEventListener('change', () => {{
            if (allOption.checked) categoryOptions.forEach((option) => {{ option.checked = false; }});
            updateSummary();
          }});
          categoryOptions.forEach((option) => option.addEventListener('change', updateSummary));
        }})();
        </script>
        """
        return self.shell("价格带统计", content, user, "category-planning")

    def render_accounts(
        self,
        user: dict,
        query: dict,
        *,
        error: str = "",
        form_values: dict | None = None,
    ) -> str:
        accounts = db.list_users(self.db_path)
        values = form_values or {}
        notice = str(query.get("notice", "") or "")
        active_count = sum(1 for account in accounts if account.get("is_active"))
        planner_count = sum(1 for account in accounts if account.get("role") == "planner" and account.get("is_active"))
        admin_count = sum(1 for account in accounts if account.get("role") == "admin" and account.get("is_active"))
        role_value = str(values.get("role") or "planner")
        rows = []
        for account in accounts:
            account_id = int(account["id"])
            is_self = account_id == int(user["id"])
            is_active = bool(account.get("is_active"))
            role_label = "企划管理员" if account.get("role") == "admin" else "商品部初审人员"
            status_label = "使用中" if is_active else "已停用"
            status_class = "status-account-active" if is_active else "status-account-disabled"
            if is_self:
                toggle_control = "<span class='account-self-note'>当前账号不可停用</span>"
                reset_control = "<a class='compact-button button' href='/profile/password'>修改我的密码</a>"
            else:
                toggle_label = "停用" if is_active else "启用"
                confirmation = f"确定{toggle_label}账号 {account['username']} 吗？"
                checked_attribute = "checked" if is_active else ""
                cancel_checked = "true" if is_active else "false"
                toggle_control = f"""
                <form class='account-toggle-form' method='post' action='/accounts/{account_id}/toggle' onsubmit="if (!confirm('{html.escape(confirmation, quote=True)}')) {{ this.querySelector('input').checked = {cancel_checked}; return false; }}">
                  <label class='account-switch' title='{html.escape(confirmation, quote=True)}'>
                    <input type='checkbox' {checked_attribute} aria-label='{html.escape(toggle_label + "账号 " + str(account["username"]), quote=True)}' onchange='this.form.requestSubmit()'>
                    <span aria-hidden='true'></span><em>{toggle_label}</em>
                  </label>
                </form>"""
                reset_control = f"""
                <details class='account-reset'>
                  <summary>重置密码</summary>
                  <form method='post' action='/accounts/{account_id}/reset-password'>
                    <label>新密码<input name='new_password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required></label>
                    <label>确认新密码<input name='confirm_password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required></label>
                    <button type='submit'>确认重置</button>
                  </form>
                </details>"""
            created_at = str(account.get("created_at") or "").replace("T", " ").replace("Z", "")
            rows.append(f"""
              <tr>
                <td><strong>{html.escape(account.get('display_name') or '')}</strong>{'<small>当前登录</small>' if is_self else ''}</td>
                <td>{html.escape(account.get('username') or '')}</td>
                <td><span class='account-role account-role-{html.escape(account.get('role') or 'planner', quote=True)}'>{role_label}</span></td>
                <td><span class='status {status_class}'>{status_label}</span></td>
                <td>{html.escape(created_at)}</td>
                <td><div class='account-actions'>{toggle_control}{reset_control}</div></td>
              </tr>""")
        content = f"""
        <section class='page-heading'><div><div class='eyebrow'>ACCESS CONTROL</div><h1>账号管理</h1><p>由企划管理员维护商品企划中心的使用人员、账号状态和登录密码。</p></div><a class='button' href='/profile/password'>修改我的密码</a></section>
        {self.alert(notice, 'success') if notice else ''}{self.alert(error, 'error') if error else ''}
        <section class='account-metrics' aria-label='账号概况'><div><span>有效账号</span><strong>{active_count}</strong></div><div><span>商品部初审人员</span><strong>{planner_count}</strong></div><div><span>企划管理员</span><strong>{admin_count}</strong></div></section>
        <section class='panel account-create-panel'><div class='panel-head'><div><div class='eyebrow'>NEW ACCOUNT</div><h2>新增账号</h2><p class='hint'>初始密码至少 {db.PASSWORD_MIN_LENGTH} 位，账号创建后请通知使用人及时修改。</p></div></div>
          <form class='account-create-form' method='post' action='/accounts'>
            <label>登录账号<input name='username' value='{html.escape(str(values.get('username') or ''), quote=True)}' minlength='3' maxlength='40' pattern='[A-Za-z0-9][A-Za-z0-9._-]{{2,39}}' autocomplete='off' placeholder='例如 merch_f' required></label>
            <label>姓名<input name='display_name' value='{html.escape(str(values.get('display_name') or ''), quote=True)}' maxlength='50' autocomplete='off' placeholder='使用人姓名' required></label>
            <label>角色<select name='role'><option value='planner' {'selected' if role_value == 'planner' else ''}>商品部初审人员</option><option value='admin' {'selected' if role_value == 'admin' else ''}>企划管理员</option></select></label>
            <label>初始密码<input name='password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required></label>
            <label>确认初始密码<input name='confirm_password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required></label>
            <button class='primary' type='submit'>新增账号</button>
          </form>
        </section>
        <section class='panel account-list-panel'><div class='panel-head'><div><div class='eyebrow'>ACCOUNT DIRECTORY</div><h2>现有账号</h2></div><span class='count'>共 {len(accounts)} 个</span></div>
          <div class='table-wrap'><table class='account-table'><thead><tr><th>姓名</th><th>登录账号</th><th>角色</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
          <p class='account-security-note'>停用账号后，该账号已有登录会立即失效；重置密码后，原密码和已有登录同时失效。</p>
        </section>"""
        return self.shell("账号管理", content, user, "accounts")

    def render_password_change(self, user: dict, query: dict, *, error: str = "") -> str:
        notice = str(query.get("notice", "") or "")
        content = f"""
        <section class='page-heading'><div><div class='eyebrow'>ACCOUNT SECURITY</div><h1>修改密码</h1><p>修改当前账号的登录密码，其他已登录设备会自动退出。</p></div>{"<a class='button' href='/accounts'>返回账号管理</a>" if user.get('role') == 'admin' else ''}</section>
        {self.alert(notice, 'success') if notice else ''}{self.alert(error, 'error') if error else ''}
        <section class='panel password-panel'>
          <div class='password-account'><span>当前账号</span><strong>{html.escape(user.get('display_name') or '')}</strong><small>{html.escape(user.get('username') or '')}</small></div>
          <form class='password-form' method='post' action='/profile/password'>
            <label>当前密码<input name='current_password' type='password' autocomplete='current-password' required></label>
            <label>新密码<input name='new_password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required><small>至少 {db.PASSWORD_MIN_LENGTH} 位，且不能与当前密码相同。</small></label>
            <label>确认新密码<input name='confirm_password' type='password' minlength='{db.PASSWORD_MIN_LENGTH}' maxlength='128' autocomplete='new-password' required></label>
            <button class='primary' type='submit'>确认修改密码</button>
          </form>
        </section>"""
        return self.shell("修改密码", content, user, "password")

    def render_settings(self, user: dict) -> str:
        content = f"<section class='page-heading'><div><div class='eyebrow'>CONNECTION</div><h1>连接设置</h1><p>商品企划中心通过藏宝阁专用内部接口读取资料和发布价格。</p></div></section><section class='panel settings'><dl><dt>藏宝阁接口地址</dt><dd>{html.escape(self.catalog_api_url)}</dd><dt>内部 Token</dt><dd>{'已配置（启动时注入）' if self.catalog_api_token else '未配置'}</dd><dt>本地数据库</dt><dd>{html.escape(self.db_path)}</dd></dl><p class='muted'>Token 不写入数据库或页面。正式部署时请通过服务环境变量注入，并限制接口仅监听公司内网。</p></section>"
        return self.shell("连接设置", content, user, "settings")

    def record_status_label(self, status: str) -> str:
        return {"suggested": "待初审", "review_pending": "待复核", "confirmed": "复核通过，待回传", "published": "已回传", "conflict": "版本冲突", "failed": "回传失败"}.get(status, status)

    def page(self, title: str, content: str, user: dict | None) -> str:
        body_class = "app-body" if user else "login-body"
        price_display_css = ".pricing-table .price-cell .final-price{display:block;font-size:30px;line-height:1.1}.pricing-table .price-cell .calculated-price{display:block;margin-top:5px;font-size:12px;color:var(--muted)}.pricing-excel-toolbar-only>a{grid-column:3}.stats-category-filter{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}.stats-category-picker{position:relative;min-width:250px;color:var(--ink);font-size:14px}.stats-category-picker summary{min-height:42px;padding:9px 34px 9px 10px;border:1px solid #cfd8d1;border-radius:3px;background:#fff;cursor:pointer;list-style-position:inside}.stats-category-options{position:absolute;z-index:6;top:calc(100% + 5px);left:0;width:100%;max-height:300px;padding:7px;background:#fff;border:1px solid #cfd8d1;box-shadow:0 12px 30px rgba(20,31,25,.14);overflow:auto}.filter-bar .stats-category-option{display:flex;flex-direction:row;align-items:center;gap:9px;padding:7px 8px;color:var(--ink);font-size:13px;cursor:pointer;white-space:nowrap}.filter-bar .stats-category-option:hover{background:#f4f7f4}.filter-bar .stats-category-option input{flex:0 0 16px;width:16px;min-width:16px;height:16px;margin:0;accent-color:var(--deep)}.stats-category-option span{min-width:0;overflow:hidden;text-overflow:ellipsis}.stats-category-option-all{border-bottom:1px solid var(--line);margin-bottom:4px;font-weight:600}.stats-band-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;align-items:start}.stats-band-card{margin-bottom:0}.stats-band-card:only-child{grid-column:1/-1}.stats-band-card .panel-head{margin-bottom:18px}@media(max-width:900px){.stats-band-grid{grid-template-columns:1fr}.stats-band-card:only-child{grid-column:auto}.stats-category-picker{min-width:0;width:100%}.stats-category-options{position:static;margin-top:5px}.stats-category-filter{width:100%}}"
        return f"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>{html.escape(title)}</title><style>{self.css()}</style><style>{price_display_css}</style></head><body class='{body_class}'>{content}</body></html>"

    def shell(self, title: str, content: str, user: dict, current: str) -> str:
        nav_items = [("dashboard", "/dashboard", "企划总览"), ("category-planning", "/category-planning", "商品企划"), ("workbench", "/workbench", "上新审核"), ("rules", "/rules", "商品规则"), ("system-rules", "/system-rules", "系统规则")]
        nav_items.insert(3, ("rotation", "/rotation", "货品轮转"))
        if user.get("role") == "admin":
            nav_items.append(("accounts", "/accounts", "账号管理"))
        nav_items.append(("settings", "/settings", "连接设置"))
        nav = ''.join(f"<a class='{'active' if current == key else ''}' href='{href}'>{label}</a>" for key, href, label in nav_items)
        content = f"<div class='app-shell'><header><a class='brand' href='/dashboard'><span>PC</span><div><strong>商品企划中心</strong><small>Merchandise Planning</small></div></a><nav>{nav}</nav><div class='user'><span>{html.escape(user.get('display_name',''))}</span><a class='profile-password-link' href='/profile/password'>修改密码</a><form method='post' action='/logout'><button type='submit' aria-label='退出登录'>退出</button></form></div></header><main class='main'>{content}</main><footer>商品企划中心 · 成本来源：藏宝阁跟单部含税价</footer></div>"
        return self.page(title, content, user)

    def render_message(self, title: str, message: str) -> str:
        return f"<main class='login'><div class='login-mark'>PC / 商品企划中心</div><h1>{html.escape(title)}</h1><p class='muted'>{html.escape(message)}</p><a class='button primary' href='/dashboard'>返回总览</a></main>"

    def alert(self, message: str, kind: str) -> str:
        return f"<div class='alert {kind}'>{html.escape(message)}</div>"

    def q(self, value: str) -> str:
        return urlencode({"notice": value})[7:]

    def redirect(self, start_response, location: str):
        start_response("302 Found", [("Location", location)])
        return [b""]

    def html_response(self, start_response, body: str, status: str = "200 OK"):
        data = body.encode("utf-8")
        start_response(status, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data)))])
        return [data]

    def json_response(self, start_response, payload: dict, status: str = "200 OK"):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(status, [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(data)))])
        return [data]

    def css(self) -> str:
        return """
        .pricing-table .actual-multiplier{display:block;color:var(--ink);font-size:20px;font-weight:700;line-height:1.2;font-variant-numeric:tabular-nums}
        .system-rules-heading{align-items:center}.system-rules-readonly{flex:0 0 auto;padding:7px 11px;border:1px solid #cbd5ce;background:#fff;color:var(--muted);font-size:12px}.system-rules-intro{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin-bottom:16px;border:1px solid var(--line);background:#fff}.system-rules-intro>div{min-width:0;padding:20px 22px;border-right:1px solid var(--line)}.system-rules-intro>div:last-child{border-right:0}.system-rules-intro span,.system-rule-title>span{color:var(--accent);font:21px Georgia,serif}.system-rules-intro strong{display:block;margin:3px 0;font-size:16px}.system-rules-intro p{margin:0;color:var(--muted);font-size:12px}.system-rules-index{display:flex;align-items:center;gap:4px;margin-bottom:24px;padding:8px;border:1px solid var(--line);background:#eef2ee;overflow-x:auto}.system-rules-index a{flex:0 0 auto;padding:6px 10px;border:0;color:var(--deep);font-size:12px}.system-rules-index a:hover{border:0;background:#fff;color:var(--accent)}.system-rule-section{scroll-margin-top:92px}.system-rule-title{display:flex;align-items:center;gap:14px;margin-bottom:13px}.system-rule-title h2{margin:1px 0 0}.system-rule-section>p{margin:0 0 17px;color:var(--muted)}.system-rule-chip-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin:4px 0 17px;border-top:1px solid var(--line);border-left:1px solid var(--line)}.system-rule-chip-grid span{padding:12px 14px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);background:#f8faf8;font-weight:600}.system-rule-note{padding:11px 13px;border-left:3px solid var(--accent);background:#fbf5f1;color:#6f6259!important;font-size:12px}.system-rule-flow{display:flex;align-items:center;gap:8px;margin:4px 0 18px;overflow-x:auto}.system-rule-flow span{flex:0 0 auto;padding:8px 11px;border:1px solid #cfdad2;background:#f2f7f3;color:var(--deep);font-weight:600}.system-rule-flow i{color:#9aa49c;font-style:normal}.system-rule-list{display:grid;gap:9px;margin:0;padding-left:20px}.system-rule-list li{padding-left:3px}.system-rule-table{min-width:960px}.system-rule-table td:first-child{white-space:nowrap}.system-rule-table td:last-child{white-space:nowrap}.system-rule-scenarios{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));margin-bottom:18px;border:1px solid var(--line)}.system-rule-scenarios article{padding:17px 19px;border-right:1px solid var(--line)}.system-rule-scenarios article:last-child{border-right:0}.system-rule-scenarios p{margin:5px 0 0;color:var(--muted)}.system-rule-publication{display:grid;grid-template-columns:1fr 1fr;margin-bottom:18px;border:1px solid var(--line)}.system-rule-publication>div{padding:17px 19px;border-right:1px solid var(--line)}.system-rule-publication>div:last-child{border-right:0}.system-rule-publication span{display:block;margin-bottom:7px;color:var(--muted);font-size:12px}.system-rule-publication strong{display:inline-block;margin:0 14px 0 0;color:var(--deep)}.system-rule-publication p{margin:0;color:var(--muted)}
        @media(max-width:900px){.system-rules-intro{grid-template-columns:1fr}.system-rules-intro>div{border-right:0;border-bottom:1px solid var(--line)}.system-rules-intro>div:last-child{border-bottom:0}.system-rule-chip-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.system-rule-scenarios,.system-rule-publication{grid-template-columns:1fr}.system-rule-scenarios article,.system-rule-publication>div{border-right:0;border-bottom:1px solid var(--line)}.system-rule-scenarios article:last-child,.system-rule-publication>div:last-child{border-bottom:0}}
        @media(max-width:620px){.system-rules-heading{align-items:flex-start}.system-rule-chip-grid{grid-template-columns:1fr}.system-rule-flow{padding-bottom:4px}.system-rule-section{padding:18px}.system-rule-publication strong{display:block;margin-bottom:4px}}
        .account-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));background:#fff;border:1px solid var(--line);margin-bottom:24px}.account-metrics>div{padding:16px 20px;border-right:1px solid var(--line);display:flex;align-items:baseline;justify-content:space-between;gap:12px}.account-metrics>div:last-child{border-right:0}.account-metrics span{color:var(--muted);font-size:12px}.account-metrics strong{font:25px Georgia,serif;color:var(--deep)}.account-create-form{display:grid;grid-template-columns:1.1fr 1.1fr .9fr 1fr 1fr auto;align-items:end;gap:9px}.account-create-form label,.password-form label,.account-reset label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}.account-create-form button{height:42px;white-space:nowrap}.account-table{min-width:960px}.account-table th:last-child,.account-table td:last-child{min-width:275px}.account-role{display:inline-block;padding:3px 7px;border-radius:3px;font-size:12px}.account-role-admin{background:#fff1e7;color:#98431d}.account-role-planner{background:#eaf0eb;color:#315447}.status-account-active{background:#e5f2e9;color:#2d6b42}.status-account-disabled{background:#f0f1ef;color:#68736a}.account-actions{display:flex;align-items:center;gap:9px}.account-actions>form{margin:0}.account-self-note{color:var(--muted);font-size:12px}.account-switch{display:flex;align-items:center;gap:7px;cursor:pointer}.account-switch input{position:absolute;opacity:0;pointer-events:none}.account-switch>span{position:relative;width:34px;height:18px;border-radius:9px;background:#bfc6c1;transition:background .15s}.account-switch>span::after{content:'';position:absolute;top:3px;left:3px;width:12px;height:12px;border-radius:50%;background:#fff;transition:transform .15s}.account-switch input:checked+span{background:var(--deep)}.account-switch input:checked+span::after{transform:translateX(16px)}.account-switch input:focus-visible+span{outline:2px solid var(--accent);outline-offset:2px}.account-switch em{font-style:normal;color:var(--muted);font-size:12px}.account-reset{position:relative}.account-reset summary{cursor:pointer;color:var(--deep);font-size:12px;list-style:none;border:1px solid #cbd5ce;border-radius:4px;padding:5px 9px;white-space:nowrap}.account-reset summary::-webkit-details-marker{display:none}.account-reset[open] summary{border-color:var(--accent);color:var(--accent)}.account-reset form{display:grid;grid-template-columns:1fr 1fr auto;align-items:end;gap:7px;margin-top:9px;min-width:410px}.account-reset input{width:130px;padding:7px 8px}.account-reset button{padding:7px 9px;white-space:nowrap}.account-security-note{margin:18px 0 0;padding-top:14px;border-top:1px solid var(--line);color:var(--muted);font-size:12px}.password-panel{max-width:700px}.password-account{display:grid;grid-template-columns:110px 1fr;align-items:baseline;padding-bottom:18px;margin-bottom:18px;border-bottom:1px solid var(--line)}.password-account span,.password-account small{color:var(--muted);font-size:12px}.password-account strong{font-size:17px}.password-account small{grid-column:2}.password-form{display:grid;gap:15px;max-width:460px}.password-form input{width:100%}.password-form label small{color:var(--muted);font-size:11px}.password-form button{justify-self:start}.profile-password-link{color:var(--deep);font-size:12px}.profile-password-link:hover{text-decoration:underline}
        @media(max-width:1100px){.account-create-form{grid-template-columns:repeat(3,minmax(0,1fr))}.account-create-form button{width:100%}}
        @media(max-width:700px){.account-metrics{grid-template-columns:1fr}.account-metrics>div{border-right:0;border-bottom:1px solid var(--line)}.account-metrics>div:last-child{border-bottom:0}.account-create-form{grid-template-columns:1fr}.account-actions{align-items:flex-start;flex-direction:column}.account-reset form{grid-template-columns:1fr;min-width:220px}.account-reset input{width:100%}.password-account{grid-template-columns:1fr}.password-account small{grid-column:1}.password-form button{width:100%}}
        .rule-access{display:flex;align-items:center;justify-content:space-between;gap:20px;padding:13px 17px;border:1px solid;margin-bottom:16px}.rule-access div{display:flex;align-items:baseline;gap:12px}.rule-access span,.rule-access small{font-size:12px}.rule-access.access-write{background:#eaf3ed;border-color:#c7d9cc;color:#315447}.rule-access.access-readonly{background:#f3f1ee;border-color:#ded8d1;color:#6f6259}.rule-logic{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));background:#fff;border:1px solid var(--line);margin-bottom:24px}.rule-logic>div{padding:20px 22px;border-right:1px solid var(--line)}.rule-logic>div:last-child{border-right:0}.rule-logic span{color:var(--accent);font:21px Georgia,serif}.rule-logic strong{display:block;font-size:17px;margin:4px 0}.rule-logic p,.range-help{margin:0;color:var(--muted);font-size:12px}.rule-form{align-items:end}.rule-form.dress-rule-form{grid-template-columns:1fr .7fr 1.5fr auto}.rule-form.cost-rule-form{grid-template-columns:1fr 1fr 1fr .7fr 1.2fr auto}.range-help{margin:-5px 0 18px}.form-actions,.rule-actions{display:flex;align-items:center;gap:6px;white-space:nowrap}.form-actions button,.form-actions .button{height:42px}.compact-button,.danger-button{padding:5px 9px;font-size:12px}.danger-button{color:#9b3e32;border-color:#efc9c2}.rule-actions form{margin:0}.workbench-summary{display:flex;align-items:baseline;gap:12px;margin:0 0 18px;color:var(--muted)}.workbench-summary strong{font:24px Georgia,serif;color:var(--deep)}.workbench-summary small{font-size:12px}.product-card-list{display:grid;gap:18px}.product-card{background:#fff;border:1px solid var(--line);padding:22px;min-width:0}.product-card-head{display:flex;justify-content:space-between;align-items:flex-start;gap:18px;margin-bottom:18px}.product-card-head h2{font:25px Georgia,serif;font-weight:500;margin:4px 0 0}.source-version{color:var(--muted);font-size:12px}.source-fields{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));border-top:1px solid var(--line);border-left:1px solid var(--line);margin-bottom:18px}.source-field{min-width:0;min-height:82px;padding:12px 14px;border-right:1px solid var(--line);border-bottom:1px solid var(--line)}.source-field span{display:block;color:var(--muted);font-size:11px;margin-bottom:5px}.source-field strong{display:block;overflow-wrap:anywhere}.source-field-image{grid-row:span 2}.source-field-image img,.product-image-empty{display:block;width:82px;height:82px;object-fit:cover;background:#f0f3f0;border:1px solid var(--line)}.product-image-empty{display:grid;place-items:center;color:var(--muted);font-size:11px;text-align:center}.cost-value{color:var(--deep)}.pricing-panel{border:1px solid #cfdcd1;background:#f7faf7;padding:18px}.pricing-panel-empty{background:#fbfaf8;border-color:var(--line)}.pricing-panel-head{display:flex;justify-content:space-between;align-items:flex-start;gap:18px;margin-bottom:12px}.pricing-panel h3{font-size:18px;margin:4px 0}.pricing-panel-head p{margin:0;color:var(--muted);font-size:12px}.price-result{display:flex;align-items:baseline;gap:14px;margin:12px 0}.price-result span,.price-result small{color:var(--muted);font-size:12px}.price-result strong{font:30px Georgia,serif;color:var(--deep)}.price-result small{margin-left:auto}.pricing-calc-form,.price-review-form{display:flex;align-items:end;gap:9px;flex-wrap:wrap}.pricing-calc-form label,.price-review-form label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}.pricing-calc-form input{min-width:220px}.price-review-form input{width:150px}.pricing-panel small{color:var(--muted);font-size:12px}.pricing-controls{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.review-controls{display:flex;align-items:end;gap:14px;flex-wrap:wrap}.review-note{color:var(--muted);font-size:12px}.status-waiting{background:#f0f1ef;color:#68736a}.status-suggested{background:#fff5e8;color:#9b5a1b}.status-review-pending{background:#fff1e7;color:#98431d}.status-confirmed{background:#e5f2e9;color:#2d6b42}.status-published{background:#dfeee5;color:#276641}.status-conflict{background:#fff0ef;color:#a23f35}.status-source{background:#eef2ee;color:#526257}.error-text{display:block;margin-top:9px;background:#fff0ef;color:#a23f35;padding:5px 7px}@media(max-width:900px){.rule-logic{grid-template-columns:1fr}.rule-logic>div{border-right:0;border-bottom:1px solid var(--line)}.rule-logic>div:last-child{border-bottom:0}.rule-form.dress-rule-form,.rule-form.cost-rule-form{grid-template-columns:1fr 1fr}.rule-form.dress-rule-form .form-actions,.rule-form.cost-rule-form .form-actions{grid-column:span 2}.source-fields{grid-template-columns:repeat(2,minmax(0,1fr))}.source-field-image{grid-row:span 2}}@media(max-width:620px){.rule-access,.rule-access div{align-items:flex-start;flex-direction:column;gap:3px}.rule-form.dress-rule-form,.rule-form.cost-rule-form{grid-template-columns:1fr}.rule-form.dress-rule-form .form-actions,.rule-form.cost-rule-form .form-actions{grid-column:auto}.product-card{padding:16px}.product-card-head{gap:10px}.product-card-head h2{font-size:21px}.source-fields{grid-template-columns:1fr 1fr}.source-field{padding:10px}.source-field-image{grid-row:span 2}.pricing-panel-head,.review-controls{flex-direction:column;align-items:flex-start}.price-result{flex-wrap:wrap}.price-result small{margin-left:0}.pricing-calc-form,.price-review-form{align-items:stretch;flex-direction:column}.pricing-calc-form label,.price-review-form label,.pricing-calc-form input,.price-review-form input,.pricing-calc-form button,.price-review-form button{width:100%;min-width:0}.form-actions{flex-wrap:wrap}}
        .module-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;margin-bottom:34px}.module-entry{min-width:0;min-height:252px;background:#fff;border:1px solid var(--line);border-top:3px solid var(--deep);padding:25px;display:flex;flex-direction:column;align-items:flex-start;justify-content:space-between;gap:24px}.module-entry-planned{border-top-color:#9a8172;background:#fbfaf8}.module-entry-top{width:100%;display:flex;justify-content:space-between;align-items:center}.module-index{font:29px Georgia,serif;color:#9aa19c}.phase-tag,.phase-badge{display:inline-block;background:#eeeae6;color:#745e51;padding:4px 9px;border-radius:3px;font-size:12px}.phase-tag-live{background:#e5f2e9;color:#2d6b42}.module-entry h2{font:28px Georgia,serif;font-weight:500;margin:5px 0 7px}.module-entry p{color:var(--muted);margin:0}.section-label{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;margin-bottom:12px}.section-label h2{font-size:20px;margin:2px 0 0}.section-label>a{color:var(--deep);font-size:13px}.planning-scope{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));background:#fff;border:1px solid var(--line);margin-bottom:24px}.planning-scope>div{min-width:0;padding:28px;border-right:1px solid var(--line);display:flex;gap:18px}.planning-scope>div:last-child{border-right:0}.scope-primary{background:#f0f5f1}.scope-number{font:25px Georgia,serif;color:var(--accent)}.planning-scope div div>span{display:block;color:var(--muted);font-size:12px}.planning-scope strong{display:block;font:24px Georgia,serif;margin:3px 0 7px}.planning-scope p{margin:0;color:var(--muted)}.phase-panel{display:flex;align-items:center;justify-content:space-between;gap:28px;background:#fbfaf8;border-left:3px solid #9a8172}.phase-panel>div{max-width:760px}.phase-panel p{margin:5px 0 0;color:var(--muted)}.phase-badge{font-size:13px;padding:7px 12px}@media(max-width:900px){.planning-scope{grid-template-columns:1fr}.planning-scope>div{border-right:0;border-bottom:1px solid var(--line)}.planning-scope>div:last-child{border-bottom:0}}@media(max-width:620px){.module-grid{grid-template-columns:1fr;gap:14px}.module-entry{min-height:220px;padding:20px}.section-label,.phase-panel{align-items:flex-start;flex-direction:column}.planning-scope>div{padding:21px}}
        :root{--ink:#202421;--muted:#6c756e;--line:#dde3dc;--paper:#f6f8f5;--card:#fff;--accent:#b5572a;--deep:#315447;--soft:#eaf0eb}*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:14px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}a{color:inherit;text-decoration:none}button,.button{border:1px solid #cbd5ce;background:#fff;color:var(--ink);border-radius:4px;padding:9px 14px;font:inherit;cursor:pointer}button:hover,.button:hover{border-color:var(--accent);color:var(--accent)}button.primary,.button.primary{background:var(--deep);border-color:var(--deep);color:#fff}button:disabled{cursor:not-allowed;opacity:.45}.app-shell{width:100%;min-width:0;min-height:100vh}header{width:100%;height:72px;background:#fff;border-bottom:1px solid var(--line);display:flex;align-items:center;padding:0 34px;gap:30px;position:sticky;top:0;z-index:3}.brand{display:flex;align-items:center;gap:10px;min-width:230px}.brand>span{display:grid;place-items:center;width:34px;height:34px;background:var(--deep);color:#fff;font-weight:700;letter-spacing:.08em;border-radius:3px}.brand strong{display:block;font-size:15px}.brand small{display:block;color:var(--muted);font-size:10px;letter-spacing:.08em;text-transform:uppercase}nav{display:flex;gap:4px;flex:1;min-width:0}nav a{padding:9px 12px;color:var(--muted);border-bottom:2px solid transparent}nav a.active,nav a:hover{color:var(--deep);border-bottom-color:var(--accent)}.user{display:flex;align-items:center;gap:13px;color:var(--muted);white-space:nowrap}.user button{padding:5px 9px}.main{width:100%;min-width:0;max-width:1320px;margin:0 auto;padding:38px 34px 60px}.hero,.page-heading{display:flex;align-items:flex-end;justify-content:space-between;gap:28px;margin-bottom:25px}.hero h1,.page-heading h1{font-family:Georgia,'Times New Roman',serif;font-weight:500;font-size:42px;line-height:1.15;margin:5px 0 10px;letter-spacing:0}.hero p,.page-heading p{margin:0;color:var(--muted);max-width:680px}.eyebrow{color:var(--accent);font-size:11px;letter-spacing:.14em;font-weight:700}.hero-note{background:var(--deep);color:#fff;padding:18px 22px;min-width:190px}.hero-note span,.hero-note small{display:block;opacity:.7;font-size:12px}.hero-note strong{display:block;font-size:21px;margin:4px 0}.metrics{display:grid;grid-template-columns:repeat(3,1fr);background:#fff;border:1px solid var(--line);margin-bottom:24px}.metrics>a,.metrics>div{padding:20px 24px;border-right:1px solid var(--line)}.metrics>*:last-child{border-right:0}.metrics span,.metrics small{display:block;color:var(--muted)}.metrics strong{display:block;font:34px Georgia,serif;margin:4px 0}.split{display:grid;grid-template-columns:1.45fr 1fr;gap:24px}.panel{min-width:0;background:var(--card);border:1px solid var(--line);padding:24px;margin-bottom:24px}.panel-head{display:flex;align-items:center;justify-content:space-between;gap:18px;margin-bottom:18px}.panel h2{font-size:20px;font-weight:600;margin:2px 0}.hint,.count,.muted,.meta{color:var(--muted)}.count{font-size:13px}.quick-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}.quick-grid a{border:1px solid var(--line);padding:17px;min-height:126px;display:flex;flex-direction:column;gap:3px}.quick-grid a:hover{border-color:var(--accent);background:#fffaf7}.quick-grid b{color:var(--accent);font:23px Georgia,serif}.quick-grid small{color:var(--muted);font-size:12px}.notice-panel{background:#f0f5f1}.notice-panel p{color:#53645a}.page-heading form{margin-bottom:4px}.filter-bar{background:#fff;border:1px solid var(--line);padding:14px 18px;margin-bottom:24px}.filter-bar form{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap}.filter-bar label,.rule-form label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}.filter-bar input,.filter-bar select{min-width:190px}input,select{border:1px solid #cfd8d1;background:#fff;padding:9px 10px;border-radius:3px;color:var(--ink);font:inherit;min-width:0}table{width:100%;border-collapse:collapse}th{text-align:left;color:var(--muted);font-size:12px;font-weight:500;background:#f7f9f7}th,td{padding:12px 11px;border-bottom:1px solid var(--line);vertical-align:middle}tbody tr:last-child td{border-bottom:0}td strong{display:block}td small{display:block;color:var(--muted);font-size:11px}.table-wrap{width:100%;max-width:100%;overflow:auto}.inline-form{display:flex;gap:6px;min-width:205px}.inline-form input{width:120px}.inline-form button{padding:7px 10px;white-space:nowrap}.status{display:inline-block;border-radius:3px;padding:3px 7px;background:var(--soft);color:var(--deep);font-size:12px}.status-confirmed{background:#fff1e7;color:#98431d}.status-published{background:#e5f2e9;color:#2d6b42}.status-conflict,.error-text{background:#fff0ef;color:#a23f35}.price{font:20px Georgia,serif;color:var(--deep)}.actions{display:flex;gap:5px;white-space:nowrap}.actions button{padding:6px 9px;font-size:12px}.empty{text-align:center;color:var(--muted);padding:30px!important}.alert{padding:11px 14px;border:1px solid;margin:0 0 20px}.alert.success{background:#edf7ef;border-color:#c8e2cd;color:#2f6741}.alert.error{background:#fff1ef;border-color:#efc9c2;color:#9b3e32}.rule-form{display:grid;grid-template-columns:1fr 1fr .7fr 1.2fr auto;gap:7px;margin-bottom:20px}.band-row{margin:19px 0}.band-label{display:flex;justify-content:space-between;gap:15px;margin-bottom:6px}.band-label span{font-weight:600}.band-label strong{color:var(--muted);font-size:13px;font-weight:500}.bar{height:11px;background:#edf1ed}.bar i{display:block;height:100%;background:var(--accent)}.settings dl{display:grid;grid-template-columns:180px 1fr;border-top:1px solid var(--line)}.settings dt,.settings dd{padding:13px 0;margin:0;border-bottom:1px solid var(--line)}.settings dt{color:var(--muted)}footer{max-width:1320px;margin:0 auto;padding:0 34px 25px;color:#909890;font-size:12px}.login-body{min-height:100vh;display:grid;place-items:center;background:#eef2ee}.login{width:min(430px,calc(100% - 36px));background:#fff;border:1px solid var(--line);padding:38px}.login-mark{color:var(--accent);font-size:12px;letter-spacing:.12em;font-weight:700}.login h1{font:36px Georgia,serif;margin:15px 0 8px}.login form{margin-top:25px}.login label{display:block;color:var(--muted);font-size:12px;margin:14px 0}.login input{width:100%;margin-top:5px}.login button{width:100%;margin-top:12px}.button{display:inline-block}.login .button{margin-top:18px} @media(max-width:900px){header{padding:0 18px;gap:16px}.brand{min-width:auto}.brand small,nav a{font-size:12px}nav{overflow:auto}.user>span{display:none}.main{padding:28px 18px 45px}.hero,.page-heading{align-items:flex-start;flex-direction:column}.hero h1,.page-heading h1{font-size:35px}.split{grid-template-columns:1fr}.rule-form{grid-template-columns:1fr 1fr}.rule-form button{grid-column:span 2}.quick-grid{grid-template-columns:1fr 1fr}}@media(max-width:620px){header{height:auto;min-height:66px;flex-wrap:wrap;padding:12px 15px}nav{order:3;flex:0 0 100%;width:100%;max-width:100%;overflow-x:auto}.metrics{grid-template-columns:1fr}.metrics>*{border-right:0;border-bottom:1px solid var(--line)}.metrics>*:last-child{border-bottom:0}.quick-grid{grid-template-columns:1fr}.rule-form{grid-template-columns:1fr}.rule-form button{grid-column:auto}.filter-bar form{align-items:stretch;flex-direction:column}.filter-bar label,.filter-bar input,.filter-bar select,.filter-bar button{width:100%}.filter-bar input,.filter-bar select{min-width:0}.panel{padding:18px}.main{padding-left:13px;padding-right:13px}.hero h1,.page-heading h1{font-size:30px}.actions{flex-direction:column}.settings dl{grid-template-columns:1fr}.settings dt{border-bottom:0;padding-bottom:3px}.settings dd{padding-top:0}.login{padding:28px 22px}}
        .pricing-board{padding:0;overflow:hidden}.pricing-board>.panel-head{padding:22px 24px 16px;margin-bottom:0}.pricing-board>.panel-head h2{margin-bottom:3px}.pricing-board>.panel-head p{margin:0}.pricing-batch-toolbar{display:flex;align-items:center;gap:10px;min-height:58px;padding:10px 24px;border-top:1px solid var(--line);background:#f7f9f7}.pricing-batch-toolbar>label{display:flex;align-items:center;gap:7px;font-weight:600;white-space:nowrap}.pricing-batch-toolbar input,.pricing-select-cell input{width:16px;height:16px;margin:0;accent-color:var(--deep)}.pricing-batch-toolbar>span{color:var(--muted);font-size:12px;white-space:nowrap}.pricing-batch-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-left:auto}.pricing-batch-actions button{padding:7px 11px;font-size:12px;white-space:nowrap}.pricing-excel-toolbar{display:flex;align-items:center;justify-content:flex-end;gap:10px;min-height:52px;padding:8px 24px;border-top:1px solid var(--line);background:#fff}.pricing-excel-toolbar>form{display:flex;align-items:center;gap:8px;margin:0}.pricing-excel-file{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:12px;white-space:nowrap}.pricing-excel-file input{width:min(280px,28vw);padding:5px 7px}.pricing-excel-toolbar .disabled{pointer-events:none;opacity:.48}.visually-hidden{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}.pricing-table-wrap{position:relative;overflow-x:auto}.pricing-table{min-width:1454px}.pricing-table tr[id]{scroll-margin-top:92px}.pricing-table th{white-space:nowrap}.pricing-table th,.pricing-table td{padding:12px 10px}.pricing-table tbody tr:hover{background:#fbfcfb}.pricing-table tbody tr:hover .pricing-select-cell{background:#fbfcfb}.pricing-table td{min-width:92px}.pricing-table .pricing-select-cell{position:sticky;left:0;z-index:1;min-width:44px;width:44px;text-align:center;padding-left:8px;padding-right:8px;background:#fff;box-shadow:1px 0 0 var(--line)}.pricing-table thead .pricing-select-cell{z-index:2;background:#f7f9f7}.pricing-table td:nth-child(2){min-width:105px}.pricing-table td:nth-child(3){min-width:88px}.pricing-table td:nth-child(4){min-width:92px}.pricing-table td:nth-child(5){min-width:78px}.pricing-table td:nth-child(6){min-width:130px}.pricing-table td:nth-child(7){min-width:110px}.pricing-table td:nth-child(8){min-width:88px}.pricing-table td:nth-child(9){min-width:112px}.pricing-table td:nth-child(10){min-width:235px}.pricing-table td:nth-child(11){min-width:112px}.pricing-table td:nth-child(12){min-width:130px}.pricing-table td:nth-child(13){min-width:270px}.pricing-table .image-cell img,.pricing-table .product-image-empty{width:56px;height:56px}.product-image-zoom{display:block;width:56px;height:56px;padding:0;border:0;background:transparent;cursor:zoom-in}.product-image-zoom:hover{border:0;color:inherit}.product-image-zoom:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.product-image-zoom img{display:block;object-fit:cover;border:1px solid var(--line)}.product-image-dialog{width:min(960px,calc(100vw - 40px));max-width:none;height:min(860px,calc(100vh - 40px));max-height:none;padding:0;border:1px solid #cbd5ce;border-radius:6px;background:#fff;color:var(--ink);box-shadow:0 24px 70px rgba(20,31,25,.28)}.product-image-dialog::backdrop{background:rgba(20,28,23,.72)}.product-image-dialog-frame{height:100%;display:grid;grid-template-rows:auto minmax(0,1fr)}.product-image-dialog-head{display:flex;align-items:center;justify-content:space-between;gap:20px;padding:14px 16px 13px 20px;border-bottom:1px solid var(--line)}.product-image-dialog-head span{display:block;color:var(--accent);font-size:10px;font-weight:700;letter-spacing:.12em}.product-image-dialog-head strong{display:block;max-width:min(720px,calc(100vw - 140px));overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.product-image-dialog-close{display:grid;place-items:center;width:36px;height:36px;padding:0;border-radius:4px;font-size:25px;line-height:1}.product-image-dialog-canvas{min-width:0;min-height:0;display:grid;place-items:center;padding:18px;background:#eef1ee;overflow:auto}.product-image-dialog-canvas img{display:block;max-width:100%;max-height:calc(100vh - 150px);width:auto;height:auto;object-fit:contain}.pricing-table .pricing-match-cell>small{margin-top:3px}.pricing-table .price-cell small{margin-top:3px}.pricing-table .pricing-action-cell{vertical-align:middle}.pricing-table .pricing-action-cell form{margin:0 0 7px}.pricing-table .pricing-action-cell>form:only-child{margin-bottom:0}.pricing-table .pricing-action-cell label{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:12px;white-space:nowrap}.pricing-table .pricing-action-cell input{width:110px;padding:7px 8px}.pricing-table .pricing-action-cell button{padding:7px 9px;font-size:12px;white-space:nowrap}.pricing-table .pricing-action-cell small{max-width:245px}.pricing-table .pricing-calc-form{display:flex;align-items:end;gap:6px;flex-wrap:wrap}.pricing-table .pricing-calc-form label{display:flex;flex-direction:column;align-items:stretch;gap:3px;color:var(--muted);font-size:12px;white-space:normal}.pricing-table .pricing-calc-form input{width:116px}.pricing-table .review-controls{display:flex;align-items:flex-start;gap:8px;flex-wrap:wrap}.pricing-table .review-controls>span{width:100%}.pricing-table .review-approval-form{display:grid;grid-template-columns:max-content max-content;align-items:end;gap:7px 9px}.pricing-table .review-approval-form select{width:110px;padding:7px 8px}.pricing-table .review-approval-form button{width:auto;min-width:0}.pricing-table .review-approve-button{grid-column:2;justify-self:end}.pricing-table .prepublish-controls{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.pricing-table .prepublish-controls form{margin:0}
        .rule-form.option-rule-form{grid-template-columns:1fr 1.4fr .55fr 1.2fr auto}.pricing-table{min-width:1690px}.pricing-table td:nth-child(10){min-width:170px}.pricing-table td:nth-child(11){min-width:180px}.pricing-table td:nth-child(12){min-width:135px}.pricing-table td:nth-child(13){min-width:112px}.pricing-table td:nth-child(14){min-width:130px}.pricing-table td:nth-child(15){min-width:270px}.pricing-table .pricing-category-cell select,.pricing-table .pricing-channel-cell select,.pricing-table .pricing-calc-form select{width:145px;padding:7px 8px}.pricing-table .category-review-control{display:flex;align-items:center;gap:7px;flex-wrap:wrap}.pricing-table .category-review-control select[hidden]{display:none}.pricing-table .category-edit-button{padding:5px 8px;font-size:12px}.pricing-table .cell-field{display:flex;flex-direction:column;gap:3px;color:var(--muted);font-size:12px}.pricing-table .pricing-rule-cell .rule-summary{display:block;white-space:nowrap}.pricing-table .pricing-rule-cell .recalculate-button{display:block;margin-top:8px;white-space:nowrap}.pricing-table .pricing-category-cell small,.pricing-table .pricing-rule-cell small{margin-top:4px}
        .cost-change-label{display:block;margin-top:5px;padding:3px 5px;background:#fff1e7;color:#98431d;font-size:11px;font-weight:700}.cost-change-controls{display:grid;gap:7px}.cost-change-controls>strong{color:#98431d}.cost-change-controls>small,.cost-change-review-note{color:#98431d}.cost-change-controls form{display:flex;align-items:center;gap:6px;flex-wrap:wrap}.cost-change-controls form button{margin:0}
        @media(max-width:900px){.rule-form.option-rule-form{grid-template-columns:1fr 1fr}.rule-form.option-rule-form .form-actions{grid-column:span 2}}
        @media(max-width:620px){.rule-form.option-rule-form{grid-template-columns:1fr}.rule-form.option-rule-form .form-actions{grid-column:auto}.pricing-board>.panel-head{padding:18px 18px 0;align-items:flex-start}.pricing-batch-toolbar{align-items:flex-start;flex-wrap:wrap;padding:10px 18px}.pricing-batch-actions{width:100%;justify-content:flex-start;margin-left:0;overflow-x:auto}.pricing-excel-toolbar,.pricing-excel-toolbar>form{align-items:stretch;flex-direction:column}.pricing-excel-toolbar{padding:10px 18px}.pricing-excel-toolbar>a,.pricing-excel-toolbar button{width:100%}.pricing-excel-file{align-items:stretch;flex-direction:column}.pricing-excel-file input{width:100%}.pricing-table{min-width:1690px}.pricing-table th,.pricing-table td{padding:10px 9px}.pricing-table .pricing-action-cell input{width:102px}.pricing-table .pricing-action-cell button{font-size:11px;padding:6px 8px}}
        .pricing-table .pricing-image-cell{position:sticky;left:44px;z-index:1;min-width:78px;width:78px;padding-left:10px;padding-right:10px;background:#fff;box-shadow:1px 0 0 var(--line)}.pricing-table thead th:nth-child(2){position:sticky;left:44px;z-index:3;min-width:78px;width:78px;background:#f7f9f7;box-shadow:1px 0 0 var(--line)}.pricing-table tbody tr:hover .pricing-image-cell{background:#fbfcfb}.pricing-table td:nth-child(2){min-width:78px;width:78px}.pricing-table td:nth-child(3){min-width:105px}.pricing-table td:nth-child(4){min-width:88px}.pricing-table td:nth-child(5){min-width:92px}.pricing-table td:nth-child(6){min-width:130px}.pricing-table td:nth-child(7){min-width:110px}.pricing-table td:nth-child(8){min-width:88px}.pricing-table td:nth-child(9){min-width:112px}.pricing-table td:nth-child(10){min-width:170px}.pricing-table td:nth-child(11){min-width:180px}.pricing-table td:nth-child(12){min-width:112px}.pricing-table td:nth-child(13){min-width:135px}.pricing-table td:nth-child(14){min-width:270px}.pricing-table .pricing-workflow-cell{vertical-align:middle}.pricing-table .workflow-status{margin-bottom:8px}.pricing-table .workflow-actions form{margin:0 0 7px}.pricing-table .workflow-actions>form:only-child{margin-bottom:0}.pricing-table .workflow-actions label{display:flex;align-items:center;gap:6px;color:var(--muted);font-size:12px;white-space:nowrap}.pricing-table .workflow-actions input{width:110px;padding:7px 8px}.pricing-table .workflow-actions button{padding:7px 9px;font-size:12px;white-space:nowrap}.pricing-table .workflow-actions small{max-width:245px}
        @media(max-width:620px){.pricing-table .workflow-actions input{width:102px}.pricing-table .workflow-actions button{font-size:11px;padding:6px 8px}}
        .pricing-board-tools{display:flex;align-items:center;justify-content:flex-end;gap:10px;flex-wrap:wrap;min-width:0;padding:0;border:0;background:transparent}.pricing-board-tools .compact-button{background:#fff}.pricing-table[data-resizable-columns]{table-layout:fixed;width:max-content;min-width:0;--select-column-width:44px;--image-column-width:78px}.pricing-table[data-resizable-columns] col{width:auto}.pricing-table[data-resizable-columns] th,.pricing-table[data-resizable-columns] td{width:auto;min-width:0!important;overflow-wrap:anywhere}.pricing-table[data-resizable-columns] .pricing-select-cell{width:var(--select-column-width)}.pricing-table[data-resizable-columns] .pricing-image-cell{left:var(--select-column-width);width:var(--image-column-width)}.pricing-table[data-resizable-columns] thead th:nth-child(2){left:var(--select-column-width);width:var(--image-column-width)}.pricing-table[data-resizable-columns] thead th:not(:first-child):not(:nth-child(2)){position:relative}.pricing-table .rule-summary{display:flex;flex-direction:column;gap:2px;white-space:normal}.pricing-table .rule-expression,.pricing-table .rule-raw-price{display:block;white-space:nowrap}.column-resize-handle{position:absolute;top:0;right:-4px;width:8px;height:100%;cursor:col-resize;touch-action:none;z-index:4}.column-resize-handle:hover,.column-resize-handle:focus-visible,.column-resizing .column-resize-handle{background:var(--accent);opacity:.6;outline:0}.column-resizing{cursor:col-resize!important;user-select:none}.column-resizing *{cursor:col-resize!important;user-select:none}
        .workbench-toolbar{display:flex;align-items:center;justify-content:space-between;gap:24px;background:#fff;border:1px solid var(--line);padding:12px 18px;margin-bottom:16px}.workbench-toolbar-summary{display:flex;align-items:center;gap:9px;min-width:max-content}.workbench-toolbar-summary strong{font-size:14px;font-weight:600;color:var(--deep)}.toolbar-status-dot{width:8px;height:8px;border-radius:50%;background:#4f8060;box-shadow:0 0 0 3px #edf5ef}.workbench-filter{display:flex;align-items:flex-end;justify-content:flex-end;gap:8px;margin-left:auto}.workbench-filter label{display:flex;flex-direction:column;gap:3px;color:#202421;font-size:13px;font-weight:700}.workbench-filter select{min-width:145px;padding:7px 9px;color:#202421;font-size:14px;font-weight:600}.workbench-filter button{padding:7px 12px}.pricing-pagination{display:flex;align-items:center;justify-content:flex-end;gap:12px}.pricing-pagination-bottom{min-height:58px;padding:10px 24px;border-top:1px solid var(--line);background:#f7f9f7}.pricing-pagination-top{width:100%;min-height:58px;padding:10px 24px;border-top:1px solid var(--line);border-bottom:1px solid var(--line);background:#f7f9f7;justify-content:center;gap:7px}.pricing-pagination>span:not(.button){color:var(--muted);font-size:12px;white-space:nowrap}.pagination-link{padding:6px 11px;font-size:12px}.pagination-link.disabled{cursor:not-allowed;opacity:.45;pointer-events:none}
        .workbench-search-wrap{display:flex;flex:0 1 460px;max-width:50%;min-width:0;flex-direction:column;gap:4px}.workbench-search{display:flex;align-items:flex-end;gap:8px;flex-wrap:wrap}.workbench-search label{display:flex;flex:1;min-width:230px;flex-direction:column;gap:3px;color:#202421;font-size:13px;font-weight:700}.workbench-search input{width:100%;min-width:280px;padding:7px 9px;color:#202421;font-size:14px}.workbench-search button,.workbench-search .button{padding:7px 12px;white-space:nowrap}.workbench-toolbar-note{color:var(--muted);font-size:12px;line-height:1.4}
        @media(max-width:900px){.pricing-board-tools{flex-wrap:wrap;justify-content:flex-end}.pricing-pagination-top{flex-basis:100%}.workbench-search-wrap{width:100%;max-width:none}.workbench-search{width:100%}.workbench-search label{min-width:0}.workbench-search input{min-width:0}.catalog-sync-form{align-items:flex-start;width:100%}.catalog-sync-form .sync-condition-note{text-align:left}}
        @media(max-width:620px){.pricing-board>.panel-head{flex-direction:column}.pricing-board-tools{align-items:flex-start;flex-direction:column;gap:6px;width:100%}.pricing-pagination-top{width:100%;justify-content:center;overflow-x:auto;flex-wrap:nowrap}.pricing-table[data-resizable-columns]{min-width:0}.product-image-dialog{width:calc(100vw - 20px);height:calc(100vh - 20px)}.product-image-dialog-head{padding:11px 10px 10px 14px}.product-image-dialog-canvas{padding:10px}}
        @media(max-width:900px){.workbench-toolbar{align-items:flex-start;flex-wrap:wrap}.workbench-filter{width:100%;margin-left:0}.workbench-filter label{flex:1}.workbench-filter select{width:100%}}
        @media(max-width:620px){.workbench-toolbar-summary{min-width:0;flex-wrap:wrap}.workbench-search{align-items:stretch;flex-direction:column}.workbench-search label,.workbench-search input,.workbench-search button,.workbench-search .button{width:100%}.workbench-filter{align-items:stretch;flex-direction:column}.workbench-filter label,.workbench-filter select,.workbench-filter button{width:100%}.pricing-pagination{justify-content:space-between;padding:10px 18px}.pricing-pagination>span:not(.button){text-align:center}.pagination-link{white-space:nowrap}}
        .pricing-batch-form{margin:0;padding:0;border:0;background:transparent}.pricing-batch-inline{display:flex;align-items:center;min-width:0}.pricing-batch-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px;min-width:0}.pricing-selection-toolbar{display:flex;align-items:center;justify-content:space-between;gap:18px;min-height:66px;padding:9px 24px;border-top:1px solid var(--line);background:#f7f9f7}.pricing-selection-controls{display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap}.pricing-selection-controls>label{display:flex;align-items:center;gap:7px;font-weight:600;white-space:nowrap}.pricing-selection-controls>span{color:var(--muted);font-size:12px;white-space:nowrap}.pricing-selection-controls input,.pricing-select-cell input{width:16px;height:16px;margin:0;accent-color:var(--deep)}.pricing-excel-toolbar{display:grid;grid-template-columns:repeat(3,minmax(120px,1fr));align-items:stretch;gap:8px;flex:0 1 620px;min-width:0;min-height:0;padding:0;border:0;background:transparent}.pricing-excel-toolbar>a{grid-column:1;display:flex;align-items:center;justify-content:center;min-width:0;text-align:center}.pricing-excel-toolbar>form{grid-column:2 / span 2;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));align-items:stretch;gap:8px;min-width:0;margin:0}.pricing-excel-toolbar>form button{width:100%;white-space:nowrap}.pricing-excel-file{display:flex;align-items:center;gap:7px;min-width:0;width:100%;padding:7px 9px;border:1px solid #cbd5ce;border-radius:4px;background:#fff;color:var(--ink);font-size:12px;white-space:nowrap;overflow:hidden}.pricing-excel-file span{flex:0 0 auto}.pricing-excel-file input{width:100%;min-width:0;padding:0;border:0;background:transparent;font:inherit;color:var(--muted);overflow:hidden}.pricing-excel-note{grid-column:1 / -1;color:var(--muted);font-size:11px;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.pagination-number,.pagination-current{min-width:28px;text-align:center;padding-left:7px;padding-right:7px}.pagination-current{background:var(--deep);border-color:var(--deep);color:#fff;pointer-events:none}.pagination-ellipsis{padding:0 2px;color:var(--muted);font-size:12px}.pricing-pagination{flex-wrap:wrap;gap:6px}.workbench-filter button{background:var(--deep);border-color:var(--deep);color:#fff}.catalog-sync-form{display:flex;flex-direction:column;align-items:flex-end;gap:0}.catalog-sync-form .sync-condition-note{text-align:right}.sync-condition-note{display:block;margin-top:7px;color:var(--muted);font-size:11px;line-height:1.45;max-width:560px}
        .pricing-table .pricing-column-filter{display:block;width:100%;min-width:0;max-width:100%;height:30px;margin-top:6px;padding:4px 18px 4px 6px;border:1px solid #cfd8d1;border-radius:3px;background:#fff;color:#202421;font-size:12px;font-weight:500;line-height:1.4;cursor:pointer;text-overflow:ellipsis}.pricing-table .pricing-column-filter.is-filtered{border-color:var(--deep);background:#edf5ef;color:var(--deep);font-weight:700}.pricing-table .pricing-column-filter:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
        @media(max-width:900px){.pricing-batch-inline{flex-basis:100%;justify-content:flex-end}.pricing-batch-actions{flex-wrap:wrap;justify-content:flex-end}.pricing-selection-toolbar{align-items:flex-start;flex-direction:column}.pricing-excel-toolbar{width:100%;flex-basis:auto}}
        @media(max-width:620px){.pricing-batch-inline{width:100%;justify-content:flex-start}.pricing-batch-actions{width:100%;justify-content:flex-start;overflow-x:auto}.pricing-selection-toolbar{padding:10px 18px}.pricing-excel-toolbar{grid-template-columns:1fr;width:100%}.pricing-excel-toolbar>a,.pricing-excel-toolbar>form{grid-column:1}.pricing-excel-toolbar>form{grid-template-columns:1fr}.pricing-excel-note{white-space:normal}}
        /* Desktop workspaces use the available screen; mobile rules stay independent. */
        @media(min-width:901px){.app-shell>header{padding-left:24px;padding-right:24px}.app-shell>header>nav{overflow-x:auto}.app-shell>header>nav>a{flex:0 0 auto;white-space:nowrap}.app-shell>.main{max-width:none;margin:0;padding-left:24px;padding-right:24px}.app-shell>footer{max-width:none;margin:0;padding-left:24px;padding-right:24px}}
        """
