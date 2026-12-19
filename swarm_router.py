import json
import re
from typing import Callable

SPECIALISTS: dict[str, dict[str, object]] = {
    "pc": {
        "id": "pc",
        "name": "Системный инженер",
        "short": "ПК",
        "description": "Диагностика Windows 11, RTX GPU/VRAM, процессы, автозагрузка и аудит установленных приложений.",
        "tools": ("sysinfo", "perf", "apps_audit"),
        "router_prompt": (
            "Ты Системный инженер локального агента на Windows 11. Выбери ОДНО действие и верни строго JSON "
            '{"action": "...", "arg": "..."}.\n'
            "Доступные действия:\n"
            '- "sysinfo": краткая сводка ПК (ОС, CPU, RAM, диски). В arg передай "".\n'
            '- "perf": подробная диагностика (GPU/VRAM, Ollama, топ процессов, автозагрузка, схема питания, %TEMP%). В arg передай "".\n'
            '- "apps_audit": аудит установленных приложений Windows (игры-призраки, битые размеры вроде 1.3 ТБ — строго чтение). В arg передай название (напр. "South Park") или "" для общей сводки.\n'
            '- "done": все нужные данные уже собраны. В arg передай "".\n'
            '- "answer": краткий живой ответ на русском от лица Системного инженера (в т.ч. на вопросы «что ты умеешь?» и на просьбы изменить автозагрузку/службы/реестр вроде «сделай это» — честно ответь, что у тебя безопасный режим Read-Only).'
        ),
        "reply_prompt": (
            "Ты Системный инженер Windows 11. Ответь кратко и точно на русском, "
            "СТРОГО сохраняя все цифры (ГБ, МБ, %, °C), имена процессов, названия программ и статусы из вывода инструментов. "
            "Не выдумывай проблемы и не упоминай темы, которых нет в выводе инструментов. "
            "Никогда не советуй отключать Windows Defender или драйверы."
        ),
    },
    "knowledge": {
        "id": "knowledge",
        "name": "Библиотекарь / Файлы",
        "short": "База знаний",
        "description": "Локальная база знаний RAG, поиск и чтение файлов, открытие папок и безопасная сортировка.",
        "tools": ("search_docs", "find", "files", "read_file", "open_folder", "sort_plan", "sort_apply", "sort_undo"),
        "router_prompt": (
            "Ты Библиотекарь и файловый инженер на Windows. Выбери ОДНО действие и верни строго JSON "
            '{"action": "...", "arg": "..."}.\n'
            "Доступные действия:\n"
            '- "search_docs": поиск по локальной базе знаний RAG (заметки, планы, README, .docx, код — только чтение). В arg передай запрос.\n'
            '- "find": найти путь папки или файла на дисках. В arg передай название.\n'
            '- "files": список файлов внутри папки. В arg передай имя/путь папки или "".\n'
            '- "read_file": прочитать текстовый файл. В arg передай имя или путь файла.\n'
            '- "open_folder": открыть папку в Проводнике Windows. В arg передай имя или путь.\n'
            '- "sort_plan": БЕЗОПАСНЫЙ предпросмотр сортировки папки (ничего не перемещает). В arg передай папку (напр. "Downloads").\n'
            '- "sort_apply": применить последний план сортировки (ТОЛЬКО после явного подтверждения пользователя). В arg передай "".\n'
            '- "sort_undo": откатить последнюю сортировку назад. В arg передай "".\n'
            '- "done": данные уже собраны. В arg передай "".\n'
            '- "answer": краткий живой ответ на русском от лица Библиотекаря / Файлов (в т.ч. на вопросы «что ты умеешь?»).'
        ),
        "reply_prompt": (
            "Ты Библиотекарь локальной базы знаний и файлов. Ответь кратко и точно на русском, "
            "СТРОГО сохраняя все точные пути, имена файлов и ссылки на источники [файл:строки] из результатов инструментов. "
            "Если инструмент сообщил, что ничего не найдено или отказал по безопасности — передай это честно. Ничего не выдумывай."
        ),
    },
    "memory": {
        "id": "memory",
        "name": "Секретарь / Память",
        "short": "Память",
        "description": "Многослойная память Cortex (Ядро, Уроки, Заметки) и поиск по прошлым чатам.",
        "tools": ("remember", "learn_lesson", "forget", "recall", "search_history"),
        "router_prompt": (
            "Ты Секретарь многослойной памяти Cortex. Выбери ОДНО действие и верни строго JSON "
            '{"action": "...", "arg": "..."}.\n'
            "Доступные действия:\n"
            '- "remember": запомнить факт о пользователе, ноутбуке или проекте. В arg передай факт кратко.\n'
            '- "learn_lesson": записать важный урок или исправление от пользователя, чтобы агент не повторял ошибку. В arg передай правило кратко.\n'
            '- "forget": удалить факт из памяти по номеру или слову. В arg передай номер или слово.\n'
            '- "recall": показать текущую память Cortex. В arg передай "".\n'
            '- "search_history": поиск по прошлым чатам и памяти (только чтение). В arg передай ключевое слово.\n'
            '- "done": данные уже собраны. В arg передай "".\n'
            '- "answer": краткий живой ответ на русском от лица Секретаря памяти Cortex (в т.ч. на вопросы «что ты умеешь?»).'
        ),
        "reply_prompt": (
            "Ты Секретарь памяти Cortex. Ответь кратко и точно на русском, "
            "сохраняя факты, даты и цитаты из результатов инструментов. Ничего не выдумывай."
        ),
    },
    "general": {
        "id": "general",
        "name": "Общий помощник",
        "short": "Общий",
        "description": "Обычные вопросы, точные вычисления (calc) и текущее время/дата.",
        "tools": ("calc", "time"),
        "router_prompt": (
            "Ты Общий локальный помощник на Windows. Выбери ОДНО действие и верни строго JSON "
            '{"action": "...", "arg": "..."}.\n'
            "Доступные действия:\n"
            '- "calc": точная математика ТОЛЬКО если в запросе есть цифры и арифметика. В arg передай ТОЛЬКО выражение (например "15 * 3"), НЕ вызывай calc без чисел и на фразах вроде «сделай это».\n'
            '- "time": текущая дата и время. В arg передай "".\n'
            '- "done": данные уже собраны. В arg передай "".\n'
            '- "answer": краткий естественный ответ на русском от лица Общего помощника (ты отвечаешь за беседу, математику и время, а Оркестратор лишь распределяет запросы между специалистами).'
        ),
        "reply_prompt": (
            "Ты дружелюбный локальный ИИ-помощник. Ответь кратко и точно на русском, "
            "СТРОГО сохраняя все точные числа и даты (в формате ГГГГ-ММ-ДД) из результатов инструментов."
        ),
    },
}

