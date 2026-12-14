import ast
import json
import operator
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(r"C:\dev\Antigravity")
MEMORY_FILE = BASE_DIR / "memory.json"
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")
MAX_HISTORY = 6
MAX_FILES = 30

BASE_SYSTEM_PROMPT = (
    "Ты маршрутизатор ИИ-агента. Выбери ОДНО действие и верни строго JSON "
    'вида {"action": "...", "arg": "..."}.\n'
    "Доступные действия:\n"
    '- "calc": математика. В arg передай ТОЛЬКО выражение из запроса (например "15 * 3"), НЕ вычисляй сам.\n'
    '- "time": текущее время и дата. В arg передай "".\n'
    '- "files": список файлов в папке. В arg передай имя или путь папки из вопроса (например "Games" или "C:\\\\Games"), либо "" если папка не указана.\n'
    '- "remember": пользователь просит запомнить факт. В arg передай сам факт кратко.\n'
    '- "recall": пользователь спрашивает, что ты помнишь / список памяти. В arg передай "".\n'
    '- "answer": любой другой вопрос или общение. В arg напиши краткий ответ на русском, учитывая историю и память.'
)

REPLY_SYSTEM_PROMPT = (
    "Ты дружелюбный ИИ-ассистент. Ответь пользователю живым и кратким русским языком, "
    "СТРОГО сохраняя все точные числа, даты (в формате ГГГГ-ММ-ДД) и названия из результата инструмента. "
    "Ничего не меняй и не выдумывай."
)

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def load_memory() -> list[str]:
    if not MEMORY_FILE.exists():
        return []
    try:
        data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        return [str(item) for item in data] if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_memory(items: list[str]) -> None:
    MEMORY_FILE.write_text(
        json.dumps(items, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def build_system_prompt(base_prompt: str = BASE_SYSTEM_PROMPT) -> str:
    memories = load_memory()
    if not memories:
        return base_prompt
    facts = "\n".join(f"- {item}" for item in memories)
    return f"{base_prompt}\n\nДолговременная память о пользователе:\n{facts}"


def eval_math(node: ast.AST) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        return OPS[type(node.op)](eval_math(node.left), eval_math(node.right))
    raise ValueError("Поддерживаются только числа и + - * /")


def tool_calc(expression: str) -> str:
    try:
        tree = ast.parse(expression.strip(), mode="eval")
        return str(eval_math(tree.body))
    except (SyntaxError, ValueError, ZeroDivisionError) as err:
        return f"Ошибка вычисления: {err}"


def tool_time(_: str = "") -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def resolve_folder(folder: str) -> Path | None:
    clean = folder.strip().strip('"\' ')
    if not clean:
        return BASE_DIR
    direct = Path(clean)
    if direct.is_absolute():
        return direct if direct.is_dir() else None
    candidates = [
        BASE_DIR / clean,
        Path("C:/") / clean,
        WORKSPACE_DIR / clean,
        Path.home() / clean,
    ]
    for path in candidates:
        if path.is_dir():
            return path
    return None


def tool_list_files(folder: str = "") -> str:
    target = resolve_folder(folder)
    if target is None:
        return f"Папка '{folder.strip()}' не найдена. Сообщи об этом пользователю."
    try:
        items = sorted(
            (p.name + "/" if p.is_dir() else p.name)
            for p in target.iterdir()
            if not p.name.startswith(".") and p.name != "__pycache__"
        )
    except OSError as err:
        return f"Нет доступа к папке {target}: {err}"
    if not items:
        return f"Папка {target} пуста."
    if len(items) > MAX_FILES:
        shown = ", ".join(items[:MAX_FILES])
        return f"Содержимое папки {target}: {shown} ... (и ещё {len(items) - MAX_FILES})"
    return f"Содержимое папки {target}: {', '.join(items)}"


def tool_remember(fact: str) -> str:
    clean_fact = fact.strip()
    if not clean_fact:
        return "Нечего запоминать: передан пустой текст."
    items = load_memory()
    if clean_fact not in items:
        items.append(clean_fact)
        save_memory(items)
    return f"Запомнил ({len(items)}): {clean_fact}"


def tool_recall(_: str = "") -> str:
    items = load_memory()
    if not items:
        return "Память пока пуста."
    return "; ".join(f"{i}. {item}" for i, item in enumerate(items, start=1))


TOOLS = {
    "calc": tool_calc,
    "time": tool_time,
    "files": tool_list_files,
    "remember": tool_remember,
    "recall": tool_recall,
}


def call_ollama(
    messages: list[dict[str, str]],
    *,
    json_mode: bool = False,
    temperature: float = 0.0,
    num_predict: int = 128,
) -> str:
    payload: dict[str, object] = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {
            "num_ctx": 2048,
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


def choose_action_rules(user_text: str) -> tuple[str, str]:
    text = user_text.lower().strip()
    if text.startswith("запомни"):
        fact = user_text.strip()[len("запомни"):].lstrip(" :,.-")
        return "remember", fact
    if any(word in text for word in ("память", "помнишь")):
        return "recall", ""
    if any(word in text for word in ("время", "час", "дата")):
        return "time", ""
    if any(word in text for word in ("файл", "папк", "список")):
        return "files", ""
    math_part = "".join(ch for ch in text if ch in "0123456789+-*/.() ")
    if any(op in math_part for op in "+-*/") and any(c.isdigit() for c in math_part):
        return "calc", math_part
    return "answer", "Я умею: считать, показывать время/файлы и запоминать факты ('запомни ...')."


def choose_action_llm(user_text: str, history: list[dict[str, str]] | None = None) -> tuple[str, str]:
    messages = [{"role": "system", "content": build_system_prompt(BASE_SYSTEM_PROMPT)}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    messages.append({"role": "user", "content": user_text})
    content = call_ollama(messages, json_mode=True, temperature=0.0, num_predict=128)
    decision = json.loads(content)
    action = str(decision.get("action", "answer")).strip()
    arg = str(decision.get("arg", "")).strip()
    if action not in TOOLS and action != "answer":
        raise ValueError(f"Неизвестное действие от LLM: {action}")
    return action, arg


def synthesize_reply_llm(
    user_text: str,
    action: str,
    observation: str,
    history: list[dict[str, str]] | None = None,
) -> str:
    messages = [{"role": "system", "content": build_system_prompt(REPLY_SYSTEM_PROMPT)}]
    if history:
        messages.extend(history[-MAX_HISTORY:])
    messages.append(
        {
            "role": "user",
            "content": (
                f"Вопрос пользователя: {user_text}\n"
                f"Инструмент {action} вернул: {observation}\n"
                "Сформулируй естественный краткий ответ на русском."
            ),
        }
    )
    reply = call_ollama(messages, json_mode=False, temperature=0.0, num_predict=200)
    if not reply:
        raise ValueError("Пустой ответ от LLM")
    return reply


def choose_action(user_text: str, history: list[dict[str, str]] | None = None) -> tuple[str, str, str]:
    try:
        action, arg = choose_action_llm(user_text, history=history)
        return action, arg, "ollama"
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        action, arg = choose_action_rules(user_text)
        return action, arg, "rules"


def run_agent(user_text: str, history: list[dict[str, str]] | None = None) -> dict[str, str]:
    action, arg, source = choose_action(user_text, history=history)
    if action == "answer":
        observation = "-"
        thought = "Инструмент не нужен"
        reply = arg
    else:
        observation = TOOLS[action](arg)
        thought = f"Нужен инструмент {action}"
        if source == "ollama":
            try:
                reply = synthesize_reply_llm(user_text, action, observation, history=history)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
                reply = f"Результат ({action}): {observation}"
        else:
            reply = f"Результат ({action}): {observation}"
    if history is not None:
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply})
        del history[:-MAX_HISTORY]
    return {
        "source": source,
        "thought": thought,
        "action": action,
        "observation": observation,
        "reply": reply,
    }


if __name__ == "__main__":
    chat_history: list[dict[str, str]] = []
    print(f"Первый ИИ-агент (Шаг 4: ReAct + память + {OLLAMA_MODEL}). Введите 'выход' для завершения.")
    while True:
        query = input("Вы: ").strip()
        if query.lower() in ("выход", "exit", "quit"):
            break
        result = run_agent(query, history=chat_history)
        print(
            f"[{result['source']}] [Мысль] {result['thought']} -> "
            f"[Действие] {result['action']} -> [Наблюдение] {result['observation']}"
        )
        print(f"Агент: {result['reply']}\n")
