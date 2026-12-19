import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import apps_audit
import guardian
import llm_adapter
import mcp_client
import memory_store
import organizer
import pc_diag
import rag_store
import swarm_router
import tools
from tools import (
    BASE_DIR,
    MAX_FILES,
    WORKSPACE_DIR,
    tool_calc,
    tool_find,
    tool_list_files,
    tool_open_folder,
    tool_read_file,
    tool_sysinfo,
    tool_time,
)

MEMORY_FILE: Path = tools.MEMORY_FILE
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
_DEFAULT_OLLAMA_URL = OLLAMA_URL
_DEFAULT_OLLAMA_MODEL = OLLAMA_MODEL
MAX_HISTORY = 6
MAX_STEPS = 3
MAX_TOOL_OBSERVATION_CHARS = 3500
_LAST_LLM_STATS: dict[str, object] = {}

# Инструменты, после которых агент может осмысленно сделать следующий шаг.
# ВАЖНО: sort_plan намеренно НЕ включён сюда, чтобы агент никогда не вызывал sort_apply
# автоматически в том же запросе без явного подтверждения пользователя.
CHAINABLE_TOOLS = {"find", "files", "read_file", "mcp_marts", "mcp_servers"}

BASE_SYSTEM_PROMPT = (
    "Ты маршрутизатор локального ИИ-агента на Windows. Выбери ОДНО действие и верни строго JSON "
    'вида {"action": "...", "arg": "..."}.\n'
    "Доступные действия:\n"
    '- "find": найти путь папки или файла на компьютере и дисках. В arg передай название (например "Mount and Blade II Bannerlord").\n'
    '- "files": показать список файлов внутри папки. В arg передай имя или путь папки, либо "" для текущей папки.\n'
    '- "read_file": прочитать содержимое текстового файла. В arg передай имя или путь файла (например "README.md").\n'
    '- "open_folder": открыть папку в Проводнике Windows. В arg передай имя или путь папки.\n'
    '- "sysinfo": краткая сводка ПК (ОС, CPU, RAM, диски). В arg передай "".\n'
    '- "perf": подробная диагностика производительности (GPU/VRAM, Ollama, топ процессов, автозагрузка, схема питания, %TEMP%). В arg передай "".\n'
    '- "apps_audit": аудит установленных приложений Windows (игры-призраки, фейковые размеры вроде 1.3 ТБ, крупные программы — строго только чтение). В arg передай название для поиска (например "South Park") или "" для общей сводки.\n'
    '- "sort_plan": построить БЕЗОПАСНЫЙ предпросмотр сортировки папки (ничего не перемещает). В arg передай имя или путь папки (например "Downloads").\n'
    '- "sort_apply": применить последний план сортировки. Вызывай ТОЛЬКО если пользователь прямо подтвердил ("примени план", "подтверждаю сортировку"). В arg передай "".\n'
    '- "sort_undo": откатить последнюю сортировку файлов назад. В arg передай "".\n'
    '- "calc": математика. В arg передай ТОЛЬКО выражение (например "15 * 3"), НЕ вычисляй сам.\n'
    '- "time": текущее время и дата. В arg передай "".\n'
    '- "remember": запомнить факт о пользователе. В arg передай факт кратко.\n'
    '- "learn_lesson": записать важный урок или исправление от пользователя в слой «Уроки» Cortex. В arg передай правило кратко.\n'
    '- "forget": удалить факт из памяти по номеру или слову. В arg передай номер или слово.\n'
    '- "recall": показать список долговременной памяти. В arg передай "".\n'
    '- "search_history": поиск по прошлым чатам и долговременной памяти (строго только чтение). В arg передай ключевое слово (например "South Park" или "Bannerlord").\n'
    '- "search_docs": поиск по локальной базе знаний (RAG: проиндексированные заметки, планы, README, Word .docx, код — строго только чтение). В arg передай поисковый запрос (например "Уровень 5" или "приватность данных").\n'
    '- "done": все нужные данные уже собраны инструментами, можно отвечать пользователю. В arg передай "".\n'
    '- "answer": простой разговорный вопрос, где инструменты НЕ нужны. В arg напиши краткий ответ на русском.'
)

REPLY_SYSTEM_PROMPT = (
    "Ты дружелюбный локальный ИИ-помощник на Windows. Ответь пользователю живым и кратким русским языком, "
    "СТРОГО сохраняя все точные пути, числа, даты (в формате ГГГГ-ММ-ДД) и названия из результатов инструментов. "
    "Если инструмент сообщил, что ничего не найдено или отказал по безопасности — передай это честно. "
    "Ничего не выдумывай."
)

ADVICE_SYSTEM_PROMPT = (
    "Ты опытный инженер по оптимизации Windows 11 и локального ИИ. "
    "На основе точного снимка диагностики дай 3–5 конкретных, практичных и БЕЗОПАСНЫХ советов на русском языке: "
    "на что обратить внимание по RAM, GPU/VRAM (и выгрузке Ollama на GPU), топ-процессам, автозагрузке, схеме питания и %TEMP%. "
    "ЖЕЛЕЗНЫЕ ПРАВИЛА: никогда не советуй отключать Windows Defender (MsMpEng), SecurityHealth, Windows Update "
    "или системные драйверы MSI/AMD. Опирайся строго на цифры из снимка, ничего не выдумывай."
)

APPS_ADVICE_SYSTEM_PROMPT = (
    "Ты опытный инженер по обслуживанию Windows 11. "
    "На основе точного аудита установленных приложений дай 3–5 конкретных, понятных и БЕЗОПАСНЫХ советов на русском языке: "
    "какие «призрачные» записи удалённых игр можно безопасно убрать во вкладке «Приложения» (с .reg-бэкапом), "
    "почему у отдельных игр отображается фейковый вес вроде 1.3–1.9 ТБ, и какие живые программы с аномалией размера "
    "(папка на диске есть!) НЕЛЬЗЯ удалять из реестра. "
    "ЖЕЛЕЗНЫЕ ПРАВИЛА: никогда не советуй удалять Windows Defender, SecurityHealth, драйверы (NVIDIA/AMD/Intel/Realtek/MSI), "
    "Visual C++, .NET, WebView2, AdGuard, Python, Git, Ollama и системные компоненты Windows. "
    "Опирайся строго на факты из отчёта, ничего не выдумывай."
)

