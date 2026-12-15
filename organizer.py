import json
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path

import tools

PENDING_PLAN_FILE = tools.BASE_DIR / "sort_plan.json"
UNDO_LOG_FILE = tools.BASE_DIR / "sort_undo.json"

BLOCKED_DIR_NAMES = {
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system volume information",
    "$recycle.bin",
    "msi",
    "amd",
    "appdata",
    ".git",
    ".ssh",
    ".gnupg",
    "project_clients",
}

SKIP_SORT_EXTENSIONS = {
    ".lnk",
    ".url",
    ".ini",
    ".tmp",
    ".crdownload",
    ".part",
}

SKIP_SORT_FILENAMES = {
    "desktop.ini",
    "thumbs.db",
}

CATEGORY_EXTENSIONS: dict[str, set[str]] = {
    "Документы": {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".epub", ".djvu", ".ppt", ".pptx"},
    "Таблицы": {".xls", ".xlsx", ".xlsm", ".csv", ".tsv", ".ods"},
    "Картинки": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico", ".tif", ".tiff", ".heic"},
    "Видео": {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".flv"},
    "Аудио": {".mp3", ".wav", ".flac", ".ogg", ".aac", ".m4a", ".wma"},
    "Архивы": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso"},
    "Установщики": {".exe", ".msi", ".msix", ".bat", ".cmd", ".ps1"},
    "Код": {
        ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".json",
        ".xml", ".yaml", ".yml", ".sql", ".sh", ".cpp", ".c", ".h", ".java", ".cs",
    },
}

EXT_TO_CATEGORY: dict[str, str] = {
    ext: category
    for category, exts in CATEGORY_EXTENSIONS.items()
    for ext in exts
}


def classify_file(path: Path) -> str:
    return EXT_TO_CATEGORY.get(path.suffix.lower(), "Другое")


def resolve_sort_target(folder: str) -> Path | None:
    clean = folder.strip().strip('"\' ')
    if not clean:
        return None

    low = clean.lower()
    home = Path.home()
    alias_candidates: dict[str, list[Path]] = {
        "downloads": [home / "Downloads", home / "Загрузки"],
        "загрузки": [home / "Downloads", home / "Загрузки"],
        "desktop": [home / "OneDrive" / "Рабочий стол", home / "Desktop", home / "OneDrive" / "Desktop"],
        "рабочий стол": [home / "OneDrive" / "Рабочий стол", home / "Desktop", home / "OneDrive" / "Desktop"],
        "documents": [home / "Documents", home / "OneDrive" / "Документы", home / "OneDrive" / "Documents"],
        "документы": [home / "Documents", home / "OneDrive" / "Документы", home / "OneDrive" / "Documents"],
    }
    if low in alias_candidates:
        for cand in alias_candidates[low]:
            if cand.is_dir():
                return cand

    direct = Path(clean)
    if direct.is_absolute():
        return direct if direct.is_dir() else None

    target, _ = tools.resolve_folder(clean)
    return target


def is_folder_allowed_for_sort(path: Path) -> tuple[bool, str]:
    try:
        resolved = path.resolve()
    except OSError as err:
        return False, f"Не удалось проверить путь: {err}"

    if not resolved.exists() or not resolved.is_dir():
        return False, f"Папка '{resolved}' не существует."

    # Защита корня диска (C:\, D:\, /)
    if len(resolved.parts) <= 1 or resolved == resolved.parent:
        return False, f"Отказ безопасности: сортировать корень диска '{resolved}' запрещено."

    # Защита рабочей папки проектов C:\dev\Antigravity
    try:
        ws_resolved = tools.WORKSPACE_DIR.resolve()
        if resolved == ws_resolved or resolved.is_relative_to(ws_resolved):
            return False, f"Отказ безопасности: папка '{resolved}' находится в защищённой рабочей директории {ws_resolved}."
    except OSError:
        pass

    # Проверка сегментов пути по чёрному списку
    for part in resolved.parts:
        if part.lower() in BLOCKED_DIR_NAMES:
            return False, f"Отказ безопасности: папка '{resolved}' входит в защищённую зону ('{part}')."

    # Защита любых Git-репозиториев и библиотек Steam
    try:
        if (resolved / ".git").exists():
            return False, f"Отказ безопасности: '{resolved}' является Git-репозиторием."
        if (resolved / "steamapps").exists():
            return False, f"Отказ безопасности: '{resolved}' является библиотекой Steam."
    except OSError:
        pass

    return True, "OK"


def unique_destination(dest: Path, reserved: set[str] | None = None) -> Path:
    reserved_set = reserved if reserved is not None else set()
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    candidate = dest
    counter = 2
    while candidate.exists() or os.path.normcase(str(candidate)) in reserved_set:
        candidate = parent / f"{stem} ({counter}){suffix}"
        counter += 1
    reserved_set.add(os.path.normcase(str(candidate)))
    return candidate


