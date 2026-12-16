import datetime
import importlib.util
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import memory_store

MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 МБ на один документ
MAX_FILES_PER_INDEX = 3000
MAX_CHUNK_CHARS = 900
OVERLAP_LINES = 2
EMBED_BATCH_SIZE = 16

# Windows file attributes для пропуска облачных заглушек OneDrive (чтобы не скачивать файлы из сети)
_WIN_ATTR_OFFLINE = 0x00001000
_WIN_ATTR_RECALL_ON_OPEN = 0x00040000
_WIN_ATTR_RECALL_ON_DATA_ACCESS = 0x00400000
_WIN_CLOUD_MASK = _WIN_ATTR_OFFLINE | _WIN_ATTR_RECALL_ON_OPEN | _WIN_ATTR_RECALL_ON_DATA_ACCESS

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "")
OLLAMA_EMBED_MODEL_ENV = os.getenv("OLLAMA_EMBED_MODEL", "").strip()
EMBED_MODEL_CANDIDATES = (
    "bge-m3",
    "nomic-embed-text",
    "mxbai-embed-large",
    "all-minilm",
    "snowflake-arctic-embed",
)

# Корни сканирования по умолчанию (если None — вычисляются динамически: профиль пользователя + C:\dev).
# В юнит-тестах можно подменить через patch.object(rag_store, "CUSTOM_SCAN_ROOTS", [tmp_dir]).
CUSTOM_SCAN_ROOTS: list[Path] | None = None

ALLOWED_TEXT_EXTS = {
    ".md",
    ".txt",
    ".rst",
    ".log",
    ".html",
    ".htm",
    ".py",
    ".sql",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".ps1",
    ".bat",
    ".sh",
    ".js",
    ".ts",
    ".css",
}
DOCX_EXT = ".docx"
PDF_EXT = ".pdf"

# Неснимаемый системный чёрный список папок (ОС Windows, кэши, игры, приватность)
SYSTEM_BLACKLIST_DIRS = {
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "application data",
    "local settings",
    "cookies",
    "nethood",
    "printhood",
    "recent",
    "sendto",
    "start menu",
    "templates",
    "winsxs",
    "recovery",
    "perflogs",
    "msocache",
    "$recycle.bin",
    "system volume information",
    "contacts",
    "favorites",
    "links",
    "searches",
    "saved games",
    "my games",
    "ansel",
    "games",
    "gog games",
    "xboxgames",
    "steam",
    "steamapps",
    "epic games",
    "paradox interactive",
    "rockstar games",
    "electronic arts",
    "amd",
    "msi",
    "intel",
    "nvidia",
    "python",
    "$360section",
    "360",
    "onedrivetemp",
    "inetpub",
    "tor browser",
    "crypto",
    "music",
    "videos",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "reg_backups",
    "project_clients",
    ".ssh",
    ".gnupg",
    ".aws",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".idea",
    ".vscode",
    ".antigravity",
}

SECRET_OR_DATA_EXTS = {
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    ".kdbx",
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
    ".xlsx",
    ".xls",
    ".xlsm",
    ".csv",
    ".reg",
}

BLOCKED_FILE_NAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "memory.json",
    "pc_history.json",
    "sort_plan.json",
    "sort_undo.json",
    "apps_cleanup_history.json",
    "package-lock.json",
}

QUERY_STOP_WORDS = {
    "что",
    "как",
    "где",
    "кто",
    "для",
    "про",
    "при",
    "под",
    "над",
    "или",
    "его",
    "она",
    "они",
    "это",
    "есть",
    "мои",
    "моих",
    "моем",
    "моём",
    "моя",
    "мой",
    "мне",
    "меня",
    "найти",
    "найди",
    "поищи",
    "покажи",
    "расскажи",
    "написано",
    "сказано",
    "входит",
    "делать",
    "документах",
    "документы",
    "документам",
    "заметках",
    "заметки",
    "базе",
    "знаний",
    "файлах",
    "файле",
}


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def is_pdf_available() -> bool:
    return importlib.util.find_spec("pypdf") is not None


def _get_ollama_base_url() -> str:
    if OLLAMA_BASE_URL:
        return OLLAMA_BASE_URL.rstrip("/")
    raw_chat = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
    parsed = urllib.parse.urlparse(raw_chat)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return "http://127.0.0.1:11434"


def _default_scan_roots() -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    home = Path.home()
    if home.exists() and home.is_dir():
        items.append(("Профиль пользователя", home))
    dev_dir = Path(r"C:\dev")
    if dev_dir.exists() and dev_dir.is_dir():
        items.append(("dev", dev_dir))
    return items


def get_mounted_drives() -> list[str]:
    drives: list[str] = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        p = Path(f"{letter}:\\")
        try:
            if p.exists() and p.is_dir():
                drives.append(str(p))
        except OSError:
            continue
    return drives


