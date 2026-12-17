# -*- coding: utf-8 -*-
import unittest
from pathlib import Path
from unittest.mock import patch

from webui.app import create_app
import webui.app as webui_app


class WebUiPlusImportTests(unittest.TestCase):
    def setUp(self):
        with webui_app._PLUS_IMPORT_LOCK:
            webui_app._PLUS_IMPORT_STATE.update({
                "running": False,
                "started_at": None,
                "finished_at": None,
                "results": [],
                "summary": None,
                "error": None,
            })
        self.client = create_app(auth_code="test-auth").test_client()
        self.client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"

    def test_preview_rejects_empty_text(self):
        response = self.client.post("/api/plus-import/preview", json={"text": ""})
        self.assertEqual(response.status_code, 400)

    @patch("core.plus_pool_import.run_plus_pool_import")
    def test_preview_returns_summary(self, run_mock):
        run_mock.return_value = {
            "dry_run": True,
            "group": {"id": 2, "name": "GPT PLUS号池", "platform": "openai"},
            "total": 1,
            "counts": {"would_create": 1},
            "results": [{"email": "a@example.com", "action": "would_create", "message": "", "account_id": None}],
        }
        response = self.client.post(
            "/api/plus-import/preview",
            json={"text": "a@example.com----pw----JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["summary"]["counts"]["would_create"], 1)
        run_mock.assert_called_once()
        self.assertTrue(run_mock.call_args.kwargs["dry_run"])

    def test_run_rejects_no_valid_accounts(self):
        response = self.client.post("/api/plus-import/run", json={"text": "not a line"})
        self.assertEqual(response.status_code, 400)

    def test_status_endpoint(self):
        response = self.client.get("/api/plus-import/status")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["running"])

    def test_templates_have_plus_import_entry(self):
        index_html = Path("webui/templates/index.html").read_text(encoding="utf-8")
        self.assertIn('href="/plus-import"', index_html)
        page_html = Path("webui/templates/plus_import.html").read_text(encoding="utf-8")
        self.assertIn("btnPlusImportPreview", page_html)

    def test_plus_import_page_serves(self):
        response = self.client.get("/plus-import")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Plus 账号导入", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
