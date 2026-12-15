import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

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
MAX_HISTORY = 6
MAX_STEPS = 3

# Инструменты, после которых агент может осмысленно сделать следующий шаг
# (например: find -> files, find -> open_folder, find -> read_file, files -> read_file)
CHAINABLE_TOOLS = {"find", "files", "read_file"}

BASE_SYSTEM_PROMPT = (
    "Ты маршрутизатор локального ИИ-агента на Windows. Выбери ОДНО действие и верни строго JSON "
    'вида {"action": "...", "arg": "..."}.\n'
    "Доступные действия:\n"
    '- "find": найти путь папки или файла на компьютере и дисках. В arg передай название (например "Mount and Blade II Bannerlord" или "README.md").\n'
    '- "files": показать список файлов внутри конкретной папки. В arg передай имя или путь папки (например "Games" или "C:\\\\Games"), либо "" для текущей папки.\n'
    '- "read_file": прочитать содержимое текстового файла. В arg передай имя или путь файла (например "README.md").\n'
    '- "open_folder": открыть папку в Проводнике Windows. В arg передай имя или путь папки.\n'
    '- "sysinfo": диагностика ПК (ОС, CPU, RAM, свободное место на дисках). В arg передай "".\n'
    '- "calc": математика. В arg передай ТОЛЬКО выражение из запроса (например "15 * 3"), НЕ вычисляй сам.\n'
    '- "time": текущее время и дата. В arg передай "".\n'
    '- "remember": пользователь просит запомнить факт. В arg передай сам факт кратко.\n'
    '- "forget": удалить факт из памяти по номеру или слову. В arg передай номер (например "2") или слово.\n'
    '- "recall": пользователь спрашивает, что ты помнишь / список памяти. В arg передай "".\n'
    '- "done": все нужные данные уже получены от инструментов, можно отвечать пользователю. В arg передай "".\n'
    '- "answer": простой разговорный вопрос, где инструменты НЕ нужны. В arg напиши краткий ответ на русском.'
)

REPLY_SYSTEM_PROMPT = (
    "Ты дружелюбный локальный ИИ-помощник на Windows. Ответь пользователю живым и кратким русским языком, "
    "СТРОГО сохраняя все точные пути, числа, даты (в формате ГГГГ-ММ-ДД) и названия из результатов инструментов. "
    "Если инструмент сообщил, что ничего не найдено или отказал по безопасности — передай это честно. "
    "Ничего не выдумывай."
)


def load_memory() -> list[str]:
    return tools.load_memory(MEMORY_FILE)


def save_memory(items: list[str]) -> None:
    tools.save_memory(items, MEMORY_FILE)


def tool_remember(fact: str) -> str:
    return tools.tool_remember(fact, memory_file=MEMORY_FILE)


def tool_recall(_: str = "") -> str:
    return tools.tool_recall(_, memory_file=MEMORY_FILE)


def tool_forget(target: str) -> str:
    return tools.tool_forget(target, memory_file=MEMORY_FILE)


TOOLS = {
    "calc": tool_calc,
    "time": tool_time,
    "find": tool_find,
    "files": tool_list_files,
    "read_file": tool_read_file,
    "open_folder": tool_open_folder,
    "sysinfo": tool_sysinfo,
    "remember": tool_remember,
    "forget": tool_forget,
    "recall": tool_recall,
}


def build_system_prompt(base_prompt: str = BASE_SYSTEM_PROMPT) -> str:
    memories = load_memory()
    if not memories:
        return base_prompt
    facts = "\n".join(f"- {item}" for item in memories)
    return f"{base_prompt}\n\nДолговременная память о пользователе:\n{facts}"


def call_ollama(
    messages: list[dict[str, str]],
    *,
    json_mode: bool = False,
    temperature: float = 0.0,
    num_predict: int = 160,
) -> str:
    payload: dict[str, object] = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {
            "num_ctx": 4096,
            "num_predict": num_predict,
            "temperature": temperature,
        },
    }
    if json_mode:
        payload["format"] = "json"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return str(raw["message"]["content"]).strip()


def _extract_after_keyword(original: str, keywords: tuple[str, ...]) -> str:
    lowered = original.lower()
    for kw in keywords:
        idx = lowered.find(kw)
        if idx != -1:
            tail = original[idx + len(kw):].strip(" :?,.-'\"")
            tail = re.sub(r"^(папку|папка|файл|файлы|в|на|про)\s+", "", tail, flags=re.IGNORECASE)
            return tail.strip(" :?,.-'\"")
    return ""


def choose_action_rules(user_text: str) -> tuple[str, str]:
    text = user_text.lower().strip()
    if text.startswith("запомни"):
        fact = user_text.strip()[len("запомни"):].lstrip(" :,.-")
        return "remember", fact
    if any(word in text for word in ("забудь", "удали из памяти", "удали факт")):
        target = _extract_after_keyword(user_text, ("удали из памяти", "удали факт", "забудь"))
        return "forget", target
    if any(word in text for word in ("память", "помнишь")):
        return "recall", ""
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
    return (
        "answer",
        "Я умею: искать папки/файлы, читать текстовые файлы, открывать папки, проверять диски/RAM/CPU, "
        "считать, показывать время и управлять памятью ('запомни ...' / 'забудь ...').",
    )


