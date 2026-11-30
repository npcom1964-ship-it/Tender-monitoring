import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import agent


CARD = """
<div class="search-results__total">1 запись</div>
<div class="search-registry-entrys-block">
  <div class="search-registry-entry-block">
    <div class="registry-entry__header-top__title">44-ФЗ Аукцион</div>
    <div class="registry-entry__header-mid__number"><a href="/epz/order/view.html?regNumber=123">№ 123</a></div>
    <div class="registry-entry__header-mid__title">Подача заявок</div>
    <div class="registry-entry__body-block">
      <div class="registry-entry__body-title">Объект закупки</div>
      <div class="registry-entry__body-value">Поставка <span>компьютер</span>ного оборудования</div>
    </div>
    <div class="registry-entry__body-block">
      <div class="registry-entry__body-title">Заказчик</div>
      <div class="registry-entry__body-href"><a>Школа</a></div>
    </div>
    <div class="price-block__title">Начальная цена</div>
    <div class="price-block__value">2 031 333,33 ₽</div>
    <div class="data-block__title">Обновлено</div><div class="data-block__value">13.11.2026</div>
    <div class="data-block__title">Окончание подачи заявок</div><div class="data-block__value">23.11.2036</div>
  </div>
</div>
"""


def config(**changes):
    result = {
        "search_terms": ["компьютер"],
        "business_description": "Поставляем компьютеры",
        "exclude_words": [],
        "min_price_rub": None,
        "max_price_rub": None,
        "max_pages_per_query": 1,
        "max_assessments_per_run": 20,
        "llm_model": "deepseek-flash",
        "irrelevant_confidence": 0.8,
    }
    result.update(changes)
    return result


