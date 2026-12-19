import ast
import ctypes
import json
import operator
import os
import platform
import re
import shutil
import time
from collections import deque
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(r"C:\dev\Antigravity")
MEMORY_FILE = BASE_DIR / "memory.json"

MAX_FILES = 30
MAX_FIND_RESULTS = 15
MAX_READ_CHARS = 3500

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}

STOP_TOKENS = {"and", "the", "of", "in", "on", "for", "и", "в", "на", "из", "по"}

SKIP_DIR_NAMES = {
    "windows",
    "$recycle.bin",
    "system volume information",
    "winsxs",
    "programdata",
    "appdata",
    "node_modules",
    ".git",
    ".venv",
    "__pycache__",
    "recovery",
    "perflogs",
    "msocache",
    "$winreagent",
    "config.msi",
}

BLOCKED_EXTENSIONS = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".xlsx",
    ".xls",
    ".xlsm",
    ".csv",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".kdbx",
    ".exe",
    ".dll",
    ".msi",
    ".zip",
    ".7z",
    ".rar",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".mp4",
    ".mkv",
    ".mp3",
}

BLOCKED_FILENAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
}

BLOCKED_PATH_PARTS = {".ssh", ".gnupg", ".aws"}


# ---------------------------------------------------------------------------
# Долговременная память
# ---------------------------------------------------------------------------


