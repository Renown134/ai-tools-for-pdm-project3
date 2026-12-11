# case-card.md — карточка дела

Карточка дела — представление одного обращения в двух контурах: у клиента и менеджера
разные данные. Разграничение выполняется сервером самими эндпоинтами и формой ответа.

## Клиентский вид — `GET /api/cases/<id>`, `POST /api/cases`

```json
{
  "case_id": "RT-1001",
  "status": "CLOSED_APPROVED",
  "status_text": "Обращение рассмотрено — см. ответ ниже.",
  "can_reply": false,
  "messages": [
    {"role": "client", "text": "Добрый день. Получила рубашку…", "ts": "…"},
    {"role": "agent",  "text": "Обращение принято и передано на рассмотрение менеджера. …", "ts": "…"},
    {"role": "agent",  "text": "Здравствуйте, Елена Морозова! … Номер разрешения на возврат: RA-1001.", "ts": "…"}
  ]
}
```

**Клиент никогда не получает:** `route`, `rule_refs`, `draft_reply`, `manager_summary`,
`escalation_reason`, менеджерскую заметку. До решения менеджера — только нейтральные статусы (P-3).
Статусы клиента: `COLLECTING` (можно отвечать на вопросы), `READY_FOR_REVIEW`/`ESCALATED`
(«передано менеджеру»), `CLOSED_*` (финальный ответ в диалоге).

## Менеджерский вид — `GET /api/manager/cases/<id>`

| Блок | Поля |
|---|---|
| Шапка | `case_id`, `order_number`, `sender_name`, `subject`, `item`, `category_title`, `price_rub`, `opened_at` |
| Состояние | `status` (FSM), `route` (маршрут), `rule_refs` (основания) |
| Серверные проверки | `server_checks`: `elapsed_days`/`in_time` (P-1), `is_expensive` (C-4), `authorized_records`, `duplicate_match` (P-4/C-5) |
| Факты | `facts` (true/false/unknown), `missing_facts` |
| Материалы агента | `questions`, `draft_reply`, `escalation_reason`, `manager_summary`, `duplicate_history_ref`, `repeat_reference` |
| Решение | `final_reply`, `authorization_number` (RA-XXXX только для подтверждённого APPROVE), `manager_note` (заметка, клиенту не видна) |
| Диалог | `messages` — полный ход общения |

Решение — `POST /api/manager/cases/<id>/decision` с телом:
`{"action": "send", "decision": "approve|deny|null", "final_text": "...", "note": "..."}`
или `{"action": "revise", "comment": "что уточнить"}`. `decision=null` — подтвердить рекомендацию;
изменение решения допускается только для `RECOMMEND_APPROVE`/`RECOMMEND_DENY`.

## Хранение (SQLite, таблица `cases`)

Колонки повторяют поля карточки: `case_id`, `order_number`, `sender_name`, `subject`,
`status`, `route`, `anchor_date` (опорная дата — дата контрольного письма или текущее время),
`opened_at`, `facts_json`, `missing_json`, `questions_json`, `rule_refs_json`, `draft_reply`,
`manager_summary`, `escalation_reason`, `duplicate_history_ref`, `repeat_reference`,
`server_checks_json`, `llm_proposal_json` (предложение модели — для журнала и разбора),
`final_reply`, `authorization_number`, `manager_note`.
Диалоги — таблица `messages` (`case_id`, `role`, `text`, `ts`); журнал — `audit_log`.

## Скриншоты интерфейса

1. `screenshots/01-interface-manager-queue.png` — менеджерский контур: очередь дел (13 открытых + 3 закрытых) с маршрутами
2. `screenshots/02-interface-client-dialog.png` — клиентский контур: полный ход диалога дела RT-1014 (вопросы → ответ клиента → финальный ответ с разрешением)
3. `screenshots/03-case-rt1014-decision.png` — RT-1014: подтверждённое решение, учебное разрешение RA-1014, заметка менеджера
4. `screenshots/04-case-rt1015-decision.png` — RT-1015: повтор — найденная история RH-5901 (RA-5901), новое разрешение не создаётся
5. `screenshots/05-case-rt1016-decision.png` — RT-1016: подтверждённый возврат полки, учебное разрешение RA-1016