class ParserTests(unittest.TestCase):
    def test_parse_card_preserves_russian_text_and_price(self):
        tender = agent.parse_page(CARD)[0]
        self.assertEqual(tender["number"], "123")
        self.assertEqual(tender["title"], "Поставка компьютерного оборудования")
        self.assertEqual(tender["price_rub"], "2031333.33")
        self.assertEqual(tender["deadline"], "23.11.2036")
        self.assertEqual(tender["customer"], "Школа")
        self.assertEqual(tender["url"], "https://zakupki.gov.ru/epz/order/view.html?regNumber=123")

    def test_unknown_currency_and_price_labels_are_not_assumed_rubles(self):
        self.assertIsNone(agent.parse_price("1 000,00 USD"))
        self.assertIsNone(agent.parse_page(CARD.replace("Начальная цена", "Цена за единицу"))[0]["price_rub"])

    def test_no_results_and_last_page(self):
        page = '<div class="search-results__total">0 записей</div><div class="search-registry-entrys-block"></div>'
        self.assertEqual(agent.parse_page(page), [])
        last = page.replace("0 записей", "50 записей")
        self.assertEqual(agent.parse_page(last, page=2), [])
        with self.assertRaises(ValueError):
            agent.parse_page(last)

    def test_unexpected_page_or_broken_card_fails_loudly(self):
        with self.assertRaises(ValueError):
            agent.parse_page("<html>Access denied</html>")
        with self.assertRaises(ValueError):
            agent.parse_page(CARD.replace("№ 123", "без номера"))

    def test_links_cannot_leave_eis(self):
        with self.assertRaises(ValueError):
            agent.parse_page(CARD.replace("/epz/order/view.html?regNumber=123", "https://evil.example/view"))
        with self.assertRaises(ValueError):
            agent.official_url("https://zakupki.gov.ru.evil.example/view")


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.tender = agent.parse_page(CARD)[0]
        self.today = date(2026, 11, 14)

    def test_price_and_exclusion_filters(self):
        self.assertTrue(agent.eligible(self.tender, config(min_price_rub=Decimal("1000000")), self.today))
        self.assertFalse(agent.eligible(self.tender, config(max_price_rub=Decimal("1000000")), self.today))
        self.assertFalse(agent.eligible(self.tender, config(exclude_words=["компьютер"]), self.today))

    def test_unknown_price_is_kept_for_review(self):
        self.tender["price_rub"] = None
        self.assertTrue(agent.eligible(self.tender, config(min_price_rub=Decimal("1000000")), self.today))

    def test_completed_and_expired_are_filtered(self):
        self.tender["status"] = "Закупка завершена"
        self.assertFalse(agent.eligible(self.tender, config(), self.today))
        self.tender["status"] = "Подача заявок"
        self.tender["deadline"] = "13.11.2026"
        self.assertFalse(agent.eligible(self.tender, config(), self.today))
        self.tender["deadline"] = "14.11.2026"
        self.assertTrue(agent.eligible(self.tender, config(), self.today))

    def test_config_validates_required_fields_and_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"search_terms": ["x"]}), encoding="utf-8")
            self.assertEqual(agent.read_config(path, dry_run=True)["business_description"], "")
            with self.assertRaises(ValueError):
                agent.read_config(path)
            path.write_text(json.dumps({"search_terms": ["x"], "business_description": "x", "min_price_rub": 2, "max_price_rub": 1}), encoding="utf-8")
            with self.assertRaises(ValueError):
                agent.read_config(path)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tender = agent.parse_page(CARD)[0]
        self.secrets = {"DEEPSEEK_API_KEY": "secret-key"}
        self.result = {"decision": "relevant", "confidence": 0.95, "reason": "Подходит"}

    def test_dry_run_does_not_call_model_or_create_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess") as assess, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            agent.run(config(), True, {}, path)
            self.assertFalse(path.exists())
            assess.assert_not_called()

    def test_success_is_saved_once_and_reassessed_when_config_changes(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", side_effect=lambda *args: self.result.copy()) as assess, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            agent.run(config(), False, self.secrets, path)
            agent.run(config(), False, self.secrets, path)
            self.assertEqual(assess.call_count, 1)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                rows = connection.execute("SELECT tender, assessment FROM results").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(json.loads(rows[0][0])["number"], "123")
                self.assertEqual(json.loads(rows[0][1])["decision"], "relevant")
            agent.run(config(business_description="Другой профиль"), False, self.secrets, path)
            agent.run(config(llm_model="deepseek-v4-pro"), False, self.secrets, path)
            self.assertEqual(assess.call_count, 3)

    def test_legacy_relevant_result_is_reassessed_and_saved(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", return_value=self.result.copy()) as assess, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            with contextlib.closing(sqlite3.connect(path)) as connection:
                connection.execute("CREATE TABLE processed (number TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, decision TEXT NOT NULL)")
                connection.execute("INSERT INTO processed VALUES (?, ?, ?)", (self.tender["number"], agent.fingerprint(self.tender, config()), "relevant"))
                connection.commit()
            agent.run(config(), False, self.secrets, path)
            assess.assert_called_once()
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 1)

    def test_main_requires_deepseek_api_key(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True), patch.object(agent, "load_dotenv"), patch.object(agent, "run") as run, contextlib.redirect_stderr(io.StringIO()) as errors:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config()), encoding="utf-8")
            self.assertEqual(agent.main(["--config", str(path)]), 1)
            self.assertIn("DEEPSEEK_API_KEY", errors.getvalue())
            run.assert_not_called()

    def test_failed_assessment_is_not_marked_processed(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", side_effect=RuntimeError("failed")), contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            with self.assertRaises(RuntimeError):
                agent.run(config(), False, self.secrets, path)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM processed").fetchone()[0], 0)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_uncertain_rejection_is_saved_for_review(self):
        assessment = {"decision": "irrelevant", "confidence": 0.3, "reason": "Не уверен"}
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", return_value=assessment), contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            agent.run(config(), False, self.secrets, path)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(json.loads(connection.execute("SELECT assessment FROM results").fetchone()[0])["decision"], "uncertain")

    def test_missing_title_does_not_get_sent_to_llm(self):
        self.tender["title"] = ""
        session = Mock()
        result = agent.assess(session, self.tender, config(), "secret")
        self.assertEqual(result["decision"], "uncertain")
        session.post.assert_not_called()

    def test_valid_model_response_and_request(self):
        session = Mock()
        response = session.post.return_value
        response.status_code = 200
        response.json.return_value = {"choices": [{"message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        result = agent.assess(session, self.tender, config(), "secret")
        self.assertEqual(result["decision"], "relevant")
        self.assertEqual(session.post.call_args.args[0], "https://api.deepseek.com/chat/completions")
        self.assertEqual(session.post.call_args.kwargs["headers"]["Authorization"], "Bearer secret")
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payload)
        self.assertNotIn("do_sample", payload)

    def test_deepseek_rate_limit_respects_retry_after_and_retries(self):
        session = Mock()
        limited = Mock(status_code=429, headers={"Retry-After": "23"})
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        session.post.side_effect = [limited, success]
        with patch.object(agent.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            result = agent.assess(session, self.tender, config(), "secret-key")
        self.assertEqual(result["decision"], "relevant")
        self.assertEqual(session.post.call_count, 2)
        sleep.assert_called_once_with(23)

    def test_deepseek_retry_after_http_date_and_invalid_value(self):
        response = Mock(headers={"Retry-After": "Sat, 14 Nov 2026 12:00:45 GMT"})
        with patch.object(agent, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
            self.assertEqual(agent.retry_after_seconds(response), 45)
        response.headers["Retry-After"] = "invalid"
        self.assertEqual(agent.retry_after_seconds(response), 0)
        response.headers["Retry-After"] = "9" * 20
        self.assertEqual(agent.retry_after_seconds(response), float("inf"))

    def test_deepseek_long_retry_after_stops_without_early_retry(self):
        session = Mock()
        session.post.return_value = Mock(status_code=429, headers={"Retry-After": "3600"})
        with patch.object(agent.time, "sleep") as sleep, self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        self.assertIn("3600", str(raised.exception))
        self.assertNotIn("secret-key", str(raised.exception))
        self.assertEqual(session.post.call_count, 1)
        sleep.assert_not_called()

    def test_deepseek_insufficient_balance_code_is_reported(self):
        session = Mock()
        session.post.return_value = Mock(
            status_code=429,
            headers={},
            json=Mock(return_value={"error": {"code": "insufficient_balance", "message": "Insufficient balance"}}),
        )
        with patch.object(agent.time, "sleep"), self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        text = str(raised.exception)
        self.assertIn("insufficient_balance", text)
        self.assertIn("баланс", text)
        self.assertNotIn("secret-key", text)

    def test_deepseek_invalid_api_key_is_reported(self):
        session = Mock()
        session.post.return_value = Mock(
            status_code=401,
            headers={},
            json=Mock(return_value={"error": {"code": "invalid_api_key", "message": "Authentication Fails"}}),
        )
        with patch.object(agent.time, "sleep") as sleep, self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        text = str(raised.exception)
        self.assertIn("401", text)
        self.assertIn("ключ", text)
        self.assertNotIn("secret-key", text)
        self.assertEqual(session.post.call_count, 1)
        sleep.assert_not_called()

    def test_deepseek_throttling_code_gets_pacing_advice(self):
        session = Mock()
        session.post.return_value = Mock(
            status_code=429,
            headers={},
            json=Mock(return_value={"error": {"code": "rate_limit_reached", "message": "Rate limit reached"}}),
        )
        with patch.object(agent.time, "sleep"), self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        self.assertIn("rate_limit_reached", str(raised.exception))
        self.assertIn("лимит", str(raised.exception).lower())

    def test_deepseek_repeated_rate_limit_stops_and_does_not_save(self):
        session = Mock()
        session.post.return_value = Mock(status_code=429, headers={})
        with tempfile.TemporaryDirectory() as directory, patch.object(agent.requests, "Session", return_value=session), patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            with self.assertRaises(RuntimeError) as raised:
                agent.run(config(), False, self.secrets, path)
            self.assertIn("лимит", str(raised.exception).lower())
            self.assertNotIn("secret-key", str(raised.exception))
            self.assertEqual(session.post.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [15, 30])
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM processed").fetchone()[0], 0)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_deepseek_server_errors_are_retried_with_retry_after(self):
        session = Mock()
        first = Mock(status_code=500, headers={"Retry-After": "20"})
        second = Mock(status_code=503, headers={})
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        session.post.side_effect = [first, second, success]
        with patch.object(agent.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            result = agent.assess(session, self.tender, config(llm_model="deepseek-flash"), "secret-key")
        self.assertEqual(result["decision"], "relevant")
        self.assertEqual(session.post.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [20, 10])

    def test_deepseek_server_long_retry_after_stops_without_early_retry(self):
        session = Mock()
        session.post.return_value = Mock(status_code=503, headers={"Retry-After": "600"}, json=Mock(return_value={"error": {"code": "500", "message": "Operation failed"}}))
        with patch.object(agent.time, "sleep") as sleep, self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        self.assertIn("600", str(raised.exception))
        session.post.assert_called_once()
        sleep.assert_not_called()

    def test_deepseek_server_failure_keeps_earlier_results(self):
        session = Mock()
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        failure = Mock(status_code=500, headers={}, json=Mock(return_value={"error": {"code": "500", "message": "Operation failed"}}))
        session.post.side_effect = [success, failure, failure, failure]
        second = {**self.tender, "number": "456"}
        with tempfile.TemporaryDirectory() as directory, patch.object(agent.requests, "Session", return_value=session), patch.object(agent, "fetch_page", return_value=[self.tender, second]), patch.object(agent.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            with self.assertRaises(RuntimeError) as raised:
                agent.run(config(llm_model="deepseek-flash"), False, self.secrets, path)
            self.assertIn("HTTP 500", str(raised.exception))
            self.assertEqual(session.post.call_count, 4)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 5, 10])
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT number FROM processed").fetchall(), [(self.tender["number"],)])
                self.assertEqual(connection.execute("SELECT number FROM results").fetchall(), [(self.tender["number"],)])

    def test_deepseek_other_errors_are_not_retried(self):
        session = Mock()
        session.post.return_value = Mock(status_code=401)
        with patch.object(agent.time, "sleep") as sleep, self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        self.assertIn("HTTP 401", str(raised.exception))
        session.post.assert_called_once()
        sleep.assert_not_called()

    def test_run_pauses_between_deepseek_assessments(self):
        second = {**self.tender, "number": "456"}
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender, second]), patch.object(agent, "assess", side_effect=lambda *args: self.result.copy()), patch.object(agent.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            agent.run(config(), False, self.secrets, Path(directory) / "state.sqlite3")
        sleep.assert_called_once_with(5)

    def test_deepseek_flash_uses_chat_completions_api(self):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        settings = agent.validate_config(config(llm_model="DeepSeek-V4-Pro"))
        result = agent.assess(session, self.tender, settings, "secret")
        self.assertEqual(result["decision"], "relevant")
        self.assertEqual(session.post.call_args.args[0], "https://api.deepseek.com/chat/completions")
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "deepseek-v4-pro")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", payload)
        self.assertEqual(session.post.call_args.kwargs["headers"]["Authorization"], "Bearer secret")

    def test_deepseek_v4_pro_uses_same_endpoint_and_payload_shape(self):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"Подходит"}'}}]}
        agent.assess(session, self.tender, config(llm_model="deepseek-v4-pro"), "secret")
        payload = session.post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "deepseek-v4-pro")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["max_tokens"], 4096)

    def test_unsupported_deepseek_model_is_rejected(self):
        session = Mock()
        with self.assertRaises(ValueError):
            agent.validate_config(config(llm_model="deepseek-v3"))
        with self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, {"llm_model": "deepseek-v3"}, "secret")
        self.assertIn("deepseek-flash", str(raised.exception))
        session.post.assert_not_called()

    def test_incomplete_model_response_is_rejected(self):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {"choices": [{"finish_reason": "length", "message": {"content": '{"decision":"relevant","confidence":0.9,"reason":"x"}'}}]}
        with self.assertRaises(RuntimeError):
            agent.assess(session, self.tender, config(), "secret")

    def test_model_network_failure_does_not_print_key(self):
        session = Mock()
        session.post.side_effect = requests.Timeout("secret-key")
        with self.assertRaises(RuntimeError) as raised:
            agent.assess(session, self.tender, config(), "secret-key")
        self.assertNotIn("secret-key", str(raised.exception))

    def test_confident_rejection_is_cached_without_result(self):
        assessment = {"decision": "irrelevant", "confidence": 0.9, "reason": "Не подходит"}
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", return_value=assessment) as assess, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            agent.run(config(), False, self.secrets, path)
            agent.run(config(), False, self.secrets, path)
            self.assertEqual(assess.call_count, 1)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM results").fetchone()[0], 0)

    def test_missing_price_is_flagged_for_review(self):
        self.tender["price_rub"] = None
        with tempfile.TemporaryDirectory() as directory, patch.object(agent, "fetch_page", return_value=[self.tender]), patch.object(agent, "assess", return_value=self.result.copy()), contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "state.sqlite3"
            agent.run(config(), False, self.secrets, path)
            with contextlib.closing(sqlite3.connect(path)) as connection:
                self.assertEqual(json.loads(connection.execute("SELECT assessment FROM results").fetchone()[0])["decision"], "uncertain")

    def test_invalid_model_response_fails_without_processing(self):
        session = Mock()
        response = session.post.return_value
        response.status_code = 200
        response.json.return_value = {"choices": [{"message": {"content": '{"decision":"relevant","confidence":2,"reason":"x"}'}}]}
        with self.assertRaises(RuntimeError):
            agent.assess(session, self.tender, config(), "secret")

if __name__ == "__main__":
    unittest.main()