def _load_json(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _save_json(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def get_sort_status(
    *,
    plan_file: Path | None = None,
    undo_file: Path | None = None,
) -> dict[str, object]:
    p_file = plan_file or PENDING_PLAN_FILE
    u_file = undo_file or UNDO_LOG_FILE
    pending = _load_json(p_file)
    undo = _load_json(u_file)
    return {
        "pending_plan": pending,
        "last_undo": (
            {
                "undo_id": undo.get("undo_id"),
                "applied_at": undo.get("applied_at"),
                "folder": undo.get("folder"),
                "moved_count": len(undo.get("moves", [])) if isinstance(undo.get("moves"), list) else 0,
            }
            if undo
            else None
        ),
    }


def build_sort_plan(
    folder: str,
    *,
    plan_file: Path | None = None,
) -> dict[str, object]:
    p_file = plan_file or PENDING_PLAN_FILE
    target = resolve_sort_target(folder)
    if target is None:
        return {"ok": False, "error": f"Папка '{folder.strip()}' не найдена."}

    allowed, reason = is_folder_allowed_for_sort(target)
    if not allowed:
        return {"ok": False, "error": reason}

    resolved = target.resolve()
    moves: list[dict[str, str]] = []
    by_category: dict[str, list[str]] = {}
    skipped_count = 0
    reserved: set[str] = set()

    try:
        with os.scandir(resolved) as it:
            entries = sorted(it, key=lambda e: e.name.lower())
    except OSError as err:
        return {"ok": False, "error": f"Нет доступа к папке {resolved}: {err}"}

    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue

        file_path = Path(entry.path)
        name_lower = file_path.name.lower()
        if (
            name_lower.startswith(".")
            or name_lower in SKIP_SORT_FILENAMES
            or file_path.suffix.lower() in SKIP_SORT_EXTENSIONS
        ):
            skipped_count += 1
            continue

        category = classify_file(file_path)
        dest_dir = resolved / category
        dest_path = unique_destination(dest_dir / file_path.name, reserved=reserved)
        moves.append(
            {
                "src": str(file_path),
                "dst": str(dest_path),
                "name": file_path.name,
                "category": category,
            }
        )
        by_category.setdefault(category, []).append(file_path.name)

    if not moves:
        if p_file.exists():
            try:
                p_file.unlink()
            except OSError:
                pass
        return {
            "ok": True,
            "folder": str(resolved),
            "total_files": 0,
            "skipped_count": skipped_count,
            "by_category": [],
            "moves": [],
            "message": f"В папке {resolved} нет файлов верхнего уровня для сортировки (пропущено системных/ярлыков: {skipped_count}).",
        }

    summary_rows = [
        {
            "category": cat,
            "count": len(names),
            "examples": names[:6],
        }
        for cat, names in sorted(by_category.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    plan: dict[str, object] = {
        "ok": True,
        "plan_id": uuid.uuid4().hex[:8],
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "folder": str(resolved),
        "total_files": len(moves),
        "skipped_count": skipped_count,
        "by_category": summary_rows,
        "moves": moves,
    }
    _save_json(p_file, plan)
    return plan


def apply_sort_plan(
    *,
    plan_file: Path | None = None,
    undo_file: Path | None = None,
) -> dict[str, object]:
    p_file = plan_file or PENDING_PLAN_FILE
    u_file = undo_file or UNDO_LOG_FILE

    plan = _load_json(p_file)
    if not plan or not plan.get("moves"):
        return {"ok": False, "error": "Нет сохранённого плана сортировки. Сначала постройте план (предпросмотр)."}

    folder = Path(str(plan.get("folder", "")))
    allowed, reason = is_folder_allowed_for_sort(folder)
    if not allowed:
        return {"ok": False, "error": reason}

    executed: list[dict[str, str]] = []
    created_dirs: list[str] = []
    created_set: set[str] = set()
    errors: list[str] = []

    for item in plan.get("moves", []):
        if not isinstance(item, dict):
            continue
        src = Path(str(item.get("src", "")))
        planned_dst = Path(str(item.get("dst", "")))
        if not src.exists() or not src.is_file():
            errors.append(f"Файл не найден (пропущен): {src.name}")
            continue
        dest_dir = planned_dst.parent
        dir_key = os.path.normcase(str(dest_dir))
        if not dest_dir.exists():
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                if dir_key not in created_set:
                    created_set.add(dir_key)
                    created_dirs.append(str(dest_dir))
            except OSError as err:
                errors.append(f"Не удалось создать папку {dest_dir.name}: {err}")
                continue
        final_dst = unique_destination(planned_dst)
        try:
            shutil.move(str(src), str(final_dst))
            executed.append({"from": str(final_dst), "to": str(src), "category": str(item.get("category", ""))})
        except OSError as err:
            errors.append(f"Не удалось перенести {src.name}: {err}")

    if executed:
        undo_record: dict[str, object] = {
            "undo_id": uuid.uuid4().hex[:8],
            "applied_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "folder": str(folder),
            "moves": executed,
            "created_dirs": created_dirs,
        }
        _save_json(u_file, undo_record)

    try:
        if p_file.exists():
            p_file.unlink()
    except OSError:
        pass

    return {
        "ok": True,
        "folder": str(folder),
        "moved_count": len(executed),
        "errors": errors,
        "message": f"Перемещено файлов: {len(executed)} в папке {folder}. Откат (Undo) сохранён.",
    }


def undo_last_sort(*, undo_file: Path | None = None) -> dict[str, object]:
    u_file = undo_file or UNDO_LOG_FILE
    record = _load_json(u_file)
    if not record or not record.get("moves"):
        return {"ok": False, "error": "Журнал отката пуст — откатывать нечего."}

    restored = 0
    errors: list[str] = []
    moves = record.get("moves", [])
    for item in reversed(moves if isinstance(moves, list) else []):
        if not isinstance(item, dict):
            continue
        cur = Path(str(item.get("from", "")))
        orig = Path(str(item.get("to", "")))
        if not cur.exists():
            errors.append(f"Файл уже отсутствует: {cur.name}")
            continue
        final_orig = unique_destination(orig)
        try:
            shutil.move(str(cur), str(final_orig))
            restored += 1
        except OSError as err:
            errors.append(f"Не удалось вернуть {cur.name}: {err}")

    removed_dirs = 0
    for d_str in record.get("created_dirs", []):
        d_path = Path(str(d_str))
        try:
            if d_path.is_dir() and not any(d_path.iterdir()):
                d_path.rmdir()
                removed_dirs += 1
        except OSError:
            continue

    try:
        if u_file.exists():
            u_file.unlink()
    except OSError:
        pass

    return {
        "ok": True,
        "folder": str(record.get("folder", "")),
        "restored_count": restored,
        "removed_empty_dirs": removed_dirs,
        "errors": errors,
        "message": f"Откат выполнен: возвращено файлов — {restored}, удалено пустых папок категорий — {removed_dirs}.",
    }


# ---------------------------------------------------------------------------
# Текстовые обёртки для чата/консоли ReAct
# ---------------------------------------------------------------------------


def format_plan_text(plan: dict[str, object]) -> str:
    if not plan.get("ok"):
        return str(plan.get("error", "Не удалось построить план сортировки."))
    total = int(plan.get("total_files", 0))
    if total == 0:
        return str(plan.get("message", "Файлов для сортировки не найдено."))
    lines = [
        f"План сортировки папки {plan['folder']} (предпросмотр, файлы НЕ перемещены):",
        f"Всего файлов к переносу: {total} (пропущено ярлыков/системных: {plan.get('skipped_count', 0)}).",
    ]
    for row in plan.get("by_category", []):
        if isinstance(row, dict):
            ex = ", ".join(str(n) for n in row.get("examples", [])[:4])
            more = " ..." if int(row.get("count", 0)) > 4 else ""
            lines.append(f"- {row['category']} ({row['count']}): {ex}{more}")
    lines.append("Чтобы выполнить этот перенос, явно подтверди (например: «Примени план сортировки»).")
    return "\n".join(lines)


def tool_sort_plan(folder: str, *, plan_file: Path | None = None) -> str:
    if not folder.strip():
        return "Укажите папку для предпросмотра сортировки (например: Downloads, Desktop или полный путь)."
    return format_plan_text(build_sort_plan(folder, plan_file=plan_file))


def tool_sort_apply(_: str = "", *, plan_file: Path | None = None, undo_file: Path | None = None) -> str:
    res = apply_sort_plan(plan_file=plan_file, undo_file=undo_file)
    if not res.get("ok"):
        return str(res.get("error"))
    msg = str(res.get("message"))
    errs = res.get("errors")
    if isinstance(errs, list) and errs:
        msg += "\nЗамечания: " + "; ".join(errs[:5])
    return msg


def tool_sort_undo(_: str = "", *, undo_file: Path | None = None) -> str:
    res = undo_last_sort(undo_file=undo_file)
    if not res.get("ok"):
        return str(res.get("error"))
    msg = str(res.get("message"))
    errs = res.get("errors")
    if isinstance(errs, list) and errs:
        msg += "\nЗамечания: " + "; ".join(errs[:5])
    return msg
