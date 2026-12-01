import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from dotenv import dotenv_values

import agent
import test_agent
import webapp


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.patches = [
            patch.object(webapp, "CONFIG_PATH", root / "config.json"),
            patch.object(webapp, "ENV_PATH", root / ".env"),
            patch.object(webapp, "STATE_PATH", root / "state.sqlite3"),
            patch.dict(os.environ, {}, clear=True),
        ]
        for item in self.patches:
            item.start()
        webapp.CONFIG_PATH.write_text(json.dumps(test_agent.config()), encoding="utf-8")
        self.server = webapp.create_server(0)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.headers = {"Origin": self.base}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        for item in reversed(self.patches):
            item.stop()
        self.directory.cleanup()

    def post(self, path, payload, headers=None):
        return requests.post(self.base + path, json=payload, headers=self.headers if headers is None else headers, timeout=5)

    def test_load_page_empty_results_and_settings(self):
        page = requests.get(self.base + "/", timeout=5)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Мониторинг закупок", page.text)
        self.assertEqual(requests.get(self.base + "/api/results", timeout=5).json()["results"], [])
        settings = requests.get(self.base + "/api/settings", timeout=5).json()
        self.assertEqual(settings["config"]["search_terms"], ["компьютер"])
        self.assertFalse(settings["has_api_key"])

    def test_save_settings_and_key_without_exposing_it(self):
        body = {"config": {"search_terms": ["ноутбук"], "business_description": "Поставляем технику"}, "api_key": "my-secret-key"}
        self.assertEqual(self.post("/api/settings", body).status_code, 200)
        self.assertEqual(json.loads(webapp.CONFIG_PATH.read_text(encoding="utf-8"))["search_terms"], ["ноутбук"])
        self.assertEqual(dotenv_values(webapp.ENV_PATH)["DEEPSEEK_API_KEY"], "my-secret-key")
        response = requests.get(self.base + "/api/settings", timeout=5)
        self.assertTrue(response.json()["has_api_key"])
        self.assertNotIn("my-secret-key", response.text)
        self.assertEqual(self.post("/api/settings", {"config": {}, "api_key": ""}).status_code, 200)
        self.assertEqual(dotenv_values(webapp.ENV_PATH)["DEEPSEEK_API_KEY"], "my-secret-key")

    def test_model_can_be_selected_without_changing_key(self):
        webapp.ENV_PATH.write_text("DEEPSEEK_API_KEY=test-key\n", encoding="utf-8")
        response = self.post("/api/settings", {"config": {"llm_model": "deepseek-v4-pro"}, "api_key": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(requests.get(self.base + "/api/settings", timeout=5).json()["config"]["llm_model"], "deepseek-v4-pro")
        self.assertEqual(dotenv_values(webapp.ENV_PATH)["DEEPSEEK_API_KEY"], "test-key")

    def test_invalid_settings_do_not_change_existing_data(self):
        before = webapp.CONFIG_PATH.read_text(encoding="utf-8")
        response = self.post("/api/settings", {"config": {"min_price_rub": 20, "max_price_rub": 10}, "api_key": "secret"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(webapp.CONFIG_PATH.read_text(encoding="utf-8"), before)
        self.assertFalse(webapp.ENV_PATH.exists())

    def test_rejects_foreign_origin_wrong_host_and_non_json(self):
        data = {"config": {}, "api_key": "secret"}
        self.assertEqual(self.post("/api/settings", data, {"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.post("/api/settings", data, {}).status_code, 403)
        self.assertEqual(requests.get(self.base + "/api/settings", headers={"Host": "evil.example"}, timeout=5).status_code, 403)
        self.assertEqual(requests.post(self.base + "/api/settings", data="{}", headers=self.headers, timeout=5).status_code, 403)
        self.assertFalse(webapp.ENV_PATH.exists())

    def test_start_requires_key(self):
        response = self.post("/api/run", {})
        self.assertEqual(response.status_code, 400)
        self.assertIn("ключ", response.json()["error"].lower())

    def test_background_run_and_local_results(self):
        tender = agent.parse_page(test_agent.CARD)[0]
        assessment = {"decision": "relevant", "confidence": 0.9, "reason": "Подходит"}
        with contextlib.closing(agent.open_state(webapp.STATE_PATH)) as connection:
            connection.execute("INSERT INTO results VALUES (?, ?, ?, ?)", (tender["number"], json.dumps(tender), json.dumps(assessment), "2026-11-14T00:00:00"))
            connection.execute("INSERT INTO processed VALUES (?, ?, ?)", (tender["number"], agent.fingerprint(tender, test_agent.config()), "relevant"))
            connection.commit()
        self.assertEqual(requests.get(self.base + "/api/results", timeout=5).json()["results"][0]["tender"]["number"], "123")
        webapp.ENV_PATH.write_text("DEEPSEEK_API_KEY=test\n", encoding="utf-8")
        process = Mock()
        process.stdout = io.StringIO("Проверено кандидатов: 1; сохранено предложений: 1.\n")
        process.wait.return_value = 0
        finished = threading.Event()
        original = self.server.job.monitor
        def monitor(p):
            original(p)
            finished.set()
        with patch.object(webapp.subprocess, "Popen", return_value=process) as popen, patch.object(self.server.job, "monitor", side_effect=monitor):
            self.assertEqual(self.post("/api/run", {}).status_code, 202)
            self.assertTrue(finished.wait(3))
            popen.assert_called_once()
            self.assertEqual(requests.get(self.base + "/api/status", timeout=5).json()["message"], "Проверка завершена")

    def test_run_warning_remains_visible_after_completion(self):
        job = webapp.Job()
        process = Mock()
        process.stdout = io.StringIO("Внимание: достигнут лимит оценок.\nПроверено кандидатов: 2.\n")
        process.wait.return_value = 0
        job.monitor(process)
        self.assertEqual(job.status()["warning"], "Внимание: достигнут лимит оценок.")
        self.assertEqual(job.status()["message"], "Проверка завершена")

    def test_results_follow_current_criteria_and_hide_outdated_assessments(self):
        tender = agent.parse_page(test_agent.CARD)[0]
        with contextlib.closing(agent.open_state(webapp.STATE_PATH)) as connection:
            connection.execute("INSERT INTO results VALUES (?, ?, ?, ?)", (tender["number"], json.dumps(tender), json.dumps({"decision": "relevant", "confidence": 0.9, "reason": "OK"}), "2026-11-14"))
            connection.execute("INSERT INTO processed VALUES (?, ?, ?)", (tender["number"], agent.fingerprint(tender, test_agent.config()), "relevant"))
            connection.commit()
        self.assertEqual(len(webapp.load_results()), 1)
        webapp.CONFIG_PATH.write_text(json.dumps(test_agent.config(max_price_rub=1000)), encoding="utf-8")
        self.assertEqual(webapp.load_results(), [])
        webapp.CONFIG_PATH.write_text(json.dumps(test_agent.config(business_description="Другой профиль")), encoding="utf-8")
        self.assertEqual(webapp.load_results(), [])

    def test_settings_locked_while_running(self):
        self.server.job.running = True
        self.assertEqual(self.post("/api/settings", {"config": {}, "api_key": ""}).status_code, 400)
        self.assertEqual(self.post("/api/run", {}).status_code, 400)
        self.server.job.running = False

    def test_export_clears_basket_after_success(self):
        tender = agent.parse_page(test_agent.CARD)[0]
        assessment = {"decision": "relevant", "confidence": 0.9, "reason": "OK"}
        with contextlib.closing(webapp._basket_connection()) as connection, connection:
            connection.execute(
                "INSERT INTO basket (number, tender, assessment, status, note, added_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tender["number"], json.dumps(tender), json.dumps(assessment), "analysis", "", "2026-11-30", "2026-11-30"),
            )

        export_tmp = Path(self.directory.name) / "exports"
        export_tmp.mkdir()

        with patch.object(webapp, "EXPORT_DIR", export_tmp), patch.object(
            webapp, "_documentation", return_value=[]
        ):
            result = webapp.export_basket()

        with contextlib.closing(webapp._basket_connection()) as connection:
            count = connection.execute("SELECT COUNT(*) FROM basket").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertTrue(Path(result["zip"]).exists())


class DocumentationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        (self.root / ".env").write_text("", encoding="utf-8")
        self.patches = [
            patch.object(webapp, "ENV_PATH", self.root / ".env"),
            patch.dict(os.environ, {"ROSTENDER_API_KEY": "key"}, clear=True),
        ]
        for item in self.patches:
            item.start()
        self.docs = self.root / "docs"
        self.docs.mkdir()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.directory.cleanup()

    def test_document_entries_understands_archive_items_and_plain_links(self):
        entries = webapp._document_entries({
            "archive": "https://files/archive",
            "items": [
                {"title": "Обоснование", "extension": "pdf", "link": "https://files/a"},
                {"title": "Смета.xlsx", "link": "https://files/b"},
                "https://files/c.docx",
            ],
        })
        names = [entry["name"] for entry in entries]
        self.assertEqual(names[0], "documents.zip")
        self.assertTrue(entries[0]["archive"])
        self.assertFalse(entries[1]["archive"])
        self.assertIn("Обоснование.pdf", names)
        self.assertIn("Смета.xlsx", names)
        self.assertIn("c.docx", names)

    def test_empty_documentation_leaves_no_folder_and_keeps_card_link(self):
        tender = {"number": "123", "platform": "rostender", "url": "https://rostender.info/1"}
        card = {"url": tender["url"], "files": {"items": [{"title": "x", "extension": "pdf", "link": "https://files/x"}]}}
        with patch.object(webapp.rostender, "fetch_rostender_tender_by_id", return_value=card), \
                patch.object(webapp.rostender, "download_file", return_value=False):
            records = webapp._documentation(tender, self.docs, requests.Session())
        self.assertFalse((self.docs / "123").exists())
        self.assertEqual(records, [{"number": "123", "file": "", "source": tender["url"]}])

    def test_downloaded_file_creates_folder(self):
        tender = {"number": "123", "platform": "rostender", "url": "https://rostender.info/1"}
        card = {"url": tender["url"], "files": {"items": [{"title": "Документ", "extension": "pdf", "link": "https://files/x"}]}}

        def fake_download(url, path, timeout=120):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"%PDF")
            return True

        with patch.object(webapp.rostender, "fetch_rostender_tender_by_id", return_value=card), \
                patch.object(webapp.rostender, "download_file", side_effect=fake_download):
            records = webapp._documentation(tender, self.docs, requests.Session())
        self.assertTrue((self.docs / "123" / "Документ.pdf").exists())
        self.assertEqual(records[0]["file"], "Документ.pdf")

    def test_archive_is_fallback_when_items_fail(self):
        tender = {"number": "123", "platform": "rostender", "url": "https://rostender.info/1"}
        card = {"url": tender["url"], "files": {
            "archive": "https://files/archive",
            "items": [{"title": "Документ", "extension": "pdf", "link": "https://files/x"}],
        }}
        requested = []

        def fake_download(url, path, timeout=120):
            requested.append(url)
            if url == "https://files/archive":
                path.write_bytes(b"PK")
                return True
            return False

        with patch.object(webapp.rostender, "fetch_rostender_tender_by_id", return_value=card), \
                patch.object(webapp.rostender, "download_file", side_effect=fake_download):
            records = webapp._documentation(tender, self.docs, requests.Session())
        self.assertEqual(records, [{"number": "123", "file": "documents.zip", "source": "https://files/archive"}])
        self.assertEqual(requested, ["https://files/x", "https://files/archive"])

    def test_archive_is_skipped_when_items_downloaded(self):
        tender = {"number": "123", "platform": "rostender", "url": "https://rostender.info/1"}
        card = {"url": tender["url"], "files": {
            "archive": "https://files/archive",
            "items": [{"title": "Первый", "extension": "pdf", "link": "https://files/a"},
                      {"title": "Второй", "extension": "docx", "link": "https://files/b"}],
        }}
        requested = []

        def fake_download(url, path, timeout=120):
            requested.append(url)
            path.write_bytes(b"data")
            return True

        with patch.object(webapp.rostender, "fetch_rostender_tender_by_id", return_value=card), \
                patch.object(webapp.rostender, "download_file", side_effect=fake_download):
            records = webapp._documentation(tender, self.docs, requests.Session())
        self.assertEqual(requested, ["https://files/a", "https://files/b"])
        self.assertEqual([record["file"] for record in records], ["Первый.pdf", "Второй.docx"])
        self.assertFalse((self.docs / "123" / "documents.zip").exists())


if __name__ == "__main__":
    unittest.main()
