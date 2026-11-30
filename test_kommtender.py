"""Ручная проверка API KomTender: ключ, шаблоны и тендеры по шаблону из config.json.

Запуск: .venv\\Scripts\\python.exe test_kommtender.py
Скрипт обращается к реальному API и расходует квоту KomTender.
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

import kommtender  # noqa: E402  (импорт после загрузки .env)

api_key = os.environ.get("KOMTENDER_API_KEY", "").strip()
print("KOMTENDER_API_KEY:", "задан" if api_key else "ПУСТО")
if not api_key:
    sys.exit("Укажите KOMTENDER_API_KEY в .env")

session = requests.Session()

# 1. Проверяем ключ и лимиты
try:
    info = kommtender.check_api_key(session, api_key)
    print("API info:", json.dumps(info, ensure_ascii=False, indent=2)[:1000])
except Exception as exc:
    print("Ошибка проверки ключа:", type(exc).__name__, exc)

# 2. Список шаблонов пользователя
try:
    templates = kommtender.fetch_templates(session, api_key)
    print("\nШаблоны:", json.dumps(templates, ensure_ascii=False, indent=2)[:2000])
except Exception as exc:
    print("Ошибка получения шаблонов:", type(exc).__name__, exc)

# 3. Тендеры по шаблону из config.json
template_id = None
config_path = BASE / "config.json"
if config_path.exists():
    config = json.loads(config_path.read_text(encoding="utf-8"))
    template_id = ((config.get("platforms") or {}).get("komtender") or {}).get("template_id")

if not template_id:
    print("\nВ config.json не задан platforms.komtender.template_id — проверка списка пропущена.")
else:
    try:
        cards = kommtender.fetch_tenders_by_template(session, api_key, int(template_id), max_pages=2)
        print(f"\nТендеры по шаблону {template_id}: {len(cards)}")
        for card in cards[:5]:
            print(" -", card.get("number"), card.get("title", "")[:80], "|", card.get("price_rub"), "|", card.get("deadline"))
    except Exception as exc:
        print("Ошибка получения тендеров:", type(exc).__name__, exc)

session.close()
