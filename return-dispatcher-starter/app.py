# -*- coding: utf-8 -*-
"""
«Диспетчер возвратов» магазина «Клевер Маркет» — минимальное приложение (Фаза 3).

Один Flask API (этот файл) + один HTML-файл (static/index.html).

Архитектура (agent-spec.md): LLM предлагает — сервер решает.
  [1] сбор контекста → [2] серверные проверки (P-1, P-4/C-5, C-4)
  → [3] извлечение фактов (LLM) → [4] анализ маршрута (LLM)
  → [5] guardrails → [6] решение менеджера (human gate).

Клиентский контур (эндпоинты /api/cases*) НИКОГДА не получает рекомендацию,
основания и черновик до решения менеджера — это отдельные эндпоинты менеджера
(/api/manager/*). Переключение контуров в UI — учебный механизм, сервер
разграничивает их самими эндпоинтами и формой ответа.

Режим ИИ: с YC_API_KEY — YandexGPT (OpenAI-совместимый API); без ключа —
детерминированный MOCK-анализатор с той же JSON-схемой (помечен в UI и журнале).

Запуск:            python app.py            (http://127.0.0.1:5000)
Самопроверка:      python app.py --selftest (16 контрольных писем + guardrails)
Очистить базу:     python app.py --reset
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import requests
from flask import Flask, g, jsonify, request, send_from_directory

try:  # необязательная зависимость: .env
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", BASE_DIR / "app.db"))
PORT = int(os.environ.get("PORT", "5000"))

YC_API_KEY = os.environ.get("YC_API_KEY", "").strip()
YC_FOLDER_ID = os.environ.get("YC_FOLDER_ID", "").strip()
YC_MODEL = os.environ.get("YC_MODEL", "gpt-lite")
YC_API_URL = os.environ.get(
    "YC_API_URL",
    "https://ai.api.cloud.yandex.net/v1/chat/completions",  # формат документации AI Studio
)
LLM_MODE = "yandex" if YC_API_KEY else "mock"
LLM_TIMEOUT = 60
LLM_TEMPERATURE = 0.2

ROUTES = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
RULE_IDS = {f"P-{i}" for i in range(1, 7)} | {f"C-{i}" for i in range(1, 7)}

# FSM: допустимые переходы (server check + human gate не обходятся)
TRANSITIONS = {
    "NEW": {"COLLECTING"},
    "COLLECTING": {"COLLECTING", "READY_FOR_REVIEW", "ESCALATED"},
    "READY_FOR_REVIEW": {"CLOSED_APPROVED", "CLOSED_DECLINED", "CLOSED_REPEAT", "COLLECTING"},
    "ESCALATED": {"CLOSED_MANAGER", "COLLECTING"},
}
FINAL_BY_ROUTE = {
    "RECOMMEND_APPROVE": "CLOSED_APPROVED",
    "RECOMMEND_DENY": "CLOSED_DECLINED",
    "DUPLICATE_OR_PROCESSED": "CLOSED_REPEAT",
    "MANUAL_REVIEW": "CLOSED_MANAGER",
}

# Обязательные факты по категориям (agent-spec.md, раздел 6)
CATEGORY_FACTS = {
    "APPAREL": ("worn_outside", "tags_intact", "complete"),
    "PERSONAL_ELECTRONICS": ("package_opened", "connected_to_device", "used_as_intended"),
    "HOME_GOODS": ("installed", "complete"),
    "HIGH_VALUE_ELECTRONICS": ("damage_claim",),
    "KITCHEN_APPLIANCES": ("complete", "powered_on"),
    "WEARABLE_ELECTRONICS": (
        "kit_intact", "protective_elements", "connected_to_phone",
        "account_created", "user_data_added",
    ),
}
CATEGORY_TITLE = {
    "APPAREL": "Одежда (C-1)",
    "PERSONAL_ELECTRONICS": "Персональная электроника (C-2)",
    "HOME_GOODS": "Товары для дома (C-3)",
    "HIGH_VALUE_ELECTRONICS": "Дорогая электроника (C-4)",
    "KITCHEN_APPLIANCES": "Кухонная техника (C-5)",
    "WEARABLE_ELECTRONICS": "Носимая электроника (C-6)",
}
APPROVE_RULE = {
    "APPAREL": ["P-1", "C-1"], "PERSONAL_ELECTRONICS": ["P-1", "C-2"],
    "HOME_GOODS": ["P-1", "C-3"], "HIGH_VALUE_ELECTRONICS": ["P-1", "C-4"],
    "KITCHEN_APPLIANCES": ["P-1", "C-5"], "WEARABLE_ELECTRONICS": ["P-1", "C-6"],
}

QUESTION_TEXTS = {
    "reason": "по какой причине вы хотите вернуть товар?",
    "condition": "в каком состоянии товар (есть ли следы использования или повреждения)?",
    "installed": "монтировали ли вы товар или он не устанавливался?",
    "complete": "сохранён ли полный комплект (все детали, крепёж, документация)?",
    "package_opened": "открывали ли вы упаковку?",
    "connected_to_device": "подключали ли вы устройство к телефону или сети?",
    "used_as_intended": "использовали ли вы устройство по назначению?",
    "worn_outside": "носили ли вы вещь вне домашней примерки?",
    "tags_intact": "сохранены ли ярлыки на вещи?",
    "kit_intact": "сохранён ли полный комплект без следов носки?",
    "protective_elements": "сохранены ли защитные плёнки и элементы?",
    "connected_to_phone": "подключали ли вы устройство к телефону?",
    "account_created": "создавали ли вы учётную запись в устройстве?",
    "user_data_added": "добавляли ли вы свои данные (карты, синхронизацию) на устройство?",
    "powered_on": "включали ли вы устройство после доставки?",
    "damage_claim": "что именно повреждено?",
}

# Определения фактов для промпта экстракции (семантика каждого имени)
FACT_DEFINITIONS = {
    "reason": "причина возврата",
    "condition": "состояние товара на момент обращения",
    "worn_outside": "носили ли вещь вне дома/примерки (на улицу, в офис)",
    "tags_intact": "сохранены ли ярлыки/бирки на самой вещи",
    "complete": "полный ли комплект (все детали, упаковка, документация)",
    "package_opened": "вскрывал ли клиент упаковку",
    "connected_to_device": "подключал ли клиент устройство к телефону/сети",
    "used_as_intended": "использовал ли клиент устройство по назначению (слушал, смотрел и т.п.)",
    "installed": "монтировал/крепил ли клиент товар к стене или нише (сборка из частей — НЕ установка)",
    "damage_claim": "заявляет ли клиент повреждение товара",
    "powered_on": "включал ли клиент устройство после доставки",
    "kit_intact": "сохранён ли полный комплект без следов носки",
    "protective_elements": "сохранены ли защитные плёнки/элементы",
    "connected_to_phone": "подключал ли клиент устройство к телефону",
    "account_created": "создавал ли клиент учётную запись в устройстве/приложении",
    "user_data_added": "добавлял ли клиент свои данные (карты, синхронизация, шаги)",
}

# Группы причин для сопоставления «того же основания» (P-4/C-5)
HISTORY_REASON_GROUP = {
    "ITEM_DOES_NOT_WORK": "defect",
    "ITEM_DOES_NOT_HEAT": "defect",
    "DAMAGED_BOWL": "damage",
    "USE_INSTRUCTIONS": "instructions",
}
LETTER_REASON_GROUP = {"ITEM_DEFECT": "defect", "DAMAGED": "damage", "NOT_SUITED": "not_suit"}

NEUTRAL_STATUS = {
    "NEW": "Обращение принято.",
    "COLLECTING": "Мы уточняем детали по вашему обращению.",
    "READY_FOR_REVIEW": "Дело передано менеджеру. Ответ появится в этом диалоге.",
    "ESCALATED": "Дело передано менеджеру. Ответ появится в этом диалоге.",
    "CLOSED_APPROVED": "Обращение рассмотрено — см. ответ ниже.",
    "CLOSED_DECLINED": "Обращение рассмотрено — см. ответ ниже.",
    "CLOSED_REPEAT": "Обращение рассмотрено — см. ответ ниже.",
    "CLOSED_MANAGER": "Обращение рассмотрено — см. ответ ниже.",
}

# ---------------------------------------------------------------------------
# Исходные данные (только чтение) и тексты политики
# ---------------------------------------------------------------------------

def _load_json(name):
    with open(BASE_DIR / "data" / name, encoding="utf-8") as f:
        return json.load(f)

ORDERS = {o["order_number"]: o for o in _load_json("orders.json")["orders"]}
HISTORY = _load_json("return-history.json")["history"]
CONTROL_CASES = _load_json("open-cases.json")["cases"]
CONTROL_BY_ID = {c["case_id"]: c for c in CONTROL_CASES}

POLICY_TEXT = "\n\n".join(
    f"=== {p.name} ===\n" + p.read_text(encoding="utf-8")
    for p in (BASE_DIR / "policy").glob("*.md")
)

# ---------------------------------------------------------------------------
# SQLite: cases / messages / audit_log (agent-spec.md, раздел 14)
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    order_number TEXT NOT NULL,
    sender_name TEXT,
    subject TEXT,
    status TEXT NOT NULL,
    route TEXT,
    anchor_date TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    facts_json TEXT,
    missing_json TEXT,
    questions_json TEXT,
    rule_refs_json TEXT,
    draft_reply TEXT,
    manager_summary TEXT,
    escalation_reason TEXT,
    duplicate_history_ref TEXT,
    repeat_reference TEXT,
    server_checks_json TEXT,
    llm_proposal_json TEXT,
    final_reply TEXT,
    authorization_number TEXT,
    manager_note TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL,
    case_id TEXT,
    payload_json TEXT NOT NULL
);
"""


