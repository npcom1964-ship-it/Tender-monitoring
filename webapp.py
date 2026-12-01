import argparse
import csv
import ctypes
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from dotenv import dotenv_values, set_key

import agent
import rostender


def get_short_path(path):
    """Возвращает короткое имя пути Windows (8.3) без кириллицы,
    чтобы subprocess.Popen не падал на кодировке папки проекта."""
    buf = ctypes.create_unicode_buffer(260)
    result = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 260)
    if result > 0:
        return buf.value
    return str(path)

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
ENV_PATH = BASE / ".env"
STATE_PATH = BASE / "state.sqlite3"
MAX_BODY = 65536


def current_settings():
    path = CONFIG_PATH if CONFIG_PATH.exists() else BASE / "config.example.json"
    return json.loads(path.read_text(encoding="utf-8"))


def key_is_set():
    return bool((dotenv_values(ENV_PATH).get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or "").strip())


def save_settings(data):
    if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
        raise ValueError("Некорректные настройки")
    key = data.get("api_key", "")
    if not isinstance(key, str) or len(key) > 2048 or any(char.isspace() for char in key):
        raise ValueError("Ключ DeepSeek не должен содержать пробелы и переносы строк")
    fields = ("search_terms", "business_description", "min_price_rub", "max_price_rub", "exclude_words", "max_pages_per_query", "max_assessments_per_run", "llm_model", "platforms")
    config = current_settings()
    for field in fields:
        if field in data["config"]:
            config[field] = data["config"][field]
    # Флаги enabled берутся из формы: раньше они принудительно возвращались к
    # значениям из config.json, из-за чего включить площадку через веб-интерфейс
    # было невозможно. Типы и диапазоны проверяет agent.validate_config,
    # поэтому мусор из формы всё равно не сохранится.
    config = agent.validate_config(config)
    CONFIG_PATH.write_text(json.dumps(config, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    if key:
        set_key(str(ENV_PATH), "DEEPSEEK_API_KEY", key)


def load_results():
    if not STATE_PATH.exists():
        return []
    try:
        config = agent.validate_config(current_settings(), dry_run=True)
    except ValueError:
        return []
    with closing(sqlite3.connect(STATE_PATH)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'results'").fetchone():
            return []
        rows = connection.execute(
            "SELECT r.tender, r.assessment, r.saved_at, p.fingerprint FROM results r JOIN processed p ON r.number = p.number ORDER BY r.saved_at DESC"
        ).fetchall()
    today = agent.datetime.now(agent.MOSCOW).date()
    results = []
    for tender_data, assessment_data, saved_at, stored_fingerprint in rows:
        tender = json.loads(tender_data)
        if agent.eligible(tender, config, today) and agent.fingerprint(tender, config) == stored_fingerprint:
            results.append({"tender": tender, "assessment": json.loads(assessment_data), "saved_at": saved_at})
    return results


BASKET_STATUSES = {"analysis": "На анализ", "participate": "Участвуем", "decline": "Не участвуем"}
EXPORT_DIR = BASE / "exports"
# Жёсткий лимит времени на скачивание документации при выгрузке: то, что не
# успело скачаться, останется в documents.csv ссылкой на карточку закупки.
EXPORT_TIME_LIMIT_SEC = 120
SCHEMA_SQL = """-- Таблица кандидатов на участие в тендерах (SQLite / PostgreSQL)
CREATE TABLE IF NOT EXISTS tender_candidates (
    number       TEXT PRIMARY KEY,   -- номер закупки на площадке
    platform     TEXT,               -- eis / rostender
    law          TEXT,
    title        TEXT,
    customer     TEXT,
    price_text   TEXT,
    price_rub    TEXT,
    deadline     TEXT,               -- дд.мм.гггг
    tender_status TEXT,
    published    TEXT,
    url          TEXT,
    decision     TEXT,               -- relevant / uncertain
    confidence   REAL,
    reason       TEXT,
    basket_status TEXT,              -- analysis / participate / decline
    basket_status_name TEXT,
    note         TEXT,
    added_at     TEXT,
    updated_at   TEXT
);
"""


def _now():
    return agent.datetime.now(agent.MOSCOW).isoformat()


def _basket_connection():
    connection = sqlite3.connect(STATE_PATH, timeout=10)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS basket ("
        "number TEXT PRIMARY KEY, tender TEXT NOT NULL, assessment TEXT NOT NULL, "
        "status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', "
        "added_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    return connection


def ensure_basket_table():
    try:
        with closing(_basket_connection()):
            pass
    except sqlite3.Error:
        pass


def load_basket():
    if not STATE_PATH.exists():
        return []
    try:
        with closing(_basket_connection()) as connection:
            rows = connection.execute(
                "SELECT number, tender, assessment, status, note, added_at, updated_at FROM basket ORDER BY updated_at DESC"
            ).fetchall()
    except sqlite3.Error:
        return []
    items = []
    for number, tender, assessment, status, note, added_at, updated_at in rows:
        items.append({
            "number": number,
            "tender": json.loads(tender),
            "assessment": json.loads(assessment),
            "status": status,
            "status_name": BASKET_STATUSES.get(status, status),
            "note": note,
            "added_at": added_at,
            "updated_at": updated_at,
        })
    return items


def update_basket(data):
    if not isinstance(data, dict):
        raise ValueError("Некорректный запрос")
    number = str(data.get("number", "")).strip()
    if not number or len(number) > 64:
        raise ValueError("Не указан номер предложения")
    action = data.get("action", "add")
    if action not in ("add", "update", "remove"):
        raise ValueError("Неизвестное действие с корзиной")
    status = data.get("status", "analysis")
    if action != "remove" and status not in BASKET_STATUSES:
        raise ValueError("Неизвестный статус кандидата")
    note = str(data.get("note", ""))[:1000]
    with closing(_basket_connection()) as connection, connection:
        if action == "remove":
            connection.execute("DELETE FROM basket WHERE number = ?", (number,))
            return
        if action == "add":
            row = connection.execute("SELECT tender, assessment FROM results WHERE number = ?", (number,)).fetchone()
            if not row:
                raise ValueError("Предложение не найдено среди результатов проверки")
            stamp = _now()
            if connection.execute("SELECT 1 FROM basket WHERE number = ?", (number,)).fetchone():
                connection.execute(
                    "UPDATE basket SET status = ?, note = ?, updated_at = ? WHERE number = ?",
                    (status, note, stamp, number),
                )
            else:
                connection.execute(
                    "INSERT INTO basket (number, tender, assessment, status, note, added_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (number, row[0], row[1], status, note, stamp, stamp),
                )
            return
        connection.execute(
            "UPDATE basket SET status = ?, note = ?, updated_at = ? WHERE number = ?",
            (status, note, _now(), number),
        )


def _safe_filename(name):
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name)).strip(" ._")
    return cleaned[:120] or "file"


EIS_FILE_MARKERS = ("filestore", "/file?", "download", "attach", "/files/")


def eis_documents_url(url):
    """Ссылка на вкладку «Документы» извещения ЕИС (44-ФЗ и 223-ФЗ)."""
    if not url:
        return ""
    return re.sub(r"/common-info\.html", "/documents.html", url)


def eis_file_links(html, base_url):
    """Вложения со страницы «Документы»: [(имя файла, абсолютная ссылка)]."""
    links = []
    seen = set()
    for match in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', html or "", re.S | re.I):
        href, text = match.group(1), match.group(2)
        low = href.lower()
        if not any(marker in low for marker in EIS_FILE_MARKERS):
            continue
        name = re.sub(r"<[^>]+>", " ", text)
        name = " ".join(name.split())
        found = re.findall(r"[^<>/\\]+\.(?:docx?|pdf|xlsx?|rtf|zip|rar|7z|txt|odt|ods|jpe?g|png|tiff?|sig)", name, re.I)
        if found:
            name = found[-1]
        name = name or href.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
        absolute = urljoin(base_url, href)
        if absolute in seen:
            continue
        seen.add(absolute)
        links.append((_safe_filename(name), absolute))
    return links


def _secure_get(session, url, **kwargs):
    """GET с откатом на отключённую проверку сертификата.

    Сертификат zakupki.gov.ru выдан российским УЦ, которого нет в хранилище
    Windows, поэтому штатная проверка на этом компьютере падает.
    """
    try:
        return session.get(url, **kwargs)
    except requests.exceptions.SSLError:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        kwargs["verify"] = False
        return session.get(url, **kwargs)


def _download(url, path, session, max_bytes=50 * 1024 * 1024, referer=None, user_agent=None, deadline=None):
    """Скачивает файл; при обрыве соединения пробует ещё раз (до трёх попыток).

    deadline (значение time.monotonic()) ограничивает общее время выгрузки:
    если лимит исчерпан, файл не скачивается, а таймауты подрезаются под
    оставшееся время, чтобы одна «зависшая» закупка не блокировала выгрузку.
    """
    headers = {"User-Agent": user_agent or agent.USER_AGENT}
    if referer:
        headers["Referer"] = referer
    timeout = (10, 120)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        timeout = (min(10, remaining), max(1, min(120, remaining)))
    response = None
    for attempt in range(3):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        try:
            response = _secure_get(session, url, stream=True, timeout=timeout, headers=headers)
            break
        except requests.RequestException:
            if attempt == 2:
                return False
            time.sleep(attempt + 1)
    if response.status_code != 200:
        return False
    if "text/html" in (response.headers.get("Content-Type") or "").lower():
        return False
    written = 0
    try:
        with path.open("wb") as handle:
            for chunk in response.iter_content(65536):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    handle.close()
                    path.unlink(missing_ok=True)
                    return False
                handle.write(chunk)
                if deadline is not None and time.monotonic() >= deadline:
                    handle.close()
                    path.unlink(missing_ok=True)
                    return False
    except OSError:
        path.unlink(missing_ok=True)
        return False
    return written > 0


EIS_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.7,en;q=0.6",
}


def _eis_documentation(tender, docs_root, session, deadline=None):
    """Вложения извещения ЕИС: вкладка «Документы» без API."""
    number = str(tender.get("number", ""))
    notice = tender.get("url") or ""
    records = []
    if not notice:
        return records
    records.append({"number": number, "file": "", "source": notice})
    headers = dict(EIS_HEADERS)
    headers["User-Agent"] = agent.USER_AGENT
    headers["Referer"] = notice
    try:
        page = _secure_get(session, notice, headers=headers, timeout=(10, 40))
    except requests.RequestException:
        return records
    docs_url = ""
    if page.status_code == 200:
        # У 223-ФЗ вкладка документов имеет свой адрес со ссылкой на GUID извещения.
        match = re.search(r'href="([^"]*notice223/documents\.html[^"]*)"', page.text)
        if match:
            docs_url = urljoin(notice, match.group(1).replace("&amp;", "&"))
    if not docs_url:
        docs_url = eis_documents_url(notice)
    records.append({"number": number, "file": "", "source": docs_url})
    if not docs_url:
        return records
    if deadline is not None and time.monotonic() >= deadline:
        return records
    try:
        docs_page = _secure_get(session, docs_url, headers=headers, timeout=(10, 40))
    except requests.RequestException:
        return records
    if docs_page.status_code != 200:
        return records
    if "text/html" not in (docs_page.headers.get("Content-Type") or "").lower():
        return records
    links = eis_file_links(docs_page.text, docs_url)[:20]
    if not links:
        return records
    target = docs_root / _safe_filename(number)
    target.mkdir(parents=True, exist_ok=True)
    for name, link in links:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if _download(link, target / name, session, referer=docs_url, deadline=deadline):
            records.append({"number": number, "file": name, "source": link})
    if target.exists() and not any(target.iterdir()):
        target.rmdir()
    return records


def _unique_path(folder, name):
    """Свободное имя файла в папке: при совпадении добавляет « (2)»."""
    path = folder / name
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(2, 1000):
        candidate = folder / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
    return path


def _document_entries(files):
    """Поле files площадки -> список {link, name, archive}.

    Поддерживаются варианты: {"archive": ..., "items": [...]}, просто список
    ссылок или объектов, а также строки вместо объектов.
    """
    entries = []

    def add(link, name, archive=False):
        link = str(link or "").strip()
        if link:
            entries.append({"link": link, "name": _safe_filename(name or "file"), "archive": archive})

    def add_archive(item):
        if isinstance(item, str):
            add(item, "documents.zip", True)
        elif isinstance(item, dict):
            add(item.get("link") or item.get("url") or item.get("href"), item.get("title") or "documents.zip", True)

    if isinstance(files, dict):
        archive = files.get("archive")
        if isinstance(archive, list):
            for item in archive:
                add_archive(item)
        else:
            add_archive(archive)
        items = files.get("items")
    else:
        items = files
    if not isinstance(items, list):
        items = []
    for item in items:
        if isinstance(item, str):
            name = Path(urlsplit(item).path).name or "file"
            add(item, name)
            continue
        if not isinstance(item, dict):
            continue
        link = item.get("link") or item.get("url") or item.get("href")
        title = str(item.get("title") or item.get("name") or item.get("filename") or "file")
        extension = str(item.get("extension") or item.get("ext") or "").strip().lstrip(".")
        if not extension:
            suffix = Path(urlsplit(str(link or "")).path).suffix.lstrip(".")
            if suffix.isascii() and suffix.isalnum() and 1 <= len(suffix) <= 6:
                extension = suffix
        if extension and not title.lower().endswith("." + extension.lower()):
            title = f"{title}.{extension}"
        add(link, title)
    return entries


def _documentation(tender, docs_root, session, deadline=None):
    """Скачивает документацию закупки; возвращает список записей для documents.csv.

    Папка закупки создаётся только под реально скачанные файлы, поэтому пустых
    каталогов в выгрузке не остаётся.
    """
    number = str(tender.get("number", ""))
    records = []
    platform = tender.get("platform", "eis")
    if platform == "rostender":
        key = (dotenv_values(ENV_PATH).get("ROSTENDER_API_KEY") or os.environ.get("ROSTENDER_API_KEY") or "").strip()
        card = rostender.fetch_rostender_tender_by_id(session, key, number) if key else None
    else:
        return _eis_documentation(tender, docs_root, session, deadline=deadline)

    entries = _document_entries((card or {}).get("files"))
    target = docs_root / _safe_filename(number)

    def save(selected):
        saved = []
        for entry in selected:
            if deadline is not None and time.monotonic() >= deadline:
                break
            target.mkdir(parents=True, exist_ok=True)
            path = _unique_path(target, entry["name"])
            timeout = 120
            if deadline is not None:
                timeout = max(1, min(120, deadline - time.monotonic()))
            # Файлы Ростендера площадка отдаёт только curl.exe (requests обрывается
            # с RemoteDisconnected), поэтому скачиваем через rostender.download_file.
            if rostender.download_file(entry["link"], path, timeout=timeout):
                saved.append({"number": number, "file": path.name, "source": entry["link"]})
        return saved

    # Сначала отдельные файлы с понятными именами; архив — запасной вариант,
    # чтобы не скачивать одни и те же документы дважды.
    records.extend(save([entry for entry in entries if not entry["archive"]]))
    if not records:
        records.extend(save([entry for entry in entries if entry["archive"]]))
    if target.exists() and not any(target.iterdir()):
        target.rmdir()
    if not records and tender.get("url"):
        records.append({"number": number, "file": "", "source": tender["url"]})
    return records


def _insert_sql(rows):
    lines = ["-- Загрузка кандидатов (SQLite). Для PostgreSQL замените на INSERT ... ON CONFLICT.", ""]
    columns = list(rows[0].keys())
    for row in rows:
        values = []
        for column in columns:
            value = row[column]
            if value is None or value == "":
                values.append("NULL")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(str(value))
            else:
                values.append("'" + str(value).replace("'", "''") + "'")
        lines.append(
            f"INSERT OR REPLACE INTO tender_candidates ({', '.join(columns)}) VALUES ({', '.join(values)});"
        )
    lines.append("")
    return "\n".join(lines)


def _readme(stamp, count, docs):
    return f"""# Кандидаты на участие в тендерах

Выгрузка от {stamp}. Записей: {count}. Файлов документации: {len(docs)}.

## Состав пакета

| Файл | Назначение |
|---|---|
| `candidates.csv` | Список кандидатов, разделитель `;`, кодировка UTF-8 с BOM (открывается в Excel двойным щелчком) |
| `candidates.json` | Те же данные с полными карточками и оценками — для программной загрузки |
| `schema.sql` | Схема таблицы `tender_candidates` (SQLite и PostgreSQL) |
| `import.sql` | Готовые `INSERT OR REPLACE` для SQLite |
| `documents.csv` | Скачанные документы: номер закупки, файл, исходная ссылка |
| `docs/<номер>/` | Документация закупок (архив `documents.zip` и отдельные файлы) |

## Загрузка в SQLite

```bash
sqlite3 tenders.db < schema.sql
sqlite3 tenders.db < import.sql
```

или из Python:

```python
import sqlite3, csv, pathlib
con = sqlite3.connect("tenders.db")
con.executescript(pathlib.Path("schema.sql").read_text(encoding="utf-8"))
con.executescript(pathlib.Path("import.sql").read_text(encoding="utf-8"))
con.commit()
```

Если нужна загрузка именно из CSV:

```python
import csv, sqlite3, pathlib
con = sqlite3.connect("tenders.db")
con.executescript(pathlib.Path("schema.sql").read_text(encoding="utf-8"))
with open("candidates.csv", encoding="utf-8-sig", newline="") as fh:
    reader = csv.DictReader(fh, delimiter=";")
    rows = list(reader)
columns = list(rows[0])
placeholders = ", ".join("?" for _ in columns)
sql = f"INSERT OR REPLACE INTO tender_candidates ({{', '.join(columns)}}) VALUES ({{placeholders}})"
con.executemany(sql, [[r[c] for c in columns] for r in rows])
con.commit()
```

## Загрузка в PostgreSQL

```bash
psql -d tenders -f schema.sql
psql -d tenders -c "\\copy tender_candidates FROM 'candidates.csv' WITH (FORMAT csv, HEADER true, DELIMITER ';')"
```

Для `import.sql` в PostgreSQL замените `INSERT OR REPLACE` на:

```sql
INSERT INTO tender_candidates (...) VALUES (...)
ON CONFLICT (number) DO UPDATE SET
  basket_status = EXCLUDED.basket_status,
  note = EXCLUDED.note,
  updated_at = EXCLUDED.updated_at;
```

## Поля

- `basket_status` — решение по кандидату: `analysis` (на анализ), `participate` (участвуем), `decline` (не участвуем);
- `decision` и `reason` — оценка релевантности от DeepSeek;
- `note` — ваш комментарий к кандидату;
- `price_rub` — цена числом (может быть пустой, если не указана);
- `deadline` — окончание подачи заявок, `дд.мм.гггг`.

Документация скачивается на момент выгрузки: сначала отдельные файлы площадки, архив вложений — как запасной вариант; для ЕИС — вложения со вкладки «Документы» извещения (нужен доступ к zakupki.gov.ru). Папка закупки создаётся только под реально скачанные файлы, поэтому пустых каталогов в пакете нет. Если площадка файлы не отдала, в `documents.csv` остаётся ссылка на карточку закупки. Скачивание ограничено по времени (около 2 минут на всю выгрузку): что не успело скачаться, остаётся ссылкой на карточку.
"""


def export_basket():
    items = [item for item in load_basket() if item["status"] == "analysis"]
    if not items:
        raise ValueError("Корзина пуста: отметьте предложения со статусом «На анализ» перед выгрузкой")
    stamp = agent.datetime.now(agent.MOSCOW).strftime("%Y-%m-%d_%H-%M-%S")
    folder = EXPORT_DIR / stamp
    folder.mkdir(parents=True, exist_ok=True)
    docs_root = folder / "docs"
    docs_root.mkdir(exist_ok=True)

    rows = []
    for item in items:
        tender, assessment = item["tender"], item["assessment"]
        rows.append({
            "number": item["number"],
            "platform": tender.get("platform", "eis"),
            "law": tender.get("law", ""),
            "title": tender.get("title", ""),
            "customer": tender.get("customer", ""),
            "price_text": tender.get("price_text", ""),
            "price_rub": tender.get("price_rub") or "",
            "deadline": tender.get("deadline", ""),
            "tender_status": tender.get("status", ""),
            "published": tender.get("published", ""),
            "url": tender.get("url", ""),
            "decision": assessment.get("decision", ""),
            "confidence": assessment.get("confidence", ""),
            "reason": assessment.get("reason", ""),
            "basket_status": item["status"],
            "basket_status_name": item["status_name"],
            "note": item["note"],
            "added_at": item["added_at"],
            "updated_at": item["updated_at"],
        })

    fields = list(rows[0].keys())
    with (folder / "candidates.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)

    (folder / "candidates.json").write_text(
        json.dumps({"exported_at": stamp, "items": items}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (folder / "schema.sql").write_text(SCHEMA_SQL, encoding="utf-8")
    (folder / "import.sql").write_text(_insert_sql(rows), encoding="utf-8")

    session = requests.Session()
    docs = []
    deadline = time.monotonic() + EXPORT_TIME_LIMIT_SEC
    try:
        for tender in (item["tender"] for item in items):
            if time.monotonic() >= deadline:
                print("Лимит времени на скачивание документации исчерпан; остальные закупки остаются ссылками на карточки.", flush=True)
                break
            try:
                docs.extend(_documentation(tender, docs_root, session, deadline=deadline))
            except (OSError, RuntimeError, ValueError, AttributeError, TypeError, KeyError):
                continue
    finally:
        session.close()

    # Пустые папки закупок в пакете не нужны: если ни один файл не скачался,
    # каталог удаляется (rmdir не тронет непустую папку).
    for path in sorted(docs_root.glob("*"), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass

    with (folder / "documents.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["number", "file", "source"], delimiter=";")
        writer.writeheader()
        writer.writerows(docs)

    (folder / "README.md").write_text(_readme(stamp, len(rows), docs), encoding="utf-8")

    files = sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())
    zip_path = shutil.make_archive(str(folder), "zip", str(folder))

    # Корзина очищается после успешного формирования пакета:
    # выгруженные кандидаты больше не должны попадать в следующую выгрузку.
    with closing(_basket_connection()) as connection, connection:
        connection.execute("DELETE FROM basket")

    return {"path": str(folder), "zip": str(zip_path), "stamp": stamp, "files": files, "docs": docs}


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.message = "Проверка ещё не запускалась"
        self.error = ""
        self.warning = ""
        self.logs = []

    def status(self):
        with self.lock:
            return {"running": self.running, "message": self.message, "error": self.error, "warning": self.warning, "logs": self.logs[-30:]}

    def start(self):
        with self.lock:
            if self.running:
                raise ValueError("Проверка уже выполняется")
            agent.read_config(CONFIG_PATH)
            if not key_is_set():
                raise ValueError("Укажите API-ключ DeepSeek в настройках")
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            if dotenv_values(ENV_PATH).get("DEEPSEEK_API_KEY"):
                env.pop("DEEPSEEK_API_KEY", None)
            # Путь к проекту содержит кириллицу — используем короткое имя (8.3),
            # чтобы subprocess.Popen не падал на кодировке папки проекта.
            short_base = get_short_path(BASE)
            agent_path = str(Path(short_base) / "agent.py")
            process = subprocess.Popen(
                [sys.executable, agent_path], cwd=short_base, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            self.running = True
            self.message = "Запускаем проверку..."
            self.error = ""
            self.warning = ""
            self.logs = []
            threading.Thread(target=self.monitor, args=(process,), daemon=True).start()

    def monitor(self, process):
        for line in process.stdout:
            line = line.strip()
            if line:
                with self.lock:
                    self.logs.append(line)
                    if line.startswith("Внимание:"):
                        self.warning = line
                    self.message = line
        code = process.wait()
        process.stdout.close()
        with self.lock:
            self.running = False
            if code:
                self.error = self.logs[-1] if self.logs else f"Проверка завершилась с кодом {code}"
                self.message = "Не удалось завершить проверку"
            else:
                self.message = "Проверка завершена"


class Handler(BaseHTTPRequestHandler):
    server_version = "TenderMonitor"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def send_data(self, status, content, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, status, data):
        self.send_data(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def send_file_download(self, file_path, filename):
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def valid_host(self):
        return self.headers.get("Host", "").lower() == f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if not self.valid_host():
            self.send_json(403, {"error": "Недопустимый адрес"})
            return
        path = urlsplit(self.path).path
        try:
            if path == "/":
                self.send_data(200, (BASE / "web.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/settings":
                self.send_json(200, {"config": current_settings(), "has_api_key": key_is_set()})
            elif path == "/api/status":
                self.send_json(200, self.server.job.status())
            elif path == "/api/results":
                self.send_json(200, {"results": load_results(), "basket": load_basket(), "statuses": BASKET_STATUSES})
            elif path.startswith("/api/download/"):
                stamp = path.rsplit("/", 1)[-1]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", stamp):
                    self.send_json(404, {"error": "Страница не найдена"})
                    return
                zip_path = EXPORT_DIR / f"{stamp}.zip"
                if not zip_path.exists():
                    self.send_json(404, {"error": "Пакет не найден"})
                    return
                self.send_file_download(zip_path, f"{stamp}.zip")
            else:
                self.send_json(404, {"error": "Страница не найдена"})
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.send_json(500, {"error": str(exc)})

    def do_POST(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        if not self.valid_host() or self.headers.get("Origin") != origin or self.headers.get_content_type() != "application/json":
            self.send_json(403, {"error": "Запрос разрешён только из локального интерфейса"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("Недопустимый размер запроса")
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            path = urlsplit(self.path).path
            if path == "/api/settings":
                with self.server.job.lock:
                    if self.server.job.running:
                        raise ValueError("Дождитесь завершения проверки, прежде чем менять настройки")
                    save_settings(data)
                self.send_json(200, {"ok": True, "has_api_key": key_is_set()})
            elif path == "/api/run":
                self.server.job.start()
                self.send_json(202, {"ok": True})
            elif path == "/api/basket":
                with self.server.job.lock:
                    if self.server.job.running:
                        raise ValueError("Дождитесь завершения проверки, прежде чем менять список кандидатов")
                    update_basket(data)
                self.send_json(200, {"ok": True, "basket": load_basket()})
            elif path == "/api/export":
                result = export_basket()
                self.send_json(200, result)
            else:
                self.send_json(404, {"error": "Страница не найдена"})
        except (ValueError, UnicodeError, OSError, sqlite3.Error) as exc:
            self.send_json(400, {"error": str(exc)})


def create_server(port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.job = Job()
    ensure_basket_table()
    return server


def main():
    try:
        import faulthandler

        crash_log = (BASE / "crash.log").open("a", encoding="utf-8")
        faulthandler.enable(crash_log)
        print(f"Журнал аварийных завершений: {BASE / 'crash.log'}", flush=True)
    except (OSError, ImportError):
        crash_log = None
    parser = argparse.ArgumentParser(description="Локальный веб-интерфейс мониторинга закупок")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    try:
        server = create_server(args.port)
    except OSError as exc:
        print(f"Не удалось открыть локальный интерфейс: {exc}")
        return 1
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Откройте в браузере: {url}", flush=True)
    print("Не закрывайте это окно, пока пользуетесь интерфейсом.", flush=True)
    if args.open:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
