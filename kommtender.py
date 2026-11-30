"""Клиент платформы KomTender: API и веб-мониторинг (без API-ключа).

Документация API: https://www.komtender.ru/docs/api
Базовый URL API: https://www.komtender.ru/api/tenders/get/
Веб-поиск (публичный): https://www.kommtender.ru/extsearch
"""

from __future__ import annotations

import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import List, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

KOMTENDER_API_BASE = "https://www.komtender.ru/api/tenders/get"
KOMTENDER_WEB_BASE = "https://www.komtender.ru"
KOMTENDER_EXTSEARCH_URL = "https://www.komtender.ru/extsearch"
# Реальный поиск по фразе — POST-форма на эту страницу с полем keywords.
# GET /extsearch?searchString=... сайт игнорирует и отдаёт общий поток.
KOMTENDER_SEARCH_URL = "https://www.komtender.ru/search/tenders"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MOSCOW = timezone(timedelta(hours=3))

ROSTENDER_API_BASE = "https://rostender.info/api/tenders/get/"
ROSTENDER_WEB_BASE = "https://rostender.info"
ROSTENDER_USER_AGENT = "Mozilla/5.0"
ROSTENDER_LAW_BY_TYPE = {"44": "44-ФЗ", "223": "223-ФЗ", "615": "ПП РФ № 615", "commerce": "Коммерческие"}
ROSTENDER_LAW_BY_INT = {1: "Коммерческие", 2: "223-ФЗ", 3: "44-ФЗ", 4: "ПП РФ № 615"}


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


def _safe_url(href) -> str:
    """Ссылка на карточку KomTender: абсолютная или относительная, только свой домен."""
    text = str(href or "").strip()
    if not text:
        return ""
    url = text if text.startswith(("http://", "https://")) else urljoin(KOMTENDER_WEB_BASE, text)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not (host == "komtender.ru" or host.endswith(".komtender.ru")):
        return ""
    return urlunsplit(("https", parts.netloc or "www.komtender.ru", parts.path, parts.query, ""))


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


def tender_from_card(card: dict) -> dict:
    """Преобразует карточку KomTender в унифицированный вид тендера.

    Короткая карточка из поиска (id, url, dts, dte, price, place, regions, stage)
    не содержит объекта закупки и заказчика — она дополняется полной карточкой
    через enrich_tender(), иначе оценка релевантности невозможна.
    """
    price = card.get("price") or {}
    deadline_raw = card.get("dte-formatted") or card.get("dte")
    return {
        "number": str(card.get("id", "")),
        "url": _safe_url(card.get("url")),
        "title": _title_from_card(card)[:700],
        "customer": _customer_from_card(card)[:300],
        "status": card.get("stage", "") or "",
        "law": "Коммерческие",
        "price_text": _price_text(price)[:100],
        "price_rub": _parse_price(price),
        "published": _parse_date(card.get("dts")),
        "updated": _parse_date(card.get("dts")),
        "deadline": _parse_date(deadline_raw),
        "platform": "kommtender",
    }


def fetch_full_card(session: requests.Session, api_key: str, tender_id) -> Optional[dict]:
    """Полная карточка тендера KomTender; None, если получить не удалось."""
    try:
        return fetch_tender_by_id(session, api_key, tender_id)
    except (RuntimeError, ValueError, requests.RequestException):
        return None


def enrich_tender(session: requests.Session, api_key: str, tender: dict) -> dict:
    """Дополняет короткую карточку поиска полными данными (объект, заказчик, цена)."""
    if (tender.get("title") or "").strip() and (tender.get("customer") or "").strip():
        return tender
    full = fetch_full_card(session, api_key, tender.get("number"))
    if not full:
        return tender
    merged = dict(full)
    merged["platform"] = "kommtender"
    merged["source_mode"] = tender.get("source_mode", "api")
    for key in ("number", "url", "title", "customer", "status", "price_text", "price_rub", "deadline"):
        if not merged.get(key):
            merged[key] = tender.get(key)
    return merged