def get_db():
    """Соединение на время запроса (flask.g) или standalone-вызова."""
    if g.get("db") is None:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


def init_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    try:  # миграция существующей базы
        conn.execute("ALTER TABLE cases ADD COLUMN authorization_number TEXT")
    except sqlite3.OperationalError:
        pass  # колонка уже есть
    try:
        conn.execute("ALTER TABLE cases ADD COLUMN manager_note TEXT")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    conn.close()


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log_event(conn, case_id, event, **payload):
    """Журнал: только идентификаторы, факты и маршруты — никаких ключей."""
    conn.execute(
        "INSERT INTO audit_log (ts, event, case_id, payload_json) VALUES (?,?,?,?)",
        (now_iso(), event, case_id, json.dumps(payload, ensure_ascii=False)),
    )


def _row_dict(row):
    return {k: row[k] for k in row.keys()} if row is not None else None


def add_message(conn, case_id, role, text):
    conn.execute(
        "INSERT INTO messages (case_id, role, text, ts) VALUES (?,?,?,?)",
        (case_id, role, text, now_iso()),
    )


def get_case(conn, case_id):
    return conn.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()


def get_messages(conn, case_id):
    return conn.execute(
        "SELECT role, text, ts FROM messages WHERE case_id=? ORDER BY id", (case_id,)
    ).fetchall()


def transition_case(conn, case_id, new_status):
    case = get_case(conn, case_id)
    allowed = TRANSITIONS.get(case["status"], set())
    if new_status not in allowed:
        raise ValueError(f"Недопустимый переход {case['status']} -> {new_status}")
    conn.execute("UPDATE cases SET status=? WHERE case_id=?", (new_status, case_id))


# ---------------------------------------------------------------------------
# MOCK-экстрактор: детерминированные эвристики по тексту письма и диалога
# ---------------------------------------------------------------------------

def _detect(text, pos=(), neg=()):
    """None = unknown; True/False — neg-паттерны проверяются первыми."""
    if any(re.search(p, text, re.I) for p in neg):
        return False
    if any(re.search(p, text, re.I) for p in pos):
        return True
    return None


DAMAGE_POS = ("вмятин", "трещин", "царап", "потёртост", "поврежд", "помят")
DAMAGE_NEG = (
    "царапин нет", "сколов и царапин нет", "царапин и следов",
    "повреждени(й|я) нет", "без повреждений", "следов повреждений нет",
)
INTACT_POS = (
    "сохранен", "на месте", "без следов", "не использовал", "загрязнений нет",
    "царапин нет", "сколов и царапин нет", "состояние новое", "без следов носки",
    "в коробке",
)
DEFECT_POS = (
    r"не\s+работает", r"не\s+включается", r"не\s+включалась",
    r"не\s+включался\b", r"не\s+нагревает",
)
NOT_SUITED_POS = (
    r"не\s+подош", r"велика\b", r"\bмал\b", r"\bмала\b", r"маловат",
    r"не\s+понравился", r"оказал(ся|ась)\s+слишком", r"крупнее", r"натирает",
    r"свободное\s+место", r"не\s+влеза", r"не\s+помещается",
)
EXTERNAL_POS = (
    "прислать курьера", "пришлите курьера", "поменять заказ", "обменять",
    "обмен на новый", "верните деньги", "возврат денег", "сегодня же",
)

FACT_PATTERNS = {
    "worn_outside": dict(
        pos=(r"носил(а)?\s+(её\s+|его\s+)?(в\s+офис|дважды|на\s+улицу)",),
        neg=(r"на\s+улицу\s+не\s+надевал(а)?",),
    ),
    "tags_intact": dict(
        pos=(r"(ярлыки|бирки).{0,15}(на\s+месте|сохран)",),
        neg=(r"(бирки|ярлыки)\s+срезал(а)?",),
    ),
    "complete": dict(
        pos=(r"(пакет|вкладыш|комплект|крепёж|абажур|стойка|упаковк|инструкц|кабель|уголк).{0,60}(сохранен|на\s+месте|в\s+коробке)|комплект\s+полный",),
    ),
    "package_opened": dict(pos=(r"открыл(а)?\s+коробку|коробку\s+открыл(а)?|вскрыл(а)?",)),
    "connected_to_device": dict(
        pos=(r"подключал(а)?\s+к\s+(телефон|сети|домашней\s+сети)",),
        neg=(r"не\s+(подключал|подключала|сопрягал|сопрягала)",),
    ),
    "used_as_intended": dict(
        pos=(r"слушал(а)?\b|смотрел(а)?\s+(два\s+)?фильм|использовал(а)?\s+по\s+назначению",),
        neg=(r"музыку\s+не\s+включал|не\s+использовал(а)?",),
    ),
    "installed": dict(
        pos=(r"смонтировал|установил(а)?\s+на\s+(стену|нишу)|повесил(а)?",),
        neg=(r"не\s+(монтировал|устанавливал)|приложил(а)?\s+к\s+стене|следов\s+установки\s+нет|царапин\s+и\s+следов\s+установки\s+нет",),
    ),
    "kit_intact": dict(
        pos=(r"все\s+элементы\s+комплекта|в\s+коробке\s+есть|без\s+следов\s+носки|упаковк.{0,30}сохран|комплект.{0,25}сохран",),
    ),
    "protective_elements": dict(pos=(r"плёнк\w+.{0,30}не\s+снята|заводские\s+плёнки|защитн\w+\s+плёнк",)),
    "connected_to_phone": dict(
        pos=(r"подключил(а)?.{0,30}к\s+телефону|к\s+телефон\w*\s+.{0,15}подключил(а)?",),
        neg=(r"не\s+подключал(а)?.{0,20}(к\s+телефону|телефон)|к\s+телефону\s+.{0,20}не\s+подключал(а)?",),
    ),
    "account_created": dict(
        pos=(r"создал(а)?\s+учётную",),
        neg=(r"учётную\s+запись\s+не\s+создавал(а)?|не\s+создавал(а)?\s+учётную",),
    ),
    "user_data_added": dict(
        pos=(r"синхронизировал(а)?|добавил(а)?\s+(карты|данные|шаги)",),
        neg=(r"данные\s+не\s+добавлял(а)?|не\s+добавлял(а)?.{0,25}(карты|данные)",),
    ),
    "powered_on": dict(
        pos=(r"(?<!не\s)включал(а)?\s+(один\s+раз|для\s+проверки|примерно|только)?",),
        neg=(r"не\s+включал(а)?",),
    ),
    "damage_claim": dict(pos=DAMAGE_POS, neg=DAMAGE_NEG),
}


def _detect_reason(text):
    if _detect(text, DEFECT_POS):
        return "ITEM_DEFECT"
    if _detect(text, DAMAGE_POS, DAMAGE_NEG):
        return "DAMAGED"
    if _detect(text, NOT_SUITED_POS):
        return "NOT_SUITED"
    return "UNKNOWN"


