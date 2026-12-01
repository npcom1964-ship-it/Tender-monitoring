"""Клиент платформы Ростендер (rostender.info): API по шаблону и карточке.

Базовый URL API: https://rostender.info/api/tenders/get/
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import List, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

ROSTENDER_API_BASE = "https://rostender.info/api/tenders/get/"
ROSTENDER_WEB_BASE = "https://rostender.info"
ROSTENDER_USER_AGENT = "Mozilla/5.0"
ROSTENDER_LAW_BY_TYPE = {"44": "44-ФЗ", "223": "223-ФЗ", "615": "ПП РФ № 615", "commerce": "Коммерческие"}
ROSTENDER_LAW_BY_INT = {1: "Коммерческие", 2: "223-ФЗ", 3: "44-ФЗ", 4: "ПП РФ № 615"}
MOSCOW = timezone(timedelta(hours=3))


def _parse_price(value) -> Optional[str]:
    """Цена в рублях как строка.

    Пустое или нулевое значение означает «цена не указана»: короткая карточка
    поиска отдаёт price.value = 0, когда цены нет, и строка "0" ломает фильтры.
    """
    if not isinstance(value, dict):
        return None
    raw = value.get("value")
    if raw in (None, ""):
        return None
    try:
        price = Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return None
    if not price.is_finite() or price <= 0:
        return None
    return str(price)


def _format_money(value) -> str:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return ""
    if not amount.is_finite() or amount <= 0:
        return ""
    text = f"{amount:,.2f}".replace(",", " ")
    if text.endswith(".00"):
        text = text[:-3]
    return f"{text} ₽"


def _price_text(price) -> str:
    if not isinstance(price, dict):
        return ""
    raw = price.get("value")
    if raw in (None, ""):
        amounts = price.get("amounts")
        if isinstance(amounts, list) and amounts and isinstance(amounts[0], dict):
            raw = amounts[0].get("value")
    return _format_money(raw)


def _parse_date(value) -> str:
    if not value:
        return ""
    text = str(value).strip()
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", text):
        return text
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(MOSCOW).strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        return text


def _title_from_card(card: dict) -> str:
    descr = str(card.get("descr") or "").strip()
    if descr:
        return descr
    positions = card.get("positions")
    if isinstance(positions, list) and positions and isinstance(positions[0], dict):
        name = str(positions[0].get("name") or "").strip()
        if name:
            return name
    branches = card.get("branches")
    if isinstance(branches, list) and branches:
        return str(branches[0]).strip()
    return ""


def _customer_from_card(card: dict) -> str:
    customer = card.get("customer")
    if isinstance(customer, dict):
        return str(customer.get("name") or "").strip()
    return str(customer or "").strip()


def _rostender_safe_url(href) -> str:
    """Абсолютная ссылка на карточку Ростендера: только свой домен."""
    text = str(href or "").strip()
    if not text:
        return ""
    url = text if text.startswith(("http://", "https://")) else urljoin(ROSTENDER_WEB_BASE, text)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not (host == "rostender.info" or host.endswith(".rostender.info")):
        return ""
    return urlunsplit(("https", parts.netloc or "rostender.info", parts.path, parts.query, ""))


def _rostender_law(value) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return ROSTENDER_LAW_BY_INT.get(value, "")
    text = str(value or "").strip()
    return ROSTENDER_LAW_BY_TYPE.get(text, text)


def rostender_list_item(card: dict) -> dict:
    """Краткая карточка списка Ростендера (template/{id}) -> унифицированный тендер.

    Список не содержит объекта закупки и заказчика — они догружаются полной
    карточкой через enrich_rostender_tender().
    """
    price = card.get("price") or {}
    return {
        "number": str(card.get("id", "")),
        "url": _rostender_safe_url(card.get("url")),
        "title": "",
        "customer": "",
        "status": card.get("stage", "") or "",
        "law": "",
        "price_text": _price_text(price)[:100],
        "price_rub": _parse_price(price),
        "published": _parse_date(card.get("dts")),
        "updated": _parse_date(card.get("dts")),
        "deadline": _parse_date(card.get("dte")),
        "place": str(card.get("place") or ""),
        "platform": "rostender",
    }


def rostender_from_card(card: dict) -> dict:
    """Полная карточка Ростендера -> унифицированный тендер."""
    price = card.get("price") or {}
    deadline_raw = card.get("dte-formatted") or card.get("dte")
    return {
        "number": str(card.get("id", "")),
        "url": _rostender_safe_url(card.get("url")),
        "title": _title_from_card(card)[:700],
        "customer": _customer_from_card(card)[:300],
        "status": card.get("stage", "") or "",
        "law": _rostender_law(card.get("type")),
        "price_text": _price_text(price)[:100],
        "price_rub": _parse_price(price),
        "published": _parse_date(card.get("dts")),
        "updated": _parse_date(card.get("dts")),
        "deadline": _parse_date(deadline_raw),
        "place": str(card.get("place") or ""),
        "platform": "rostender",
    }


def fetch_rostender_tender_by_id(session: requests.Session, api_key: str, tender_id) -> Optional[dict]:
    """Полная карточка Ростендера по ID; None, если получить не удалось."""
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    headers = {"X-API-KEY": api_key, "User-Agent": ROSTENDER_USER_AGENT}
    response = None
    for attempt in range(3):
        try:
            response = session.get(f"{ROSTENDER_API_BASE}{tender_id}", headers=headers, timeout=(10, 60), verify=False)
            break
        except requests.exceptions.ConnectionError:
            if attempt == 2:
                return None
            time.sleep(2 * (attempt + 1))
        except requests.RequestException:
            return None
    if response is None or response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data.get("data") if data.get("success") else None


def enrich_rostender_tender(session: requests.Session, api_key: str, tender: dict) -> dict:
    """Дополняет короткую карточку списка Ростендера полными данными (объект, заказчик)."""
    if (tender.get("title") or "").strip() and (tender.get("customer") or "").strip():
        return tender
    full = fetch_rostender_tender_by_id(session, api_key, tender.get("number"))
    if not full:
        return tender
    merged = rostender_from_card(full)
    for key in ("number", "url", "title", "customer", "status", "law", "price_text", "price_rub", "deadline", "place"):
        if not merged.get(key):
            merged[key] = tender.get(key)
    merged["platform"] = "rostender"
    return merged


def fetch_rostender_tenders_by_template(
    session: requests.Session, api_key: str, template_id: int, max_pages: int = 2
) -> List[dict]:
    """Возвращает тендеры по шаблону поиска Ростендер (краткий формат списка)."""
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    headers = {"X-API-KEY": api_key, "User-Agent": ROSTENDER_USER_AGENT}
    tenders: List[dict] = []
    for page in range(1, max_pages + 1):
        for attempt in range(3):
            try:
                response = session.get(
                    f"{ROSTENDER_API_BASE}template/{template_id}",
                    params={"page": page, "sort": "new-first"},
                    headers=headers,
                    timeout=(10, 60),
                    verify=False,
                )
                break
            except requests.exceptions.ConnectionError as exc:
                if attempt == 2:
                    raise RuntimeError(f"Не удалось запросить Ростендер: {type(exc).__name__}") from exc
                time.sleep(2 * (attempt + 1))
        if response.status_code != 200:
            raise RuntimeError(f"Ростендер API вернул HTTP {response.status_code}")
        data = response.json()
        if not data.get("success"):
            raise RuntimeError(f"Ростендер API: {data.get('message', 'ошибка поиска')}")
        page_data = data.get("data", []) or []
        tenders.extend(rostender_list_item(card) for card in page_data)
        meta = data.get("_meta") or {}
        if page >= int(meta.get("pageCount", 1)):
            break
    return tenders


def download_file(url: str, path: Path, timeout: int = 120) -> bool:
    """Скачивает файл Ростендера в path; True при успехе.

    Файловый сервер площадки (files.rostender.info) обрывает соединение без
    ответа (RemoteDisconnected / curl 52) для python-requests и для любого
    клиента с браузерным User-Agent («Mozilla/...»). Системный curl.exe с
    собственным User-Agent получает файл штатно, поэтому качаем через него и
    намеренно не переопределяем User-Agent.
    """
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        return False
    command = [
        curl, "-sS", "-L", "--max-time", str(int(timeout)),
        "-o", str(path),
        "-w", "%{http_code} %{content_type}",
        url,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=int(timeout) + 15)
    except (OSError, subprocess.SubprocessError):
        path.unlink(missing_ok=True)
        return False
    status, _, content_type = (result.stdout or "").strip().partition(" ")
    if status != "200" or "text/html" in content_type.lower():
        path.unlink(missing_ok=True)
        return False
    return path.exists() and path.stat().st_size > 0
