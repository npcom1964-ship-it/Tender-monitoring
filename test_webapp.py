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


if __name__ == "__main__":
    unittest.main()