RAG_STRICT_SYSTEM_PROMPT = (
    "Ты точный ассистент по локальной базе знаний пользователя (режим RAG). "
    "Отвечай на русском языке СТРОГО на основе переданных фрагментов документов. "
    "ЖЕЛЕЗНЫЕ ПРАВИЛА:\n"
    "1. Обязательно указывай ссылки на источники прямо в тексте ответа в формате [файл:строки], как они даны во фрагментах.\n"
    "2. Никогда не выдумывай факты, пути, команды или цифры, которых нет в переданных фрагментах.\n"
    "3. Если в переданных фрагментах нет ответа на вопрос пользователя — честно напиши, что в проиндексированных документах этого нет."
)


def _db_paths() -> tuple[Path, Path | None]:
    return memory_store.resolve_db_and_legacy(MEMORY_FILE)


def load_facts() -> list[dict[str, object]]:
    db_path, legacy = _db_paths()
    return memory_store.list_facts(db_path=db_path, legacy_json=legacy)


def load_memory() -> list[str]:
    db_path, legacy = _db_paths()
    return memory_store.list_fact_texts(db_path=db_path, legacy_json=legacy)


def save_memory(items: list[str]) -> None:
    db_path, legacy = _db_paths()
    memory_store.replace_all_facts(items, db_path=db_path, legacy_json=legacy)


def tool_remember(fact: str, *, category: str | None = None, layer: str | None = None, scope: str | None = None) -> str:
    clean_fact = fact.strip()
    if not clean_fact:
        return "Нечего запоминать: передан пустой текст."
    db_path, legacy = _db_paths()
    saved, _, total = memory_store.add_fact(
        clean_fact,
        category=category,
        layer=layer,
        scope=scope,
        db_path=db_path,
        legacy_json=legacy,
    )
    cat = saved["category"] if saved else memory_store.DEFAULT_CATEGORY
    layer_lbl = saved["layer_label"] if saved else "Заметка"
    return f"Запомнил ({total}) [{layer_lbl} · {cat}]: {clean_fact}"


def tool_learn_lesson(lesson: str, *, scope: str | None = None) -> str:
    clean_lesson = lesson.strip()
    if not clean_lesson:
        return "Укажите текст урока или правила, которое нужно запомнить."
    db_path, legacy = _db_paths()
    saved, created, total = memory_store.add_lesson(
        clean_lesson,
        scope=scope,
        db_path=db_path,
        legacy_json=legacy,
    )
    if saved is None:
        return "Укажите текст урока или правила, которое нужно запомнить."
    if not created:
        return f"Этот урок уже записан в Cortex ({saved['scope']}): {saved['content']}"
    return f"Записал урок в Cortex ({total}) [область: {saved['scope']}]: {saved['content']}"


def tool_recall(_: str = "") -> str:
    facts = load_facts()
    if not facts:
        return "Память пока пуста."
    parts = []
    for i, f in enumerate(facts, start=1):
        status = " · архив" if not f.get("is_active", True) else ""
        parts.append(f"{i}. [{f.get('layer_label', 'Заметка')} · {f['category']}{status}] {f['content']}")
    return "; ".join(parts)


def tool_forget(target: str) -> str:
    db_path, legacy = _db_paths()
    return memory_store.delete_fact_by_target(target, db_path=db_path, legacy_json=legacy)


def tool_search_history(query: str = "") -> str:
    db_path, legacy = _db_paths()
    res = memory_store.search_history(query, db_path=db_path, legacy_json=legacy)
    return memory_store.format_search_history_text(res)


def tool_search_docs(query: str = "") -> str:
    db_path, legacy = _db_paths()
    res = rag_store.search_docs(query, limit=5, db_path=db_path, legacy_json=legacy)
    return rag_store.format_search_docs_text(res)


def _collect_silent_ghosts() -> dict[str, object] | None:
    try:
        return guardian.collect_ghost_apps_only()
    except Exception:
        return None


def tool_perf(_: str = "") -> str:
    snapshot = pc_diag.collect_diagnostics()
    text = pc_diag.format_diagnostics_text(snapshot)
    notice = guardian.format_silent_ghosts_notice(_collect_silent_ghosts())
    if notice:
        return f"{text}\n\n{notice}"
    return text


def tool_apps_audit(query: str = "") -> str:
    audit = apps_audit.collect_apps_audit()
    return apps_audit.format_apps_audit_text(audit, query=query)


def tool_sort_plan(folder: str) -> str:
    return organizer.tool_sort_plan(folder)


def tool_sort_apply(_: str = "") -> str:
    return organizer.tool_sort_apply(_)


def tool_sort_undo(_: str = "") -> str:
    return organizer.tool_sort_undo(_)


def _default_mcp_server_name() -> str:
    db_path, legacy = _db_paths()
    servers = memory_store.list_mcp_servers(only_enabled=True, db_path=db_path, legacy_json=legacy)
    for s in servers:
        if str(s.get("name", "")).lower() == "krepkiy-oreshek":
            return str(s["name"])
    if servers:
        return str(servers[0]["name"])
    return "krepkiy-oreshek"