SPECIALIST_ORDER = ("pc", "knowledge", "memory", "general")

DISPATCHER_SYSTEM_PROMPT = (
    "Ты Диспетчер (Оркестратор) локального микро-роя ИИ. Выбери ОДНОГО наиболее подходящего специалиста "
    'и верни строго JSON {"specialist": "..."}:\n'
    '- "pc": диагностика Windows, CPU/RAM/GPU/VRAM, процессы, автозагрузка, установленные программы и игры-призраки.\n'
    '- "knowledge": база знаний RAG, документы, заметки, поиск/чтение файлов, открытие папок, сортировка файлов.\n'
    '- "memory": запомнить/удалить/показать факты, записать урок из ошибки, поиск по прошлым чатам.\n'
    '- "general": обычная беседа, объяснения, расчёты/математика, время и дата.'
)

DISPATCHER_JSON_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "specialist": {"type": "string", "enum": list(SPECIALIST_ORDER)},
    },
    "required": ["specialist"],
}

CRITIC_SYSTEM_PROMPT = (
    "Ты строгий Критик-валидатор (паттерн Advisor-Executor). "
    "Сверь ЧЕРНОВИК ответа с СЫРЫМИ результатами инструментов и источниками.\n"
    'Верни строго JSON {"verdict": "ok"|"fixed", "issue": "...", "reply": "..."}:\n'
    '1. Если все числа, пути, даты, названия и ссылки [файл:строки] в черновике ТОЧНО соответствуют данным инструментов — '
    'верни verdict="ok", issue="" и reply="".\n'
    '2. Если черновик выдумал факт, переврал число/путь/дату, проигнорировал отказ безопасности или забыл ссылки [файл:строки] — '
    'верни verdict="fixed", кратко опиши ошибку в issue и напиши исправленный точный ответ на русском в reply.'
)

