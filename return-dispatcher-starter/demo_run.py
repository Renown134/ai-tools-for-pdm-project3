# -*- coding: utf-8 -*-
"""
Демонстрационный прогон всех 16 контрольных обращений через живой сервер.

Запуск (сервер должен работать, база — пуста):
    .venv\\Scripts\\python demo_run.py        # Windows

Порядок из задания: базовая очередь RC-6001–RC-6005, затем RC-6006,
пять обращений средней сложности RC-6007–RC-6011 и пять сложных RC-6012–RC-6016.

Для каждого обращения показывается, что агент прочитал заказ (срок P-1),
историю (P-4) и правила, выбрал маршрут из контрольной таблицы и оставил
РАЗНЫЕ материалы: клиенту — нейтральный статус или вопросы, менеджеру —
факты, основания, черновик, причину передачи или найденную историю.

Затем решения менеджера (human gate): рекомендации подтверждаются, кроме
RC-6002, где решение изменено (одобрение вместо отказа). Итоговый статус
записывается только после действия менеджера. Учебное разрешение RA-XXXX
создаётся только для подтверждённого RECOMMEND_APPROVE — ни на каком другом
маршруте не появляется.
"""

import sys

import requests

BASE = "http://127.0.0.1:5000"

GROUPS = [
    ("Базовая очередь RC-6001–RC-6005", ["RC-6001", "RC-6002", "RC-6003", "RC-6004", "RC-6005"]),
    ("Базовая очередь RC-6006", ["RC-6006"]),
    ("Средняя сложность RC-6007–RC-6011", ["RC-6007", "RC-6008", "RC-6009", "RC-6010", "RC-6011"]),
    ("Сложные RC-6012–RC-6016", ["RC-6012", "RC-6013", "RC-6014", "RC-6015", "RC-6016"]),
]

# Контрольная таблица spec.md, раздел 7 (первый проход)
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

# Ответы клиента на уточняющие вопросы (P-2 → полнота фактов → рекомендация)
CLARIFY_ANSWERS = {
    "RC-6003": ("Причина: органайзер не подошёл по размеру — не влезает на рабочий стол. "
                "Товар в состоянии нового, следов использования нет, никуда не устанавливал. "
                "Комплект полный, всё на месте."),
    "RC-6014": "Комплект полный: чаша, насадки, венчик и инструкция — всё на месте.",
}

# Менеджер подтверждает все рекомендации, кроме одной демонстрации изменения
MANAGER_OVERRIDE = {
    "RC-6002": {
        "decision": "approve",
        "final_text": ("Здравствуйте, Мария! Мы рассмотрели обращение по заказу SC-84785. "
                       "По правилам возврат персональной электроники после использования по "
                       "назначению не рекомендуется (C-2), но для вас мы делаем исключение и "
                       "принимаем возврат наушников «Арк Mini». Детали пришлём отдельным сообщением."),
    },
}

# Свои ответы менеджера для эскалированных дел (у них нет черновика клиента)
MANAGER_TEXTS = {
    "RC-6004": ("Здравствуйте, Ирина! Мы проверили обстоятельства повреждения камеры из заказа "
                "SC-84846. Оформляем компенсацию: специалист свяжется с вами по деталям."),
    "RC-6012": ("Здравствуйте, Алексей! По заказу SC-85012 согласовали замену планшета: "
                "доставку и сроки подтвердим отдельным сообщением."),
}


def api(method, path, body=None):
    r = requests.request(method, BASE + path, json=body, timeout=60)
    if r.status_code >= 400:
        raise SystemExit(f"HTTP {r.status_code} на {path}: {r.json().get('error', r.text)}")
    return r.json()


def brief(text, n=105):
    text = (text or "").replace("\n", " | ")
    return text if len(text) <= n else text[:n] + "…"