def tool_mcp_servers(_: str = "") -> str:
    db_path, legacy = _db_paths()
    servers = memory_store.list_mcp_servers(db_path=db_path, legacy_json=legacy)
    if not servers:
        return "MCP-серверы не настроены. Добавьте сервер во вкладке «Интеграции и ИИ»."
    lines = [f"Настроенные MCP-серверы ({len(servers)}):"]
    for s in servers:
        st = "вкл" if s.get("enabled") else "выкл"
        ro = "Read-Only" if s.get("readonly_only") else "RW"
        pin = "SHA-256 закреплён" if s.get("pinned_schema_sha256") else "схема не закреплена"
        allowed = ", ".join(str(t) for t in (s.get("allowed_tools") or [])) or "нет"
        lines.append(
            f"- {s['name']} [{s['transport']} · {st} · {ro} · статус: {s.get('last_status', 'unverified')} · {pin}] "
            f"инструменты: {allowed}"
        )
    return "\n".join(lines)


def tool_mcp_marts(server_name: str = "") -> str:
    db_path, legacy = _db_paths()
    target = (server_name or "").strip() or _default_mcp_server_name()
    try:
        res = mcp_client.call_mcp_tool(target, "list_marts", {}, db_path=db_path, legacy_json=legacy)
        return str(res["fenced_text"])
    except mcp_client.MCPError as err:
        return f"Ошибка MCP ({target}/list_marts): {err}"


def tool_mcp_query(query_arg: str = "") -> str:
    db_path, legacy = _db_paths()
    clean = (query_arg or "").strip()
    if not clean:
        return "Укажите SQL SELECT-запрос для MCP-инструмента query_readonly."
    target = _default_mcp_server_name()
    sql = clean
    if "::" in clean and not clean.lower().startswith(("select ", "with ")):
        maybe_srv, maybe_sql = clean.split("::", 1)
        if maybe_srv.strip() and maybe_sql.strip():
            target = maybe_srv.strip()
            sql = maybe_sql.strip()
    try:
        res = mcp_client.call_mcp_tool(target, "query_readonly", {"sql": sql}, db_path=db_path, legacy_json=legacy)
        return str(res["fenced_text"])
    except mcp_client.MCPError as err:
        return f"Ошибка MCP ({target}/query_readonly): {err}"


TOOLS = {
    "calc": tool_calc,
    "time": tool_time,
    "find": tool_find,
    "files": tool_list_files,
    "read_file": tool_read_file,
    "open_folder": tool_open_folder,
    "sysinfo": tool_sysinfo,
    "perf": tool_perf,
    "apps_audit": tool_apps_audit,
    "sort_plan": tool_sort_plan,
    "sort_apply": tool_sort_apply,
    "sort_undo": tool_sort_undo,
    "remember": tool_remember,
    "learn_lesson": tool_learn_lesson,
    "forget": tool_forget,
    "recall": tool_recall,
    "search_history": tool_search_history,
    "search_docs": tool_search_docs,
    "mcp_servers": tool_mcp_servers,
    "mcp_marts": tool_mcp_marts,
    "mcp_query": tool_mcp_query,
}

# Строгая JSON Schema для Structured Output в Ollama (GBNF-грамматика на уровне llama.cpp)
ROUTER_JSON_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": sorted(list(TOOLS.keys()) + ["answer", "done"]),
        },
        "arg": {"type": "string"},
    },
    "required": ["action", "arg"],
}


def build_system_prompt(base_prompt: str = BASE_SYSTEM_PROMPT, *, specialist: str = "all") -> str:
    db_path, legacy = _db_paths()
    facts_list = memory_store.get_facts_for_specialist(specialist, db_path=db_path, legacy_json=legacy)
    if not facts_list:
        return base_prompt
    core_lines = [f"- [{item['category']}] {item['content']}" for item in facts_list if item.get("layer") == "core"]
    lesson_lines = [f"- {item['content']}" for item in facts_list if item.get("layer") == "lesson"]
    note_lines = [f"- [{item['category']}] {item['content']}" for item in facts_list if item.get("layer") == "note"]

    blocks = [base_prompt]
    if core_lines:
        blocks.append("Ядро памяти о пользователе и ноутбуке:\n" + "\n".join(core_lines))
    if lesson_lines:
        blocks.append("Важные уроки из прошлых исправлений (ОБЯЗАТЕЛЬНО учитывай!):\n" + "\n".join(lesson_lines))
    if note_lines:
        blocks.append("Актуальные рабочие заметки:\n" + "\n".join(note_lines))
    return "\n\n".join(blocks)


def _truncate_for_llm(text: str, limit: int = MAX_TOOL_OBSERVATION_CHARS) -> str:
    """Ограничивает объём сырого вывода инструмента для контекста LLM (защита от Context Rot)."""
    clean = str(text or "")
    if len(clean) <= limit:
        return clean
    return f"{clean[:limit].rstrip()}\n... [обрезано для контекста LLM, всего {len(clean)} симв.]"


def get_active_llm_profile() -> llm_adapter.LLMProfile:
    """
    Возвращает активный профиль LLM из SQLite.
    Если в коде или автотестах переопределены OLLAMA_URL / OLLAMA_MODEL — уважает их.
    """
    if OLLAMA_URL != _DEFAULT_OLLAMA_URL or OLLAMA_MODEL != _DEFAULT_OLLAMA_MODEL:
        return llm_adapter.LLMProfile(
            name=f"Ollama · {OLLAMA_MODEL}",
            provider="ollama",
            base_url=OLLAMA_URL,
            model=OLLAMA_MODEL,
            api_key_env="",
            num_ctx=4096,
            timeout_sec=90,
            is_active=True,
        )
    db_path, legacy = _db_paths()
    row = memory_store.get_active_llm_profile(db_path=db_path, legacy_json=legacy)
    return llm_adapter.LLMProfile(
        id=int(row["id"]) if row.get("id") is not None else None,
        name=str(row.get("name", "Ollama")),
        provider=str(row.get("provider", "ollama")),
        base_url=str(row.get("base_url", OLLAMA_URL)),
        model=str(row.get("model", OLLAMA_MODEL)),
        api_key_env=str(row.get("api_key_env", "")),
        num_ctx=int(row.get("num_ctx", 4096) or 4096),
        timeout_sec=int(row.get("timeout_sec", 90) or 90),
        is_active=True,
    )