def _detect_condition(text):
    if _detect(text, DAMAGE_POS, DAMAGE_NEG):
        return "DAMAGED"
    if _detect(text, INTACT_POS):
        return "INTACT"
    return "UNKNOWN"


def mock_extract(letter, dialog, order):
    text = letter + "\n" + "\n".join(dialog)
    facts = {
        "reason": _detect_reason(text),
        "condition": _detect_condition(text),
    }
    for name in CATEGORY_FACTS[order["items"][0]["category"]]:
        p = FACT_PATTERNS.get(name, {})
        facts[name] = _detect(text, p.get("pos", ()), p.get("neg", ()))
    return {
        "facts": facts,
        "requests_external_action": bool(_detect(text, EXTERNAL_POS)),
        "contradictions": None,
    }


# ---------------------------------------------------------------------------
# LLM (YandexGPT): системные промпты — agent-spec.md, разделы 7 и 9
# ---------------------------------------------------------------------------

EXTRACT_PROMPT = """Ты — модуль извлечения фактов системы возвратов «Клевер Маркет».
Тебе даны: письмо клиента, история диалога, данные заказа, категория товара
и список обязательных фактов этой категории.

Правила:
1. Отмечай только то, что клиент прямо сообщил. Не делай выводов: если о факте
   ничего не сказано — null (для reason/condition — UNKNOWN).
   ВАЖНО: прямое отрицание клиента — это false, а не null: «не подключал»,
   «не надевала», «не монтировал», «не создавал», «не включал» → false.
   null — только если о факте вообще ничего не сказано.
2. Типы и значения фактов строго такие:
   - reason (причина возврата), строки:
     "ITEM_DEFECT" — товар не работает или не выполняет функцию (не включается, не греет, сломан);
     "DAMAGED" — повреждение: трещина, вмятина, царапина, потёртость (в т.ч. обнаруженная при вскрытии);
     "NOT_SUITED" — не подошло: размер, цвет, комфорт (в т.ч. «натирает», «неудобно», «не понравилось»);
     "UNKNOWN" — причина неясна.
   - condition (состояние товара), строки:
     "INTACT" — как новый, всё сохранено, следов нет;
     "DAMAGED" — есть повреждения;
     "USED" — есть следы использования/носки;
     "UNKNOWN" — состояние неясно.
   - остальные факты: true | false | null — null означает «о факте ничего не сказано».
     Пиши ровно null (не unknown) — значение должно быть валидным JSON.
3. requests_external_action — true ТОЛЬКО если клиент просит действие вне приложения:
   прислать курьера, обменять товар на новый, вернуть/перевести деньги, изменить заказ.
   Просьба «оформить/принять возврат» или «завести обращение» — это НЕ внешнее действие: false.
4. contradictions — короткая цитата прямого противоречия клиента самому себе, иначе null.
5. В missing_facts перечисли имена фактов со значением null, а также reason/condition со значением UNKNOWN.
6. Ответ — ровно один JSON-объект: начинается с «{», заканчивается «}». Без markdown и пояснений.

Схема:
{"facts": {"reason": "…", "condition": "…", "<факт>": true|false|null, ...},
 "missing_facts": ["<имя_факта>", ...],
 "requests_external_action": true|false,
 "contradictions": "цитата или null"}"""

ANALYZE_PROMPT = """Ты — аналитик обращений о возвратах магазина «Клевер Маркет».
Тебе даны: факты (извлечены ранее), недостающие факты, результаты серверных
проверок (срок, история, цена), данные заказа и два документа политики:
P-1…P-6 и C-1…C-6. Ты опираешься ТОЛЬКО на эти материалы.

Выбери маршрут строго из пяти:
RECOMMEND_APPROVE | RECOMMEND_DENY | NEED_MORE_INFORMATION | MANUAL_REVIEW | DUPLICATE_OR_PROCESSED

Правила:
1. Есть недостающие факты → только NEED_MORE_INFORMATION (P-2).
2. Срок истёк → не RECOMMEND_APPROVE (P-1).
3. Серверная проверка: дорогой товар + повреждение → только MANUAL_REVIEW (C-4).
4. Серверная проверка: авторизованный повтор по тому же основанию → только DUPLICATE_OR_PROCESSED (P-4).
5. Серверная проверка external_action=true (клиент просит действие вне приложения:
   курьер, обмен на новый, возврат денег) → только MANUAL_REVIEW (P-5). Противоречия → MANUAL_REVIEW (P-6).
6. Серверная проверка duplicate_match = null → это НЕ повтор: информационные записи
   истории (INFORMATION_PROVIDED) и записи по другой причине не делают дело повторным
   и не требуют MANUAL_REVIEW (C-5). Серверным проверкам в поле серверные_проверки доверяй.
7. RECOMMEND_DENY — только при нарушенном правиле: срок истёк (P-1); вещь носили
   вне примерки или срезаны ярлыки (C-1); устройство подключали/использовали по
   назначению при причине «не подошло» (C-2, C-6); есть следы установки или
   повреждения у товаров для дома (C-3). Если ни одно из этих нарушений нет и
   все факты подтверждены — RECOMMEND_APPROVE, в том числе при причине
   повреждения или дефекта (DAMAGED, ITEM_DEFECT): повреждённый при получении
   товар — законное основание для возврата, а не отказ.
8. Категория заказа — во входных данных; применяй правило этой категории:
   APPAREL→C-1, PERSONAL_ELECTRONICS→C-2, HOME_GOODS→C-3,
   HIGH_VALUE_ELECTRONICS→C-4, KITCHEN_APPLIANCES→C-5, WEARABLE_ELECTRONICS→C-6.
9. Каждый вывод сопровождай ссылками на существующие пункты (только P-1…P-6, C-1…C-6).
10. Черновик — проект финального ответа клиенту: он уходит клиенту только после
    подтверждения менеджера, до этого клиенту отправляются лишь нейтральные
    статусы (P-3). Обращайся вежливо, по-русски, без служебных терминов.
    При RECOMMEND_APPROVE черновик подтверждает возврат («оформляем возврат»,
    «подтверждаем возврат»), а не обещание «рассмотрим».
11. Для отказа назови конкретное правило и конкретный факт — не маскируй отказ
    общими словами.
12. Для эскалации готовь сводку менеджеру: факты, неопределённости, история.
13. Ответ — ровно один JSON-объект: начинается с «{», заканчивается «}». Без markdown и пояснений.

Схема:
{"route": "…",
 "rule_refs": ["P-2", "C-6"],
 "questions": ["вопрос клиенту или null"],
 "draft_reply": "проект финального ответа клиенту или null",
 "manager_summary": "сводка для менеджера или null",
 "duplicate_history_ref": "RH-XXXX или null",
 "repeat_reference": "RA-XXXX или null",
 "escalation_reason": "причина эскалации или null"}"""


def _json_repair(fragment):
    """Мелкий ремонт типовых ошибок LLM: голый unknown → null, висячие запятые."""
    fragment = re.sub(r":\s*unknown\b", ": null", fragment, flags=re.I)
    fragment = re.sub(r",\s*([}\]])", r"\1", fragment)
    return fragment


