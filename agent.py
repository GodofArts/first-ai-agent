import ast
import json
import operator
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3.5:4b")

SYSTEM_PROMPT = (
    "Ты маршрутизатор ИИ-агента. Выбери ОДНО действие и верни строго JSON "
    'вида {"action": "...", "arg": "..."}.\n'
    "Доступные действия:\n"
    '- "calc": математика. В arg передай ТОЛЬКО выражение из запроса (например "15 * 3"), НЕ вычисляй сам.\n'
    '- "time": текущее время и дата. В arg передай "".\n'
    '- "files": список файлов в папке. В arg передай "".\n'
    '- "answer": любой другой вопрос или приветствие. В arg напиши краткий ответ на русском.'
)

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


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


def tool_list_files(_: str = "") -> str:
    files = sorted(
        p.name for p in BASE_DIR.iterdir()
        if not p.name.startswith(".") and p.name != "__pycache__"
    )
    return ", ".join(files) if files else "Папка пуста"


TOOLS = {
    "calc": tool_calc,
    "time": tool_time,
    "files": tool_list_files,
}


def choose_action_rules(user_text: str) -> tuple[str, str]:
    text = user_text.lower().strip()
    if any(word in text for word in ("время", "час", "дата")):
        return "time", ""
    if any(word in text for word in ("файл", "папк", "список")):
        return "files", ""
    math_part = "".join(ch for ch in text if ch in "0123456789+-*/.() ")
    if any(op in math_part for op in "+-*/") and any(c.isdigit() for c in math_part):
        return "calc", math_part
    return "answer", "Я пока умею: считать (например `12 * 5`), показывать время и список файлов."


def choose_action_llm(user_text: str) -> tuple[str, str]:
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"num_ctx": 2048, "num_predict": 128, "temperature": 0},
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    decision = json.loads(raw["message"]["content"])
    action = str(decision.get("action", "answer")).strip()
    arg = str(decision.get("arg", "")).strip()
    if action not in TOOLS and action != "answer":
        raise ValueError(f"Неизвестное действие от LLM: {action}")
    return action, arg


def choose_action(user_text: str) -> tuple[str, str, str]:
    try:
        action, arg = choose_action_llm(user_text)
        return action, arg, "ollama"
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, ValueError):
        action, arg = choose_action_rules(user_text)
        return action, arg, "rules"


def run_agent(user_text: str) -> dict[str, str]:
    action, arg, source = choose_action(user_text)
    if action == "answer":
        return {
            "source": source,
            "thought": "Инструмент не нужен",
            "action": action,
            "observation": "-",
            "reply": arg,
        }
    observation = TOOLS[action](arg)
    reply = f"Результат ({action}): {observation}"
    return {
        "source": source,
        "thought": f"Нужен инструмент {action}",
        "action": action,
        "observation": observation,
        "reply": reply,
    }


if __name__ == "__main__":
    print(f"Первый ИИ-агент (Шаг 2, модель {OLLAMA_MODEL}). Введите 'выход' для завершения.")
    while True:
        query = input("Вы: ").strip()
        if query.lower() in ("выход", "exit", "quit"):
            break
        result = run_agent(query)
        print(f"[{result['source']}] [Мысль] {result['thought']} -> [Действие] {result['action']}")
        print(f"Агент: {result['reply']}\n")