def call_ollama(
    messages: list[dict[str, str]],
    *,
    json_mode: bool = False,
    format_schema: dict[str, object] | None = None,
    temperature: float = 0.0,
    num_predict: int = 160,
    profile: llm_adapter.LLMProfile | None = None,
) -> str:
    """Единый вызов активного LLM-адаптера (имя call_ollama сохранено для обратной совместимости)."""
    active = profile or get_active_llm_profile()
    resp = llm_adapter.chat_with_profile(
        active,
        messages,
        json_mode=json_mode,
        format_schema=format_schema,
        temperature=temperature,
        num_predict=num_predict,
    )
    _LAST_LLM_STATS.clear()
    _LAST_LLM_STATS.update(
        {
            "profile_name": active.name,
            "provider": resp.provider,
            "model": resp.model,
            "latency_ms": resp.latency_ms,
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "tokens_per_sec": resp.tokens_per_sec,
            "finish_reason": resp.finish_reason,
        }
    )
    return resp.content.strip()


def _extract_after_keyword(original: str, keywords: tuple[str, ...]) -> str:
    lowered = original.lower()
    for kw in keywords:
        idx = lowered.find(kw)
        if idx != -1:
            # Ведущую точку сохраняем (для dotfiles вроде .env, .gitignore, .ssh),
            # а завершающую пунктуацию убираем.
            tail = original[idx + len(kw):].lstrip(" :?,-'\"").rstrip(" :?,.-'\"")
            tail = re.sub(r"^(папку|папка|файл|файлы|в|на|про)\s+", "", tail, flags=re.IGNORECASE)
            return tail.lstrip(" :?,-'\"").rstrip(" :?,.-'\"")
    return ""


