"""用模板和源码默认值检查新旧 WebUI，不读取本机账号，也不提交真实配置。"""
import os
import unittest
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

from webui import config_editor


ROOT = Path(__file__).resolve().parents[1]


class LinkProviderTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", pw.chromium.executable_path)
        if not Path(executable).exists():
            raise unittest.SkipTest("未安装 Playwright Chromium")
        cls.browser = pw.chromium.launch(executable_path=executable)
        cls.addClassCleanup(cls.browser.close)

    def open_config(self, template):
        env = Environment(loader=FileSystemLoader(ROOT / "webui/templates"), autoescape=True)
        html = env.get_template(template).render()
        fields = []
        for f in config_editor.EDITABLE_FIELDS:
            if f["group"] == "提链":
                source = (ROOT / "config" / f["file"]).read_text(encoding="utf-8")
                value = config_editor._parse_value_from_source(source, f["key"], f["type"])
                fields.append(dict(f, value=value))
        self.saved = {}
        self.balance_queries = 0

        def respond(route):
            req = route.request
            if req.resource_type == "document":
                return route.fulfill(content_type="text/html; charset=utf-8", body=html)
            if req.url.endswith("/api/config"):
                if req.method == "GET":
                    return route.fulfill(json=fields)
                self.saved.update(req.post_data_json["updates"])
                return route.fulfill(json={"ok": True, "reloaded": True})
            if "/api/extract-link/lumen-flow/status" in req.url:
                return route.fulfill(json={"provider": "pix", "link_type": "pix", "provider_label": "Colorarr PIX"})
            if req.url.endswith("/api/accounts/extract-link-batch/preview"):
                self.preview_body = req.post_data_json
                return route.fulfill(json={"total_count": 2})
            if req.url.endswith("/api/extract-link/cdk"):
                self.balance_queries += 1
                return route.fulfill(json={"provider": "pix", "remaining": 0})
            route.fulfill(json={})

        page = self.browser.new_page(viewport={"width": 1440, "height": 1000})
        self.addCleanup(page.close)
        page.set_default_timeout(5000)
        page.route("**/*", respond)
        page.add_init_script("localStorage.setItem('gpt_console_active_tab', 'config')")
        page.goto("http://webui.test/")
        page.locator("[data-link-tab].active").wait_for()
        return page

    def test_batch_shows_pix_balance_only_on_request(self):
        page = self.open_config("index.html")
        page.locator('[data-tab="accounts"]').click()
        # 从其他服务切到 PIX 后，隐藏的旧输入不能阻止提交。
        page.locator('#ebGenericWorkers').evaluate("el => el.value = '17'")
        page.locator('#ebLumenMaxConcurrent').evaluate("el => el.value = '101'")
        page.locator('#btnBatchExtractLinks').click()
        page.locator('#ebBtnConfirmStart:enabled').wait_for()
        self.assertEqual(page.locator('#ebProviderBadge').inner_text(), "Colorarr PIX")
        self.assertTrue(page.locator('#ebLumenOptionsBox').is_hidden())
        self.assertTrue(page.locator('#ebGenericWorkersBox').is_hidden())
        self.assertTrue(page.locator('#extractBatchStartDialog form').evaluate("form => form.checkValidity()"))
        self.assertNotIn("workers", self.preview_body)
        self.assertIn("每批最多 500", page.locator("#ebServiceStatusBox").inner_text())
        self.assertEqual(self.balance_queries, 0)
        page.get_by_role("button", name="查询 PIX 余量").click()
        page.get_by_text("剩余 0 次", exact=True).wait_for()
        self.assertEqual(self.balance_queries, 1)

    def test_tabs_preserve_drafts_and_only_select_changes_provider(self):
        for template in ("index.html", "index_legacy.html"):
            with self.subTest(template=template):
                page = self.open_config(template)
                provider = page.locator('[data-key="LINK_PROVIDER"]')
                tabs = page.locator("[data-link-tab]")
                self.assertEqual(tabs.count(), 4)
                self.assertEqual(page.locator("[data-link-tab].active").get_attribute("data-link-tab"), "cdk")
                page.locator('[data-key="EXTRACT_LINK_CDK"]').fill("old-service")
                page.locator('[data-link-tab="pix"]').click()
                self.assertEqual(provider.input_value(), "cdk")
                self.assertEqual(page.locator('[data-key="EXTRACT_LINK_CDK"]').count(), 0)
                pix = page.locator('[data-key="PIX_CDK"]')
                self.assertEqual(pix.get_attribute("type"), "password")
                pix.fill("EXT-DRAFT")
                page.locator('[data-link-tab="pix"]').press("ArrowRight")
                page.locator('[data-key="NERVER_UPI_PROXY_POOL"]').fill("proxy-1\nproxy-2")
                page.locator('[data-link-tab="lumen_flow"]').click()
                self.assertTrue(page.locator('[data-key="LUMEN_FLOW_CDK"]').is_visible())
                provider.select_option("pix")
                self.assertEqual(pix.input_value(), "EXT-DRAFT")
                self.assertTrue(page.locator('[data-key="EXTRACT_LINK_WORKERS"]').is_visible())
                page.set_viewport_size({"width": 600, "height": 844})
                self.assertGreaterEqual(pix.bounding_box()["width"], 220)
                # 更窄时沿用原页面侧栏，检查提链控件不超出可用区域。
                page.set_viewport_size({"width": 390, "height": 844})
                self.assertLessEqual(pix.bounding_box()["x"] + pix.bounding_box()["width"], 390)
                for tab in tabs.all():
                    self.assertTrue(tab.is_visible())
                    self.assertLessEqual(tab.bounding_box()["x"] + tab.bounding_box()["width"], 390)
                with page.expect_response(lambda r: r.url.endswith("/api/config") and r.request.method == "POST"):
                    page.locator('#btnSaveConfig, [data-config-section="提链"] [data-save-config-v2]').click()
                self.assertEqual(self.saved["LINK_PROVIDER"], "pix")
                self.assertEqual(self.saved["PIX_CDK"], "EXT-DRAFT")
                self.assertEqual(self.saved["EXTRACT_LINK_CDK"], "old-service")
                self.assertEqual(self.saved["NERVER_UPI_PROXY_POOL"], ["proxy-1", "proxy-2"])