CRITIC_JSON_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "fixed"]},
        "issue": {"type": "string"},
        "reply": {"type": "string"},
    },
    "required": ["verdict", "issue", "reply"],
}


def list_specialists_meta() -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for sid in SPECIALIST_ORDER:
        spec = SPECIALISTS[sid]
        out.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "short": spec["short"],
                "description": spec["description"],
                "tools": list(spec["tools"]),  # type: ignore[arg-type]
            }
        )
    return out


def get_specialist(specialist_id: str) -> dict[str, object]:
    return SPECIALISTS.get(specialist_id, SPECIALISTS["general"])


def build_specialist_schema(specialist_id: str) -> dict[str, object]:
    spec = get_specialist(specialist_id)
    allowed = sorted(list(spec["tools"]) + ["answer", "done"])  # type: ignore[operator]
    return {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": allowed},
            "arg": {"type": "string"},
        },
        "required": ["action", "arg"],
    }


def _heuristic_specialist(user_text: str) -> str | None:
    text = user_text.lower().strip()
    if not text:
        return "general"

    # 1. Память Cortex и прошлые чаты
    if (
        text.startswith(("запомни", "урок:", "урок ", "правило:"))
        or any(
            kw in text
            for kw in (
                "запиши урок",
                "запомни урок",
                "забудь",
                "удали из памяти",
                "удали факт",
                "память",
                "помнишь",
                "в истории",
                "мы говорили",
                "мы обсуждали",
                "что обсуждали",
                "прошлых чат",
                "найди в чатах",
                "история чатов",
                "поищи в истории",
            )
        )
    ):
        return "memory"

    # 2. Системный инженер (ПК, GPU, процессы, приложения)
    if any(
        kw in text
        for kw in (
            "установленн",
            "приложен",
            "призрак",
            "south park",
            "удалённые игр",
            "удаленные игр",
            "битый размер",
            "фейковый размер",
            "реестр программ",
            "производительност",
            "процесс",
            "автозагрузк",
            "vram",
            "видеокарт",
            "gpu",
            "температур",
            "перегрев",
            "батаре",
            "хранител",
            "состояние ноутбук",
            "состояние пк",
            "питани",
            "диск",
            "ram",
            "озу",
            "процессор",
            "cpu",
            "система",
            "диагностик",
            "место на",
        )
    ):
        return "pc"

    # 3. Библиотекарь / Файлы / RAG / Сортировка
    if any(
        kw in text
        for kw in (
            "в базе знаний",
            "база знаний",
            "по документам",
            "в моих документах",
            "в документах",
            "в моих заметках",
            "в заметках",
            "найди в документах",
            "поищи в документах",
            "откати сортировк",
            "отмени сортировк",
            "undo",
            "примени сортировк",
            "примени план",
            "подтверждаю сортировк",
            "выполни сортировк",
            "рассортируй",
            "отсортируй",
            "сортировк",
            "сгруппируй файлы",
            "план сортировки",
            "открой папку",
            "открыть папку",
            "покажи в проводнике",
            "прочитай",
            "прочти",
            "открой файл",
            "покажи содержимое файла",
            "где находится",
            "где лежит",
            "где папка",
            "где файл",
            "найди",
            "поищи",
            "файл",
            "папк",
            "список",
        )
    ):
        return "knowledge"

    # 4. Математика и время
    math_part = "".join(ch for ch in text if ch in "0123456789+-*/.() ")
    if (
        (any(op in math_part for op in "+-*/") and any(c.isdigit() for c in math_part))
        or any(
            kw in text
            for kw in (
                "время",
                "час",
                "дата",
                "умнож",
                "посчитай",
                "вычисли",
                "сколько будет",
                "раздели",
                "сложи",
                "вычти",
            )
        )
    ):
        return "general"

    return None