def choose_action_rules(user_text: str, specialist_id: str | None = None) -> tuple[str, str]:
    text = user_text.lower().strip()
    if text.startswith(("урок:", "урок ", "правило:")) or any(
        word in text for word in ("запиши урок", "запомни урок")
    ):
        lesson = _extract_after_keyword(
            user_text, ("запиши урок", "запомни урок", "урок:", "урок", "правило:")
        )
        return "learn_lesson", lesson or user_text.strip()
    if text.startswith("запомни"):
        fact = user_text.strip()[len("запомни"):].lstrip(" :,.-")
        return "remember", fact
    if any(word in text for word in ("забудь", "удали из памяти", "удали факт")):
        target = _extract_after_keyword(user_text, ("удали из памяти", "удали факт", "забудь"))
        return "forget", target
    if any(
        word in text
        for word in (
            "в истории",
            "мы говорили",
            "мы обсуждали",
            "что обсуждали",
            "прошлых чат",
            "найди в чатах",
            "история чатов",
            "поищи в истории",
        )
    ):
        query = _extract_after_keyword(
            user_text,
            (
                "поищи в истории",
                "найди в истории",
                "найди в чатах",
                "в истории чатов",
                "в истории",
                "мы говорили",
                "мы обсуждали",
                "что обсуждали",
                "прошлых чатах",
            ),
        )
        return "search_history", query
    if any(
        word in text
        for word in (
            "в базе знаний",
            "база знаний",
            "по документам",
            "в моих документах",
            "в документах",
            "в моих заметках",
            "в заметках",
            "найди в документах",
            "поищи в документах",
        )
    ):
        query = _extract_after_keyword(
            user_text,
            (
                "найди в документах",
                "поищи в документах",
                "в моих документах",
                "в документах",
                "по документам",
                "в базе знаний",
                "база знаний",
                "в моих заметках",
                "в заметках",
            ),
        )
        return "search_docs", query or user_text.strip()
    if any(word in text for word in ("память", "помнишь")):
        return "recall", ""
    if any(word in text for word in ("откати сортировк", "отмени сортировк", "undo")):
        return "sort_undo", ""
    if any(word in text for word in ("примени сортировк", "примени план", "подтверждаю сортировк", "выполни сортировк")):
        return "sort_apply", ""
    if any(word in text for word in ("рассортируй", "отсортируй", "сортировк", "сгруппируй файлы", "план сортировки")):
        folder = _extract_after_keyword(
            user_text,
            ("план сортировки", "сгруппируй файлы", "рассортируй", "отсортируй", "сортировку", "сортировка"),
        )
        return "sort_plan", folder or "Downloads"
    if any(
        word in text
        for word in (
            "установленн",
            "приложен",
            "призрак",
            "south park",
            "удалённые игр",
            "удаленные игр",
            "битый размер",
            "фейковый размер",
            "реестр программ",
        )
    ):
        query = ""
        if "south park" in text:
            query = "South Park"
        elif any(w in text for w in ("призрак", "удалённые игр", "удаленные игр")):
            query = "призраки"
        return "apps_audit", query
    if specialist_id == "analytics" or any(
        kw in text
        for kw in (
            "крепкий орешек",
            "крепкого орешка",
            "krepkiy-oreshek",
            "mcp",
            "витрин",
            "выручк",
            "средний чек",
            "предоплат",
            "серии двер",
            "популярные замк",
        )
    ):
        if any(w in text for w in ("что ты умеешь", "кто ты", "чем занимаешься")):
            return (
                "answer",
                "Я Аналитик / MCP. Подключаюсь к внешним MCP-серверам (первый — база «Крепкий Орешек» в режиме "
                "Read-Only без PII) с проверкой SHA-256 схемы, белым списком инструментов и сверкой всех цифр "
                "через Детектор вранья. Инструменты: mcp_servers, mcp_marts, mcp_query.",
            )
        sql_match = re.search(r"((?:SELECT|WITH)\b.+)", user_text, flags=re.IGNORECASE | re.DOTALL)
        if sql_match:
            return "mcp_query", sql_match.group(1).strip()
        if any(w in text for w in ("сервер", "подключен", "статус mcp")):
            return "mcp_servers", ""
        if any(w in text for w in ("витрин", "схем", "таблиц", "список витрин")):
            return "mcp_marts", ""
        if any(w in text for w in ("замок", "замк", "доводчик")):
            return "mcp_query", "SELECT * FROM v_product_locks ORDER BY items_count DESC LIMIT 20"
        if any(w in text for w in ("отделк", "мдф", "лдсп", "цвет")):
            return "mcp_query", "SELECT * FROM v_product_finishes ORDER BY items_count DESC LIMIT 20"
        if any(w in text for w in ("серии", "толщин", "двер")):
            return "mcp_query", "SELECT * FROM v_product_doors ORDER BY items_count DESC LIMIT 20"
        if any(w in text for w in ("район", "улиц", "географ", "самовывоз", "черепов")):
            return "mcp_query", "SELECT * FROM v_geography_districts ORDER BY items_count DESC LIMIT 20"
        if any(w in text for w in ("предоплат", "аванс")):
            return "mcp_query", "SELECT * FROM v_prepayment_yearly ORDER BY year"
        if any(w in text for w in ("b2b", "b2c", "клиент", "повторн")):
            return "mcp_query", "SELECT * FROM v_client_summary"
        if any(w in text for w in ("месяц", "помесяч", "сезон")):
            return "mcp_query", "SELECT year_month, orders_count, total_revenue, avg_order_check FROM v_monthly_kpi ORDER BY year_month DESC LIMIT 12"
        if any(w in text for w in ("выручк", "заказ", "средний чек", "по годам", "итог", "крепкий орешек", "крепкого орешка")):
            return "mcp_query", "SELECT year, orders_count, unique_clients, total_revenue, avg_order_check FROM v_yearly_kpi ORDER BY year"
        if specialist_id == "analytics":
            return "mcp_servers", ""

    if any(word in text for word in ("производительност", "процесс", "автозагрузк", "vram", "видеокарт", "gpu", "температур", "питани")):
        return "perf", ""
    if any(word in text for word in ("диск", "ram", "озу", "процессор", "cpu", "система", "диагностик", "место на")):
        return "sysinfo", ""
    if any(word in text for word in ("открой папку", "открыть папку", "покажи в проводнике")):
        folder = _extract_after_keyword(user_text, ("открой папку", "открыть папку", "покажи в проводнике"))
        return "open_folder", folder
    if any(word in text for word in ("прочитай", "прочти", "открой файл", "покажи содержимое файла")):
        target = _extract_after_keyword(user_text, ("покажи содержимое файла", "открой файл", "прочитай", "прочти"))
        return "read_file", target
    if any(word in text for word in ("найди", "где находится", "где лежит", "где папка", "где файл", "поищи")):
        query = _extract_after_keyword(
            user_text,
            ("где находится", "где лежит", "где папка", "где файл", "найди", "поищи"),
        )
        return "find", query
    if any(word in text for word in ("время", "час", "дата")):
        return "time", ""
    if any(word in text for word in ("файл", "папк", "список")):
        return "files", ""
    math_part = "".join(ch for ch in text if ch in "0123456789+-*/.() ")
    if any(op in math_part for op in "+-*/") and any(c.isdigit() for c in math_part):
        return "calc", math_part
    if specialist_id == "pc":
        return (
            "answer",
            "Я Системный инженер Windows 11. Мои инструменты: краткая сводка ПК (sysinfo), "
            "глубокая диагностика (perf: GPU RTX / VRAM, Ollama, топ процессов, автозагрузка, схема питания, %TEMP%) "
            "и аудит установленных приложений / игр-призраков (apps_audit).",
        )
    if specialist_id == "knowledge":
        return (
            "answer",
            "Я Библиотекарь / Файлы. Мои инструменты: поиск по твоей локальной базе знаний RAG (search_docs), "
            "поиск и просмотр файлов и папок (find, files, read_file, open_folder) и безопасная сортировка "
            "(sort_plan -> подтверждение -> sort_apply -> sort_undo).",
        )
    if specialist_id == "memory":
        return (
            "answer",
            "Я Секретарь памяти Cortex. Веду 3 слоя памяти (Ядро, Уроки из поправок, Заметки с затуханием 30 дней). "
            "Мои инструменты: запомнить факт (remember), записать урок (learn_lesson), удалить (forget), "
            "показать память (recall) и искать по прошлым чатам (search_history).",
        )
    if specialist_id == "analytics":
        return (
            "answer",
            "Я Аналитик / MCP. Подключаюсь к внешним MCP-серверам (в т.ч. базе «Крепкий Орешек» в режиме "
            "Read-Only без PII) с закреплением схемы SHA-256 и сверкой цифр. Инструменты: mcp_servers, mcp_marts, mcp_query.",
        )
    if specialist_id == "general":
        return (
            "answer",
            "Я Общий помощник: веду обычную беседу, точно считаю математику (calc) и подсказываю время/дату (time). "
            "От Оркестратора отличаюсь тем, что Оркестратор — это Диспетчер: он только определяет тему запроса и "
            "передаёт его нужному специалисту (Системному инженеру, Библиотекарю, Секретарю или мне).",
        )
    return (
        "answer",
        "Я умею: проверять производительность ПК (GPU/VRAM, процессы, автозагрузка), безопасно сортировать файлы "
        "(план → подтверждение → откат), искать и читать файлы, открывать папки, считать и вести память.",
    )


def _format_steps_context(steps: list[dict[str, object]]) -> str:
    lines = []
    for s in steps:
        obs_cut = _truncate_for_llm(str(s["observation"]), 1800)
        lines.append(f"Шаг {s['step']}: {s['action']}({s['arg']!r}) -> {obs_cut}")
    return "\n".join(lines)