def _format_steps_context(steps: list[dict[str, object]]) -> str:
    lines = []
    for s in steps:
        lines.append(f"Шаг {s['step']}: {s['action']}({s['arg']!r}) -> {s['observation']}")
    return "\n".join(lines)


def choose_action_llm(
    user_text: str,
    history: list[dict[str, str]] | None = None,
    steps: list[dict[str, object]] | None = None,
) -> tuple[str, str]:
    messages = [{"role": "system", "content": build_system_prompt(BASE_SYSTEM_PROMPT)}]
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
    content = call_ollama(messages, json_mode=True, temperature=0.0, num_predict=160)
    decision = json.loads(content)
    action = str(decision.get("action", "answer")).strip()
    arg = str(decision.get("arg", "")).strip()
    if action not in TOOLS and action not in ("answer", "done"):
        raise ValueError(f"Неизвестное действие от LLM: {action}")
    return action, arg


def synthesize_reply_llm(
    user_text: str,
    steps: list[dict[str, object]],
    history: list[dict[str, str]] | None = None,
) -> str:
    messages = [{"role": "system", "content": build_system_prompt(REPLY_SYSTEM_PROMPT)}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    if len(steps) == 1:
        step = steps[0]
        tool_block = f"Инструмент {step['action']} вернул: {step['observation']}"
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
    reply = call_ollama(messages, json_mode=False, temperature=0.0, num_predict=350)
    if not reply:
        raise ValueError("Пустой ответ от LLM")
    return reply


def choose_action(
    user_text: str,
    history: list[dict[str, str]] | None = None,
    steps: list[dict[str, object]] | None = None,
) -> tuple[str, str, str]:
    try:
        action, arg = choose_action_llm(user_text, history=history, steps=steps)
        return action, arg, "ollama"
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        if steps:
            return "done", "", "rules"
        action, arg = choose_action_rules(user_text)
        return action, arg, "rules"


def _fallback_reply(steps: list[dict[str, object]]) -> str:
    if len(steps) == 1:
        step = steps[0]
        return f"Результат ({step['action']}): {step['observation']}"
    return "\n".join(f"Шаг {s['step']} ({s['action']}): {s['observation']}" for s in steps)


def run_agent(user_text: str, history: list[dict[str, str]] | None = None) -> dict[str, object]:
    steps: list[dict[str, object]] = []
    seen_calls: set[tuple[str, str]] = set()
    source = "ollama"
    direct_reply: str | None = None

    for step_num in range(1, MAX_STEPS + 1):
        action, arg, step_source = choose_action(user_text, history=history, steps=steps or None)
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

        observation = TOOLS[action](arg)
        steps.append(
            {
                "step": step_num,
                "action": action,
                "arg": arg,
                "observation": observation,
            }
        )

        # Если упали на офлайн-правила или инструмент самодостаточный — выходим без лишнего вызова LLM
        if step_source != "ollama" or action not in CHAINABLE_TOOLS:
            break

    if not steps:
        thought = "Инструмент не нужен"
        last_action = "answer"
        last_observation = "-"
        reply = direct_reply or ""
    else:
        last = steps[-1]
        last_action = str(last["action"])
        last_observation = str(last["observation"])
        if len(steps) == 1:
            thought = f"Нужен инструмент {last_action}"
        else:
            chain = " -> ".join(str(s["action"]) for s in steps)
            thought = f"Выполнена цепочка ({len(steps)} шага): {chain}"

        if source == "ollama":
            try:
                reply = synthesize_reply_llm(user_text, steps, history=history)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
                reply = _fallback_reply(steps)
        else:
            reply = _fallback_reply(steps)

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
    }


if __name__ == "__main__":
    chat_history: list[dict[str, str]] = []
    print(f"Локальный ИИ-помощник v2.0 (многошаговый ReAct + ПК-инструменты + {OLLAMA_MODEL}).")
    print("Введите 'выход' для завершения.\n")
    while True:
        query = input("Вы: ").strip()
        if not query:
            continue
        if query.lower() in ("выход", "exit", "quit"):
            break
        result = run_agent(query, history=chat_history)
        steps_list = result.get("steps", [])
        if isinstance(steps_list, list) and len(steps_list) > 1:
            print(f"[{result['source']}] [Мысль] {result['thought']}")
            for step in steps_list:
                print(
                    f"  [Шаг {step['step']}] {step['action']}({step['arg']!r}) -> {step['observation']}"
                )
        else:
            print(
                f"[{result['source']}] [Мысль] {result['thought']} -> "
                f"[Действие] {result['action']} -> [Наблюдение] {result['observation']}"
            )
        print(f"Агент: {result['reply']}\n")