def _parse_rub_text(text: str) -> Optional[str]:
    if not text:
        return None
    if "₽" not in text and "руб" not in text.lower():
        return None
    m = re.search(r"[\d\s\u00a0\u202f]+(?:[.,]\d+)?", text)
    if not m:
        return None
    try:
        value = Decimal(re.sub(r"[\s\u00a0\u202f]", "", m.group()).replace(",", "."))
        return str(value) if value.is_finite() and value >= 0 else None
    except InvalidOperation:
        return None


def _first_date(text: str) -> str:
    m = re.search(r"\b(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?\b", text or "")
    if not m:
        return ""
    return m.group(1)


def _status_from_dates(deadline: str) -> str:
    if not deadline:
        return ""
    try:
        d = datetime.strptime(deadline, "%d.%m.%Y").date()
        return "Подача заявок" if d >= datetime.now(MOSCOW).date() else "Завершён"
    except ValueError:
        return ""


def _extract_text_after(label: str, text: str) -> str:
    pattern = re.escape(label) + r"\s*(?:\(МСК\))?\s*[:\n]*\s*([^\n]+)"
    m = re.search(pattern, text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def parse_extsearch_page(html: str) -> List[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results: List[dict] = []
    seen = set()
    for a in soup.select('a[href*="/tender/"]'):
        href = a.get("href", "")
        m = re.search(r"/tender/(\d+)", href)
        if not m:
            continue
        number = m.group(1)
        if number in seen:
            continue
        block = a
        chosen = None
        for _ in range(16):
            if block.parent is None:
                break
            block = block.parent
            txt = block.get_text("\n", strip=True)
            if ("№" in txt or number in txt) and ("Окончание" in txt or "Подача заявок" in txt or "Начальная цена" in txt):
                chosen = block
                if len(txt) < 3000:
                    break
        if chosen is None:
            continue
        text = chosen.get_text("\n", strip=True)
        if number in seen:
            continue
        seen.add(number)

        title = (a.get("title") or "").strip()
        if not title:
            # first meaningful line often is title
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("№") or line in {"Место поставки", "Отрасли", "Начальная цена", "Окончание (МСК)", "Подача заявок до (МСК)"}:
                    continue
                if re.fullmatch(r"\d[\d\s]*₽?", line):
                    continue
                title = line
                break

        deadline = ""
        m_dead = re.search(r"Подача заявок(?: до)?(?: \(МСК\))?\s*\n?\s*(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?", text)
        if m_dead:
            deadline = m_dead.group(1)
        if not deadline:
            m_end = re.search(r"Окончание(?: \(МСК\))?\s*\n?\s*(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?", text)
            if m_end:
                deadline = m_end.group(1)

        published = ""
        m_pub = re.search(r"№\s*" + re.escape(number) + r"\s*(?:от\s*)?(\d{2}\.\d{2}\.(?:\d{4}|\d{2}))", text)
        if m_pub:
            published = m_pub.group(1)
            if len(published.split('.')[-1]) == 2:
                published = published[:-2] + "20" + published[-2:]

        price_text = ""
        m_price = re.search(r"Начальная цена\s*\n?\s*([^\n]+)", text)
        if m_price:
            candidate = m_price.group(1).strip()
            if candidate and candidate != "—":
                price_text = candidate

        place = ""
        m_place = re.search(r"Место поставки\s*\n([^\n]+(?:\n[^\n]+)?)", text)
        if m_place:
            place = " ".join(x.strip() for x in m_place.group(1).splitlines() if x.strip() and x.strip() != "Отрасли")
            place = re.sub(r"\s*Отрасли.*$", "", place).strip()

        results.append({
            "number": number,
            "url": urljoin(KOMTENDER_WEB_BASE, href),
            "title": title[:700],
            "customer": "",
            "place": place[:300],
            "status": _status_from_dates(deadline),
            "law": "Коммерческие",
            "price_text": price_text[:100],
            "price_rub": _parse_rub_text(price_text),
            "published": published,
            "updated": published,
            "deadline": deadline,
            "platform": "kommtender",
            "source_mode": "web",
        })
    return results


def _sleep_human(delay_min_sec: float, delay_max_sec: float):
    delay = random.uniform(float(delay_min_sec), float(delay_max_sec))
    if delay > 0:
        time.sleep(delay)


def _csrf_token(session: requests.Session, headers: dict) -> str:
    """Токен формы поиска: без него POST /search/tenders отклоняется."""
    try:
        page = session.get(KOMTENDER_EXTSEARCH_URL, headers=headers, timeout=(10, 30))
    except requests.RequestException as exc:
        raise RuntimeError(f"Не удалось открыть поиск KomTender (web): {type(exc).__name__}") from exc
    if page.status_code != 200:
        if page.status_code in (403, 429):
            raise RuntimeError(f"KomTender (web) ограничил доступ (HTTP {page.status_code}); увеличьте паузы/уменьшите объём")
        raise RuntimeError(f"KomTender (web) вернул HTTP {page.status_code} на странице поиска")
    match = re.search(r'name="_csrf-frontend"\s+value="([^"]+)"', page.text)
    return match.group(1) if match else ""


def _search_response(session: requests.Session, term: str, headers: dict, csrf: str):
    """Поиск по фразе через форму сайта; возвращает страницу выдачи."""
    payload = {
        "keywords": term,
        "mode": "simple",
        "path": "/extsearch",
        "open_data": "1",
        "default_search": "0",
        "with_fo": "0",
    }
    if csrf:
        payload["_csrf-frontend"] = csrf
    post_headers = dict(headers)
    post_headers["Referer"] = KOMTENDER_EXTSEARCH_URL
    try:
        response = session.post(KOMTENDER_SEARCH_URL, data=payload, headers=post_headers, timeout=(10, 30))
    except requests.RequestException as exc:
        raise RuntimeError(f"Не удалось выполнить поиск KomTender (web): {type(exc).__name__}") from exc
    if response.status_code != 200:
        if response.status_code in (403, 429):
            raise RuntimeError(f"KomTender (web) ограничил доступ (HTTP {response.status_code}); увеличьте паузы/уменьшите объём")
        raise RuntimeError(f"KomTender (web) вернул HTTP {response.status_code}")
    response.encoding = response.encoding or "utf-8"
    return response


def fetch_tenders_web(
    session: requests.Session,
    terms: List[str],
    max_pages: int,
    delay_min_sec: float = 2.0,
    delay_max_sec: float = 6.0,
    user_agents: Optional[List[str]] = None,
) -> List[dict]:
    user_agents = user_agents or [USER_AGENT]
    tenders: List[dict] = []
    seen_numbers = set()

    def add_cards(cards: List[dict]) -> int:
        new_count = 0
        for card in cards:
            if card["number"] in seen_numbers:
                continue
            seen_numbers.add(card["number"])
            tenders.append(card)
            new_count += 1
        return new_count

    for ti, term in enumerate(terms):
        headers = {
            "User-Agent": random.choice(user_agents),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.7,en;q=0.6",
            "Referer": KOMTENDER_WEB_BASE + "/",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        csrf = _csrf_token(session, headers)
        first = _search_response(session, term, headers, csrf)
        search_url = str(first.url)
        page_cards = parse_extsearch_page(first.text)
        print(f"KomTender (web): «{term}», страница 1, новых {add_cards(page_cards)}", flush=True)

        for page in range(2, max_pages + 1):
            if not page_cards:
                break
            _sleep_human(delay_min_sec, delay_max_sec)
            try:
                resp = session.get(search_url, params={"page": page}, headers=headers, timeout=(10, 30))
            except requests.RequestException as exc:
                raise RuntimeError(f"Не удалось запросить KomTender (web): {type(exc).__name__}") from exc
            if resp.status_code != 200:
                if resp.status_code in (403, 429):
                    raise RuntimeError(f"KomTender (web) ограничил доступ (HTTP {resp.status_code}); увеличьте паузы/уменьшите объём")
                raise RuntimeError(f"KomTender (web) вернул HTTP {resp.status_code}")
            resp.encoding = resp.encoding or "utf-8"
            page_cards = parse_extsearch_page(resp.text)
            print(f"KomTender (web): «{term}», страница {page}, новых {add_cards(page_cards)}", flush=True)

        if ti < len(terms) - 1:
            _sleep_human(delay_min_sec, delay_max_sec)
    return tenders


def fetch_templates(session: requests.Session, api_key: str) -> List[dict]:
    """Возвращает список поисковых шаблонов пользователя."""
    headers = {"X-API-KEY": api_key, "User-Agent": USER_AGENT}
    response = session.get(f"{KOMTENDER_API_BASE}/templates", headers=headers, timeout=(10, 30))
    response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise RuntimeError(f"KomTender API: {data.get('message', 'ошибка получения шаблонов')}")
    return data.get("data", [])


def fetch_tenders_by_template(
    session: requests.Session, api_key: str, template_id: int, max_pages: int = 2
) -> List[dict]:
    """Возвращает тендеры по шаблону поиска KomTender."""
    headers = {"X-API-KEY": api_key, "User-Agent": USER_AGENT}
    tenders: List[dict] = []
    for page in range(1, max_pages + 1):
        try:
            response = session.get(
                f"{KOMTENDER_API_BASE}/template/{template_id}",
                params={"page": page, "sort": "new-first"},
                headers=headers,
                timeout=(10, 60),  # Увеличили таймаут чтения до 60 секунд
                verify=False,  # Отключаем проверку SSL для надежности
            )
        except requests.exceptions.SSLError:
            # Попытка без проверки SSL
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            response = session.get(
                f"{KOMTENDER_API_BASE}/template/{template_id}",
                params={"page": page, "sort": "new-first"},
                headers=headers,
                timeout=(10, 60),
                verify=False,
            )
        if response.status_code != 200:
            raise RuntimeError(f"KomTender API вернул HTTP {response.status_code}")
        data = response.json()
        if not data.get("success"):
            raise RuntimeError(f"KomTender API: {data.get('message', 'ошибка поиска')}")
        page_data = data.get("data", []) or []
        tenders.extend(tender_from_card(card) for card in page_data)
        meta = data.get("_meta") or {}
        if page >= int(meta.get("pageCount", 1)):
            break
    return tenders


def fetch_tender_by_id(session: requests.Session, api_key: str, tender_id) -> dict:
    """Возвращает полную карточку тендера KomTender по ID."""
    headers = {"X-API-KEY": api_key, "User-Agent": USER_AGENT}
    response = session.get(f"{KOMTENDER_API_BASE}/{tender_id}", headers=headers, timeout=(10, 30))
    response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise RuntimeError(f"KomTender API: {data.get('message', 'ошибка карточки')}")
    card = data.get("data", {})
    return tender_from_card(card)


def fetch_full_card_raw(session: requests.Session, api_key: str, tender_id) -> Optional[dict]:
    """Сырые данные полной карточки: нужны для ссылок на документацию (files)."""
    headers = {"X-API-KEY": api_key, "User-Agent": USER_AGENT}
    try:
        response = session.get(f"{KOMTENDER_API_BASE}/{tender_id}", headers=headers, timeout=(10, 30))
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data.get("data") if data.get("success") else None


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


def check_api_key(session: requests.Session, api_key: str) -> dict:
    """Проверяет API-ключ и возвращает информацию о лимите."""
    headers = {"X-API-KEY": api_key, "User-Agent": USER_AGENT}
    response = session.get(f"{KOMTENDER_API_BASE}/info", headers=headers, timeout=(10, 30))
    response.raise_for_status()
    data = response.json()
    if not data.get("success"):
        raise RuntimeError(f"KomTender API: {data.get('message', 'ошибка проверки ключа')}")
    return data.get("data", {})