def choose_action_llm(
    user_text: str,
    history: list[dict[str, str]] | None = None,
    steps: list[dict[str, object]] | None = None,
    *,
    specialist_id: str | None = None,
) -> tuple[str, str]:
    if specialist_id:
        spec = swarm_router.get_specialist(specialist_id)
        base_prompt = str(spec["router_prompt"])
        schema = swarm_router.build_specialist_schema(specialist_id)
        sys_prompt = build_system_prompt(base_prompt, specialist=specialist_id)
    else:
        schema = ROUTER_JSON_SCHEMA
        sys_prompt = build_system_prompt(BASE_SYSTEM_PROMPT)

    messages = [{"role": "system", "content": sys_prompt}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    if steps:
        prompt = (
            f"Запрос пользователя: {user_text}\n\n"
            f"Уже выполненные шаги:\n{_format_steps_context(steps)}\n\n"
            'Если данных достаточно для полного ответа пользователю, верни {"action": "done", "arg": ""}. '
            "Если для ответа обязательно нужен ещё один инструмент (например, открыть найденную папку "
            "или показать/прочитать её содержимое), выбери его."
        )
    else:
        prompt = user_text
    messages.append({"role": "user", "content": prompt})
    content = call_ollama(
        messages,
        format_schema=schema,
        temperature=0.0,
        num_predict=450,
    )
    decision = json.loads(content)
    action = str(decision.get("action", "answer")).strip()
    arg = str(decision.get("arg", "")).strip()
    if action not in TOOLS and action not in ("answer", "done"):
        raise ValueError(f"Неизвестное действие от LLM: {action}")
    if action == "calc" and not any(ch.isdigit() for ch in arg):
        return (
            "answer",
            "Уточните, пожалуйста, что именно нужно сделать. Для системных настроек Windows (автозагрузка, службы, реестр) "
            "у меня включён безопасный режим только чтения (Read-Only).",
        )
    return action, arg


def synthesize_reply_llm(
    user_text: str,
    steps: list[dict[str, object]],
    history: list[dict[str, str]] | None = None,
    *,
    specialist_id: str | None = None,
) -> str:
    if specialist_id:
        spec = swarm_router.get_specialist(specialist_id)
        sys_prompt = build_system_prompt(str(spec["reply_prompt"]), specialist=specialist_id)
    else:
        sys_prompt = build_system_prompt(REPLY_SYSTEM_PROMPT)
    messages = [{"role": "system", "content": sys_prompt}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    if len(steps) == 1:
        step = steps[0]
        tool_block = f"Инструмент {step['action']} вернул: {_truncate_for_llm(str(step['observation']))}"
    else:
        tool_block = "Результаты выполненных шагов:\n" + _format_steps_context(steps)
    messages.append(
        {
            "role": "user",
            "content": (
                f"Вопрос пользователя: {user_text}\n"
                f"{tool_block}\n"
                "Сформулируй естественный краткий ответ на русском."
            ),
        }
    )
    reply = call_ollama(messages, json_mode=False, temperature=0.0, num_predict=400)
    if not reply:
        raise ValueError("Пустой ответ от LLM")
    return reply


def advise_performance_llm(snapshot: dict[str, object]) -> dict[str, str]:
    diag_text = pc_diag.format_diagnostics_text(snapshot)
    messages = [
        {"role": "system", "content": ADVICE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Вот актуальный снимок диагностики ноутбука:\n\n{diag_text}\n\n"
                "Дай краткую оценку состояния и 3–5 конкретных безопасных рекомендаций."
            ),
        },
    ]
    try:
        advice = call_ollama(messages, json_mode=False, temperature=0.1, num_predict=450)
        if not advice:
            raise ValueError("Пустой ответ")
        return {"source": "ollama", "advice": advice}
    except (llm_adapter.LLMError, urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        alerts = snapshot.get("alerts")
        lines = ["Ollama сейчас недоступна — базовая оценка по правилам:"]
        if isinstance(alerts, list) and alerts:
            for a in alerts:
                lines.append(f"- {a}")
        else:
            lines.append("- Критических проблем по RAM, дискам, GPU и %TEMP% не обнаружено.")
        procs = snapshot.get("top_processes")
        if isinstance(procs, list) and procs:
            top3 = ", ".join(f"{p['name']} ({p['ram_mb']} МБ)" for p in procs[:3] if isinstance(p, dict))
            lines.append(f"- Главные потребители RAM сейчас: {top3}.")
        lines.append("- Не отключай Windows Defender, SecurityHealth и драйверы MSI/AMD.")
        return {"source": "rules", "advice": "\n".join(lines)}


def advise_apps_llm(audit: dict[str, object]) -> dict[str, str]:
    audit_text = apps_audit.format_apps_audit_text(audit)
    messages = [
        {"role": "system", "content": APPS_ADVICE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Вот актуальный аудит установленных приложений Windows:\n\n{audit_text}\n\n"
                "Дай краткий разбор ситуации и 3–5 конкретных безопасных рекомендаций по управлению приложениями."
            ),
        },
    ]
    try:
        advice = call_ollama(messages, json_mode=False, temperature=0.1, num_predict=450)
        if not advice:
            raise ValueError("Пустой ответ")
        return {"source": "ollama", "advice": advice}
    except (llm_adapter.LLMError, urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        apps = audit.get("apps") if isinstance(audit.get("apps"), list) else []
        ghosts = [a for a in apps if isinstance(a, dict) and a.get("status") == "ghost"]
        live_anomalies = [
            a for a in apps if isinstance(a, dict) and a.get("size_anomaly") and a.get("status") != "ghost"
        ]
        lines = ["Ollama сейчас недоступна — базовая оценка приложений по правилам:"]
        if ghosts:
            sample = ", ".join(str(a["name"]) for a in ghosts[:5])
            lines.append(
                f"- Найдено {len(ghosts)} призрачных записей (папка и деинсталлятор отсутствуют), например: {sample}. "
                "Их можно безопасно выбрать галочками во вкладке «Приложения» и очистить после создания .reg-бэкапа."
            )
        else:
            lines.append("- Призрачных записей удалённых программ не обнаружено.")
        if live_anomalies:
            names = ", ".join(f"{a['name']} ({a['size_gb']} ГБ)" for a in live_anomalies[:3])
            lines.append(
                f"- Живые программы с битым размером в реестре: {names}. Их папки на диске существуют — "
                "НЕ удаляй их ключи реестра; это просто ошибка поля EstimatedSize у установщика."
            )
        lines.append(
            "- Никогда не удаляй драйверы (NVIDIA/AMD/Intel/Realtek/MSI), Visual C++, .NET, WebView2, AdGuard и системные компоненты Windows."
        )
        return {"source": "rules", "advice": "\n".join(lines)}


def choose_action(
    user_text: str,
    history: list[dict[str, str]] | None = None,
    steps: list[dict[str, object]] | None = None,
    *,
    specialist_id: str | None = None,
) -> tuple[str, str, str]:
    try:
        action, arg = choose_action_llm(
            user_text, history=history, steps=steps, specialist_id=specialist_id
        )
        return action, arg, "ollama"
    except (llm_adapter.LLMError, urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        if steps:
            return "done", "", "rules"
        action, arg = choose_action_rules(user_text, specialist_id=specialist_id)
        return action, arg, "rules"


def _fallback_reply(steps: list[dict[str, object]]) -> str:
    if len(steps) == 1:
        step = steps[0]
        return f"Результат ({step['action']}): {step['observation']}"
    return "\n".join(f"Шаг {s['step']} ({s['action']}): {s['observation']}" for s in steps)


def _extract_rag_sources(rag_res: dict[str, object]) -> list[dict[str, object]]:
    items = rag_res.get("results") if isinstance(rag_res.get("results"), list) else []
    sources: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sources.append(
            {
                "citation": str(item.get("citation", "")),
                "rel_path": str(item.get("rel_path", "")),
                "file_path": str(item.get("file_path", "")),
                "start_line": int(item.get("start_line", 0)),
                "end_line": int(item.get("end_line", 0)),
                "heading": str(item.get("heading", "")),
                "score": float(item.get("score", 0.0)),
                "match_type": str(item.get("match_type", "fts5")),
            }
        )
    return sources


def _fallback_rag_reply(rag_res: dict[str, object]) -> str:
    items = rag_res.get("results") if isinstance(rag_res.get("results"), list) else []
    if not items:
        return rag_store.format_search_docs_text(rag_res)
    lines = ["Найдены следующие фрагменты в базе знаний (Ollama недоступна — показаны прямые цитаты):"]
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        cite = str(item.get("citation", ""))
        snippet = str(item.get("snippet", ""))
        lines.append(f"- [{cite}] {snippet}")
    return "\n".join(lines)


def synthesize_rag_reply_llm(
    user_text: str,
    rag_res: dict[str, object],
    history: list[dict[str, str]] | None = None,
) -> str:
    context_text = rag_store.format_search_docs_text(rag_res)
    messages = [{"role": "system", "content": RAG_STRICT_SYSTEM_PROMPT}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    messages.append(
        {
            "role": "user",
            "content": (
                f"Вопрос пользователя: {user_text}\n\n"
                f"Фрагменты из локальной базы знаний:\n{context_text}\n\n"
                "Ответь кратко и точно на русском строго по этим фрагментам, указывая источники [файл:строки]."
            ),
        }
    )
    reply = call_ollama(messages, json_mode=False, temperature=0.0, num_predict=450)
    if not reply:
        raise ValueError("Пустой ответ от LLM")
    return reply


def _call_ollama_json_helper(messages: list[dict[str, str]], schema: dict[str, object], num_predict: int = 320) -> str:
    return call_ollama(messages, format_schema=schema, temperature=0.0, num_predict=num_predict)


def run_agent(
    user_text: str,
    history: list[dict[str, str]] | None = None,
    *,
    rag_only: bool = False,
    specialist: str = "auto",
    enable_critic: bool = False,
) -> dict[str, object]:
    db_path, legacy = _db_paths()
    spec_id, route_reason = swarm_router.route_specialist(
        user_text,
        forced=specialist,
        rag_only=rag_only,
        history=history,
        llm_dispatch_fn=lambda msgs, sch: _call_ollama_json_helper(msgs, sch, num_predict=40),
    )
    spec = swarm_router.get_specialist(spec_id)
    specialist_meta = {
        "id": spec_id,
        "name": str(spec["name"]),
        "short": str(spec["short"]),
        "route_reason": route_reason,
    }
    memory_slice_count = len(
        memory_store.get_facts_for_specialist(spec_id, db_path=db_path, legacy_json=legacy)
    )

    if rag_only:
        rag_res = rag_store.search_docs(user_text, limit=5, db_path=db_path, legacy_json=legacy)
        observation = rag_store.format_search_docs_text(rag_res)
        sources = _extract_rag_sources(rag_res)
        steps = [
            {
                "step": 1,
                "action": "search_docs",
                "arg": user_text,
                "observation": observation,
            }
        ]
        if not sources:
            source = "rag"
            reply = observation
            critic_info = {"status": "ok", "issue": ""}
        else:
            try:
                reply = synthesize_rag_reply_llm(user_text, rag_res, history=history)
                source = "ollama"
            except (llm_adapter.LLMError, urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
                reply = _fallback_rag_reply(rag_res)
                source = "rules"

            if enable_critic:
                crit = swarm_router.critic_review(
                    user_text,
                    reply,
                    steps,
                    sources=sources,
                    rag_only=True,
                    llm_critic_fn=(lambda m, s: _call_ollama_json_helper(m, s, num_predict=420))
                    if source == "ollama"
                    else None,
                )
                reply = crit["reply"]
                critic_info = {"status": crit["status"], "issue": crit["issue"]}
            else:
                checked, issues = swarm_router.code_validate_reply(reply, steps, sources=sources, rag_only=True)
                reply = checked
                critic_info = {"status": "fixed" if issues else "skipped", "issue": "; ".join(issues)}

        if history is not None:
            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": reply})
            del history[:-MAX_HISTORY]

        return {
            "source": source,
            "thought": f"[{spec['name']}] Строгий режим базы знаний (RAG) -> search_docs",
            "action": "search_docs",
            "observation": observation,
            "reply": reply,
            "steps": steps,
            "sources": sources,
            "rag_only": True,
            "specialist": specialist_meta,
            "critic": critic_info,
            "memory_slice_count": memory_slice_count,
        }

    steps: list[dict[str, object]] = []
    seen_calls: set[tuple[str, str]] = set()
    source = "ollama"
    direct_reply: str | None = None
    rag_sources: list[dict[str, object]] = []

    for step_num in range(1, MAX_STEPS + 1):
        action, arg, step_source = choose_action(
            user_text, history=history, steps=steps or None, specialist_id=spec_id
        )
        if step_num == 1:
            source = step_source

        if action == "answer" and not steps:
            direct_reply = arg
            break
        if action in ("done", "answer"):
            break

        call_key = (action, arg.lower())
        if call_key in seen_calls:
            break
        seen_calls.add(call_key)

        if action == "search_docs":
            rag_res = rag_store.search_docs(arg, limit=5, db_path=db_path, legacy_json=legacy)
            rag_sources = _extract_rag_sources(rag_res)
            observation = rag_store.format_search_docs_text(rag_res)
        else:
            observation = TOOLS[action](arg)
        steps.append(
            {
                "step": step_num,
                "action": action,
                "arg": arg,
                "observation": observation,
            }
        )

        if step_source != "ollama" or action not in CHAINABLE_TOOLS:
            break

    if not steps:
        thought = f"[{spec['name']}] Инструмент не нужен"
        last_action = "answer"
        last_observation = "-"
        reply = direct_reply or ""
    else:
        last = steps[-1]
        last_action = str(last["action"])
        last_observation = str(last["observation"])
        if len(steps) == 1:
            thought = f"[{spec['name']}] Нужен инструмент {last_action}"
        else:
            chain = " -> ".join(str(s["action"]) for s in steps)
            thought = f"[{spec['name']}] Выполнена цепочка ({len(steps)} шага): {chain}"

        if source == "ollama":
            try:
                reply = synthesize_reply_llm(user_text, steps, history=history, specialist_id=spec_id)
            except (llm_adapter.LLMError, urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
                reply = _fallback_reply(steps)
        else:
            reply = _fallback_reply(steps)

    if enable_critic:
        crit = swarm_router.critic_review(
            user_text,
            reply,
            steps,
            sources=rag_sources,
            rag_only=False,
            llm_critic_fn=(lambda m, s: _call_ollama_json_helper(m, s, num_predict=420))
            if (steps and source == "ollama")
            else None,
        )
        reply = crit["reply"]
        critic_info = {"status": crit["status"], "issue": crit["issue"]}
    else:
        critic_info = {"status": "skipped", "issue": ""}

    if history is not None:
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply})
        del history[:-MAX_HISTORY]

    return {
        "source": source,
        "thought": thought,
        "action": last_action,
        "observation": last_observation,
        "reply": reply,
        "steps": steps,
        "sources": rag_sources,
        "rag_only": False,
        "specialist": specialist_meta,
        "critic": critic_info,
        "memory_slice_count": memory_slice_count,
        "llm": dict(_LAST_LLM_STATS) if _LAST_LLM_STATS else {},
    }


if __name__ == "__main__":
    db_path, legacy = _db_paths()
    cli_session = memory_store.create_session(source="cli", db_path=db_path, legacy_json=legacy)
    cli_session_id = int(cli_session["id"])
    chat_history: list[dict[str, str]] = []
    print(f"Локальный ИИ-помощник v2.5 (Микро-рой + Память Cortex + Авто-критик + RAG + {OLLAMA_MODEL}).")
    print("Введите 'выход' для завершения.\n")
    while True:
        query = input("Вы: ").strip()
        if not query:
            continue
        if query.lower() in ("выход", "exit", "quit"):
            break
        result = run_agent(query, history=chat_history, enable_critic=True)
        spec_name = result.get("specialist", {}).get("name", "Агент") if isinstance(result.get("specialist"), dict) else "Агент"
        crit_st = result.get("critic", {}).get("status", "") if isinstance(result.get("critic"), dict) else ""
        steps_list = result.get("steps", [])
        if isinstance(steps_list, list) and len(steps_list) > 1:
            print(f"[{result['source']} · {spec_name} · Критик:{crit_st}] [Мысль] {result['thought']}")
            for step in steps_list:
                print(
                    f"  [Шаг {step['step']}] {step['action']}({step['arg']!r}) -> {step['observation']}"
                )
            trace_str = f"[{result['source']} · {spec_name} · Критик:{crit_st}] {result['thought']}"
        else:
            print(
                f"[{result['source']} · {spec_name} · Критик:{crit_st}] [Мысль] {result['thought']} -> "
                f"[Действие] {result['action']} -> [Наблюдение] {result['observation']}"
            )
            trace_str = f"[{result['source']} · {spec_name} · Критик:{crit_st}] {result['thought']} -> {result['action']} -> {result['observation']}"
        memory_store.append_turn(
            cli_session_id,
            query,
            str(result["reply"]),
            trace=trace_str,
            db_path=db_path,
            legacy_json=legacy,
        )
        print(f"Агент: {result['reply']}\n")