def get_scan_roots(
    scan_roots: list[Path] | None = None,
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    if scan_roots is not None or CUSTOM_SCAN_ROOTS is not None:
        raw_roots = list(scan_roots) if scan_roots is not None else list(CUSTOM_SCAN_ROOTS or [])
        roots: list[dict[str, object]] = []
        seen: set[str] = set()
        for idx, p in enumerate(raw_roots, start=1):
            try:
                resolved = p.resolve()
            except OSError:
                continue
            if not resolved.exists() or not resolved.is_dir():
                continue
            key = str(resolved).lower()
            if key in seen:
                continue
            seen.add(key)
            label = "Профиль пользователя" if resolved == Path.home().resolve() else resolved.name or str(resolved)
            roots.append({"id": idx, "label": label, "path": str(resolved), "exists": True})
        return roots

    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        rows = conn.execute("SELECT id, path, label, added_at FROM rag_roots ORDER BY id ASC").fetchall()
    out: list[dict[str, object]] = []
    for r in rows:
        item = dict(r)
        item["exists"] = Path(str(item["path"])).is_dir()
        out.append(item)
    return out


def init_rag_db(
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> None:
    memory_store.init_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rag_roots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rag_blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL DEFAULT 'name',
                note TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rag_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                root_path TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL UNIQUE,
                rel_path TEXT NOT NULL,
                ext TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rag_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL REFERENCES rag_files(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                heading TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                embedding_json TEXT NOT NULL DEFAULT '',
                embedding_model TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_rag_chunks_file ON rag_chunks(file_id, chunk_index);
            CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks_fts USING fts5(
                chunk_id UNINDEXED,
                file_id UNINDEXED,
                file_path UNINDEXED,
                heading,
                content,
                tokenize='unicode61'
            );
            """
        )

        # Один раз добавляем дефолтные зоны (Профиль + C:\dev), если ещё не были засеяны
        seeded = conn.execute("SELECT value FROM meta WHERE key = 'rag_roots_seeded'").fetchone()
        if seeded is None and CUSTOM_SCAN_ROOTS is None:
            now = _now_str()
            for label, p in _default_scan_roots():
                try:
                    resolved = str(p.resolve())
                except OSError:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO rag_roots (path, label, added_at) VALUES (?, ?, ?)",
                    (resolved, label, now),
                )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rag_roots_seeded', '1')")

        # Плавная миграция схемы, если БД была создана старой версией с folder_id вместо root_path
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(rag_files)").fetchall()}
        if "folder_id" in cols and "root_path" not in cols:
            conn.executescript(
                """
                DROP TABLE IF EXISTS rag_chunks_fts;
                DROP TABLE IF EXISTS rag_chunks;
                DROP TABLE IF EXISTS rag_files;
                DROP TABLE IF EXISTS rag_folders;
                CREATE TABLE rag_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    root_path TEXT NOT NULL DEFAULT '',
                    path TEXT NOT NULL UNIQUE,
                    rel_path TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL
                );
                CREATE TABLE rag_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES rag_files(id) ON DELETE CASCADE,
                    chunk_index INTEGER NOT NULL,
                    start_line INTEGER NOT NULL,
                    end_line INTEGER NOT NULL,
                    heading TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    embedding_json TEXT NOT NULL DEFAULT '',
                    embedding_model TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX idx_rag_chunks_file ON rag_chunks(file_id, chunk_index);
                CREATE VIRTUAL TABLE rag_chunks_fts USING fts5(
                    chunk_id UNINDEXED,
                    file_id UNINDEXED,
                    file_path UNINDEXED,
                    heading,
                    content,
                    tokenize='unicode61'
                );
                """
            )


# ---------------------------------------------------------------------------
# Управление зонами сканирования (можно добавить любую папку или целый диск C:\)
# ---------------------------------------------------------------------------


def add_scan_root(
    raw_path: str,
    *,
    label: str = "",
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    cleaned = raw_path.strip().strip('"\' ')
    if not cleaned:
        return {"ok": False, "error": "Укажите путь к папке или диску (например C:\\ или D:\\Docs)."}
    if len(cleaned) == 2 and cleaned[1] == ":":
        cleaned = cleaned + "\\"
    try:
        resolved = Path(cleaned).expanduser().resolve()
    except OSError as err:
        return {"ok": False, "error": f"Некорректный путь: {err}"}

    if not resolved.exists() or not resolved.is_dir():
        return {"ok": False, "error": f"Папка или диск не найдены: {resolved}"}

    # Не позволяем напрямую добавить системную папку из чёрного списка (но сам корень C:\ разрешён —
    # при его обходе системные подпапки автоматически отфильтруются чёрным списком!)
    parts_low = [p.lower() for p in resolved.parts]
    direct_blocked = {"windows", "program files", "program files (x86)", "programdata", ".ssh", ".gnupg", ".aws", "project_clients", "reg_backups"}
    if any(p in direct_blocked for p in parts_low):
        return {"ok": False, "error": f"Системная или приватная папка ({resolved}) запрещена чёрным списком."}

    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    path_str = str(resolved)
    if label.strip():
        clean_label = label.strip()
    elif resolved == resolved.parent:
        clean_label = f"Весь диск {path_str}"
    elif resolved == Path.home().resolve():
        clean_label = "Профиль пользователя"
    else:
        clean_label = resolved.name or path_str

    now = _now_str()
    with memory_store._connect(db_path) as conn:
        existing = conn.execute(
            "SELECT id, path, label, added_at FROM rag_roots WHERE lower(path) = lower(?)",
            (path_str,),
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "created": False,
                "message": f"Зона уже добавлена: {existing['path']}",
                "root": dict(existing),
            }
        cur = conn.execute(
            "INSERT INTO rag_roots (path, label, added_at) VALUES (?, ?, ?)",
            (path_str, clean_label, now),
        )
        rid = int(cur.lastrowid)
        row = conn.execute("SELECT id, path, label, added_at FROM rag_roots WHERE id = ?", (rid,)).fetchone()
    return {
        "ok": True,
        "created": True,
        "message": f"Зона добавлена: {clean_label} ({path_str}). Нажмите «Обновить индекс».",
        "root": dict(row),
    }


def delete_scan_root(
    root_id: int,
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        row = conn.execute("SELECT id, path, label FROM rag_roots WHERE id = ?", (root_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "Зона сканирования не найдена."}
        conn.execute("DELETE FROM rag_roots WHERE id = ?", (root_id,))
        remaining = [str(r["path"]).lower().rstrip("\\/") for r in conn.execute("SELECT path FROM rag_roots").fetchall()]

        # Удаляем из индекса файлы, которые больше не попадают ни в одну активную зону
        purged = 0
        for fr in conn.execute("SELECT id, path FROM rag_files").fetchall():
            fp = str(fr["path"]).lower()
            covered = any(
                fp == rp or fp.startswith(rp + "\\") or (len(rp) == 2 and fp.startswith(rp + "\\"))
                for rp in remaining
            )
            if not covered:
                fid = int(fr["id"])
                conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (fid,))
                conn.execute("DELETE FROM rag_files WHERE id = ?", (fid,))
                purged += 1
    extra = f" (убрано файлов из индекса: {purged})" if purged else ""
    return {"ok": True, "message": f"Зона удалена: {row['path']}{extra}", "purged_files": purged}


def _dedupe_nested_roots(roots: list[dict[str, object]]) -> list[dict[str, object]]:
    """Если одновременно указаны C:\\ и C:\\dev, оставляем C:\\, чтобы не обходить поддеревья дважды."""
    sorted_roots = sorted(roots, key=lambda r: len(str(r["path"])))
    kept: list[dict[str, object]] = []
    kept_paths: list[Path] = []
    for r in sorted_roots:
        p = Path(str(r["path"]))
        nested = False
        for kp in kept_paths:
            try:
                p.relative_to(kp)
                nested = True
                break
            except ValueError:
                continue
        if not nested:
            kept.append(r)
            kept_paths.append(p)
    return kept


# ---------------------------------------------------------------------------
# Управление пользовательским чёрным списком исключений
# ---------------------------------------------------------------------------


def _normalize_blacklist_pattern(raw: str) -> tuple[str, str]:
    cleaned = raw.strip().strip('"\' ')
    if not cleaned:
        return "", "name"
    # Если передан путь (есть слеш или двоеточие диска) — нормализуем как путь
    if "\\" in cleaned or "/" in cleaned or (len(cleaned) >= 2 and cleaned[1] == ":"):
        try:
            resolved = str(Path(cleaned).expanduser().resolve())
        except OSError:
            resolved = cleaned.rstrip("\\/")
        return resolved, "path"
    return cleaned, "name"


def _path_matches_user_rules(path_obj: Path, user_rules: list[dict[str, object]]) -> bool:
    parts_low = [p.lower() for p in path_obj.parts]
    full_low = str(path_obj).lower()

    for rule in user_rules:
        pat = str(rule["pattern"]).lower().rstrip("\\/")
        kind = str(rule["kind"])
        if not pat:
            continue
        if kind == "path":
            if full_low == pat or full_low.startswith(pat + "\\") or full_low.startswith(pat + "/"):
                return True
        else:
            if pat in parts_low:
                return True
    return False


def list_blacklist(
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, pattern, kind, note, added_at FROM rag_blacklist ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def add_blacklist_rule(
    raw_pattern: str,
    *,
    note: str = "",
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    pattern, kind = _normalize_blacklist_pattern(raw_pattern)
    if not pattern:
        return {"ok": False, "error": "Укажите имя папки (например Downloads) или путь для исключения."}

    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    now = _now_str()
    purged_files = 0

    with memory_store._connect(db_path) as conn:
        existing = conn.execute(
            "SELECT id, pattern, kind, note, added_at FROM rag_blacklist WHERE lower(pattern) = lower(?)",
            (pattern,),
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "created": False,
                "message": f"Исключение уже есть в чёрном списке: {existing['pattern']}",
                "rule": dict(existing),
                "purged_files": 0,
            }
        cur = conn.execute(
            "INSERT INTO rag_blacklist (pattern, kind, note, added_at) VALUES (?, ?, ?, ?)",
            (pattern, kind, note.strip(), now),
        )
        rid = int(cur.lastrowid)
        rule_row = conn.execute(
            "SELECT id, pattern, kind, note, added_at FROM rag_blacklist WHERE id = ?",
            (rid,),
        ).fetchone()
        rule_dict = dict(rule_row)

        # Сразу вычищаем из текущего индекса все файлы, попавшие под новое исключение
        file_rows = conn.execute("SELECT id, path FROM rag_files").fetchall()
        for fr in file_rows:
            if _path_matches_user_rules(Path(str(fr["path"])), [rule_dict]):
                fid = int(fr["id"])
                conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (fid,))
                conn.execute("DELETE FROM rag_files WHERE id = ?", (fid,))
                purged_files += 1

    extra = f" (убрано из индекса файлов: {purged_files})" if purged_files else ""
    return {
        "ok": True,
        "created": True,
        "message": f"Добавлено в чёрный список: {pattern}{extra}",
        "rule": rule_dict,
        "purged_files": purged_files,
    }


def delete_blacklist_rule(
    rule_id: int,
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        row = conn.execute("SELECT id, pattern FROM rag_blacklist WHERE id = ?", (rule_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "Правило исключения не найдено."}
        conn.execute("DELETE FROM rag_blacklist WHERE id = ?", (rule_id,))
    return {"ok": True, "message": f"Убрано из чёрного списка: {row['pattern']}"}


def get_system_blacklist_summary() -> list[str]:
    return [
        "Windows / Program Files / ProgramData / AppData",
        "Игры (Games, My Games, Saved Games, Steam, Epic Games)",
        "Системные и кэши (.git, .venv, __pycache__, node_modules, точечные папки .ollama/.gemini/.ssh)",
        "Секреты и личные базы (.env*, id_rsa*, *.pem, *.key, *.db, *.xlsx, *.csv, project_clients, reg_backups)",
    ]


# ---------------------------------------------------------------------------
# Фильтрация файлов, извлечение текста и умный чанкинг
# ---------------------------------------------------------------------------


def classify_file_for_rag(file_path: Path) -> tuple[bool, str]:
    name_low = file_path.name.lower()
    ext = file_path.suffix.lower()

    if (
        name_low in BLOCKED_FILE_NAMES
        or name_low.startswith(".env")
        or name_low.startswith("id_rsa")
        or name_low.startswith("id_ed25519")
    ):
        return False, "secret"
    if ext in SECRET_OR_DATA_EXTS:
        return False, "secret"
    if ext in ALLOWED_TEXT_EXTS or ext == DOCX_EXT:
        return True, "ok"
    if ext == PDF_EXT:
        if is_pdf_available():
            return True, "ok"
        return False, "pdf_unavailable"
    return False, "unsupported"


def _is_cloud_placeholder(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _WIN_CLOUD_MASK)


def _read_text_with_encodings(file_path: Path) -> str:
    try:
        raw = file_path.read_bytes()
    except OSError:
        return ""
    if b"\x00" in raw[:4096]:
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_docx_text(file_path: Path) -> str:
    paragraphs: list[str] = []
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = zf.read("word/document.xml")
    except (OSError, zipfile.BadZipFile):
        return ""

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""

    ns_w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for p_el in root.iter(f"{ns_w}p"):
        parts: list[str] = []
        for elem in p_el.iter():
            if elem.tag == f"{ns_w}t" and elem.text:
                parts.append(elem.text)
            elif elem.tag == f"{ns_w}tab":
                parts.append("\t")
            elif elem.tag == f"{ns_w}br":
                parts.append("\n")
        line = "".join(parts).strip()
        if line:
            paragraphs.append(line)
    return "\n".join(paragraphs)


def _extract_pdf_text(file_path: Path) -> str:
    if not is_pdf_available():
        return ""
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(str(file_path))
        pages = []
        for page in reader.pages:
            txt = page.extract_text() or ""
            if txt.strip():
                pages.append(txt.strip())
        return "\n\n".join(pages)
    except Exception:
        return ""


def extract_file_text(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext == DOCX_EXT:
        return _extract_docx_text(file_path)
    if ext == PDF_EXT:
        return _extract_pdf_text(file_path)
    return _read_text_with_encodings(file_path)


def chunk_text(
    text: str,
    *,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap_lines: int = OVERLAP_LINES,
) -> list[dict[str, object]]:
    lines = text.splitlines()
    if not lines:
        return []

    chunks: list[dict[str, object]] = []
    buf: list[tuple[int, str]] = []
    buf_chars = 0
    current_heading = ""
    chunk_heading = ""
    heading_re = re.compile(r"^(#{1,6})\s+(.+)$")

    def flush_chunk(keep_overlap: bool) -> None:
        nonlocal buf, buf_chars, chunk_heading
        if not buf:
            return
        content = "\n".join(line for _, line in buf).strip()
        if content:
            chunks.append(
                {
                    "chunk_index": len(chunks),
                    "start_line": buf[0][0],
                    "end_line": buf[-1][0],
                    "heading": chunk_heading,
                    "content": content,
                }
            )
        if keep_overlap and overlap_lines > 0:
            non_empty = [pair for pair in buf if pair[1].strip()]
            tail = non_empty[-overlap_lines:]
            buf = list(tail)
            buf_chars = sum(len(s) + 1 for _, s in buf)
        else:
            buf = []
            buf_chars = 0
        chunk_heading = current_heading

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip()
        h_match = heading_re.match(line.strip())
        if h_match and re.search(r"[A-Za-zА-Яа-яЁё0-9]", h_match.group(2)):
            new_heading = h_match.group(2).strip()[:120]
            if buf_chars >= 250 and len(h_match.group(1)) <= 3:
                flush_chunk(keep_overlap=False)
            current_heading = new_heading
            if not buf or all(
                (not ln.strip()) or bool(heading_re.match(ln.strip()))
                for _, ln in buf
            ):
                chunk_heading = current_heading

        if len(line) > max_chars:
            if buf:
                flush_chunk(keep_overlap=False)
            start = 0
            while start < len(line):
                piece = line[start : start + max_chars].strip()
                if piece:
                    chunks.append(
                        {
                            "chunk_index": len(chunks),
                            "start_line": line_no,
                            "end_line": line_no,
                            "heading": current_heading,
                            "content": piece,
                        }
                    )
                start += max(max_chars - 120, 200)
            continue

        if buf and buf_chars + len(line) + 1 > max_chars:
            flush_chunk(keep_overlap=True)

        if not buf:
            chunk_heading = current_heading
        buf.append((line_no, line))
        buf_chars += len(line) + 1

    flush_chunk(keep_overlap=False)
    return chunks


# ---------------------------------------------------------------------------
# Опциональные локальные эмбеддинги Ollama (/api/tags + /api/embed)
# ---------------------------------------------------------------------------


def detect_ollama_embed_model(*, timeout: float = 1.5) -> str | None:
    base = _get_ollama_base_url()
    try:
        req = urllib.request.Request(f"{base}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
        return None

    models_raw = data.get("models") if isinstance(data, dict) else []
    if not isinstance(models_raw, list):
        return None
    installed = [str(m.get("name", "")).strip() for m in models_raw if isinstance(m, dict) and m.get("name")]

    if OLLAMA_EMBED_MODEL_ENV:
        for name in installed:
            if name == OLLAMA_EMBED_MODEL_ENV or name.split(":")[0] == OLLAMA_EMBED_MODEL_ENV.split(":")[0]:
                return name

    for cand in EMBED_MODEL_CANDIDATES:
        for name in installed:
            base_name = name.split(":")[0].lower()
            if base_name == cand or base_name.startswith(cand):
                return name
    return None


def fetch_embeddings(
    texts: list[str],
    model: str,
    *,
    timeout: float = 20.0,
) -> list[list[float]] | None:
    if not texts or not model:
        return None
    base = _get_ollama_base_url()
    all_vecs: list[list[float]] = []

    for idx in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[idx : idx + EMBED_BATCH_SIZE]
        payload = json.dumps({"model": model, "input": batch}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
            return None

        vecs = raw.get("embeddings") if isinstance(raw, dict) else None
        if not isinstance(vecs, list) or len(vecs) != len(batch):
            return None
        for v in vecs:
            if not isinstance(v, list) or not v:
                return None
            all_vecs.append([float(x) for x in v])
    return all_vecs


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom > 0.0 else 0.0


# ---------------------------------------------------------------------------
# Инкрементальная индексация (Профиль + C:\dev минус Чёрный список)
# ---------------------------------------------------------------------------


def _dir_is_blocked(dir_path: Path, dir_name: str, user_rules: list[dict[str, object]]) -> bool:
    name_low = dir_name.lower()
    if name_low.startswith(".") or name_low in SYSTEM_BLACKLIST_DIRS:
        return True
    try:
        if dir_path.is_symlink() or dir_path.is_junction():
            return True
    except OSError:
        return True

    full_low = str(dir_path).lower()
    for rule in user_rules:
        pat = str(rule["pattern"]).lower().rstrip("\\/")
        kind = str(rule["kind"])
        if not pat:
            continue
        if kind == "path":
            if full_low == pat or full_low.startswith(pat + "\\") or full_low.startswith(pat + "/"):
                return True
        else:
            if name_low == pat:
                return True
    return False


def reindex_all(
    *,
    with_embeddings: bool = True,
    scan_roots: list[Path] | None = None,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    started = time.perf_counter()
    init_rag_db(db_path=db_path, legacy_json=legacy_json)

    roots = _dedupe_nested_roots(get_scan_roots(scan_roots=scan_roots, db_path=db_path, legacy_json=legacy_json))
    user_rules = list_blacklist(db_path=db_path, legacy_json=legacy_json)
    embed_model = detect_ollama_embed_model() if with_embeddings else None

    indexed = 0
    unchanged = 0
    removed = 0
    skipped_secret = 0
    skipped_pdf = 0
    skipped_large = 0
    skipped_cloud = 0
    skipped_unsupported = 0
    errors: list[str] = []
    now = _now_str()

    with memory_store._connect(db_path) as conn:
        existing_rows = conn.execute(
            "SELECT id, root_path, path, size_bytes, mtime_ns FROM rag_files"
        ).fetchall()
        existing_by_path: dict[str, sqlite3.Row] = {str(r["path"]): r for r in existing_rows}
        seen_paths: set[str] = set()
        total_scanned = 0

        for root_info in roots:
            root = Path(root_info["path"])
            root_str = str(root)
            if not root.exists() or not root.is_dir():
                errors.append(f"Папка недоступна: {root}")
                continue

            for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=lambda _e: None):
                cur_dir = Path(dirpath)
                kept_dirs: list[str] = []
                for dname in dirnames:
                    sub = cur_dir / dname
                    if not _dir_is_blocked(sub, dname, user_rules):
                        kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in filenames:
                    if total_scanned >= MAX_FILES_PER_INDEX:
                        break
                    fpath = cur_dir / fname
                    ok_file, reason = classify_file_for_rag(fpath)
                    if not ok_file:
                        if reason == "secret":
                            skipped_secret += 1
                        elif reason == "pdf_unavailable":
                            skipped_pdf += 1
                        else:
                            skipped_unsupported += 1
                        continue

                    try:
                        st = fpath.stat()
                    except OSError:
                        continue

                    if _is_cloud_placeholder(st):
                        skipped_cloud += 1
                        continue

                    if st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                        if st.st_size > MAX_FILE_BYTES:
                            skipped_large += 1
                        continue

                    total_scanned += 1
                    try:
                        resolved_f = fpath.resolve()
                    except OSError:
                        continue
                    path_str = str(resolved_f)
                    seen_paths.add(path_str)
                    ext = fpath.suffix.lower()

                    prev = existing_by_path.get(path_str)
                    if (
                        prev is not None
                        and int(prev["size_bytes"]) == st.st_size
                        and int(prev["mtime_ns"]) == st.st_mtime_ns
                    ):
                        unchanged += 1
                        continue

                    text = extract_file_text(resolved_f)
                    chunks = chunk_text(text) if text.strip() else []
                    try:
                        rel_path = str(resolved_f.relative_to(root))
                    except ValueError:
                        rel_path = fpath.name

                    if prev is not None:
                        old_fid = int(prev["id"])
                        conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (old_fid,))
                        conn.execute("DELETE FROM rag_chunks WHERE file_id = ?", (old_fid,))
                        conn.execute(
                            """
                            UPDATE rag_files
                            SET root_path = ?, rel_path = ?, ext = ?, size_bytes = ?, mtime_ns = ?,
                                chunk_count = ?, indexed_at = ?
                            WHERE id = ?
                            """,
                            (root_str, rel_path, ext, st.st_size, st.st_mtime_ns, len(chunks), now, old_fid),
                        )
                        file_id = old_fid
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO rag_files (root_path, path, rel_path, ext, size_bytes, mtime_ns, chunk_count, indexed_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (root_str, path_str, rel_path, ext, st.st_size, st.st_mtime_ns, len(chunks), now),
                        )
                        file_id = int(cur.lastrowid)

                    vecs: list[list[float]] | None = None
                    if embed_model and chunks:
                        vecs = fetch_embeddings([str(c["content"]) for c in chunks], embed_model)
                        if vecs is None:
                            embed_model = None

                    for i, ch in enumerate(chunks):
                        emb_json = json.dumps(vecs[i]) if (vecs is not None and i < len(vecs)) else ""
                        emb_mod = embed_model if emb_json else ""
                        c_cur = conn.execute(
                            """
                            INSERT INTO rag_chunks (file_id, chunk_index, start_line, end_line, heading, content, embedding_json, embedding_model)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                file_id,
                                int(ch["chunk_index"]),
                                int(ch["start_line"]),
                                int(ch["end_line"]),
                                str(ch["heading"]),
                                str(ch["content"]),
                                emb_json,
                                emb_mod,
                            ),
                        )
                        chunk_id = int(c_cur.lastrowid)
                        conn.execute(
                            """
                            INSERT INTO rag_chunks_fts (chunk_id, file_id, file_path, heading, content)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (chunk_id, file_id, rel_path, str(ch["heading"]), str(ch["content"])),
                        )

                    indexed += 1

        # Удаляем пропавшие или попавшие в чёрный список файлы
        for path_str, prev in existing_by_path.items():
            if path_str not in seen_paths:
                old_fid = int(prev["id"])
                conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (old_fid,))
                conn.execute("DELETE FROM rag_files WHERE id = ?", (old_fid,))
                removed += 1

        files_total = int(conn.execute("SELECT COUNT(*) FROM rag_files").fetchone()[0])
        chunks_total = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
        emb_chunks = int(
            conn.execute("SELECT COUNT(*) FROM rag_chunks WHERE embedding_json != ''").fetchone()[0]
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('rag_last_indexed_at', ?)",
            (now,),
        )

    duration = round(time.perf_counter() - started, 2)
    search_mode = f"Гибрид (FTS5 + {embed_model})" if (embed_model and emb_chunks > 0) else "FTS5 + русский"
    return {
        "ok": True,
        "indexed": indexed,
        "unchanged": unchanged,
        "removed": removed,
        "skipped_secret": skipped_secret,
        "skipped_pdf": skipped_pdf,
        "skipped_large": skipped_large,
        "skipped_cloud": skipped_cloud,
        "skipped_unsupported": skipped_unsupported,
        "files_total": files_total,
        "chunks_total": chunks_total,
        "embedded_chunks": emb_chunks,
        "embed_model": embed_model or "",
        "search_mode": search_mode,
        "duration_sec": duration,
        "errors": errors,
        "indexed_at": now,
    }


def get_status(
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
    probe_ollama: bool = False,
) -> dict[str, object]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    roots = get_scan_roots(db_path=db_path, legacy_json=legacy_json)
    user_blacklist = list_blacklist(db_path=db_path, legacy_json=legacy_json)

    with memory_store._connect(db_path) as conn:
        files_count = int(conn.execute("SELECT COUNT(*) FROM rag_files").fetchone()[0])
        chunks_count = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
        emb_row = conn.execute(
            "SELECT embedding_model, COUNT(*) AS cnt FROM rag_chunks WHERE embedding_json != '' GROUP BY embedding_model ORDER BY cnt DESC LIMIT 1"
        ).fetchone()
        last_meta = conn.execute("SELECT value FROM meta WHERE key = 'rag_last_indexed_at'").fetchone()
        recent_rows = conn.execute(
            """
            SELECT rel_path, path, root_path, ext, chunk_count, indexed_at
            FROM rag_files
            ORDER BY indexed_at DESC, id DESC
            LIMIT 15
            """
        ).fetchall()

    active_embed_model = str(emb_row["embedding_model"]) if emb_row is not None else ""
    embedded_chunks = int(emb_row["cnt"]) if emb_row is not None else 0
    detected_embed = detect_ollama_embed_model() if probe_ollama else (active_embed_model or None)

    if active_embed_model and embedded_chunks > 0:
        search_mode = f"Гибрид (FTS5 + {active_embed_model})"
    elif detected_embed:
        search_mode = f"FTS5 (доступна модель {detected_embed} — обновите индекс)"
    else:
        search_mode = "FTS5 + русский"

    return {
        "mode_label": "Выбранные зоны / диски минус чёрный список",
        "scan_roots": roots,
        "mounted_drives": get_mounted_drives(),
        "system_blacklist": get_system_blacklist_summary(),
        "user_blacklist": user_blacklist,
        "files_count": files_count,
        "chunks_count": chunks_count,
        "embedded_chunks": embedded_chunks,
        "embed_model": active_embed_model or (detected_embed or ""),
        "search_mode": search_mode,
        "pdf_available": is_pdf_available(),
        "last_indexed_at": str(last_meta["value"]) if last_meta is not None else "",
        "recent_files": [dict(r) for r in recent_rows],
    }


# ---------------------------------------------------------------------------
# Строгий гибридный поиск (без ложных срабатываний на абракадабру и коды)
# ---------------------------------------------------------------------------


def _russian_stem(token: str) -> str:
    if len(token) >= 7 and re.fullmatch(r"[а-яё]+", token):
        return token[:-2]
    if len(token) >= 5 and re.fullmatch(r"[а-яё]+", token):
        return token[:-1]
    return token


def _parse_query(query: str) -> tuple[list[str], list[str]]:
    """
    Возвращает (exact_identifiers, word_terms).
    - exact_identifiers: цельные коды/токены с дефисом или смешанным буквенно-цифровым составом
      длиной >= 6 (например API-ключ или имя репозитория), которые НЕЛЬЗЯ дробить на случайные OR-куски.
    - word_terms: обычные поисковые слова без стоп-слов.
    """
    exact_ids: list[str] = []
    remaining_parts: list[str] = []

    for raw_piece in re.findall(r"\S+", query):
        piece = raw_piece.strip(".,:;!?()[]{}\"'«»")
        if not piece:
            continue
        low = piece.casefold()
        has_dash = "-" in piece and len(piece) >= 6
        has_mix = bool(re.search(r"[a-zа-яё]", low) and re.search(r"\d", low)) and len(low) >= 6
        if has_dash or has_mix:
            exact_ids.append(low)
        else:
            remaining_parts.append(piece)

    word_source = " ".join(remaining_parts)
    raw_tokens = [t.casefold() for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]+", word_source) if len(t) >= 2]
    filtered = [t for t in raw_tokens if t not in QUERY_STOP_WORDS]
    tokens = filtered if filtered else raw_tokens

    seen: set[str] = set()
    uniq_words: list[str] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq_words.append(t)

    return exact_ids[:4], uniq_words[:8]


def _term_matches_text(term: str, text_low: str) -> bool:
    # Короткие термины (2–3 символа вроде 'ant', 'sk', 'git', 'rag') ищем только как целое слово!
    if len(term) <= 3:
        return bool(re.search(rf"(?<![a-zа-яё0-9_]){re.escape(term)}(?![a-zа-яё0-9_])", text_low))
    if re.fullmatch(r"[а-яё]+", term):
        stem = _russian_stem(term)
        return bool(re.search(rf"(?<![а-яё]){re.escape(stem)}", text_low))
    return bool(re.search(rf"(?<![a-z0-9_]){re.escape(term)}", text_low))


def _build_fts_expr(exact_ids: list[str], word_terms: list[str]) -> str:
    clauses: list[str] = []
    # Для цельных кодов с дефисами требуем наличие ВСЕХ их сегментов (AND), а потом перепроверяем точную подстроку
    for eid in exact_ids:
        segs = [s for s in re.findall(r"[a-zа-яё0-9]+", eid) if len(s) >= 2]
        if segs:
            clauses.append("(" + " AND ".join(f'"{s}"' for s in segs) + ")")

    for t in word_terms:
        if len(t) <= 3:
            # Без звёздочки для коротких слов (чтобы 'ant' не находил 'Antigravity')
            clauses.append(f'"{t}"')
        elif re.fullmatch(r"[а-яё]+", t):
            stem = _russian_stem(t)
            if stem != t:
                clauses.append(f'("{t}"* OR "{stem}"*)')
            else:
                clauses.append(f'"{t}"*')
        else:
            clauses.append(f'"{t}"*')

    if not clauses:
        return ""
    if len(clauses) <= 2:
        return " AND ".join(clauses)
    return " OR ".join(clauses)


def _make_snippet(content: str, exact_ids: list[str], terms: list[str], max_len: int = 340) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= max_len:
        return compact
    low = compact.casefold()
    pos = -1
    for target in list(exact_ids) + [_russian_stem(t) for t in terms]:
        idx = low.find(target)
        if idx != -1:
            pos = idx
            break
    if pos <= 40:
        return compact[: max_len - 3].rstrip() + "..."
    start = max(0, pos - 70)
    end = min(len(compact), start + max_len - 6)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    return prefix + compact[start:end].strip() + suffix


def _evaluate_lexical_match(
    hay_low: str,
    q_low: str,
    exact_ids: list[str],
    word_terms: list[str],
) -> float:
    # 1. Все цельные идентификаторы/коды (например sk-ant-api03-...) обязаны присутствовать буквально
    for eid in exact_ids:
        if eid not in hay_low:
            return 0.0

    exact_phrase_hit = len(q_low) >= 4 and (q_low in hay_low)
    matched_words = sum(1 for t in word_terms if _term_matches_text(t, hay_low))

    if word_terms:
        if len(word_terms) <= 2:
            min_required = len(word_terms)
        else:
            min_required = math.ceil(len(word_terms) * 0.6)
        if not exact_phrase_hit and matched_words < min_required:
            return 0.0

    if not exact_ids and not word_terms and not exact_phrase_hit:
        return 0.0

    score = len(exact_ids) * 2.5 + matched_words * 0.8 + (2.0 if exact_phrase_hit else 0.0)
    return score


def search_docs(
    query: str,
    *,
    limit: int = 6,
    use_embeddings: bool = True,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    clean = (query or "").strip()
    init_rag_db(db_path=db_path, legacy_json=legacy_json)

    with memory_store._connect(db_path) as conn:
        total_chunks = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
        if not clean or total_chunks == 0:
            return {
                "query": clean,
                "mode": "empty" if total_chunks == 0 else "fts5",
                "embed_model": "",
                "total_chunks": total_chunks,
                "results": [],
            }

        exact_ids, word_terms = _parse_query(clean)
        q_low = clean.casefold()

        lex_scores: dict[int, float] = {}
        chunk_meta: dict[int, dict[str, object]] = {}

        # 1. FTS5-кандидаты со строгой перепроверкой порога совпадений
        fts_expr = _build_fts_expr(exact_ids, word_terms)
        if fts_expr:
            try:
                fts_rows = conn.execute(
                    """
                    SELECT c.id, c.file_id, c.start_line, c.end_line, c.heading, c.content,
                           rf.path AS file_path, rf.rel_path,
                           bm25(rag_chunks_fts) AS bm25_rank
                    FROM rag_chunks_fts f
                    JOIN rag_chunks c ON c.id = f.chunk_id
                    JOIN rag_files rf ON rf.id = c.file_id
                    WHERE rag_chunks_fts MATCH ?
                    ORDER BY bm25_rank ASC
                    LIMIT ?
                    """,
                    (fts_expr, max(limit * 10, 60)),
                ).fetchall()
                for rank_i, r in enumerate(fts_rows, start=1):
                    hay = f"{r['rel_path']} {r['heading']} {r['content']}".casefold()
                    eval_score = _evaluate_lexical_match(hay, q_low, exact_ids, word_terms)
                    if eval_score <= 0.0:
                        continue
                    cid = int(r["id"])
                    chunk_meta[cid] = dict(r)
                    lex_scores[cid] = (1.0 / (10.0 + rank_i)) + eval_score
            except sqlite3.OperationalError:
                pass

        # 2. Кириллический / регистронезависимый фолбэк с тем же строгим порогом
        if len(lex_scores) < limit:
            scan_rows = conn.execute(
                """
                SELECT c.id, c.file_id, c.start_line, c.end_line, c.heading, c.content,
                       rf.path AS file_path, rf.rel_path
                FROM rag_chunks c
                JOIN rag_files rf ON rf.id = c.file_id
                LIMIT 4000
                """
            ).fetchall()
            for r in scan_rows:
                cid = int(r["id"])
                if cid in lex_scores:
                    continue
                hay = f"{r['rel_path']} {r['heading']} {r['content']}".casefold()
                eval_score = _evaluate_lexical_match(hay, q_low, exact_ids, word_terms)
                if eval_score > 0.0:
                    chunk_meta[cid] = dict(r)
                    lex_scores[cid] = eval_score

        lex_ordered = [cid for cid, _ in sorted(lex_scores.items(), key=lambda kv: kv[1], reverse=True)]
        lex_rank_map = {cid: idx for idx, cid in enumerate(lex_ordered, start=1)}

        # 3. Опциональный векторный слой (не подтягиваем векторный шум, если искался точный код/токен)
        vec_rank_map: dict[int, int] = {}
        active_embed_model = ""
        mode = "fts5"

        if use_embeddings and not exact_ids:
            emb_model_row = conn.execute(
                "SELECT embedding_model FROM rag_chunks WHERE embedding_json != '' GROUP BY embedding_model ORDER BY COUNT(*) DESC LIMIT 1"
            ).fetchone()
            if emb_model_row is not None and emb_model_row["embedding_model"]:
                cand_model = str(emb_model_row["embedding_model"])
                q_vecs = fetch_embeddings([clean], cand_model, timeout=10.0)
                if q_vecs and q_vecs[0]:
                    q_vec = q_vecs[0]
                    active_embed_model = cand_model
                    mode = "hybrid"
                    vec_rows = conn.execute(
                        """
                        SELECT c.id, c.file_id, c.start_line, c.end_line, c.heading, c.content,
                               c.embedding_json, rf.path AS file_path, rf.rel_path
                        FROM rag_chunks c
                        JOIN rag_files rf ON rf.id = c.file_id
                        WHERE c.embedding_model = ? AND c.embedding_json != ''
                        """,
                        (cand_model,),
                    ).fetchall()
                    sim_pairs: list[tuple[int, float]] = []
                    for r in vec_rows:
                        try:
                            v = json.loads(str(r["embedding_json"]))
                        except json.JSONDecodeError:
                            continue
                        sim = _cosine_similarity(q_vec, v)
                        if sim >= 0.45:
                            cid = int(r["id"])
                            if cid not in chunk_meta:
                                chunk_meta[cid] = dict(r)
                            sim_pairs.append((cid, sim))
                    sim_pairs.sort(key=lambda kv: kv[1], reverse=True)
                    vec_rank_map = {cid: idx for idx, (cid, _) in enumerate(sim_pairs[: max(limit * 5, 25)], start=1)}

    candidate_ids = set(lex_rank_map.keys()) | set(vec_rank_map.keys())
    scored: list[tuple[int, float, str]] = []
    k_rrf = 30.0
    for cid in candidate_ids:
        score = 0.0
        in_lex = cid in lex_rank_map
        in_vec = cid in vec_rank_map
        if in_lex:
            score += 1.0 / (k_rrf + lex_rank_map[cid]) + min(lex_scores.get(cid, 0.0), 4.0) * 0.01
        if in_vec:
            score += 1.2 / (k_rrf + vec_rank_map[cid])
        match_type = "hybrid" if (in_lex and in_vec) else ("vector" if in_vec else "fts5")
        scored.append((cid, score, match_type))

    scored.sort(key=lambda item: item[1], reverse=True)

    results: list[dict[str, object]] = []
    for cid, score, match_type in scored[:limit]:
        meta = chunk_meta[cid]
        content = str(meta["content"])
        results.append(
            {
                "chunk_id": cid,
                "file_path": str(meta["file_path"]),
                "rel_path": str(meta["rel_path"]),
                "start_line": int(meta["start_line"]),
                "end_line": int(meta["end_line"]),
                "heading": str(meta.get("heading", "")),
                "content": content,
                "snippet": _make_snippet(content, exact_ids, word_terms),
                "score": round(score, 4),
                "match_type": match_type,
                "citation": f"{meta['rel_path']}:{meta['start_line']}-{meta['end_line']}",
            }
        )

    return {
        "query": clean,
        "mode": mode,
        "embed_model": active_embed_model,
        "total_chunks": total_chunks,
        "results": results,
    }


def format_search_docs_text(result: dict[str, object]) -> str:
    query = str(result.get("query", ""))
    total_chunks = int(result.get("total_chunks", 0))
    items = result.get("results") if isinstance(result.get("results"), list) else []

    if total_chunks == 0:
        return (
            "База знаний пока пуста (0 проиндексированных фрагментов). "
            "Откройте вкладку «База знаний» и нажмите «Обновить индекс»."
        )
    if not query:
        return f"Укажите поисковый запрос для базы знаний (сейчас в индексе {total_chunks} фрагментов)."
    if not items:
        return f"В проиндексированных документах по запросу '{query}' совпадений не найдено."

    mode = str(result.get("mode", "fts5"))
    mode_ru = f"гибрид + {result.get('embed_model')}" if mode == "hybrid" else "FTS5 + русский"
    lines = [f"Найдено в базе знаний по запросу '{query}' ({len(items)} фрагм., режим: {mode_ru}):"]
    for i, item in enumerate(items, start=1):
        cite = str(item["citation"])
        heading = str(item.get("heading", "")).strip()
        h_part = f" · раздел «{heading}»" if heading else ""
        content = str(item.get("content", "")).strip()
        if len(content) > 650:
            content = content[:647].rstrip() + "..."
        lines.append(f"\n[{i}] Источник: [{cite}]{h_part}\n{content}")
    return "\n".join(lines)