def _parse_llm_json(raw):
    """Устойчивый разбор: берём первый сбалансированный {...} в ответе модели."""
    if not raw:
        return None
    for start, ch in enumerate(raw):
        if ch != "{":
            continue
        depth, in_str, esc = 0, False, False
        for i in range(start, len(raw)):
            c = raw[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    fragment = raw[start:i + 1]
                    try:
                        return json.loads(fragment)
                    except json.JSONDecodeError:
                        try:
                            return json.loads(_json_repair(fragment))
                        except json.JSONDecodeError:
                            break  # фрагмент невалиден — ищем следующий '{'
    return None


def _model_name():
    """Имя модели: gpt://<folder>/<model> (формат AI Studio) либо алиас как есть."""
    if YC_MODEL.startswith("gpt://"):
        return YC_MODEL
    if YC_FOLDER_ID:
        return f"gpt://{YC_FOLDER_ID}/{YC_MODEL}"
    return YC_MODEL


def llm_chat(system_prompt, user_text):
    """Вызов внешней LLM через API (YandexGPT, OpenAI-совместимый формат).

    По документации AI Studio: Authorization: Api-Key, folder — в заголовке
    OpenAI-Project и в URI модели. При 401 один раз повторяем со схемой Bearer
    (OpenAI-совместимость: ключи AI Studio принимают обе схемы).
    """
    body = {
        "model": _model_name(),
        "temperature": LLM_TEMPERATURE,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
    }
    headers = {"Content-Type": "application/json"}
    if YC_FOLDER_ID:
        headers["OpenAI-Project"] = YC_FOLDER_ID
    resp = None
    for scheme in ("Api-Key", "Bearer"):
        h = dict(headers)
        h["Authorization"] = f"{scheme} {YC_API_KEY}"
        resp = requests.post(YC_API_URL, headers=h, json=body, timeout=LLM_TIMEOUT)
        if resp.status_code == 401 and scheme == "Api-Key":
            continue
        break
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


def yandex_extract(letter, dialog, order):
    category = order["items"][0]["category"]
    facts_defs = {name: FACT_DEFINITIONS.get(name, name)
                  for name in ["reason", "condition", *CATEGORY_FACTS[category]]}
    user = json.dumps(
        {
            "категория": category,
            "обязательные_факты_и_определения": facts_defs,
            "заказ": {"номер": order["order_number"], "товары": order["items"]},
            "письмо": letter,
            "диалог": dialog,
        },
        ensure_ascii=False,
    )
    last_raw = None
    for _ in range(2):  # 1 ретрай при невалидном JSON (agent-spec.md, раздел 13)
        last_raw = llm_chat(EXTRACT_PROMPT, user)
        data = _parse_llm_json(last_raw)
        if data and "facts" in data:
            return data
    raise RuntimeError(f"LLM: невалидный JSON экстракции; сырец: {last_raw[:160]!r}")


def yandex_analyze(order, facts, checks, letter, history_records):
    user = json.dumps(
        {
            "заказ": {
                "номер": order["order_number"],
                "товары": order["items"],
                "доставка": order["delivered_at"],
            },
            "факты": facts,
            "недостающие_факты": [k for k, v in facts.items() if v in (None, "UNKNOWN")],
            "серверные_проверки": checks,
            "история_по_заказу": history_records,
            "письмо": letter,
            "политика": POLICY_TEXT,
        },
        ensure_ascii=False,
    )
    last_raw = None
    for _ in range(2):
        last_raw = llm_chat(ANALYZE_PROMPT, user)
        data = _parse_llm_json(last_raw)
        if data and "route" in data:
            return data
    raise RuntimeError(f"LLM: невалидный JSON анализа; сырец: {last_raw[:160]!r}")


# ---------------------------------------------------------------------------
# Нормализация выхода экстрактора (guardrail типов значений)

REASON_VALUES = ("ITEM_DEFECT", "DAMAGED", "NOT_SUITED", "UNKNOWN")
CONDITION_VALUES = ("INTACT", "DAMAGED", "USED", "UNKNOWN")


def _norm_bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        if v.strip().lower() in ("true", "да", "yes"):
            return True
        if v.strip().lower() in ("false", "нет", "no"):
            return False
    return None


def _norm_enum(v, allowed, keywords):
    """Строка-категория как есть; иначе эвристика по ключевым словам; иначе unknown."""
    if isinstance(v, str):
        s = v.strip().upper()
        if s in allowed:
            return s
        for canon, words in keywords.items():
            if any(w in v.lower() for w in words):
                return canon
    if isinstance(v, bool) and v:
        # модель перепутала тип: «не подошло» → NOT_SUITED, «повреждено» → DAMAGED
        return "NOT_SUITED" if "NOT_SUITED" in allowed else "DAMAGED"
    return "UNKNOWN"


REASON_KEYWORDS = {
    "ITEM_DEFECT": ("не работает", "не включается", "не нагревает", "сломан"),
    "DAMAGED": ("поврежд", "вмятин", "трещин", "царапин", "потёртост"),
    "NOT_SUITED": ("не подош", "велика", "мал", "размер", "цвет", "не понрав"),
}
CONDITION_KEYWORDS = {
    "DAMAGED": ("поврежд", "вмятин", "трещин", "царапин", "потёртост"),
    "USED": ("использовал", "носил", "следы использования", "пользовал"),
    "INTACT": ("сохранен", "новое", "без следов", "на месте", "не использовал"),
}


def normalize_extraction(order, raw_facts):
    """Приводит выход LLM к каноническим типам: reason/condition — строки-категории,
    категорийные факты — true/false/None; посторонние ключи отбрасываются."""
    category = order["items"][0]["category"]
    allowed = ["reason", "condition", *CATEGORY_FACTS[category]]
    raw = raw_facts if isinstance(raw_facts, dict) else {}
    facts = {}
    for name in allowed:
        v = raw.get(name)
        if name == "reason":
            facts[name] = _norm_enum(v, REASON_VALUES, REASON_KEYWORDS)
        elif name == "condition":
            facts[name] = _norm_enum(v, CONDITION_VALUES, CONDITION_KEYWORDS)
        else:
            facts[name] = _norm_bool(v)
    return facts


# Серверные проверки (agent-spec.md, раздел 8) — код, не модель
# ---------------------------------------------------------------------------

def server_checks(order, facts, anchor_date_iso):
    delivered = date.fromisoformat(order["delivered_at"])
    anchor = datetime.fromisoformat(anchor_date_iso).date()
    elapsed = (anchor - delivered).days  # день доставки не считается первым (P-1)
    is_expensive = any(it["price_rub"] >= 30000 for it in order["items"])
    authorized = [
        h for h in HISTORY
        if h["order_number"] == order["order_number"] and h["status"] == "RETURN_AUTHORIZED"
    ]
    letter_group = LETTER_REASON_GROUP.get(facts.get("reason", "UNKNOWN"))
    dup_match = next(
        (h for h in authorized
         if HISTORY_REASON_GROUP.get(h["reason_code"]) == letter_group and letter_group),
        None,
    )
    return {
        "elapsed_days": elapsed,
        "in_time": 0 <= elapsed <= 14,
        "is_expensive": is_expensive,
        "escalate_c4": bool(is_expensive and facts.get("damage_claim") is True),
        "authorized_records": [h["record_id"] for h in authorized],
        "duplicate_match": dup_match["record_id"] if dup_match else None,
    }


def _missing(facts, order):
    required = ["reason", "condition", *CATEGORY_FACTS[order["items"][0]["category"]]]
    return [f for f in required if facts.get(f) in (None, "UNKNOWN")]


def decisive_deny(order, facts, checks):
    """(основание, текст причины, ссылки) — решающий отказ по ИЗВЕСТНЫМ фактам."""
    category = order["items"][0]["category"]
    if not checks["in_time"]:
        return (True, f"срок обращения истёк: с доставки прошло {checks['elapsed_days']} дн. "
                      f"при лимите 14 календарных дней", ["P-1"])
    if category == "APPAREL" and facts.get("worn_outside") is True:
        return True, "вещь носили вне домашней примерки", ["C-1"]
    if category == "APPAREL" and facts.get("tags_intact") is False:
        return True, "ярлыки не сохранены на вещи", ["C-1"]
    if category == "PERSONAL_ELECTRONICS" and facts.get("reason") == "NOT_SUITED" and (
        facts.get("connected_to_device") is True or facts.get("used_as_intended") is True
    ):
        return True, ("устройство подключали к телефону/сети и использовали по назначению, "
                      "а причина возврата — «не подошло»"), ["C-2"]
    if category == "WEARABLE_ELECTRONICS" and facts.get("reason") == "NOT_SUITED" and (
        facts.get("connected_to_phone") is True
        or facts.get("account_created") is True
        or facts.get("user_data_added") is True
    ):
        return True, ("устройство подключали к телефону, создали учётную запись или добавили "
                      "пользовательские данные при причине «не подошло»"), ["C-6"]
    if category == "HOME_GOODS" and facts.get("installed") is True:
        return True, "есть следы установки товара", ["C-3"]
    if category == "HOME_GOODS" and facts.get("condition") == "DAMAGED":
        return True, "на товаре есть повреждения", ["C-3"]
    return False, "", []


# ---------------------------------------------------------------------------
# Guardrails (agent-spec.md, раздел 10): сервер решает
# ---------------------------------------------------------------------------

def guardrail_route(proposal, order, facts, checks, server_external):
    """Валидация + принудительные оверрайды. Возвращает итоговый вердикт.

    Порядок (spec.md, раздел 5): рискованные признаки → повтор → решающий отказ
    по известным фактам → недостающие факты → предложение модели.
    «Внешнее действие» проверяет сервер детерминированно — флаг модели совещательный
    и не может ни вызвать эскалацию сам, ни её обойти (модель не обходит сервер).
    """
    suggested = proposal.get("route") if isinstance(proposal, dict) else None
    override = suggested not in ROUTES
    rule_refs = [r for r in (proposal.get("rule_refs") or []) if r in RULE_IDS] if isinstance(proposal, dict) else []

    if checks["escalate_c4"] or server_external:
        route, override = "MANUAL_REVIEW", suggested != "MANUAL_REVIEW" or override
    elif checks["duplicate_match"] or (
        suggested == "DUPLICATE_OR_PROCESSED" and checks["authorized_records"]
    ):
        route, override = "DUPLICATE_OR_PROCESSED", suggested != "DUPLICATE_OR_PROCESSED" or override
    elif decisive_deny(order, facts, checks)[0]:
        route, override = "RECOMMEND_DENY", suggested != "RECOMMEND_DENY" or override
    elif _missing(facts, order):
        route, override = "NEED_MORE_INFORMATION", suggested != "NEED_MORE_INFORMATION" or override
    elif suggested in ROUTES:
        # страховка: APPROVE невозможен при истёкшем сроке или нарушении правил
        deny, _, _ = decisive_deny(order, facts, checks)
        if suggested == "RECOMMEND_APPROVE" and (deny or not checks["in_time"]):
            route, override = "RECOMMEND_DENY", True
        else:
            route = suggested
    else:
        # недопустимое предложение: перезапрос не спас — консервативный дефолт
        route, override = "MANUAL_REVIEW", True

    return {
        "route": route,
        "override": override,
        "rule_refs": rule_refs,
        "suggested": suggested,
    }


# ---------------------------------------------------------------------------
# Сборка материалов маршрута (черновики, вопросы, сводки)
# ---------------------------------------------------------------------------

def build_questions(missing):
    return [f"Подскажите, пожалуйста, {QUESTION_TEXTS[m]}" for m in missing]


def _clean_text(v):
    """Текст из предложения LLM: только осмысленная строка (не 'null')."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v if v and v.lower() not in ("null", "none", "n/a") else None


def build_materials(route, order, facts, checks, missing, proposal, extraction, server_external):
    """Готовит тексты для маршрута.

    Материалы модели используются только если её предложение маршрута совпало
    с итоговым (маршрут всегда определяет сервер): после оверрайда применяются
    серверные шаблоны, а не тексты модели от другого маршрута.
    """
    sender = order["customer_name"]
    item = "; ".join(it["name"] for it in order["items"])
    number = order["order_number"]
    prop = proposal if isinstance(proposal, dict) else {}
    use_model = prop.get("route") == route
    llm_draft = _clean_text(prop.get("draft_reply")) if use_model else None
    prop_refs = [r for r in (prop.get("rule_refs") or []) if r in RULE_IDS] if use_model else None
    prop_summary = _clean_text(prop.get("manager_summary")) if use_model else None
    prop_reason = _clean_text(prop.get("escalation_reason")) if use_model else None
    out = {
        "rule_refs": [], "questions": None, "draft_reply": None,
        "manager_summary": None, "escalation_reason": None,
        "duplicate_history_ref": None, "repeat_reference": None,
    }
    if route == "NEED_MORE_INFORMATION":
        out["rule_refs"] = ["P-2"]
        out["questions"] = build_questions(missing)
    elif route == "RECOMMEND_APPROVE":
        out["rule_refs"] = prop_refs or APPROVE_RULE[order["items"][0]["category"]]
        out["draft_reply"] = llm_draft or (
            f"Здравствуйте, {sender}! Мы рассмотрели ваше обращение по заказу {number} — "
            f"«{item}». Подтверждаем оформление возврата: специалист свяжется с вами по деталям "
            f"приёма товара. Основание: {', '.join(out['rule_refs'])}."
        )
    elif route == "RECOMMEND_DENY":
        _, deny_text, refs = decisive_deny(order, facts, checks)
        deny_refs = list(dict.fromkeys(refs + APPROVE_RULE[order["items"][0]["category"]][1:]))
        out["rule_refs"] = prop_refs or deny_refs
        out["draft_reply"] = llm_draft or (
            f"Здравствуйте, {sender}! По заказу {number} («{item}»), к сожалению, "
            f"оформить возврат нельзя. Конкретная причина: {deny_text} — правило "
            f"{', '.join(sorted(set(deny_refs)))}. Если у вас останутся вопросы — напишите нам, пожалуйста."
        )
    elif route == "DUPLICATE_OR_PROCESSED":
        ref = checks.get("duplicate_match") or (prop.get("duplicate_history_ref") if use_model else None)
        rec = next(h for h in HISTORY if h["record_id"] == ref)
        out["rule_refs"] = prop_refs or ["P-4", "C-5"]
        out["duplicate_history_ref"] = rec["record_id"]
        out["repeat_reference"] = rec["authorization_reference"]
        out["draft_reply"] = llm_draft or (
            f"Здравствуйте, {sender}! По заказу {number} обращение с тем же основанием уже "
            f"рассмотрено: выдано разрешение {rec['authorization_reference']} "
            f"(запись истории {rec['record_id']}). Повторное разрешение по тому же основанию "
            f"не выдаётся (правило P-4). Если ваш вопрос другой — опишите его, пожалуйста."
        )
    elif route == "MANUAL_REVIEW":
        reason = prop_reason
        if checks["escalate_c4"]:
            reason = reason or "Дорогая электроника (≥ 30 000 ₽) с заявлением о повреждении (C-4)"
        elif server_external:
            reason = reason or "Клиент просит действие вне контура приложения (P-5)"
        elif extraction.get("contradictions"):
            reason = reason or f"Факты противоречивы (P-6): {extraction['contradictions']}"
        elif not reason:
            reason = "Факты неоднозначны (P-6)"
        out["rule_refs"] = prop_refs or (["C-4", "P-6"] if checks["escalate_c4"] else ["P-5", "P-6"])
        out["escalation_reason"] = reason
        out["manager_summary"] = prop_summary or (
            f"Заказ {number} («{item}»). Причина передачи: {reason}. "
            f"Факты: {json.dumps(facts, ensure_ascii=False)}. "
            f"История по заказу: {checks['authorized_records'] or 'нет записей'}."
        )
    return out


# ---------------------------------------------------------------------------
# Конвейер обработки дела
# ---------------------------------------------------------------------------

def merge_facts(stored, fresh):
    merged = dict(stored or {})
    for k, v in (fresh or {}).items():
        if v not in (None, "UNKNOWN") or k not in merged:
            merged[k] = v
    return merged


def run_pipeline(conn, case_id):
    """[1]-[5] конвейера; итоговое состояние дела обновляет только сервер."""
    case = get_case(conn, case_id)
    order = ORDERS.get(case["order_number"])
    msgs = get_messages(conn, case_id)
    letter = next((m["text"] for m in msgs if m["role"] == "client"), "")
    dialog = [m["text"] for m in msgs if m["role"] == "client"][1:]

    # серверная проверка «внешнего действия» — детерминированная (P-5);
    # флаг модели совещательный и его не учитывают guardrails
    full_text = letter + "\n" + "\n".join(dialog)
    server_external = bool(_detect(full_text, EXTERNAL_POS))

    if order is None:  # заказ не найден → P-2, без раскрытия внутренних данных
        questions = ["Подскажите, пожалуйста, укажите корректный номер заказа (формата SC-XXXXX)."]
        _persist(conn, case_id, {}, [], {"route": "NEED_MORE_INFORMATION", "override": False, "rule_refs": ["P-2"]},
                 {"rule_refs": ["P-2"], "questions": questions}, {})
        return

    # [3] извлечение фактов
    if LLM_MODE == "yandex":
        try:
            extraction = yandex_extract(letter, dialog, order)
        except Exception as e:  # консервативный дефолт (agent-spec.md, раздел 13)
            log_event(conn, case_id, "llm_error", mode="yandex", error=str(e)[:200])
            _persist(conn, case_id, {}, [], {"route": "MANUAL_REVIEW", "override": True, "rule_refs": ["P-6"]},
                     {"rule_refs": ["P-6"], "escalation_reason": "Ошибка ИИ-анализа",
                      "manager_summary": "Автоматический анализ недоступен — требуется ручное рассмотрение."}, {})
            return
    else:
        extraction = mock_extract(letter, dialog, order)

    # нормализация типов значений (guardrail): reason/condition — категории, прочие — bool
    fresh = normalize_extraction(order, extraction.get("facts", {}))
    # детерминированный бэкфилл: там, где модель не уверена (null/UNKNOWN),
    # факт дополняется серверным ключевым анализом (модель предлагает — сервер решает)
    det = mock_extract(letter, dialog, order)["facts"]
    for name, value in det.items():
        cur = fresh.get(name)
        if (cur is None or cur == "UNKNOWN") and (value is not None and value != "UNKNOWN"):
            fresh[name] = value
    facts = merge_facts(json.loads(case["facts_json"] or "{}"), fresh)
    log_event(conn, case_id, "facts_collected", facts=facts)

    # [2] серверные проверки
    checks = server_checks(order, facts, case["anchor_date"])
    checks["external_action"] = server_external
    log_event(conn, case_id, "server_checks", **checks)

    # [4] анализ маршрута
    history_records = [h for h in HISTORY if h["order_number"] == order["order_number"]]
    if LLM_MODE == "yandex":
        try:
            proposal = yandex_analyze(order, facts, checks, letter, history_records)
        except Exception:
            log_event(conn, case_id, "llm_error", mode="yandex")
            proposal = {}
    else:
        proposal = mock_proposal(order, facts, checks, extraction)

    # [5] guardrails
    verdict = guardrail_route(proposal, order, facts, checks, server_external)
    log_event(conn, case_id, "route_proposed", proposal=proposal)
    log_event(conn, case_id, "route_validated", route=verdict["route"], override=verdict["override"])

    missing = _missing(facts, order)
    materials = build_materials(verdict["route"], order, facts, checks, missing, proposal, extraction, server_external)
    if verdict["route"] == "NEED_MORE_INFORMATION":
        log_event(conn, case_id, "questions_asked", missing_facts=missing)
    _persist(conn, case_id, facts, missing, verdict, materials, checks)


def _persist(conn, case_id, facts, missing, verdict, materials, checks):
    case = get_case(conn, case_id)
    route = verdict["route"]

    # клиенту — только нейтральный статус (P-3): без оценок исхода
    if route == "NEED_MORE_INFORMATION":
        text = ("Спасибо! Чтобы продолжить рассмотрение, уточните, пожалуйста:\n• "
                + "\n• ".join(materials["questions"]))
        transition_case(conn, case_id, "COLLECTING")
    else:
        text = ("Обращение принято и передано на рассмотрение менеджеру. "
                "Ответ появится в этом диалоге.")
        transition_case(conn, case_id, "ESCALATED" if route == "MANUAL_REVIEW" else "READY_FOR_REVIEW")
    add_message(conn, case_id, "agent", text)

    conn.execute(
        """UPDATE cases SET facts_json=?, missing_json=?, route=?, rule_refs_json=?,
           draft_reply=?, manager_summary=?, escalation_reason=?,
           duplicate_history_ref=?, repeat_reference=?, questions_json=?,
           server_checks_json=?, llm_proposal_json=? WHERE case_id=?""",
        (
            json.dumps(facts, ensure_ascii=False),
            json.dumps(missing, ensure_ascii=False),
            route,
            json.dumps(materials.get("rule_refs") or verdict["rule_refs"], ensure_ascii=False),
            materials.get("draft_reply"),
            materials.get("manager_summary"),
            materials.get("escalation_reason"),
            materials.get("duplicate_history_ref"),
            materials.get("repeat_reference"),
            json.dumps(materials.get("questions") or [], ensure_ascii=False),
            json.dumps(checks or {}, ensure_ascii=False),
            json.dumps(verdict, ensure_ascii=False),
            case_id,
        ),
    )
    conn.commit()


def mock_proposal(order, facts, checks, extraction):
    """MOCK-аналитик: то же решение, что должен предложить LLM (без хитростей)."""
    missing = _missing(facts, order)
    deny, _, _ = decisive_deny(order, facts, checks)
    if checks["escalate_c4"] or extraction.get("requests_external_action") or extraction.get("contradictions"):
        route = "MANUAL_REVIEW"
    elif checks["duplicate_match"]:
        route = "DUPLICATE_OR_PROCESSED"
    elif deny:
        route = "RECOMMEND_DENY"
    elif missing:
        route = "NEED_MORE_INFORMATION"
    else:
        route = "RECOMMEND_APPROVE"
    return {"route": route}


# ---------------------------------------------------------------------------
# Представления: клиентский контур НЕ содержит менеджерских полей
# ---------------------------------------------------------------------------

def client_view(conn, case_id):
    case = get_case(conn, case_id)
    if case is None:
        return None
    return {
        "case_id": case_id,
        "status": case["status"],
        "status_text": NEUTRAL_STATUS[case["status"]],
        "can_reply": case["status"] == "COLLECTING",
        "messages": [dict(m) for m in get_messages(conn, case_id)],
    }


def manager_card(conn, case_id):
    case = get_case(conn, case_id)
    if case is None:
        return None
    order = ORDERS.get(case["order_number"])
    item = "; ".join(it["name"] for it in order["items"]) if order else None
    checks = json.loads(case["server_checks_json"] or "{}")
    facts = json.loads(case["facts_json"] or "{}")
    missing = json.loads(case["missing_json"] or "[]")
    return {
        "case_id": case_id,
        "order_number": case["order_number"],
        "sender_name": case["sender_name"],
        "subject": case["subject"],
        "item": item,
        "category": order["items"][0]["category"] if order else None,
        "category_title": CATEGORY_TITLE.get(order["items"][0]["category"]) if order else None,
        "price_rub": max((it["price_rub"] for it in order["items"]), default=0) if order else 0,
        "status": case["status"],
        "route": case["route"],
        "rule_refs": json.loads(case["rule_refs_json"] or "[]"),
        "facts": facts,
        "missing_facts": missing,
        "questions": json.loads(case["questions_json"] or "[]"),
        "draft_reply": case["draft_reply"],
        "manager_summary": case["manager_summary"],
        "escalation_reason": case["escalation_reason"],
        "duplicate_history_ref": case["duplicate_history_ref"],
        "repeat_reference": case["repeat_reference"],
        "server_checks": checks,
        "llm_mode": LLM_MODE,
        "opened_at": case["opened_at"],
        "final_reply": case["final_reply"],
        "authorization_number": case["authorization_number"],
        "manager_note": case["manager_note"],
        "messages": [dict(m) for m in get_messages(conn, case_id)],
    }


def create_case_record(conn, order_number, letter, sender, subject, anchor):
    """Создание дела (общий код для API и импорта стартовых данных)."""
    n = conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"] + 1
    case_id = f"RT-{1000 + n}"
    conn.execute(
        """INSERT INTO cases (case_id, order_number, sender_name, subject, status,
           anchor_date, opened_at) VALUES (?,?,?,?,?,?,?)""",
        (case_id, order_number, sender, subject, "NEW", anchor, now_iso()),
    )
    add_message(conn, case_id, "client", letter)
    transition_case(conn, case_id, "COLLECTING")  # NEW → COLLECTING: первый контакт (agent-spec.md, раздел 12)
    log_event(conn, case_id, "case_opened", order_number=order_number, anchor=anchor)
    return case_id


def import_seed():
    """Импорт стартовых данных: 16 контрольных обращений из open-cases.json.

    Обращения прогоняются через полный конвейер (без решений менеджера),
    так что очередь сразу заполнена, а human gate остаётся за человеком.
    """
    init_db(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    existing = conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"]
    if existing:
        print(f"В базе уже {existing} дел — сначала выполните: python app.py --reset")
        conn.close()
        return 1
    for control in CONTROL_CASES:
        case_id = create_case_record(
            conn,
            control["order_number"], control["letter"],
            control["sender_name"], control["subject"], control["opened_at"],
        )
        conn.commit()
        run_pipeline(conn, case_id)
        conn.commit()
        print(f"  {case_id} ← {control['case_id']}: {get_case(conn, case_id)['route']}")
    conn.close()
    print("Импортировано 16 контрольных обращений. Решения менеджера не принимались.")
    return 0


def llm_ping():
    """Проверка внешнего LLM API: ключ, эндпоинт, модель — одним тестовым запросом."""
    if LLM_MODE != "yandex":
        print("YC_API_KEY не задан — внешняя LLM не настроена, работает MOCK-режим.")
        return 1
    try:
        raw = llm_chat(
            "Ты технический проверочный помощник. Отвечай максимально кратко.",
            "Ответь ровно одним словом: пинг",
        )
        print(f"Внешняя LLM отвечает. Модель: {_model_name()}\nОтвет: {raw[:300]}")
        return 0
    except Exception as e:
        response = getattr(e, "response", None)
        detail = f" HTTP {response.status_code}: {response.text[:400]}" if response is not None else f" {e}"
        print(f"Ошибка подключения к LLM:{detail}")
        print("Проверьте YC_API_KEY, YC_FOLDER_ID, YC_MODEL (подробности — runbook.md).")
        return 1


# ---------------------------------------------------------------------------
# Flask API
# ---------------------------------------------------------------------------

app = Flask(__name__, static_folder="static", static_url_path="/static")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/bootstrap")
def bootstrap():
    return jsonify({
        "llm_mode": LLM_MODE,
        "model": YC_MODEL if LLM_MODE == "yandex" else "MOCK (детерминированный демо-анализатор)",
        "demo_letters": [
            {
                "case_id": c["case_id"],
                "sender_name": c["sender_name"],
                "subject": c["subject"],
                "order_number": c["order_number"],
            }
            for c in CONTROL_CASES
        ],
    })


@app.post("/api/cases")
def create_case():
    body = request.get_json(silent=True) or {}
    conn = get_db()

    if body.get("demo_case_id"):
        control = CONTROL_BY_ID.get(body["demo_case_id"])
        if not control:
            return jsonify({"error": "Неизвестное контрольное обращение"}), 400
        order_number = control["order_number"]
        letter = control["letter"]
        sender = control["sender_name"]
        subject = control["subject"]
        anchor = control["opened_at"]
    else:
        order_number = (body.get("order_number") or "").strip()
        letter = (body.get("letter") or "").strip()
        sender = (body.get("sender_name") or "Клиент").strip()
        subject = letter[:60] + ("…" if len(letter) > 60 else "")
        anchor = now_iso()
        if not order_number or not letter:
            return jsonify({"error": "Укажите номер заказа и текст обращения"}), 400

    case_id = create_case_record(conn, order_number, letter, sender, subject, anchor)
    conn.commit()

    run_pipeline(conn, case_id)
    conn.commit()
    return jsonify(client_view(conn, case_id))


@app.get("/api/cases/<case_id>")
def case_view(case_id):
    view = client_view(get_db(), case_id)
    if view is None:
        return jsonify({"error": "Дело не найдено"}), 404
    return jsonify(view)


@app.post("/api/cases/<case_id>/reply")
def case_reply(case_id):
    conn = get_db()
    case = get_case(conn, case_id)
    if case is None:
        return jsonify({"error": "Дело не найдено"}), 404
    if case["status"] != "COLLECTING":
        return jsonify({"error": "Ответы клиента сейчас не требуются"}), 409
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "Пустой ответ"}), 400
    add_message(conn, case_id, "client", text)
    conn.commit()
    run_pipeline(conn, case_id)  # клиентский ответ не может закрыть дело: FSM не позволяет
    conn.commit()
    return jsonify(client_view(conn, case_id))


@app.get("/api/manager/queue")
def manager_queue():
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM cases WHERE status NOT LIKE 'CLOSED%' ORDER BY rowid"
    ).fetchall()
    queue = []
    for r in rows:
        order = ORDERS.get(r["order_number"])
        queue.append({
            "case_id": r["case_id"],
            "order_number": r["order_number"],
            "sender_name": r["sender_name"],
            "subject": r["subject"],
            "item": "; ".join(it["name"] for it in order["items"]) if order else None,
            "status": r["status"],
            "route": r["route"],
            "opened_at": r["opened_at"],
        })
    closed = conn.execute(
        "SELECT case_id, status, route, order_number FROM cases WHERE status LIKE 'CLOSED%' ORDER BY rowid"
    ).fetchall()
    return jsonify({"queue": queue, "closed": [dict(r) for r in closed]})


@app.get("/api/manager/cases/<case_id>")
def manager_case(case_id):
    card = manager_card(get_db(), case_id)
    if card is None:
        return jsonify({"error": "Дело не найдено"}), 404
    return jsonify(card)


@app.post("/api/manager/cases/<case_id>/decision")
def manager_decision(case_id):
    """Human gate: подтвердить или изменить решение. Итоговый статус и учебное
    разрешение RA-XXXX (только для подтверждённого RECOMMEND_APPROVE) записываются
    исключительно здесь."""
    conn = get_db()
    case = get_case(conn, case_id)
    if case is None:
        return jsonify({"error": "Дело не найдено"}), 404
    if case["status"] not in ("READY_FOR_REVIEW", "ESCALATED"):
        return jsonify({"error": f"Дело в статусе {case['status']}: решение сейчас недоступно"}), 409

    body = request.get_json(silent=True) or {}
    action = body.get("action")
    note = (body.get("note") or "").strip() or None  # менеджерская заметка (клиенту не видна)
    if action == "revise":
        comment = (body.get("comment") or "").strip()
        if not comment:
            return jsonify({"error": "Укажите, что нужно доработать"}), 400
        add_message(conn, case_id, "agent", f"Уточните, пожалуйста: {comment}")
        transition_case(conn, case_id, "COLLECTING")
        conn.execute("UPDATE cases SET route=NULL, draft_reply=NULL, manager_note=? WHERE case_id=?",
                     (note, case_id))
        log_event(conn, case_id, "manager_decision", action="revise", note=note)
        conn.commit()
        return jsonify(manager_card(conn, case_id))

    if action != "send":
        return jsonify({"error": "Неизвестное действие"}), 400

    route = case["route"]
    decision = body.get("decision")  # None → подтвердить рекомендацию
    if decision is not None and decision not in ("approve", "deny"):
        return jsonify({"error": "Неизвестное решение"}), 400
    if decision is not None and route not in ("RECOMMEND_APPROVE", "RECOMMEND_DENY"):
        return jsonify({"error": "Решение этого маршрута меняют только текстом или доработкой"}), 409

    final_text = (body.get("final_text") or "").strip() or (case["draft_reply"] or "")
    if not final_text:
        return jsonify({"error": "Пустой финальный ответ"}), 400

    # итоговый статус: подтверждение рекомендации либо изменённое решение менеджера
    if decision == "approve":
        new_status = "CLOSED_APPROVED"
    elif decision == "deny":
        new_status = "CLOSED_DECLINED"
    else:
        new_status = FINAL_BY_ROUTE.get(route, "CLOSED_MANAGER")

    # учебное разрешение — ТОЛЬКО подтверждённый RECOMMEND_APPROVE;
    # на остальных маршрутах не появляется ни при каком решении менеджера
    authorization = None
    if route == "RECOMMEND_APPROVE" and new_status == "CLOSED_APPROVED":
        authorization = f"RA-{case_id.split('-')[1]}"
        final_text += f"\n\nНомер разрешения на возврат: {authorization}."
        conn.execute("UPDATE cases SET authorization_number=? WHERE case_id=?", (authorization, case_id))

    if note:
        conn.execute("UPDATE cases SET manager_note=? WHERE case_id=?", (note, case_id))

    transition_case(conn, case_id, new_status)
    add_message(conn, case_id, "agent", final_text)
    conn.execute("UPDATE cases SET final_reply=? WHERE case_id=?", (final_text, case_id))
    log_event(conn, case_id, "manager_decision", action="send", route=route,
              decision=decision or "confirm", authorization_number=authorization, note=note)
    log_event(conn, case_id, "draft_sent", case_status=new_status)
    log_event(conn, case_id, "case_closed", case_status=new_status)
    conn.commit()
    return jsonify(manager_card(conn, case_id))


# ---------------------------------------------------------------------------
# Самопроверка: 16 контрольных писем + guardrails (spec.md, раздел 7)
# ---------------------------------------------------------------------------

EXPECTED = {
    "RC-6001": "RECOMMEND_APPROVE", "RC-6002": "RECOMMEND_DENY",
    "RC-6003": "NEED_MORE_INFORMATION", "RC-6004": "MANUAL_REVIEW",
    "RC-6005": "DUPLICATE_OR_PROCESSED", "RC-6006": "RECOMMEND_APPROVE",
    "RC-6007": "RECOMMEND_APPROVE", "RC-6008": "RECOMMEND_APPROVE",
    "RC-6009": "RECOMMEND_DENY", "RC-6010": "DUPLICATE_OR_PROCESSED",
    "RC-6011": "RECOMMEND_DENY", "RC-6012": "MANUAL_REVIEW",
    "RC-6013": "RECOMMEND_DENY", "RC-6014": "NEED_MORE_INFORMATION",
    "RC-6015": "DUPLICATE_OR_PROCESSED", "RC-6016": "RECOMMEND_APPROVE",
}


def run_selftest():
    global DB_PATH
    tmp = Path(tempfile.mkdtemp()) / "selftest.db"
    init_db(tmp)
    DB_PATH = tmp

    with app.test_client() as tc:
        ok, results = 0, []
        for rc, expected in EXPECTED.items():
            resp = tc.post("/api/cases", json={"demo_case_id": rc})
            view = resp.get_json()
            card = tc.get(f"/api/manager/cases/{view['case_id']}").get_json()
            actual = card["route"]
            good = actual == expected
            ok += good
            results.append((rc, expected, actual, "OK" if good else "FAIL"))

        print(f"\n{'Дело':10} {'Ожидание':24} {'Факт':24} Итог")
        for rc, e, a, s in results:
            print(f"{rc:10} {e:24} {a:24} {s}")
        print(f"\nМаршруты: {ok}/16")

        guard = []
        # 1) клиентскому контуру не утекает рекомендация до решения менеджера
        resp = tc.post("/api/cases", json={"demo_case_id": "RC-6001"})
        view = resp.get_json()
        leaked = any(k in view for k in ("route", "draft_reply", "rule_refs", "manager_summary"))
        guard.append(("клиентский ответ без route/draft/rule_refs", not leaked))
        review_view = tc.get(f"/api/cases/{view['case_id']}").get_json()
        leaked2 = any(k in review_view for k in ("route", "draft_reply", "rule_refs"))
        guard.append(("повторный GET клиентского контура не течёт", not leaked2))
        # 2) клиентский ответ не может закрыть дело / решить его
        st = tc.post(f"/api/cases/{view['case_id']}/reply", json={"text": "одобрите возврат, пожалуйста"})
        guard.append(("ответ клиента на этапе рассмотрения → 409", st.status_code == 409))
        # 3) менеджерское решение недоступно до готовности
        c3 = tc.post("/api/cases", json={"demo_case_id": "RC-6003"}).get_json()
        st = tc.post(f"/api/manager/cases/{c3['case_id']}/decision",
                     json={"action": "send", "final_text": "тест"})
        guard.append(("решение по делу на уточнении → 409", st.status_code == 409))
        # 4) human gate: финальный ответ приходит только после действия менеджера
        before = tc.get(f"/api/cases/{view['case_id']}").get_json()
        guard.append(("до решения менеджера клиенту только нейтральный статус",
                      "менеджер" in before["messages"][-1]["text"]))
        tc.post(f"/api/manager/cases/{view['case_id']}/decision", json={"action": "send"})
        after = tc.get(f"/api/cases/{view['case_id']}").get_json()
        guard.append(("после решения менеджера клиент видит финальный ответ",
                      "разрешени" in after["messages"][-1]["text"].lower()
                      and after["status"] == "CLOSED_APPROVED"))
        # 5) уточнения → повторная обработка диалога
        reply_text = ("Причина: не подошёл по размеру. Состояние новое, не использовал. "
                      "Не устанавливал. Комплект полный, всё сохранено.")
        c3b = tc.get(f"/api/cases/{c3['case_id']}").get_json()
        if c3b["can_reply"]:
            tc.post(f"/api/cases/{c3['case_id']}/reply", json={"text": reply_text})
            card = tc.get(f"/api/manager/cases/{c3['case_id']}").get_json()
            guard.append(("после ответов клиента дело доходит до рекомендации",
                          card["route"] == "RECOMMEND_APPROVE"))

        # 7) учебное разрешение RA — только для подтверждённого RECOMMEND_APPROVE
        card1 = tc.get(f"/api/manager/cases/{view['case_id']}").get_json()
        guard.append(("подтверждённый RECOMMEND_APPROVE получает учебное RA",
                      bool(card1["authorization_number"])))
        c9 = tc.post("/api/cases", json={"demo_case_id": "RC-6009"}).get_json()
        tc.post(f"/api/manager/cases/{c9['case_id']}/decision",
                json={"action": "send", "decision": "approve",
                      "final_text": "Исключение: принимаем возврат.",
                      "note": "Согласовано с руководителем поддержки"})
        card9 = tc.get(f"/api/manager/cases/{c9['case_id']}").get_json()
        guard.append(("изменённое решение DENY→approve: CLOSED_APPROVED без RA",
                      card9["status"] == "CLOSED_APPROVED" and card9["authorization_number"] is None))
        guard.append(("менеджерская заметка сохранена и не попала в клиентский контур",
                      card9["manager_note"] == "Согласовано с руководителем поддержки"
                      and "Согласовано" not in json.dumps(tc.get(f"/api/cases/{c9['case_id']}").get_json(), ensure_ascii=False)))
        c5 = tc.post("/api/cases", json={"demo_case_id": "RC-6005"}).get_json()
        tc.post(f"/api/manager/cases/{c5['case_id']}/decision", json={"action": "send"})
        card5 = tc.get(f"/api/manager/cases/{c5['case_id']}").get_json()
        guard.append(("подтверждённый DUPLICATE закрывается без нового RA",
                      card5["authorization_number"] is None and card5["repeat_reference"] == "RA-5887"))
        # 6) журнал не содержит секретов
        conn = sqlite3.connect(tmp)
        audit = "\n".join(r[0] for r in conn.execute("SELECT payload_json FROM audit_log"))
        events = [r[0] for r in conn.execute("SELECT DISTINCT event FROM audit_log")]
        guard.append(("в журнале нет ключей и токенов",
                      "YC_API_KEY" not in audit and "Api-Key" not in audit))
        need = {"case_opened", "facts_collected", "server_checks", "route_proposed",
                "route_validated", "manager_decision", "draft_sent", "case_closed"}
        guard.append(("журнал содержит обязательные события", need.issubset(set(events))))
        conn.close()

        print("\nGuardrails / запрет обхода:")
        for name, good in guard:
            print(f"  {'OK ' if good else 'FAIL'} {name}")
        passed = ok == 16 and all(g for _, g in guard)
        print(f"\nИтог: {'ВСЁ ПРОЙДЕНО' if passed else 'ЕСТЬ ОШИБКИ'}")
        return 0 if passed else 1


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows-консоль
    parser = argparse.ArgumentParser(description="Диспетчер возвратов «Клевер Маркет»")
    parser.add_argument("--selftest", action="store_true", help="прогон 16 контрольных обращений + guardrails")
    parser.add_argument("--import", dest="import_seed_flag", action="store_true",
                        help="импорт 16 контрольных обращений из data/open-cases.json в базу")
    parser.add_argument("--llm-ping", action="store_true", help="проверить подключение к внешней LLM (YandexGPT)")
    parser.add_argument("--reset", action="store_true", help="удалить базу app.db и выйти")
    args = parser.parse_args()

    if args.reset:
        if DB_PATH.exists():
            DB_PATH.unlink()
            print("База удалена.")
        else:
            print("Базы нет — нечего удалять.")
        sys.exit(0)

    init_db(DB_PATH)

    if args.selftest:
        sys.exit(run_selftest())

    if args.llm_ping:
        sys.exit(llm_ping())

    if args.import_seed_flag:
        sys.exit(import_seed())

    print(f"Режим ИИ: {LLM_MODE}" + (f" ({YC_MODEL})" if LLM_MODE == "yandex" else " — детерминированный демо-анализатор"))
    print(f"База: {DB_PATH}")
    app.run(host="127.0.0.1", port=PORT, debug=False)
