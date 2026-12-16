import datetime
import importlib.util
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import memory_store
import tools

MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 МБ на один документ
MAX_FILES_PER_INDEX = 2000
MAX_CHUNK_CHARS = 900
OVERLAP_LINES = 2
EMBED_BATCH_SIZE = 16

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "")
OLLAMA_EMBED_MODEL_ENV = os.getenv("OLLAMA_EMBED_MODEL", "").strip()
EMBED_MODEL_CANDIDATES = (
    "bge-m3",
    "nomic-embed-text",
    "mxbai-embed-large",
    "all-minilm",
    "snowflake-arctic-embed",
)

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

SKIP_DIR_NAMES = {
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
    "appdata",
    "programdata",
    "windows",
    "$recycle.bin",
    "system volume information",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".idea",
    ".vscode",
    ".antigravity",
    "winsxs",
    "recovery",
    "perflogs",
    "msocache",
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


def init_rag_db(
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> None:
    memory_store.init_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rag_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                added_at TEXT NOT NULL,
                last_indexed_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS rag_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id INTEGER NOT NULL REFERENCES rag_folders(id) ON DELETE CASCADE,
                path TEXT NOT NULL UNIQUE,
                rel_path TEXT NOT NULL,
                ext TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                indexed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rag_files_folder ON rag_files(folder_id);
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

        # Один раз предлагаем рабочую папку C:\dev\Antigravity для основной БД
        try:
            is_prod_db = db_path.resolve() == memory_store.DEFAULT_DB_FILE.resolve()
        except OSError:
            is_prod_db = str(db_path) == str(memory_store.DEFAULT_DB_FILE)

        seeded = conn.execute("SELECT value FROM meta WHERE key = 'rag_defaults_seeded'").fetchone()
        if is_prod_db and seeded is None:
            if tools.WORKSPACE_DIR.exists() and tools.WORKSPACE_DIR.is_dir():
                ws = str(tools.WORKSPACE_DIR.resolve())
                now = _now_str()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO rag_folders (path, label, enabled, added_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    (ws, "Antigravity (рабочая папка)", now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('rag_defaults_seeded', '1')"
            )


# ---------------------------------------------------------------------------
# Безопасность путей и управление белым списком папок
# ---------------------------------------------------------------------------


def _resolve_folder_alias(raw_path: str) -> Path:
    cleaned = raw_path.strip().strip('"\' ')
    low = cleaned.lower()
    home = Path.home()
    aliases = {
        "documents": home / "Documents",
        "документы": home / "Documents",
        "desktop": home / "Desktop",
        "рабочий стол": home / "Desktop",
        "downloads": home / "Downloads",
        "загрузки": home / "Downloads",
        "workspace": tools.WORKSPACE_DIR,
        "antigravity": tools.WORKSPACE_DIR,
    }
    if low in aliases:
        return aliases[low]
    return Path(cleaned).expanduser()


def _is_inside_temp(path: Path) -> bool:
    try:
        temp_root = Path(tempfile.gettempdir()).resolve()
        path.resolve().relative_to(temp_root)
        return True
    except (OSError, ValueError):
        return False


def validate_folder_path(raw_path: str) -> tuple[Path | None, str]:
    if not raw_path or not raw_path.strip():
        return None, "Укажите путь к папке для добавления в базу знаний."
    candidate = _resolve_folder_alias(raw_path)
    try:
        resolved = candidate.resolve()
    except OSError as err:
        return None, f"Некорректный путь: {err}"

    if not resolved.exists():
        return None, f"Папка не найдена: {resolved}"
    if not resolved.is_dir():
        return None, f"Указанный путь — это файл, а нужна папка: {resolved}"

    if resolved == resolved.parent:
        return None, f"Нельзя индексировать корень диска ({resolved}) целиком — выберите конкретную папку."

    parts_low = [p.lower() for p in resolved.parts]
    forbidden_roots = {"windows", "program files", "program files (x86)", "programdata"}
    if len(parts_low) >= 2 and parts_low[1] in forbidden_roots:
        return None, f"Системная папка Windows ({resolved}) запрещена для индексации."

    always_blocked = {
        ".ssh",
        ".gnupg",
        ".aws",
        ".git",
        "reg_backups",
        "project_clients",
        "$recycle.bin",
        "system volume information",
    }
    for part in parts_low:
        if part in always_blocked:
            return None, f"Папка '{part}' защищена правилами приватности и не может быть добавлена."

    if "appdata" in parts_low and not _is_inside_temp(resolved):
        return None, f"Системная папка AppData ({resolved}) запрещена для индексации."

    return resolved, ""


def list_folders(
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT f.id, f.path, f.label, f.enabled, f.added_at, f.last_indexed_at,
                   COUNT(rf.id) AS file_count,
                   COALESCE(SUM(rf.chunk_count), 0) AS chunk_count
            FROM rag_folders f
            LEFT JOIN rag_files rf ON rf.folder_id = f.id
            GROUP BY f.id
            ORDER BY f.id ASC
            """
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        item["exists"] = Path(str(item["path"])).is_dir()
        result.append(item)
    return result


def add_folder(
    raw_path: str,
    *,
    label: str = "",
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    resolved, err = validate_folder_path(raw_path)
    if resolved is None:
        return {"ok": False, "error": err}

    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    path_str = str(resolved)
    clean_label = label.strip() or resolved.name or path_str
    now = _now_str()

    with memory_store._connect(db_path) as conn:
        existing = conn.execute(
            "SELECT id, path, label FROM rag_folders WHERE lower(path) = lower(?)",
            (path_str,),
        ).fetchone()
        if existing is not None:
            return {
                "ok": True,
                "created": False,
                "message": f"Папка уже есть в базе знаний: {existing['path']}",
                "folder": dict(existing),
            }
        cur = conn.execute(
            "INSERT INTO rag_folders (path, label, enabled, added_at) VALUES (?, ?, 1, ?)",
            (path_str, clean_label, now),
        )
        fid = int(cur.lastrowid)
        row = conn.execute(
            "SELECT id, path, label, enabled, added_at, last_indexed_at FROM rag_folders WHERE id = ?",
            (fid,),
        ).fetchone()

    return {
        "ok": True,
        "created": True,
        "message": f"Папка добавлена в белый список: {path_str}",
        "folder": dict(row),
    }


def delete_folder(
    folder_id: int,
    *,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_rag_db(db_path=db_path, legacy_json=legacy_json)
    with memory_store._connect(db_path) as conn:
        row = conn.execute("SELECT id, path FROM rag_folders WHERE id = ?", (folder_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "Папка не найдена в базе знаний."}
        file_ids = [
            int(r["id"])
            for r in conn.execute("SELECT id FROM rag_files WHERE folder_id = ?", (folder_id,)).fetchall()
        ]
        for fid in file_ids:
            conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (fid,))
        conn.execute("DELETE FROM rag_folders WHERE id = ?", (folder_id,))
    return {"ok": True, "message": f"Папка удалена из базы знаний: {row['path']}", "removed_files": len(file_ids)}


def get_suggested_folders() -> list[dict[str, str]]:
    home = Path.home()
    candidates = [
        ("Antigravity", tools.WORKSPACE_DIR),
        ("Документы", home / "Documents"),
        ("Рабочий стол", home / "Desktop"),
    ]
    out = []
    for name, p in candidates:
        if p.exists() and p.is_dir():
            out.append({"label": name, "path": str(p.resolve())})
    return out


# ---------------------------------------------------------------------------
# Фильтрация файлов, извлечение текста и умный чанкинг
# ---------------------------------------------------------------------------


def classify_file_for_rag(file_path: Path) -> tuple[bool, str]:
    name_low = file_path.name.lower()
    ext = file_path.suffix.lower()

    if name_low in BLOCKED_FILE_NAMES or name_low.startswith(".env") or name_low.startswith("id_rsa") or name_low.startswith("id_ed25519"):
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


def _read_text_with_encodings(file_path: Path) -> str:
    raw = file_path.read_bytes()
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

    heading_re = re.compile(r"^(#{1,6})\s+(.+)$")

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip()
        h_match = heading_re.match(line.strip())
        if h_match:
            new_heading = h_match.group(2).strip()[:120]
            if buf_chars >= 250 and len(h_match.group(1)) <= 3:
                flush_chunk(keep_overlap=False)
            current_heading = new_heading
            if not buf or all(
                (not ln.strip()) or bool(heading_re.match(ln.strip()))
                for _, ln in buf
            ):
                chunk_heading = current_heading

        # Очень длинную одиночную строку режем безопасно по кускам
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
# Инкрементальная индексация
# ---------------------------------------------------------------------------


def reindex_all(
    *,
    with_embeddings: bool = True,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, object]:
    started = time.perf_counter()
    init_rag_db(db_path=db_path, legacy_json=legacy_json)

    embed_model = detect_ollama_embed_model() if with_embeddings else None
    indexed = 0
    unchanged = 0
    removed = 0
    skipped_secret = 0
    skipped_pdf = 0
    skipped_large = 0
    skipped_unsupported = 0
    errors: list[str] = []

    now = _now_str()

    with memory_store._connect(db_path) as conn:
        folders = conn.execute(
            "SELECT id, path, label FROM rag_folders WHERE enabled = 1 ORDER BY id ASC"
        ).fetchall()

        existing_rows = conn.execute(
            "SELECT id, folder_id, path, size_bytes, mtime_ns FROM rag_files"
        ).fetchall()
        existing_by_path: dict[str, sqlite3.Row] = {str(r["path"]): r for r in existing_rows}
        seen_paths: set[str] = set()
        total_scanned = 0

        for folder in folders:
            folder_id = int(folder["id"])
            root = Path(str(folder["path"]))
            if not root.exists() or not root.is_dir():
                errors.append(f"Папка недоступна: {root}")
                continue

            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d.lower() not in SKIP_DIR_NAMES and not d.startswith(".")
                ]

                for fname in filenames:
                    if total_scanned >= MAX_FILES_PER_INDEX:
                        break
                    fpath = Path(dirpath) / fname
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

                    if st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                        if st.st_size > MAX_FILE_BYTES:
                            skipped_large += 1
                        continue

                    total_scanned += 1
                    path_str = str(fpath.resolve())
                    seen_paths.add(path_str)
                    ext = fpath.suffix.lower()

                    prev = existing_by_path.get(path_str)
                    if (
                        prev is not None
                        and int(prev["folder_id"]) == folder_id
                        and int(prev["size_bytes"]) == st.st_size
                        and int(prev["mtime_ns"]) == st.st_mtime_ns
                    ):
                        unchanged += 1
                        continue

                    text = extract_file_text(fpath)
                    chunks = chunk_text(text) if text.strip() else []
                    try:
                        rel_path = str(fpath.resolve().relative_to(root.resolve()))
                    except ValueError:
                        rel_path = fpath.name

                    # Если файл уже был в БД — очищаем старые чанки и FTS
                    if prev is not None:
                        old_fid = int(prev["id"])
                        conn.execute("DELETE FROM rag_chunks_fts WHERE file_id = ?", (old_fid,))
                        conn.execute("DELETE FROM rag_chunks WHERE file_id = ?", (old_fid,))
                        conn.execute(
                            """
                            UPDATE rag_files
                            SET folder_id = ?, rel_path = ?, ext = ?, size_bytes = ?, mtime_ns = ?,
                                chunk_count = ?, indexed_at = ?
                            WHERE id = ?
                            """,
                            (folder_id, rel_path, ext, st.st_size, st.st_mtime_ns, len(chunks), now, old_fid),
                        )
                        file_id = old_fid
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO rag_files (folder_id, path, rel_path, ext, size_bytes, mtime_ns, chunk_count, indexed_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (folder_id, path_str, rel_path, ext, st.st_size, st.st_mtime_ns, len(chunks), now),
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

            conn.execute(
                "UPDATE rag_folders SET last_indexed_at = ? WHERE id = ?",
                (now, folder_id),
            )

        # Удаляем из индекса пропавшие файлы (или файлы отключённых папок)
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
    folders = list_folders(db_path=db_path, legacy_json=legacy_json)

    with memory_store._connect(db_path) as conn:
        files_count = int(conn.execute("SELECT COUNT(*) FROM rag_files").fetchone()[0])
        chunks_count = int(conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0])
        emb_row = conn.execute(
            "SELECT embedding_model, COUNT(*) AS cnt FROM rag_chunks WHERE embedding_json != '' GROUP BY embedding_model ORDER BY cnt DESC LIMIT 1"
        ).fetchone()
        last_row = conn.execute("SELECT MAX(indexed_at) AS last_at FROM rag_files").fetchone()
        recent_rows = conn.execute(
            """
            SELECT rf.rel_path, rf.path, rf.ext, rf.chunk_count, rf.indexed_at, f.label AS folder_label
            FROM rag_files rf
            JOIN rag_folders f ON f.id = rf.folder_id
            ORDER BY rf.indexed_at DESC, rf.id DESC
            LIMIT 12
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
        "folders": folders,
        "folders_count": len(folders),
        "files_count": files_count,
        "chunks_count": chunks_count,
        "embedded_chunks": embedded_chunks,
        "embed_model": active_embed_model or (detected_embed or ""),
        "search_mode": search_mode,
        "pdf_available": is_pdf_available(),
        "last_indexed_at": str(last_row["last_at"] or "") if last_row else "",
        "recent_files": [dict(r) for r in recent_rows],
        "suggested_folders": get_suggested_folders(),
    }


# ---------------------------------------------------------------------------
# Гибридный поиск (FTS5 BM25 + кириллический фолбэк + опциональный RRF)
# ---------------------------------------------------------------------------


def _extract_query_terms(query: str) -> list[str]:
    raw_tokens = [t.casefold() for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9_]+", query) if len(t) >= 2]
    filtered = [t for t in raw_tokens if t not in QUERY_STOP_WORDS]
    tokens = filtered if filtered else raw_tokens
    # Убираем дубли с сохранением порядка
    seen: set[str] = set()
    uniq: list[str] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq[:8]


def _russian_stem(token: str) -> str:
    if len(token) >= 7 and re.fullmatch(r"[а-яё]+", token):
        return token[:-2]
    if len(token) >= 5 and re.fullmatch(r"[а-яё]+", token):
        return token[:-1]
    return token


def _build_fts_expr(terms: list[str]) -> str:
    if not terms:
        return ""
    clauses: list[str] = []
    for t in terms:
        stem = _russian_stem(t)
        if stem != t:
            clauses.append(f'("{t}"* OR "{stem}"*)')
        else:
            clauses.append(f'"{t}"*')
    return " OR ".join(clauses)


def _make_snippet(content: str, terms: list[str], max_len: int = 340) -> str:
    compact = re.sub(r"\s+", " ", content).strip()
    if len(compact) <= max_len:
        return compact
    low = compact.casefold()
    pos = -1
    for t in terms:
        stem = _russian_stem(t)
        idx = low.find(stem)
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

        terms = _extract_query_terms(clean)
        stems = [_russian_stem(t) for t in terms]
        q_low = clean.casefold()

        # 1. FTS5 BM25 + оценка покрытия ключевых слов
        lex_scores: dict[int, float] = {}
        chunk_meta: dict[int, dict[str, object]] = {}

        fts_expr = _build_fts_expr(terms)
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
                    (fts_expr, max(limit * 6, 30)),
                ).fetchall()
                for rank_i, r in enumerate(fts_rows, start=1):
                    cid = int(r["id"])
                    chunk_meta[cid] = dict(r)
                    hay = f"{r['rel_path']} {r['heading']} {r['content']}".casefold()
                    matched_stems = sum(1 for st in stems if st in hay)
                    exact_bonus = 2.0 if q_low in hay else 0.0
                    lex_scores[cid] = (1.0 / (10.0 + rank_i)) + matched_stems * 0.6 + exact_bonus
            except sqlite3.OperationalError:
                pass

        # 2. Кириллический / регистронезависимый фолбэк (если FTS5 нашёл мало или пропустил падежи/подстроки)
        if len(lex_scores) < limit * 2 and stems:
            scan_rows = conn.execute(
                """
                SELECT c.id, c.file_id, c.start_line, c.end_line, c.heading, c.content,
                       rf.path AS file_path, rf.rel_path
                FROM rag_chunks c
                JOIN rag_files rf ON rf.id = c.file_id
                LIMIT 3000
                """
            ).fetchall()
            for r in scan_rows:
                cid = int(r["id"])
                if cid in lex_scores:
                    continue
                hay = f"{r['rel_path']} {r['heading']} {r['content']}".casefold()
                hits = sum(1 for st in stems if st in hay)
                if hits > 0 or q_low in hay:
                    chunk_meta[cid] = dict(r)
                    exact_bonus = 2.0 if q_low in hay else 0.0
                    lex_scores[cid] = hits * 0.55 + exact_bonus

        lex_ordered = [cid for cid, _ in sorted(lex_scores.items(), key=lambda kv: kv[1], reverse=True)]
        lex_rank_map = {cid: idx for idx, cid in enumerate(lex_ordered, start=1)}

        # 3. Опциональный векторный слой (Ollama embeddings + RRF)
        vec_rank_map: dict[int, int] = {}
        active_embed_model = ""
        mode = "fts5"

        if use_embeddings:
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
                        if sim > 0.25:
                            cid = int(r["id"])
                            if cid not in chunk_meta:
                                chunk_meta[cid] = dict(r)
                            sim_pairs.append((cid, sim))
                    sim_pairs.sort(key=lambda kv: kv[1], reverse=True)
                    vec_rank_map = {cid: idx for idx, (cid, _) in enumerate(sim_pairs[: max(limit * 5, 25)], start=1)}

    # Объединение через Reciprocal Rank Fusion (RRF)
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
                "snippet": _make_snippet(content, terms),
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
