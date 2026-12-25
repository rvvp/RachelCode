"""Regression tests for the independent merchandise workspace."""
import io
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook
from planning_center import merchandise as service, merchandise_excel as excel, init_db


class PlanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name)/"plans.db"
        service.ensure_schema(self.db)
        self.season = "2027春夏"
        service.create_season_plan(self.db, self.season, "test")
        self.item = dict(primary_category="连衣裙", category_name="女式连衣裙",
                         planned_colors_tmall=6, planned_colors_vip=4, planned_styles=None,
                         monthly_values={"6":{"唯品":4,"天猫":6}},
                         supply_band_tmall="100-150", supply_band_vip="80-120")

    def test_annual_templates(self):
        from planning_center import annual_budget as budget
        for kind in ("targets", "actuals"):
            content = budget.template(kind, 2027)
            with self.assertRaises(ValueError):
                budget.read_budget(content, kind, 2027)
            book = load_workbook(io.BytesIO(content))
            sheet = book.active
            sheet["B2"] = "店铺一"
            for col in range(5, 17):
                sheet.cell(2, col, 100)
            output = io.BytesIO()
            book.save(output)
            content = output.getvalue()
            self.assertEqual(budget.read_budget(content, kind, 2027)[0], {"店铺一":["100"]*12})
            with self.assertRaises(ValueError):
                budget.read_budget(content, kind, 2028)
            with self.assertRaises(ValueError):
                budget.read_budget(content, "actuals" if kind=="targets" else "targets", 2027)

    def test_saved_budget_exports(self):
        import json
        from planning_center import annual_budget as budget
        with self.assertRaises(ValueError):
            budget.export_saved(self.db,"targets",2027)
        data = dict(year=2027, targets={str(n):["100"]*12 for n in range(52)},
                    actuals={"店铺":[None,"0"]+["12.35"]*10}, estimates=[12])
        with service.get_connection(self.db) as db:
            db.execute("INSERT INTO annual_versions(year,payload,actor,created_at) VALUES(2027,?,?,?)",
                       (json.dumps(data),"test",service.utc_now()))
        for kind in ("targets","actuals"):
            body = budget.export_saved(self.db,kind,2027)
            records, estimates = budget.read_budget(body,kind,2027)
            self.assertEqual(records,data[kind])
            self.assertEqual(estimates,[12] if kind=="actuals" else [])
            book = load_workbook(io.BytesIO(body))
            self.assertFalse(book.active.protection.sheet)
            book.active["E2"] = 123.45
            stream = io.BytesIO()
            book.save(stream)
            edited,_ = budget.read_budget(stream.getvalue(),kind,2027)
            self.assertEqual(next(iter(edited.values()))[0],"123.45")

    def test_edit_annual_months(self):
        import json
        from planning_center import annual_budget as budget
        data = dict(year=2027,targets={"A":["100"]*12},actuals={"B":["50"]*12},estimates=[12])
        with service.get_connection(self.db) as db:
            db.execute("INSERT INTO annual_versions(year,payload,actor,created_at) VALUES(2027,?,?,?)",
                       (json.dumps(data),"test",service.utc_now()))
        form = dict(year="2027",kind="targets",version="1",**{f"m0_{j}":"100" for j in range(12)})
        with self.assertRaises(ValueError):
            budget.save_months(self.db,"test",dict(form,m0_0="-1"))
        budget.save_months(self.db,"test",dict(form,m0_0="125.50"))
        with self.assertRaises(ValueError):
            budget.save_months(self.db,"test",form)
        budget.save_months(self.db,"test",dict(form,version="2",kind="actuals",m0_0=""))
        with service.get_connection(self.db) as db:
            saved = budget.current(db,self.db,2027)
        self.assertEqual(saved["targets"]["A"][0],"125.50")
        self.assertIsNone(saved["actuals"]["B"][0])
        self.assertEqual(saved["estimates"],[12])

    def test_empty_annual_actions(self):
        import json
        from planning_center.annual_budget import annual_view
        def page(role="admin"):
            return annual_view(None, {"role":role}, {"year":"2027"}, self.db)
        empty = page()
        for kind in ("targets","actuals"):
            anchor = "budget-" + kind
            self.assertIn(f'id="{anchor}"',empty)
            self.assertIn("annual-preview#" + anchor,empty)
            preview = annual_view(None, {"role":"admin"}, dict(kind=kind,token="test",
                pending=dict(year=2027,targets={},actuals={},estimates=[])),self.db)
            self.assertIn("annual-save#" + anchor,preview)
            self.assertIn("year=2027#" + anchor,preview)
        self.assertEqual(empty.count(" disabled "),4)
        self.assertEqual(empty.count(">修改</button>"),2)
        self.assertEqual(empty.count(">导出Excel</button>"),2)
        with self.assertRaises(PermissionError):
            page("planner")
        data = dict(year=2027,targets={"A":["100"]*12},actuals={},estimates=[])
        with service.get_connection(self.db) as db:
            db.execute("INSERT INTO annual_versions(year,payload,actor,created_at) VALUES(2027,?,?,?)",
                       (json.dumps(data),"test",service.utc_now()))
        saved = page()
        self.assertEqual(saved.count(" disabled "),2)
        self.assertIn("annual-export.xlsx?kind=targets",saved)
        self.assertIn("&edit=targets",saved)
        self.assertNotIn("&edit=actuals",saved)

    def test_annual_comparison(self):
        from planning_center import annual_budget as budget
        data = dict(year=2027, estimates=[], targets={"A":["120"]*12,"B":["300"]*12},
                    actuals={"B":["300"]*12,"A":["100","0"]+[None]*10})
        page = budget.table(data,False,"")
        self.assertEqual(page.count("<th>同比</th>"),12)
        self.assertIn("+20.0%",page)
        self.assertIn("+5.0%",page.split("<tfoot>")[1])
        self.assertEqual(page.count('class="yoy">—'),11)
        self.assertNotIn("同比",budget.table(data,True,""))

    def test_roundtrip(self):
        for season in ("2027春夏","2027秋冬"):
            data = excel.build_excel(season,[self.item])
            self.assertEqual(excel.read_excel(data,season),[self.item])
            sheet = load_workbook(io.BytesIO(data)).active
            self.assertFalse(sheet.protection.sheet)
            self.assertIn("$Z$17",sheet["S18"].value)
            self.assertIn("$AH$17",sheet["AA18"].value)
            self.assertIn("$B$17",sheet["C3"].value)
            with self.assertRaises(ValueError):
                excel.read_excel(data,"2028春夏")

    def test_custom_layout_roundtrip(self):
        fields = excel.fields()
        fields[3], fields[4] = fields[4], fields[3]
        fields[6]["hidden"] = True
        fields.append({"id":34, "name":"备注"})
        layout = excel.validate_layout(fields, None)
        item = dict(self.item, custom={"34":"首批"})
        data = excel.build_excel(self.season,[item],layout)
        sheet = load_workbook(io.BytesIO(data)).active
        self.assertEqual(sheet["D2"].value,"天猫SKU")
        self.assertIn("SUM(D3,F3)",sheet["H3"].value)

    def test_empty_season_view_shows_creation_and_template_actions(self):
        from types import SimpleNamespace
        from planning_center.merchandise_web import _season_view, export_season_plan

        from planning_center.db import init_db
        source = self.db.with_name("pricing.db")
        init_db(source,seed_demo=False)
        app = SimpleNamespace(db_path=str(source))
        html = _season_view(app, {"role":"admin"}, {}, self.db)
        self.assertIn("＋新建季节", html)
        self.assertIn("下载模板", html)
        self.assertIn('id="new-season"', html)
        status = {}
        body = export_season_plan(app, lambda code, headers: status.update(code=code,headers=headers),
                                  {"role":"admin"}, {"season":"2027春夏","template":"1"}, self.db)
        self.assertEqual(status["code"],"200 OK")
        sheet = load_workbook(io.BytesIO(body[0])).active
        self.assertEqual(sheet["A1"].value,"2027春夏 马天奴红标商品企划")

    def test_invalid_inputs(self):
        for column,value in [(4,9),(5,-1),(6,12),(10,0.5),(33,99)]:
            row = excel.inputs(self.item,self.season)+[None]*8
            row[column] = value
            with self.assertRaises(ValueError):
                excel.parse_rows([row],self.season)
        row = excel.inputs(self.item,self.season)+[None]*8
        row[6]=2
        with self.assertRaisesRegex(ValueError,"同款"):
            excel.parse_rows([row],self.season,True)

    def test_tracking_from_review_submission(self):
        import sqlite3
        audit = self.db.with_name("pricing.db")
        with sqlite3.connect(audit) as db:
            db.executescript("""
                CREATE TABLE source_products(id,style_code,season_year);
                CREATE TABLE pricing_records(id,source_product_id,created_at,status,category,channel,cost,launch_price);
                CREATE TABLE price_bands(id,sort_order,enabled,label,lower_bound,upper_bound);
                INSERT INTO price_bands VALUES(1,1,1,'低',NULL,300),(2,2,1,'高',300,NULL);
                INSERT INTO source_products VALUES(1,'ABC','2027春夏'),(2,'ABC','2027春夏'),
                    (3,'VYS1','2027春夏'),(4,'VYS2','2027秋冬'),(5,'VYS3','2027春夏');
            """)
            for i,status in enumerate(['review_pending','confirmed','published','published','review_pending','suggested'],1):
                price = 299 if i == 1 else 599
                channel = {1:"天猫官",2:"唯品",3:"同款",4:"天猫奥",5:"唯品",6:"天猫"}[i]
                db.execute("INSERT INTO pricing_records VALUES(?,?,?,?,'连衣裙',?,150,?)",(i,min(i,5),i,status,channel,price))
        for rev,styles,count in [(0,None,3),(1,5,2)]:
            service.save_revision(self.db,self.season,rev,"test",items=[dict(self.item,planned_styles=styles)])
            row = service.category_progress(self.db,self.season,audit)["progress"][0]
            self.assertEqual((row["actual_styles"],row["actual_colors"]),(2,3))
            self.assertEqual(row["completed_basis"],count)
            self.assertEqual(row["completion_rate"],count/(styles or 10))
            self.assertEqual(row["cost_distribution"],[3,0,0,0,0])
            self.assertEqual(row["launch_distribution"],[1,0,2,0,0])
            self.assertEqual(row["channel_distribution"],[2,2])

        from types import SimpleNamespace
        from planning_center.merchandise_web import _tracking_view
        page = _tracking_view(SimpleNamespace(db_path=audit), {}, {}, self.db)
        self.assertEqual(page.count("scope='colgroup'"), 3)
        self.assertIn('name="season" onchange="this.form.submit()"', page)
        self.assertIn('class="tracking-actions"', page)
        self.assertIn("tracking.xlsx?season=", page)
        self.assertEqual(page.count("<td>"), 18)
        self.assertIn("渠道划分（款色数）", page)
        self.assertLess(page.index("天猫</th>"), page.index("唯品</th>"))
        self.assertLess(page.index("唯品</th>"), page.index("150以下</th>"))
        self.assertIn("1201以上",page)
        self.assertIn("<small class='band-share'> / 33%</small>", page)
        self.assertIn("<small class='band-share'> / 67%</small>", page)
        report = excel.build_tracking(service.category_progress(self.db, self.season, audit))
        sheet = load_workbook(io.BytesIO(report)).active
        self.assertEqual((sheet["H3"].value, sheet["I3"].value), (2,2))
        self.assertAlmostEqual(sheet["P3"].value, 1/3)
        self.assertAlmostEqual(sheet["T3"].value, 2/3)
        self.assertFalse(sheet.protection.sheet)
        self.assertIn("上新价格带比例为各价格带款色数占本品类上新价格带款色总数", page)
        self.assertIn("完成进度(款色数)", page)
        self.assertIn("二级品类", page)
        self.assertIn("<td>3 / 10</td>", page)
        self.assertIn("款数完成率 40.0%", page)
        self.assertIn("<th>3 / 10</th><th>30.0%</th><th>2</th><th>3</th>", page)
        self.assertIn("<th>2</th><th>2</th><th>3</th><th>0</th><th>0</th><th>0</th>", page)
        self.assertIn("<th>1<small class='band-share'> / 33%</small></th>", page)
        self.assertIn("<th>2<small class='band-share'> / 67%</small></th>", page)
        self.assertEqual((sheet["C4"].value, sheet["D4"].value, sheet["E4"].value,
                          sheet["F4"].value, sheet["H4"].value, sheet["I4"].value),
                         (5, 2, 10, 3, 2, 2))
        self.assertEqual([sheet.cell(4, col).value for col in range(10, 15)], [3, 0, 0, 0, 0])
        self.assertEqual([sheet.cell(4, col).value for col in (15, 17, 19, 21, 23)], [1, 0, 2, 0, 0])
        self.assertAlmostEqual(sheet["P4"].value, 1 / 3)
        self.assertAlmostEqual(sheet["T4"].value, 2 / 3)
        other = dict(self.item, primary_category="外套", category_name="女式外套",
                     planned_colors_tmall=30, planned_colors_vip=0)
        service.save_revision(self.db,self.season,2,"test",items=[self.item,other])
        page = _tracking_view(SimpleNamespace(db_path=audit), {}, {}, self.db)
        self.assertIn("<th>3 / 40</th><th>7.5%</th>", page)

    def test_price_band_limits(self):
        for limits in (service.COST_LIMITS, service.LAUNCH_LIMITS):
            rows = [{"v":v+d} for v in limits for d in (0,0.01)]
            self.assertEqual(service.band_counts(rows,"v",limits),[1,2,2,2,1])

    def test_history_and_tracking(self):
        audit = self.db.with_name("review.db")
        init_db(audit)
        def save(rev, **kw):
            service.save_revision(self.db,self.season,rev,"demo",**kw)
        def progress():
            return service.category_progress(self.db,self.season,audit)
        save(0,items=[self.item])
        self.assertEqual(progress()["progress"][0]["planned_basis"],10)
        with self.assertRaises(ValueError):
            save(0,items=[self.item])
        save(1,items=[dict(self.item,planned_styles=5)])
        self.assertEqual(progress()["progress"][0]["planned_basis"],5)
        self.assertEqual(service.get_season_plan(self.db,self.season,1)["items"],[self.item])

    def test_channel_order_and_old_template(self):
        book = load_workbook(io.BytesIO(excel.build_excel(self.season,[self.item])))
        sheet = book.active
        self.assertEqual((sheet["K1"].value,sheet["S1"].value),("天猫上新计划","唯品上新计划"))
        self.assertEqual((sheet["Q3"].value,sheet["Y3"].value),(6,4))
        self.assertEqual(sheet.column_dimensions["K"].width,6)
        self.assertEqual(sheet.column_dimensions["R"].width,9)
        for a,b in [("K1","S1"),("Q3","Y3")]:
            sheet[a].value,sheet[b].value = sheet[b].value,sheet[a].value
        stream = io.BytesIO()
        book.save(stream)
        self.assertEqual(excel.read_excel(stream.getvalue(),self.season),[self.item])