def load_memory(memory_file: Path | None = None) -> list[str]:
    target = memory_file or MEMORY_FILE
    if not target.exists():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return [str(item) for item in data] if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def save_memory(items: list[str], memory_file: Path | None = None) -> None:
    target = memory_file or MEMORY_FILE
    target.write_text(
        json.dumps(items, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def tool_remember(fact: str, *, memory_file: Path | None = None) -> str:
    clean_fact = fact.strip()
    if not clean_fact:
        return "Нечего запоминать: передан пустой текст."
    items = load_memory(memory_file)
    if clean_fact not in items:
        items.append(clean_fact)
        save_memory(items, memory_file)
    return f"Запомнил ({len(items)}): {clean_fact}"


def tool_recall(_: str = "", *, memory_file: Path | None = None) -> str:
    items = load_memory(memory_file)
    if not items:
        return "Память пока пуста."
    return "; ".join(f"{i}. {item}" for i, item in enumerate(items, start=1))


def tool_forget(target: str, *, memory_file: Path | None = None) -> str:
    clean = target.strip().strip('"\' ')
    if not clean:
        return "Укажите номер факта (например 1) или ключевое слово, чтобы удалить из памяти."
    items = load_memory(memory_file)
    if not items:
        return "Память уже пуста."

    num_candidate = clean.lstrip("#№ ").strip()
    if num_candidate.isdigit():
        idx = int(num_candidate)
        if 1 <= idx <= len(items):
            removed = items.pop(idx - 1)
            save_memory(items, memory_file)
            return f"Удалил из памяти (#{idx}): {removed}. Осталось фактов: {len(items)}."
        return f"Факта с номером {idx} нет. Сейчас в памяти записей: {len(items)}."

    lowered = clean.lower()
    matches = [(i, item) for i, item in enumerate(items, start=1) if lowered in item.lower()]
    if not matches:
        return f"Не нашёл в памяти запись по запросу '{clean}'."
    if len(matches) > 1:
        listed = "; ".join(f"{i}. {item}" for i, item in matches[:5])
        return f"Найдено несколько совпадений ({len(matches)}): {listed}. Уточните номер факта."

    idx, removed = matches[0]
    items.pop(idx - 1)
    save_memory(items, memory_file)
    return f"Удалил из памяти (#{idx}): {removed}. Осталось фактов: {len(items)}."


# ---------------------------------------------------------------------------
# Базовые утилиты: калькулятор и время
# ---------------------------------------------------------------------------


def eval_math(node: ast.AST) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -eval_math(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        return OPS[type(node.op)](eval_math(node.left), eval_math(node.right))
    raise ValueError("Поддерживаются только числа и + - * /")


def tool_calc(expression: str) -> str:
    clean = (expression or "").strip()
    if not clean or not any(ch.isdigit() for ch in clean):
        return (
            "Ошибка вычисления: инструмент calc принимает только арифметическое выражение с числами "
            "(например '15 * 4'). Если пользователь просит действие с системой или пояснение — ответь текстом без calc."
        )
    try:
        tree = ast.parse(clean, mode="eval")
        return str(eval_math(tree.body))
    except (SyntaxError, ValueError, ZeroDivisionError) as err:
        return f"Ошибка вычисления: {err}"


def tool_time(_: str = "") -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Умный поиск папок и файлов по ПК
# ---------------------------------------------------------------------------


def normalize_tokens(text: str) -> list[str]:
    raw_tokens = re.findall(r"[a-zа-яё0-9]+", text.lower().replace("&", " "))
    meaningful = [tok for tok in raw_tokens if tok not in STOP_TOKENS]
    return meaningful if meaningful else raw_tokens


def name_matches_query(name: str, query_lower: str, query_tokens: list[str]) -> bool:
    name_lower = name.lower()
    if query_lower and query_lower in name_lower:
        return True
    if not query_tokens:
        return False
    name_norm = " ".join(re.findall(r"[a-zа-яё0-9]+", name_lower.replace("&", " ")))
    return all(tok in name_norm for tok in query_tokens)


def get_available_drives() -> list[Path]:
    if os.name == "nt":
        if hasattr(os, "listdrives"):
            drives = [Path(d) for d in os.listdrives()]
        else:
            drives = [Path(f"{chr(code)}:/") for code in range(ord("C"), ord("Z") + 1)]
        return [d for d in drives if d.exists()]
    return [Path("/")]


def get_priority_roots() -> list[tuple[Path, int]]:
    home = Path.home()
    candidates: list[tuple[Path, int]] = [
        (BASE_DIR, 2),
        (WORKSPACE_DIR, 4),
        (home / "Desktop", 3),
        (home / "Downloads", 3),
        (home / "Documents", 3),
        (home / "OneDrive" / "Рабочий стол", 3),
        (home / "OneDrive" / "Документы", 3),
        (home / "OneDrive" / "Desktop", 3),
        (home / "OneDrive" / "Documents", 3),
    ]

    hot_subpaths = [
        "Games",
        "Игры",
        r"Steam\steamapps\common",
        r"SteamLibrary\steamapps\common",
        r"Program Files (x86)\Steam\steamapps\common",
        r"Program Files\Steam\steamapps\common",
        r"Program Files\Epic Games",
        r"Program Files (x86)\Epic Games",
        "Epic Games",
        "GOG Games",
        r"Program Files (x86)\GOG Galaxy\Games",
        "XboxGames",
        "Riot Games",
        r"Ubisoft\Ubisoft Game Launcher\games",
        "EA Games",
        r"Program Files\EA Games",
    ]

    drives = get_available_drives()
    for drive in drives:
        for rel in hot_subpaths:
            candidates.append((drive / rel, 3))
        candidates.append((drive, 2))

    result: list[tuple[Path, int]] = []
    seen: set[str] = set()
    for path, depth in candidates:
        try:
            if not path.is_dir():
                continue
            key = os.path.normcase(str(path.resolve()))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            result.append((path, depth))
    return result


def _scan_root(
    root: Path,
    *,
    query_lower: str,
    query_tokens: list[str],
    max_depth: int,
    deadline: float,
    results: list[Path],
    seen_results: set[str],
    visited_dirs: set[str],
    only_dirs: bool,
    max_results: int,
) -> bool:
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    timed_out = False

    while queue:
        if len(results) >= max_results:
            break
        if time.monotonic() > deadline:
            timed_out = True
            break

        current, depth = queue.popleft()
        try:
            norm_dir = os.path.normcase(str(current))
        except OSError:
            continue
        if norm_dir in visited_dirs:
            continue
        visited_dirs.add(norm_dir)

        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError:
            continue

        for entry in entries:
            if len(results) >= max_results:
                break
            if time.monotonic() > deadline:
                timed_out = True
                break

            try:
                is_symlink = entry.is_symlink()
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue

            if is_symlink:
                continue

            name_lower = entry.name.lower()
            if is_dir and name_lower in SKIP_DIR_NAMES:
                continue

            if (not only_dirs or is_dir) and name_matches_query(entry.name, query_lower, query_tokens):
                full_key = os.path.normcase(entry.path)
                if full_key not in seen_results:
                    seen_results.add(full_key)
                    results.append(Path(entry.path))

            if is_dir and depth < max_depth:
                queue.append((Path(entry.path), depth + 1))

    return timed_out


def find_paths(
    query: str,
    *,
    only_dirs: bool = False,
    search_roots: list[tuple[Path, int]] | None = None,
    time_budget: float = 4.0,
    max_results: int = MAX_FIND_RESULTS,
) -> tuple[list[Path], bool]:
    clean = query.strip().strip('"\' ')
    if not clean:
        return [], False

    query_lower = clean.lower()
    query_tokens = normalize_tokens(clean)
    deadline = time.monotonic() + time_budget

    results: list[Path] = []
    seen_results: set[str] = set()
    visited_dirs: set[str] = set()
    timed_out = False

    direct = Path(clean)
    if direct.is_absolute() and direct.exists():
        if not only_dirs or direct.is_dir():
            return [direct], False

    phase1_roots = search_roots if search_roots is not None else get_priority_roots()
    for root, depth in phase1_roots:
        if len(results) >= max_results or time.monotonic() > deadline:
            timed_out = time.monotonic() > deadline
            break
        if _scan_root(
            root,
            query_lower=query_lower,
            query_tokens=query_tokens,
            max_depth=depth,
            deadline=deadline,
            results=results,
            seen_results=seen_results,
            visited_dirs=visited_dirs,
            only_dirs=only_dirs,
            max_results=max_results,
        ):
            timed_out = True
            break

    if search_roots is None and not results and time.monotonic() < deadline:
        for drive in get_available_drives():
            if len(results) >= max_results or time.monotonic() > deadline:
                timed_out = time.monotonic() > deadline
                break
            if _scan_root(
                drive,
                query_lower=query_lower,
                query_tokens=query_tokens,
                max_depth=5,
                deadline=deadline,
                results=results,
                seen_results=seen_results,
                visited_dirs=visited_dirs,
                only_dirs=only_dirs,
                max_results=max_results,
            ):
                timed_out = True
                break

    results.sort(key=lambda p: (not p.is_dir(), len(p.parts), str(p).lower()))
    return results, timed_out


def tool_find(query: str, *, search_roots: list[tuple[Path, int]] | None = None) -> str:
    clean = query.strip().strip('"\' ')
    if not clean:
        return "Укажите название папки или файла для поиска."

    matches, timed_out = find_paths(clean, search_roots=search_roots, time_budget=4.0)
    if not matches:
        suffix = " (поиск был ограничен по времени — попробуйте указать диск или более короткое ключевое слово)." if timed_out else "."
        return f"По запросу '{clean}' ничего не найдено в проверенных папках и дисках{suffix}"

    lines = [
        f"{'[папка]' if p.is_dir() else '[файл]'} {p}"
        for p in matches[:MAX_FIND_RESULTS]
    ]
    header = f"Найдено по запросу '{clean}' ({len(lines)}):"
    note = "\n(Поиск остановлен по лимиту времени, показаны найденные совпадения.)" if timed_out else ""
    return header + "\n" + "\n".join(lines) + note


# ---------------------------------------------------------------------------
# Просмотр папки и открытие в Проводнике
# ---------------------------------------------------------------------------


def resolve_folder(
    folder: str,
    *,
    search_roots: list[tuple[Path, int]] | None = None,
) -> tuple[Path | None, list[Path]]:
    clean = folder.strip().strip('"\' ')
    if not clean:
        return BASE_DIR, []

    direct = Path(clean)
    if direct.is_absolute():
        return (direct if direct.is_dir() else None), []

    candidates = [
        BASE_DIR / clean,
        Path("C:/") / clean,
        WORKSPACE_DIR / clean,
        Path.home() / clean,
    ]
    for path in candidates:
        if path.is_dir():
            return path, []

    found, _ = find_paths(
        clean,
        only_dirs=True,
        search_roots=search_roots,
        time_budget=1.5,
        max_results=5,
    )
    if len(found) == 1:
        return found[0], []
    if len(found) > 1:
        return None, found
    return None, []


def tool_list_files(folder: str = "", *, search_roots: list[tuple[Path, int]] | None = None) -> str:
    target, multiple = resolve_folder(folder, search_roots=search_roots)
    if target is None:
        if multiple:
            listed = "\n".join(f"- {p}" for p in multiple)
            return f"Найдено несколько папок по запросу '{folder.strip()}':\n{listed}\nУточните нужный путь."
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


def tool_open_folder(folder: str = "", *, search_roots: list[tuple[Path, int]] | None = None) -> str:
    clean = folder.strip().strip('"\' ')
    if clean:
        direct = Path(clean)
        if direct.is_absolute() and direct.exists() and not direct.is_dir():
            return f"Отказ безопасности: '{direct}' — это файл, а не папка. Открывать можно только папки."

    target, multiple = resolve_folder(clean, search_roots=search_roots)
    if target is None:
        if multiple:
            listed = "\n".join(f"- {p}" for p in multiple)
            return f"Найдено несколько папок по запросу '{clean}':\n{listed}\nУточните, какую именно открыть."
        return f"Папка '{clean}' не найдена, открыть нечего."
    if not target.is_dir():
        return f"Отказ безопасности: '{target}' не является папкой."

    if not hasattr(os, "startfile"):
        return f"Открытие в Проводнике поддерживается только в Windows (цель: {target})."
    try:
        os.startfile(str(target))
        return f"Открыл папку в Проводнике Windows: {target}"
    except OSError as err:
        return f"Не удалось открыть папку {target}: {err}"


# ---------------------------------------------------------------------------
# Безопасное чтение текстовых файлов
# ---------------------------------------------------------------------------


def is_sensitive_path(path: Path) -> str | None:
    parts_lower = {part.lower() for part in path.parts}
    if parts_lower & BLOCKED_PATH_PARTS:
        return "Доступ запрещён: защищённая системная/ключевая папка."

    name_lower = path.name.lower()
    if name_lower in BLOCKED_FILENAMES or name_lower.startswith(".env.") or name_lower.endswith(".env"):
        return "Доступ запрещён: файл может содержать секреты или ключи."

    suffix_lower = path.suffix.lower()
    if suffix_lower in BLOCKED_EXTENSIONS:
        return f"Чтение файлов типа '{suffix_lower}' запрещено (поддерживаются только текстовые файлы без БД/таблиц/ключей)."

    return None


def resolve_text_file(target: str) -> Path | None:
    clean = target.strip().strip('"\' ')
    if not clean:
        return None
    direct = Path(clean)
    if direct.is_absolute():
        return direct if direct.exists() else None

    for candidate in (BASE_DIR / clean, WORKSPACE_DIR / clean, Path.home() / clean):
        if candidate.exists():
            return candidate

    if WORKSPACE_DIR.is_dir():
        found, _ = find_paths(
            clean,
            only_dirs=False,
            search_roots=[(WORKSPACE_DIR, 4)],
            time_budget=1.5,
            max_results=5,
        )
        files_only = [p for p in found if p.is_file()]
        if files_only:
            return files_only[0]
    return None


def tool_read_file(target: str) -> str:
    clean = target.strip().strip('"\' ')
    if not clean:
        return "Укажите путь или имя текстового файла для чтения."

    # Защита от existence oracle: блокируем секретные имена/расширения/папки ДО обращения к диску.
    pre_path = Path(clean)
    pre_reason = is_sensitive_path(pre_path)
    if pre_reason:
        return f"Отказ безопасности ({pre_path.name or clean}): {pre_reason}"

    path = resolve_text_file(clean)
    if path is None:
        return f"Файл '{clean}' не найден."
    if path.is_dir():
        return f"'{path}' — это папка, а не файл. Используйте инструмент files для просмотра содержимого."

    reason = is_sensitive_path(path)
    if reason:
        return f"Отказ безопасности ({path.name}): {reason}"

    try:
        raw_head = path.read_bytes()[:4096]
    except OSError as err:
        return f"Не удалось прочитать файл {path}: {err}"

    if b"\x00" in raw_head:
        return f"Файл {path.name} выглядит как бинарный и не подходит для текстового чтения."

    try:
        raw_all = path.read_bytes()
    except OSError as err:
        return f"Не удалось прочитать файл {path}: {err}"

    try:
        text = raw_all.decode("utf-8")
    except UnicodeDecodeError:
        text = raw_all.decode("cp1251", errors="replace")

    total_len = len(text)
    if total_len > MAX_READ_CHARS:
        snippet = text[:MAX_READ_CHARS]
        return f"Файл {path} (показаны первые {MAX_READ_CHARS} из {total_len} символов):\n{snippet}\n... [обрезано]"
    return f"Файл {path} ({total_len} символов):\n{text}"


# ---------------------------------------------------------------------------
# Диагностика ПК (чистый Python + Windows API через ctypes)
# ---------------------------------------------------------------------------


def _get_windows_ram_gb() -> tuple[float, float, float, float] | None:
    if os.name != "nt":
        return None

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    try:
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None
    except OSError:
        return None

    gb = 1024 ** 3
    total = stat.ullTotalPhys / gb
    avail = stat.ullAvailPhys / gb
    used = total - avail
    pct = float(stat.dwMemoryLoad)
    return total, used, avail, pct


def _get_windows_cpu_percent(sample_sec: float = 0.15) -> float | None:
    if os.name != "nt":
        return None

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

    def to_int(ft: FILETIME) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    def read_times() -> tuple[int, int, int] | None:
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        try:
            ok = ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            )
        except OSError:
            return None
        if not ok:
            return None
        return to_int(idle), to_int(kernel), to_int(user)

    t1 = read_times()
    if t1 is None:
        return None
    time.sleep(sample_sec)
    t2 = read_times()
    if t2 is None:
        return None

    idle_delta = t2[0] - t1[0]
    total_delta = (t2[1] - t1[1]) + (t2[2] - t1[2])
    if total_delta <= 0:
        return 0.0
    busy = max(0.0, (total_delta - idle_delta) / total_delta * 100.0)
    return round(min(busy, 100.0), 1)


def get_system_metrics_dict() -> dict[str, object]:
    os_name = f"{platform.system()} {platform.release()}"
    cores = os.cpu_count() or 0
    cpu_pct = _get_windows_cpu_percent()

    ram_data: dict[str, float] | None = None
    ram = _get_windows_ram_gb()
    if ram is not None:
        total, used, avail, pct = ram
        ram_data = {
            "total_gb": round(total, 1),
            "used_gb": round(used, 1),
            "avail_gb": round(avail, 1),
            "percent": round(pct, 1),
        }

    disks: list[dict[str, object]] = []
    gb = 1024 ** 3
    for drive in get_available_drives():
        try:
            usage = shutil.disk_usage(drive)
        except OSError:
            continue
        total_gb = usage.total / gb
        free_gb = usage.free / gb
        used_pct = (usage.used / usage.total * 100.0) if usage.total else 0.0
        disks.append(
            {
                "drive": str(drive),
                "total_gb": round(total_gb, 1),
                "free_gb": round(free_gb, 1),
                "used_percent": round(used_pct, 1),
            }
        )

    return {
        "os": os_name,
        "cpu_cores": cores,
        "cpu_percent": cpu_pct,
        "ram": ram_data,
        "disks": disks,
    }


def tool_sysinfo(_: str = "") -> str:
    metrics = get_system_metrics_dict()
    lines: list[str] = []
    cpu_pct = metrics["cpu_percent"]
    cores = metrics["cpu_cores"]
    cpu_text = f"{cores} логич. ядер, загрузка ~{cpu_pct:.1f}%" if isinstance(cpu_pct, (int, float)) else f"{cores} логич. ядер"
    lines.append(f"ОС: {metrics['os']}")
    lines.append(f"CPU: {cpu_text}")

    ram = metrics["ram"]
    if isinstance(ram, dict):
        lines.append(
            f"RAM: занято {ram['used_gb']:.1f} / {ram['total_gb']:.1f} ГБ "
            f"({ram['percent']:.0f}%), свободно {ram['avail_gb']:.1f} ГБ"
        )

    disks = metrics["disks"]
    if isinstance(disks, list):
        for d in disks:
            lines.append(
                f"Диск {d['drive']}: свободно {d['free_gb']:.1f} из {d['total_gb']:.1f} ГБ "
                f"(занято {d['used_percent']:.0f}%)"
            )
    return "\n".join(lines)