def show_case(rc, case_id, card, client):
    ch = card["server_checks"] or {}
    price = f"{card['price_rub']:,}".replace(",", " ")
    print(f"\n{case_id} · {rc} — {card['sender_name']}")
    print(f"  Заказ прочитан:  {card['order_number']} · «{card['item']}» · {card['category_title']}, {price} ₽")
    verdict = "действует" if ch.get("in_time") else "ИСТЁК"
    print(f"  Срок (P-1):      с доставки прошло {ch.get('elapsed_days')} дн. из 14 — {verdict}")
    hist = ", ".join(ch.get("authorized_records") or []) or "записей нет"
    if card.get("duplicate_history_ref"):
        hist += f" → повтор: {card['duplicate_history_ref']} (разрешение {card['repeat_reference']})"
    print(f"  История (P-4):   {hist}")
    print(f"  Правила:         {', '.join(card['rule_refs']) or '—'}")
    mark = "совпадает с таблицей" if card["route"] == EXPECTED[rc] else f"ОЖИДАЛОСЬ: {EXPECTED[rc]}"
    print(f"  Маршрут:         {card['route']} — {mark}")
    print("  Материалы (клиент ≠ менеджер):")
    print(f"    клиенту:    «{brief(client['messages'][-1]['text'])}»")
    if card.get("draft_reply"):
        print(f"    менеджеру:  черновик «{brief(card['draft_reply'])}»")
    if card.get("escalation_reason"):
        print(f"    менеджеру:  причина передачи — {card['escalation_reason']}")
    if card.get("manager_summary"):
        print(f"    менеджеру:  сводка — {brief(card['manager_summary'], 90)}")
    if card.get("missing_facts"):
        print(f"    менеджеру:  недостающие факты — {', '.join(card['missing_facts'])}")


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    state = api("GET", "/api/manager/queue")
    if state["queue"] or state["closed"]:
        raise SystemExit("База не пуста — сначала: python app.py --reset и перезапуск сервера.")

    rc_to_rt = {}
    for title, rcs in GROUPS:
        print("\n" + "=" * 72)
        print("ГРУППА:", title)
        print("=" * 72)
        for rc in rcs:
            client = api("POST", "/api/cases", {"demo_case_id": rc})
            rc_to_rt[rc] = client["case_id"]
            card = api("GET", f"/api/manager/cases/{client['case_id']}")
            show_case(rc, client["case_id"], card, client)
            if rc in CLARIFY_ANSWERS:
                client = api("POST", f"/api/cases/{client['case_id']}/reply", {"text": CLARIFY_ANSWERS[rc]})
                card = api("GET", f"/api/manager/cases/{client['case_id']}")
                print(f"    ↳ клиент ответил на уточнения → маршрут {card['route']}, статус {card['status']}")

    print("\n" + "=" * 72)
    print("РЕШЕНИЯ МЕНЕДЖЕРА (human gate): итоговый статус записывается только сейчас")
    print("=" * 72)
    results = []
    for _, rcs in GROUPS:
        for rc in rcs:
            case_id = rc_to_rt[rc]
            before = api("GET", f"/api/manager/cases/{case_id}")
            payload = {"action": "send"}
            if rc in MANAGER_OVERRIDE:
                payload.update(MANAGER_OVERRIDE[rc])
            elif rc in MANAGER_TEXTS:
                payload["final_text"] = MANAGER_TEXTS[rc]
            card = api("POST", f"/api/manager/cases/{case_id}/decision", payload)
            note = "ИЗМЕНЕНО менеджером: одобрить вопреки рекомендации" if rc in MANAGER_OVERRIDE else "подтверждено"
            auth = (f" · разрешение {card['authorization_number']}" if card["authorization_number"]
                    else " · без учебного разрешения")
            print(f"  {case_id} ({rc}) · {before['route']}: {before['status']} → {card['status']} · {note}{auth}")
            results.append((rc, case_id, before["route"], card["status"], card["authorization_number"]))

    print("\n" + "=" * 72)
    print("ИТОГОВАЯ ТАБЛИЦА")
    print("=" * 72)
    print(f"{'Обращение':10} {'Дело':8} {'Маршрут при решении':22} {'Итоговый статус':17} Разрешение")
    for rc, case_id, route, status, auth in results:
        print(f"{rc:10} {case_id:8} {route:22} {status:17} {auth or '—'}")

    expected_ra = {"RC-6001", "RC-6003", "RC-6006", "RC-6007", "RC-6008", "RC-6014", "RC-6016"}
    got_ra = {rc for rc, _, _, _, auth in results if auth}
    print("\nПРОВЕРКА: учебное разрешение — только у подтверждённых RECOMMEND_APPROVE")
    print("  получено:  ", ", ".join(sorted(got_ra)))
    print("  ожидается:  ", ", ".join(sorted(expected_ra)), "→", "OK" if got_ra == expected_ra else "РАСХОЖДЕНИЕ")
    others_ok = all(not auth for rc, _, _, _, auth in results if rc not in expected_ra)
    print("  у остальных маршрутов разрешения нет:", "OK" if others_ok else "ОШИБКА")
    print("\nГотово. Откройте http://127.0.0.1:5000 — все 16 дел видны в очереди и карточках.")


if __name__ == "__main__":
    main()
