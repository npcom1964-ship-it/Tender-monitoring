"""Ручная проверка API Ростендер: ключ и тендеры по шаблону из config.json.

Запуск: .venv\\Scripts\\python.exe test_rostender.py
Скрипт обращается к реальному API и расходует дневную квоту Ростендера.
"""
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
load_dotenv(BASE / ".env")

import rostender  # noqa: E402  (импорт после загрузки .env)

api_key = os.environ.get("ROSTENDER_API_KEY", "").strip()
print("ROSTENDER_API_KEY:", "задан" if api_key else "ПУСТО")
if not api_key:
    sys.exit("Укажите ROSTENDER_API_KEY в .env")

session = requests.Session()

# Тендеры по шаблону из config.json
template_id = None
config_path = BASE / "config.json"
if config_path.exists():
    config = json.loads(config_path.read_text(encoding="utf-8"))
    template_id = ((config.get("platforms") or {}).get("rostender") or {}).get("template_id")

if not template_id:
    print("В config.json не задан platforms.rostender.template_id — проверка списка пропущена.")
else:
    try:
        cards = rostender.fetch_rostender_tenders_by_template(session, api_key, int(template_id), max_pages=2)
        print(f"Тендеры по шаблону {template_id}: {len(cards)}")
        for card in cards[:5]:
            print(" -", card.get("number"), card.get("title", "")[:80], "|", card.get("price_rub"), "|", card.get("deadline"))
    except Exception as exc:
        print("Ошибка получения тендеров:", type(exc).__name__, exc)

session.close()