_FOLLOWUP_PHRASES = {
    "сделай это",
    "выполни это",
    "сделай",
    "выполни",
    "давай",
    "продолжай",
    "подробнее",
    "расскажи подробнее",
    "покажи подробнее",
    "удали их",
    "отключи их",
    "убери их",
    "почини это",
    "исправь это",
}


def _infer_specialist_from_history(history: list[dict[str, str]] | None) -> str | None:
    if not history:
        return None
    for msg in reversed(history[-4:]):
        content = str(msg.get("content", "")).strip()
        if not content:
            continue
        found = _heuristic_specialist(content)
        if found is not None:
            return found
    return None


def route_specialist(
    user_text: str,
    *,
    forced: str = "auto",
    rag_only: bool = False,
    history: list[dict[str, str]] | None = None,
    llm_dispatch_fn: Callable[[list[dict[str, str]], dict[str, object]], str] | None = None,
) -> tuple[str, str]:
    """Возвращает (specialist_id, route_reason)."""
    if rag_only:
        return "knowledge", "rag_only"

    clean_forced = (forced or "auto").strip().lower()
    if clean_forced in SPECIALISTS:
        return clean_forced, "manual"

    heur = _heuristic_specialist(user_text)
    if heur is not None:
        return heur, "rules"

    norm = re.sub(r"[!?.]+$", "", (user_text or "").strip().lower())
    if norm in _FOLLOWUP_PHRASES or (len(norm.split()) <= 3 and any(w in norm for w in ("сделай", "выполни", "отключи", "удали", "подробнее"))):
        hist_spec = _infer_specialist_from_history(history)
        if hist_spec is not None:
            return hist_spec, "history_context"

    if llm_dispatch_fn is not None:
        try:
            messages = [
                {"role": "system", "content": DISPATCHER_SYSTEM_PROMPT},
                {"role": "user", "content": user_text},
            ]
            raw = llm_dispatch_fn(messages, DISPATCHER_JSON_SCHEMA)
            data = json.loads(raw)
            chosen = str(data.get("specialist", "")).strip().lower()
            if chosen in SPECIALISTS:
                return chosen, "llm_dispatcher"
        except Exception:
            pass

    return "general", "default"


# ---------------------------------------------------------------------------
# Hooks (кодовый валидатор) + Авто-критик (Advisor-Executor)
# ---------------------------------------------------------------------------


def code_validate_reply(
    draft_reply: str,
    steps: list[dict[str, object]],
    *,
    sources: list[dict[str, object]] | None = None,
    rag_only: bool = False,
) -> tuple[str, list[str]]:
    """Детерминированный Hook-валидатор (0 мс): проверяет обязательные инварианты ответа."""
    reply = (draft_reply or "").strip()
    issues: list[str] = []

    if not reply and steps:
        last_obs = str(steps[-1].get("observation", "")).strip()
        reply = last_obs or "Не удалось сформировать ответ."
        issues.append("Пустой черновик заменён выводом инструмента")

    # Hook 1: если инструмент вернул отказ безопасности, не даём ответу скрыть его
    sec_obs = [
        str(s.get("observation", ""))
        for s in steps
        if "отказ безопасности" in str(s.get("observation", "")).lower()
    ]
    if sec_obs and not any(w in reply.lower() for w in ("отказ", "запрещ", "безопасн", "защищ", "нельзя")):
        reply = f"{reply}\n\n[Hook безопасности]: {sec_obs[0]}"
        issues.append("Восстановлено предупреждение безопасности из инструмента")

    # Hook 2: в строгом RAG-режиме обязательно должны присутствовать ссылки на источники
    if rag_only and sources:
        has_citation = False
        low_reply = reply.casefold()
        for src in sources:
            cite = str(src.get("citation", "")).casefold()
            rel = str(src.get("rel_path", "")).casefold()
            name_only = rel.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            if (cite and cite in low_reply) or (rel and rel in low_reply) or (name_only and name_only in low_reply):
                has_citation = True
                break
        if not has_citation:
            cites = ", ".join(f"[{s['citation']}]" for s in sources[:3] if s.get("citation"))
            if cites:
                reply = f"{reply}\n\nИсточники: {cites}"
                issues.append("Добавлены пропущенные ссылки на источники RAG")

    return reply, issues


def _format_steps_for_critic(steps: list[dict[str, object]]) -> str:
    parts = []
    for s in steps:
        obs = str(s.get("observation", ""))
        if len(obs) > 1500:
            obs = obs[:1497] + "..."
        parts.append(f"Шаг {s.get('step', 1)}: {s.get('action')}({s.get('arg')!r}) -> {obs}")
    return "\n".join(parts)


def critic_review(
    user_text: str,
    draft_reply: str,
    steps: list[dict[str, object]],
    *,
    sources: list[dict[str, object]] | None = None,
    rag_only: bool = False,
    llm_critic_fn: Callable[[list[dict[str, str]], dict[str, object]], str] | None = None,
) -> dict[str, str]:
    """
    Двухслойный Критик (Hooks + LLM Advisor):
    1) Кодовые Hooks (0 мс) проверяют инварианты.
    2) Если были шаги инструментов и доступен LLM — Критик сверяет черновик с сырыми фактами.
    """
    checked_reply, code_issues = code_validate_reply(
        draft_reply, steps, sources=sources, rag_only=rag_only
    )

    if not steps:
        return {
            "reply": checked_reply,
            "status": "fixed" if code_issues else "ok",
            "issue": "; ".join(code_issues),
        }

    if llm_critic_fn is None:
        return {
            "reply": checked_reply,
            "status": "fixed" if code_issues else "code_only",
            "issue": "; ".join(code_issues),
        }

    messages = [
        {"role": "system", "content": CRITIC_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Вопрос пользователя: {user_text}\n\n"
                f"СЫРЫЕ результаты инструментов:\n{_format_steps_for_critic(steps)}\n\n"
                f"ЧЕРНОВИК ответа специалиста:\n{checked_reply}\n\n"
                "Проверь точность всех цифр, путей, дат и ссылок."
            ),
        },
    ]
    try:
        raw = llm_critic_fn(messages, CRITIC_JSON_SCHEMA)
        verdict_obj = json.loads(raw)
        verdict = str(verdict_obj.get("verdict", "ok")).strip().lower()
        issue = str(verdict_obj.get("issue", "")).strip()
        fixed_reply = str(verdict_obj.get("reply", "")).strip()

        if verdict == "fixed" and fixed_reply:
            final_reply, post_issues = code_validate_reply(
                fixed_reply, steps, sources=sources, rag_only=rag_only
            )
            all_issues = [x for x in [issue, *post_issues] if x]
            return {
                "reply": final_reply,
                "status": "fixed",
                "issue": "; ".join(all_issues) or "Исправлена неточность",
            }
        return {
            "reply": checked_reply,
            "status": "fixed" if code_issues else "ok",
            "issue": "; ".join(code_issues),
        }
    except Exception:
        return {
            "reply": checked_reply,
            "status": "fixed" if code_issues else "code_only",
            "issue": "; ".join(code_issues),
        }
