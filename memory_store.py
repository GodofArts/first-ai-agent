import datetime
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pc_diag
import tools

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_FILE = BASE_DIR / "agent_memory.db"
LEGACY_JSON_FILE = BASE_DIR / "memory.json"

CATEGORIES = ("Профиль", "Ноутбук", "Проекты", "Уроки", "Заметки")
DEFAULT_CATEGORY = "Заметки"
DEFAULT_SESSION_TITLE = "Новый чат"

LAYERS = ("core", "lesson", "note")
LAYER_LABELS = {"core": "Ядро", "lesson": "Урок", "note": "Заметка"}
SCOPES = ("all", "pc", "knowledge", "memory", "general", "analytics")
NOTE_DECAY_DAYS = 30

_PROFILE_HINTS = ("зовут", "имя", "живу", "город", "люблю", "учусь", "сава", "godofarts", "череповец")
_LAPTOP_HINTS = ("ноутбук", "rtx", "gpu", "vram", "ram", "озу", "диск", "windows", "процессор", "cpu", "папка", "c:\\", "призрак", "реестр")
_PROJECT_HINTS = ("проект", "орешек", "github", "git", "репозитор", "crm", "агент", "python", "sql", "би ", "дашборд", "rag", "база знаний")
_LESSON_HINTS = ("урок:", "никогда не", "всегда ", "не выдумывай", "правило:", "исправление:")


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(raw: str) -> datetime.datetime | None:
    try:
        return datetime.datetime.strptime(raw.strip()[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def normalize_category(category: str | None) -> str:
    if not category:
        return DEFAULT_CATEGORY
    cleaned = category.strip().lower()
    for cat in CATEGORIES:
        if cleaned == cat.lower():
            return cat
    return DEFAULT_CATEGORY


def normalize_layer(layer: str | None) -> str:
    if not layer:
        return "note"
    cleaned = layer.strip().lower()
    mapping = {
        "core": "core",
        "ядро": "core",
        "lesson": "lesson",
        "урок": "lesson",
        "уроки": "lesson",
        "note": "note",
        "заметка": "note",
        "заметки": "note",
    }
    return mapping.get(cleaned, "note")


def normalize_scope(scope: str | None) -> str:
    if not scope:
        return "all"
    cleaned = scope.strip().lower()
    return cleaned if cleaned in SCOPES else "all"


def infer_category(text: str) -> str:
    low = text.lower()
    if any(h in low for h in _LESSON_HINTS):
        return "Уроки"
    if any(h in low for h in _LAPTOP_HINTS):
        return "Ноутбук"
    if any(h in low for h in _PROJECT_HINTS):
        return "Проекты"
    if any(h in low for h in _PROFILE_HINTS):
        return "Профиль"
    return DEFAULT_CATEGORY


def infer_layer(category: str, text: str) -> str:
    if category == "Уроки" or any(h in text.lower() for h in _LESSON_HINTS):
        return "lesson"
    if category in ("Профиль", "Ноутбук", "Проекты"):
        return "core"
    return "note"


def infer_scope(category: str, text: str) -> str:
    if category == "Ноутбук":
        return "pc"
    if category == "Проекты":
        return "knowledge"
    low = text.lower()
    if any(h in low for h in ("gpu", "vram", "rtx", "процесс", "реестр", "призрак", "автозагрузк", "диагностик")):
        return "pc"
    if any(h in low for h in ("rag", "баз знаний", "документ", "сортировк", "файл", "индекс")):
        return "knowledge"
    if any(h in low for h in ("памят", "истори", "чат", "сесси")):
        return "memory"
    return "all"


def _enrich_fact(row: sqlite3.Row | dict[str, object], *, decay_days: int = NOTE_DECAY_DAYS) -> dict[str, object]:
    item = dict(row)
    layer = normalize_layer(str(item.get("layer", "note")))
    scope = normalize_scope(str(item.get("scope", "all")))
    archived = int(item.get("archived", 0) or 0)
    updated_dt = _parse_dt(str(item.get("updated_at", ""))) or _parse_dt(str(item.get("created_at", "")))
    if updated_dt is not None:
        days_old = max(0, (datetime.datetime.now() - updated_dt).days)
    else:
        days_old = 0
    is_decayed = (layer == "note") and (days_old >= decay_days)
    is_active = (archived == 0) and (not is_decayed)
    item["layer"] = layer
    item["layer_label"] = LAYER_LABELS.get(layer, "Заметка")
    item["scope"] = scope
    item["archived"] = bool(archived)
    item["days_old"] = days_old
    item["is_decayed"] = is_decayed
    item["is_active"] = is_active
    return item


def resolve_db_and_legacy(memory_file: Path | None = None) -> tuple[Path, Path | None]:
    if memory_file is None:
        return DEFAULT_DB_FILE, LEGACY_JSON_FILE
    try:
        is_default = memory_file.resolve() == LEGACY_JSON_FILE.resolve()
    except OSError:
        is_default = str(memory_file) == str(LEGACY_JSON_FILE)
    if is_default:
        return DEFAULT_DB_FILE, LEGACY_JSON_FILE
    return memory_file.with_suffix(".db"), memory_file


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path = DEFAULT_DB_FILE, legacy_json: Path | None = LEGACY_JSON_FILE) -> None:
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'Заметки',
                content TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL DEFAULT 'user',
                layer TEXT NOT NULL DEFAULT 'note',
                scope TEXT NOT NULL DEFAULT 'all',
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'web',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                trace TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                message_id UNINDEXED,
                session_id UNINDEXED,
                content,
                tokenize='unicode61'
            );
            CREATE TABLE IF NOT EXISTS guardian_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'warn',
                dedup_key TEXT NOT NULL,
                title TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                resolved INTEGER NOT NULL DEFAULT 0,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_guardian_active ON guardian_events(resolved, dedup_key);
            CREATE INDEX IF NOT EXISTS idx_guardian_created ON guardian_events(created_at DESC);
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER,
                source TEXT NOT NULL DEFAULT 'ollama',
                specialist_id TEXT NOT NULL DEFAULT 'general',
                specialist_name TEXT NOT NULL DEFAULT '',
                critic_status TEXT NOT NULL DEFAULT 'skipped',
                steps_count INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                rag_only INTEGER NOT NULL DEFAULT 0,
                error_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_runs_created ON agent_runs(created_at DESC);
            CREATE TABLE IF NOT EXISTS llm_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL DEFAULT 'ollama',
                base_url TEXT NOT NULL,
                model TEXT NOT NULL,
                api_key_env TEXT NOT NULL DEFAULT '',
                num_ctx INTEGER NOT NULL DEFAULT 4096,
                timeout_sec INTEGER NOT NULL DEFAULT 90,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS eval_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode TEXT NOT NULL DEFAULT 'offline',
                profile_name TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                trials INTEGER NOT NULL DEFAULT 1,
                total_cases INTEGER NOT NULL DEFAULT 0,
                passed_cases INTEGER NOT NULL DEFAULT 0,
                score_pct REAL NOT NULL DEFAULT 0.0,
                regression_pct REAL NOT NULL DEFAULT 0.0,
                capability_pct REAL NOT NULL DEFAULT 0.0,
                pass_at_k_pct REAL NOT NULL DEFAULT 0.0,
                pass_pow_k_pct REAL NOT NULL DEFAULT 0.0,
                p50_ms INTEGER NOT NULL DEFAULT 0,
                p95_ms INTEGER NOT NULL DEFAULT 0,
                avg_tok_s REAL NOT NULL DEFAULT 0.0,
                by_category_json TEXT NOT NULL DEFAULT '{}',
                failed_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_eval_runs_created ON eval_runs(created_at DESC);
            CREATE TABLE IF NOT EXISTS mcp_servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                transport TEXT NOT NULL DEFAULT 'stdio',
                command TEXT NOT NULL DEFAULT '',
                args_json TEXT NOT NULL DEFAULT '[]',
                cwd TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                auth_env_var TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                readonly_only INTEGER NOT NULL DEFAULT 1,
                allowed_tools_json TEXT NOT NULL DEFAULT '[]',
                pinned_schema_sha256 TEXT NOT NULL DEFAULT '',
                cached_tools_json TEXT NOT NULL DEFAULT '[]',
                last_status TEXT NOT NULL DEFAULT 'unverified',
                last_error TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mcp_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_name TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                args_summary TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ok',
                latency_ms INTEGER NOT NULL DEFAULT 0,
                result_chars INTEGER NOT NULL DEFAULT 0,
                error_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_audit_created ON mcp_audit_log(created_at DESC);
            """
        )

        # Плавная миграция таблицы facts на слои Cortex (v2.5)
        fact_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(facts)").fetchall()}
        if "layer" not in fact_cols:
            conn.execute("ALTER TABLE facts ADD COLUMN layer TEXT NOT NULL DEFAULT 'note'")
        if "scope" not in fact_cols:
            conn.execute("ALTER TABLE facts ADD COLUMN scope TEXT NOT NULL DEFAULT 'all'")
        if "archived" not in fact_cols:
            conn.execute("ALTER TABLE facts ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

        # Однократная автоматическая миграция старого memory.json
        row = conn.execute("SELECT value FROM meta WHERE key = 'legacy_json_migrated'").fetchone()
        if row is None and legacy_json is not None and legacy_json.exists():
            now = _now_str()
            try:
                raw = json.loads(legacy_json.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        text = str(item).strip()
                        if not text:
                            continue
                        cat = infer_category(text)
                        layer = infer_layer(cat, text)
                        scope = infer_scope(cat, text)
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO facts (category, content, source, layer, scope, archived, created_at, updated_at)
                            VALUES (?, ?, 'migrated', ?, ?, 0, ?, ?)
                            """,
                            (cat, text, layer, scope, now, now),
                        )
            except (OSError, json.JSONDecodeError):
                pass
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_json_migrated', '1')"
            )

        # Однократная расстановка слоёв Cortex для фактов, созданных до v2.5
        cortex_row = conn.execute("SELECT value FROM meta WHERE key = 'cortex_migrated'").fetchone()
        if cortex_row is None:
            old_facts = conn.execute("SELECT id, category, content, source FROM facts").fetchall()
            for f in old_facts:
                cat = str(f["category"])
                txt = str(f["content"])
                src = str(f["source"])
                layer = "core" if src == "laptop_profile" else infer_layer(cat, txt)
                scope = "pc" if src == "laptop_profile" else infer_scope(cat, txt)
                conn.execute(
                    "UPDATE facts SET layer = ?, scope = ? WHERE id = ?",
                    (layer, scope, int(f["id"])),
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('cortex_migrated', '1')"
            )

        # Стартовые профили LLM-адаптера (v2.7): создаются один раз, если таблица пуста
        prof_cnt = int(conn.execute("SELECT COUNT(*) AS c FROM llm_profiles").fetchone()["c"])
        if prof_cnt == 0:
            now = _now_str()
            conn.execute(
                """
                INSERT INTO llm_profiles (name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("Ollama · qwen3.5:4b (локальный)", "ollama", "http://127.0.0.1:11434", "qwen3.5:4b", "", 4096, 90, 1, now, now),
            )
            conn.execute(
                """
                INSERT INTO llm_profiles (name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("Magnitude · Qwen3.6-35B-A3B (шаблон)", "openai_compat", "http://127.0.0.1:8000/v1", "qwen3.6-35b-a3b", "", 8192, 120, 0, now, now),
            )

        # Стартовый локальный MCP-сервер «Крепкий Орешек» (v3.0): создаётся один раз
        mcp_seeded = conn.execute("SELECT value FROM meta WHERE key = 'mcp_default_seeded'").fetchone()
        if mcp_seeded is None:
            mcp_cnt = int(conn.execute("SELECT COUNT(*) AS c FROM mcp_servers").fetchone()["c"])
            ko_server = BASE_DIR.parent.parent / "projects" / "krepkiy_oreshek" / "mcp_server.py"
            if mcp_cnt == 0:
                now = _now_str()
                ko_args = json.dumps(["-X", "utf8", str(ko_server)], ensure_ascii=False)
                ko_allowed = json.dumps(["list_marts", "query_readonly"], ensure_ascii=False)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO mcp_servers
                        (name, transport, command, args_json, cwd, url, auth_env_var,
                         enabled, readonly_only, allowed_tools_json, pinned_schema_sha256,
                         cached_tools_json, last_status, last_error, last_checked_at, created_at, updated_at)
                    VALUES (?, 'stdio', ?, ?, ?, '', '', ?, 1, ?, '', '[]', 'unverified', '', '', ?, ?)
                    """,
                    (
                        "krepkiy-oreshek",
                        sys.executable,
                        ko_args,
                        str(ko_server.parent),
                        1 if ko_server.exists() else 0,
                        ko_allowed,
                        now,
                        now,
                    ),
                )
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('mcp_default_seeded', '1')")


# ---------------------------------------------------------------------------
# Факты долговременной памяти
# ---------------------------------------------------------------------------


_FACT_SELECT = "SELECT id, category, content, source, layer, scope, archived, created_at, updated_at FROM facts"


def list_facts(
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
    *,
    include_archived: bool = True,
    decay_days: int = NOTE_DECAY_DAYS,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute(f"{_FACT_SELECT} ORDER BY id ASC").fetchall()
    enriched = [_enrich_fact(r, decay_days=decay_days) for r in rows]
    if include_archived:
        return enriched
    return [f for f in enriched if f["is_active"]]


def get_facts_for_specialist(
    specialist: str = "all",
    *,
    decay_days: int = NOTE_DECAY_DAYS,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    """Возвращает активный срез памяти Cortex для конкретного специалиста (core -> lesson -> свежие note)."""
    spec = normalize_scope(specialist)
    active = list_facts(db_path=db_path, legacy_json=legacy_json, include_archived=False, decay_days=decay_days)
    if spec != "all":
        active = [f for f in active if f["scope"] in ("all", spec)]
    order = {"core": 0, "lesson": 1, "note": 2}
    active.sort(key=lambda f: (order.get(str(f["layer"]), 2), int(f["id"])))
    return active


def list_fact_texts(db_path: Path = DEFAULT_DB_FILE, legacy_json: Path | None = LEGACY_JSON_FILE) -> list[str]:
    return [str(f["content"]) for f in list_facts(db_path, legacy_json)]


def add_fact(
    content: str,
    *,
    category: str | None = None,
    layer: str | None = None,
    scope: str | None = None,
    source: str = "user",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[dict[str, object] | None, bool, int]:
    clean = content.strip()
    if not clean:
        return None, False, len(list_facts(db_path, legacy_json))

    init_db(db_path, legacy_json)
    cat = normalize_category(category) if category else infer_category(clean)
    resolved_layer = normalize_layer(layer) if layer else infer_layer(cat, clean)
    if resolved_layer == "lesson" and not category:
        cat = "Уроки"
    resolved_scope = normalize_scope(scope) if scope else infer_scope(cat, clean)
    now = _now_str()

    with _connect(db_path) as conn:
        existing = conn.execute(f"{_FACT_SELECT} WHERE content = ?", (clean,)).fetchone()
        if existing is not None:
            total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            return _enrich_fact(existing), False, total

        cur = conn.execute(
            """
            INSERT INTO facts (category, content, source, layer, scope, archived, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (cat, clean, source, resolved_layer, resolved_scope, now, now),
        )
        new_id = int(cur.lastrowid)
        row = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (new_id,)).fetchone()
        total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
    return _enrich_fact(row), True, total


def add_lesson(
    content: str,
    *,
    scope: str | None = None,
    source: str = "user_lesson",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[dict[str, object] | None, bool, int]:
    clean = content.strip()
    clean = re.sub(r"^(урок|правило|исправление)\s*[:\-–]\s*", "", clean, flags=re.IGNORECASE).strip()
    if not clean:
        return None, False, len(list_facts(db_path, legacy_json))
    resolved_scope = normalize_scope(scope) if scope else infer_scope("Уроки", clean)
    return add_fact(
        clean,
        category="Уроки",
        layer="lesson",
        scope=resolved_scope,
        source=source,
        db_path=db_path,
        legacy_json=legacy_json,
    )


def promote_fact_to_core(
    fact_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[bool, dict[str, object] | None]:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        row = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (fact_id,)).fetchone()
        if row is None:
            return False, None
        conn.execute(
            "UPDATE facts SET layer = 'core', archived = 0, updated_at = ? WHERE id = ?",
            (now, fact_id),
        )
        updated = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (fact_id,)).fetchone()
    return True, _enrich_fact(updated)


def refresh_fact(
    fact_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[bool, dict[str, object] | None]:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        row = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (fact_id,)).fetchone()
        if row is None:
            return False, None
        conn.execute(
            "UPDATE facts SET archived = 0, updated_at = ? WHERE id = ?",
            (now, fact_id),
        )
        updated = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (fact_id,)).fetchone()
    return True, _enrich_fact(updated)


def replace_all_facts(
    items: list[str],
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> None:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM facts")
        for item in items:
            clean = str(item).strip()
            if not clean:
                continue
            cat = infer_category(clean)
            layer = infer_layer(cat, clean)
            scope = infer_scope(cat, clean)
            conn.execute(
                """
                INSERT OR IGNORE INTO facts (category, content, source, layer, scope, archived, created_at, updated_at)
                VALUES (?, ?, 'user', ?, ?, 0, ?, ?)
                """,
                (cat, clean, layer, scope, now, now),
            )
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('legacy_json_migrated', '1')")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('cortex_migrated', '1')")


def delete_fact_by_id(
    fact_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[bool, dict[str, object] | None, int]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute(f"{_FACT_SELECT} WHERE id = ?", (fact_id,)).fetchone()
        if row is None:
            total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            return False, None, total
        conn.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
        total = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
    return True, _enrich_fact(row), total


def delete_fact_by_target(
    target: str,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> str:
    clean = target.strip().strip('"\' ')
    if not clean:
        return "Укажите номер факта (например 1) или ключевое слово, чтобы удалить из памяти."
    facts = list_facts(db_path, legacy_json)
    if not facts:
        return "Память уже пуста."

    num_candidate = clean.lstrip("#№ ").strip()
    if num_candidate.isdigit():
        idx = int(num_candidate)
        if 1 <= idx <= len(facts):
            fact = facts[idx - 1]
            _, _, rem = delete_fact_by_id(int(fact["id"]), db_path=db_path, legacy_json=legacy_json)
            return f"Удалил из памяти (#{idx}): {fact['content']}. Осталось фактов: {rem}."
        return f"Факта с номером {idx} нет. Сейчас в памяти записей: {len(facts)}."

    lowered = clean.casefold()
    matches = [(i, f) for i, f in enumerate(facts, start=1) if lowered in str(f["content"]).casefold()]
    if not matches:
        return f"Не нашёл в памяти запись по запросу '{clean}'."
    if len(matches) > 1:
        listed = "; ".join(f"{i}. {f['content']}" for i, f in matches[:5])
        return f"Найдено несколько совпадений ({len(matches)}): {listed}. Уточните номер факта."

    idx, fact = matches[0]
    _, _, rem = delete_fact_by_id(int(fact["id"]), db_path=db_path, legacy_json=legacy_json)
    return f"Удалил из памяти (#{idx}): {fact['content']}. Осталось фактов: {rem}."


def refresh_laptop_profile(
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
    metrics: dict[str, object] | None = None,
    gpu_info: dict[str, object] | None = None,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    sys_m = metrics if metrics is not None else tools.get_system_metrics_dict()
    gpu = gpu_info if gpu_info is not None else pc_diag.get_gpu_info()

    os_name = str(sys_m.get("os", "Windows"))
    cores = sys_m.get("cpu_cores", 0)
    ram = sys_m.get("ram") if isinstance(sys_m.get("ram"), dict) else {}
    ram_total = ram.get("total_gb")
    disks = sys_m.get("disks") if isinstance(sys_m.get("disks"), list) else []

    hw_parts = [f"ОС: {os_name}", f"CPU: {cores} логич. ядер"]
    if ram_total:
        hw_parts.append(f"RAM: {ram_total} ГБ")
    if isinstance(gpu, dict) and gpu.get("name"):
        hw_parts.append(f"GPU: {gpu['name']} ({gpu.get('vram_total_mb', 0)} МБ VRAM)")

    profile_lines = ["Паспорт ноутбука — " + " | ".join(hw_parts)]
    if disks:
        disk_desc = ", ".join(
            f"{d['drive']} ({d['free_gb']}/{d['total_gb']} ГБ свободно)"
            for d in disks
            if isinstance(d, dict) and "drive" in d
        )
        if disk_desc:
            profile_lines.append(f"Диски ноутбука: {disk_desc}")
    profile_lines.append(f"Рабочая папка проектов: {tools.WORKSPACE_DIR}")

    now = _now_str()
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM facts WHERE source = 'laptop_profile'")
        for line in profile_lines:
            conn.execute(
                """
                INSERT OR REPLACE INTO facts (category, content, source, layer, scope, archived, created_at, updated_at)
                VALUES ('Ноутбук', ?, 'laptop_profile', 'core', 'pc', 0, ?, ?)
                """,
                (line, now, now),
            )

    facts = list_facts(db_path, legacy_json)
    return {
        "ok": True,
        "message": f"Паспорт ноутбука обновлён ({len(profile_lines)} записей в категории «Ноутбук»).",
        "profile_lines": profile_lines,
        "facts": facts,
        "memory": [str(f["content"]) for f in facts],
    }


# ---------------------------------------------------------------------------
# Сохранённые чат-сессии и сообщения
# ---------------------------------------------------------------------------


def _make_session_title(first_message: str) -> str:
    cleaned = re.sub(r"\s+", " ", first_message).strip()
    if not cleaned:
        return DEFAULT_SESSION_TITLE
    return cleaned if len(cleaned) <= 48 else cleaned[:45].rstrip() + "..."


def create_session(
    title: str = DEFAULT_SESSION_TITLE,
    *,
    source: str = "web",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    now = _now_str()
    clean_title = (title or DEFAULT_SESSION_TITLE).strip() or DEFAULT_SESSION_TITLE
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO sessions (title, source, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (clean_title, source, now, now),
        )
        sid = int(cur.lastrowid)
        row = conn.execute(
            "SELECT id, title, source, created_at, updated_at FROM sessions WHERE id = ?",
            (sid,),
        ).fetchone()
    res = dict(row)
    res["message_count"] = 0
    return res


def get_session(
    session_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object] | None:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT s.id, s.title, s.source, s.created_at, s.updated_at,
                   COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            WHERE s.id = ?
            GROUP BY s.id
            """,
            (session_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def list_sessions(
    *,
    limit: int = 50,
    query: str = "",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    q = (query or "").strip().casefold()
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.title, s.source, s.created_at, s.updated_at,
                   COUNT(m.id) AS message_count
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            GROUP BY s.id
            ORDER BY s.updated_at DESC, s.id DESC
            LIMIT ?
            """,
            (limit if not q else max(limit * 4, 200),),
        ).fetchall()
        sessions = [dict(r) for r in rows]
        if not q:
            return sessions[:limit]

        # Ищем по заголовкам и по текстам сообщений (регистронезависимо для кириллицы)
        matched_ids: set[int] = set()
        for s in sessions:
            if q in str(s["title"]).casefold():
                matched_ids.add(int(s["id"]))
        msg_rows = conn.execute("SELECT session_id, content FROM messages").fetchall()
        for mr in msg_rows:
            if q in str(mr["content"]).casefold():
                matched_ids.add(int(mr["session_id"]))
        return [s for s in sessions if int(s["id"]) in matched_ids][:limit]


def get_session_messages(
    session_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, session_id, role, content, trace, created_at
            FROM messages
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_llm_history(
    session_id: int,
    *,
    limit: int = 6,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, str]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT role, content
            FROM messages
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (session_id, limit),
        ).fetchall()
    return [{"role": str(r["role"]), "content": str(r["content"])} for r in reversed(rows)]


def append_turn(
    session_id: int,
    user_text: str,
    reply: str,
    *,
    trace: str = "",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        sess = conn.execute("SELECT id, title FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if sess is None:
            raise ValueError(f"Сессия #{session_id} не найдена")

        cur1 = conn.execute(
            "INSERT INTO messages (session_id, role, content, trace, created_at) VALUES (?, 'user', ?, '', ?)",
            (session_id, user_text, now),
        )
        m1_id = int(cur1.lastrowid)
        conn.execute(
            "INSERT INTO messages_fts (message_id, session_id, content) VALUES (?, ?, ?)",
            (m1_id, session_id, user_text),
        )

        cur2 = conn.execute(
            "INSERT INTO messages (session_id, role, content, trace, created_at) VALUES (?, 'assistant', ?, ?, ?)",
            (session_id, reply, trace, now),
        )
        m2_id = int(cur2.lastrowid)
        conn.execute(
            "INSERT INTO messages_fts (message_id, session_id, content) VALUES (?, ?, ?)",
            (m2_id, session_id, reply),
        )

        new_title = str(sess["title"])
        if new_title == DEFAULT_SESSION_TITLE:
            new_title = _make_session_title(user_text)
        conn.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (new_title, now, session_id),
        )
    return {"session_id": session_id, "title": new_title, "updated_at": now}


def delete_session(
    session_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> bool:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT id FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM messages_fts WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    return True


# ---------------------------------------------------------------------------
# Поиск по прошлым чатам и фактам (FTS5 + кириллический casefold)
# ---------------------------------------------------------------------------


def _build_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", query)
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"*' for tok in tokens[:6])


def search_history(
    query: str,
    *,
    limit: int = 10,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    clean = (query or "").strip()
    if not clean:
        return {"query": "", "facts": [], "messages": []}

    init_db(db_path, legacy_json)
    q_low = clean.casefold()
    q_tokens = [tok.casefold() for tok in re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", clean)]

    matched_facts: list[dict[str, object]] = []
    for fact in list_facts(db_path, legacy_json):
        text_low = str(fact["content"]).casefold()
        if q_low in text_low or (q_tokens and all(t in text_low for t in q_tokens)):
            matched_facts.append(fact)

    matched_messages: list[dict[str, object]] = []
    seen_msg_ids: set[int] = set()

    with _connect(db_path) as conn:
        fts_expr = _build_fts_query(clean)
        if fts_expr:
            try:
                fts_rows = conn.execute(
                    """
                    SELECT m.id, m.session_id, s.title AS session_title, m.role, m.content, m.created_at
                    FROM messages_fts f
                    JOIN messages m ON m.id = f.message_id
                    JOIN sessions s ON s.id = m.session_id
                    WHERE messages_fts MATCH ?
                    ORDER BY m.id DESC
                    LIMIT ?
                    """,
                    (fts_expr, limit),
                ).fetchall()
                for r in fts_rows:
                    mid = int(r["id"])
                    if mid not in seen_msg_ids:
                        seen_msg_ids.add(mid)
                        matched_messages.append(dict(r))
            except sqlite3.OperationalError:
                pass

        if len(matched_messages) < limit:
            all_rows = conn.execute(
                """
                SELECT m.id, m.session_id, s.title AS session_title, m.role, m.content, m.created_at
                FROM messages m
                JOIN sessions s ON s.id = m.session_id
                ORDER BY m.id DESC
                LIMIT 500
                """
            ).fetchall()
            for r in all_rows:
                if len(matched_messages) >= limit:
                    break
                mid = int(r["id"])
                if mid in seen_msg_ids:
                    continue
                text_low = str(r["content"]).casefold()
                if q_low in text_low or (q_tokens and all(t in text_low for t in q_tokens)):
                    seen_msg_ids.add(mid)
                    matched_messages.append(dict(r))

    return {
        "query": clean,
        "facts": matched_facts[:limit],
        "messages": matched_messages[:limit],
    }


def format_search_history_text(result: dict[str, object]) -> str:
    query = str(result.get("query", ""))
    if not query:
        return "Укажите ключевое слово для поиска по истории чатов и памяти."
    facts = result.get("facts") if isinstance(result.get("facts"), list) else []
    messages = result.get("messages") if isinstance(result.get("messages"), list) else []
    if not facts and not messages:
        return f"По запросу '{query}' в долговременной памяти и прошлых чатах совпадений не найдено."

    lines = [f"Поиск по истории и памяти ('{query}'):"]
    if facts:
        lines.append(f"\nФакты из памяти ({len(facts)}):")
        for f in facts[:6]:
            lines.append(f"  * [{f['category']}] {f['content']}")
    if messages:
        lines.append(f"\nФрагменты из прошлых чатов ({len(messages)}):")
        for m in messages[:8]:
            role_ru = "Вы" if m["role"] == "user" else "Агент"
            snippet = re.sub(r"\s+", " ", str(m["content"])).strip()
            if len(snippet) > 180:
                snippet = snippet[:177] + "..."
            lines.append(f"  * [{m['created_at']} · {m['session_title']}] {role_ru}: {snippet}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Мета-настройки, Хранитель дома (guardian_events) и Наблюдаемость (agent_runs)
# ---------------------------------------------------------------------------

OBSERVABILITY_RETENTION_DAYS = 30
GUARDIAN_SEVERITIES = ("info", "warn", "critical")


def get_meta_value(
    key: str,
    default: str = "",
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> str:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_meta_value(
    key: str,
    value: str,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> None:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def record_guardian_event(
    *,
    event_type: str,
    dedup_key: str,
    title: str,
    details: str = "",
    severity: str = "warn",
    cooldown_minutes: int = 60,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[dict[str, object], bool]:
    """
    Записывает событие Хранителя с дедупликацией по dedup_key и cooldown.
    Возвращает (event_dict, should_notify):
      - should_notify=True для нового события, при повышении серьёзности до critical,
        либо если cooldown_minutes уже истёк для нерешённой проблемы.
    """
    init_db(db_path, legacy_json)
    sev = severity if severity in GUARDIAN_SEVERITIES else "warn"
    now_dt = datetime.datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    sev_rank = {"info": 0, "warn": 1, "critical": 2}

    with _connect(db_path) as conn:
        existing = conn.execute(
            """
            SELECT * FROM guardian_events
            WHERE dedup_key = ? AND resolved = 0
            ORDER BY id DESC LIMIT 1
            """,
            (dedup_key,),
        ).fetchone()

        if existing is not None:
            eid = int(existing["id"])
            old_sev = str(existing["severity"])
            old_upd = _parse_dt(str(existing["updated_at"])) or _parse_dt(str(existing["created_at"]))
            escalated = sev_rank.get(sev, 1) > sev_rank.get(old_sev, 1)
            cooldown_passed = (
                old_upd is not None
                and cooldown_minutes > 0
                and (now_dt - old_upd).total_seconds() >= cooldown_minutes * 60
            )
            should_notify = escalated or cooldown_passed
            new_acked = 0 if should_notify else int(existing["acknowledged"])
            new_upd = now_str if should_notify else str(existing["updated_at"])
            conn.execute(
                """
                UPDATE guardian_events
                SET severity = ?, title = ?, details = ?, acknowledged = ?, updated_at = ?
                WHERE id = ?
                """,
                (sev, title.strip(), details.strip(), new_acked, new_upd, eid),
            )
            row = conn.execute("SELECT * FROM guardian_events WHERE id = ?", (eid,)).fetchone()
            return dict(row), should_notify

        cur = conn.execute(
            """
            INSERT INTO guardian_events
                (event_type, severity, dedup_key, title, details, resolved, acknowledged, created_at, updated_at, resolved_at)
            VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, '')
            """,
            (event_type.strip(), sev, dedup_key.strip(), title.strip(), details.strip(), now_str, now_str),
        )
        row = conn.execute("SELECT * FROM guardian_events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row), True


def resolve_guardian_events(
    dedup_key: str,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> int:
    """Помечает активные события по dedup_key как решённые (проблема исчезла)."""
    init_db(db_path, legacy_json)
    now_str = _now_str()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE guardian_events
            SET resolved = 1, acknowledged = 1, resolved_at = ?, updated_at = ?
            WHERE dedup_key = ? AND resolved = 0
            """,
            (now_str, now_str, dedup_key),
        )
        return int(cur.rowcount)


def acknowledge_guardian_events(
    event_id: int | None = None,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> int:
    """Помечает одну или все активные тревоги как просмотренные пользователем."""
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        if event_id is not None:
            cur = conn.execute(
                "UPDATE guardian_events SET acknowledged = 1 WHERE id = ?",
                (int(event_id),),
            )
        else:
            cur = conn.execute("UPDATE guardian_events SET acknowledged = 1 WHERE resolved = 0")
        return int(cur.rowcount)


def list_guardian_events(
    *,
    only_active: bool = False,
    only_unacked: bool = False,
    limit: int = 30,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    clauses: list[str] = []
    if only_active:
        clauses.append("resolved = 0")
    if only_unacked:
        clauses.append("acknowledged = 0")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM guardian_events {where} ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
    out: list[dict[str, object]] = []
    for r in rows:
        item = dict(r)
        item["resolved"] = bool(item.get("resolved", 0))
        item["acknowledged"] = bool(item.get("acknowledged", 0))
        out.append(item)
    return out


def record_agent_run(
    *,
    session_id: int | None,
    source: str,
    specialist_id: str,
    specialist_name: str,
    critic_status: str,
    steps_count: int,
    latency_ms: int,
    rag_only: bool = False,
    error_text: str = "",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    """Сохраняет метрику одного запроса к агенту для панели Наблюдаемости."""
    init_db(db_path, legacy_json)
    now_str = _now_str()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO agent_runs
                (session_id, source, specialist_id, specialist_name, critic_status,
                 steps_count, latency_ms, rag_only, error_text, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                str(source or "ollama")[:40],
                str(specialist_id or "general")[:40],
                str(specialist_name or "")[:80],
                str(critic_status or "skipped")[:40],
                max(0, int(steps_count)),
                max(0, int(latency_ms)),
                1 if rag_only else 0,
                str(error_text or "")[:300],
                now_str,
            ),
        )
        row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
    item = dict(row)
    item["rag_only"] = bool(item.get("rag_only", 0))
    return item


def prune_observability(
    days: int = OBSERVABILITY_RETENTION_DAYS,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, int]:
    """Удаляет записи Наблюдаемости (agent_runs и решённые guardian_events) старше N дней."""
    init_db(db_path, legacy_json)
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d %H:%M:%S")
    with _connect(db_path) as conn:
        c1 = conn.execute("DELETE FROM agent_runs WHERE created_at < ?", (cutoff,)).rowcount
        c2 = conn.execute(
            "DELETE FROM guardian_events WHERE resolved = 1 AND updated_at < ?",
            (cutoff,),
        ).rowcount
        c3 = conn.execute("DELETE FROM mcp_audit_log WHERE created_at < ?", (cutoff,)).rowcount
    return {"deleted_runs": int(c1), "deleted_events": int(c2), "deleted_mcp_audit": int(c3)}


def get_observability_summary(
    *,
    days: int = OBSERVABILITY_RETENTION_DAYS,
    runs_limit: int = 25,
    events_limit: int = 30,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    """Возвращает агрегированную сводку Наблюдаемости и последние записи."""
    init_db(db_path, legacy_json)
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d %H:%M:%S")
    with _connect(db_path) as conn:
        agg = conn.execute(
            """
            SELECT
                COUNT(*) AS total_runs,
                COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                SUM(CASE WHEN error_text != '' OR source = 'rules' THEN 1 ELSE 0 END) AS fallback_or_error_runs,
                SUM(CASE WHEN critic_status = 'ok' THEN 1 ELSE 0 END) AS critic_ok,
                SUM(CASE WHEN critic_status = 'fixed' THEN 1 ELSE 0 END) AS critic_fixed,
                SUM(CASE WHEN critic_status = 'code_only' THEN 1 ELSE 0 END) AS critic_code_only
            FROM agent_runs
            WHERE created_at >= ?
            """,
            (cutoff,),
        ).fetchone()
        spec_rows = conn.execute(
            """
            SELECT specialist_id, specialist_name, COUNT(*) AS cnt, ROUND(AVG(latency_ms)) AS avg_ms
            FROM agent_runs
            WHERE created_at >= ?
            GROUP BY specialist_id, specialist_name
            ORDER BY cnt DESC
            """,
            (cutoff,),
        ).fetchall()
        run_rows = conn.execute(
            "SELECT * FROM agent_runs ORDER BY id DESC LIMIT ?",
            (max(1, min(int(runs_limit), 100)),),
        ).fetchall()

    events = list_guardian_events(limit=events_limit, db_path=db_path, legacy_json=legacy_json)
    active_events = [e for e in events if not e["resolved"]]

    runs: list[dict[str, object]] = []
    for r in run_rows:
        item = dict(r)
        item["rag_only"] = bool(item.get("rag_only", 0))
        runs.append(item)

    return {
        "retention_days": int(days),
        "total_runs": int(agg["total_runs"] or 0),
        "avg_latency_ms": int(round(float(agg["avg_latency_ms"] or 0))),
        "fallback_or_error_runs": int(agg["fallback_or_error_runs"] or 0),
        "critic_ok": int(agg["critic_ok"] or 0),
        "critic_fixed": int(agg["critic_fixed"] or 0),
        "critic_code_only": int(agg["critic_code_only"] or 0),
        "active_alerts_count": len(active_events),
        "by_specialist": [
            {
                "id": str(r["specialist_id"]),
                "name": str(r["specialist_name"] or r["specialist_id"]),
                "count": int(r["cnt"]),
                "avg_latency_ms": int(r["avg_ms"] or 0),
            }
            for r in spec_rows
        ],
        "recent_runs": runs,
        "recent_events": events,
    }


# ---------------------------------------------------------------------------
# Профили LLM-адаптера (llm_profiles) и история Evals (eval_runs) — v2.7
# ---------------------------------------------------------------------------


def _row_to_profile_dict(row: sqlite3.Row) -> dict[str, object]:
    item = dict(row)
    item["is_active"] = bool(item.get("is_active", 0))
    return item


def list_llm_profiles(
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM llm_profiles ORDER BY is_active DESC, id ASC").fetchall()
    return [_row_to_profile_dict(r) for r in rows]


def get_active_llm_profile(
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM llm_profiles WHERE is_active = 1 ORDER BY id ASC LIMIT 1").fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM llm_profiles ORDER BY id ASC LIMIT 1").fetchone()
    if row is None:
        return {
            "id": None,
            "name": "Ollama · qwen3.5:4b (локальный)",
            "provider": "ollama",
            "base_url": "http://127.0.0.1:11434",
            "model": "qwen3.5:4b",
            "api_key_env": "",
            "num_ctx": 4096,
            "timeout_sec": 90,
            "is_active": True,
        }
    return _row_to_profile_dict(row)


def get_llm_profile_by_id_or_name(
    target: int | str,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object] | None:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        if isinstance(target, int) or (isinstance(target, str) and target.strip().isdigit()):
            row = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (int(target),)).fetchone()
        else:
            row = conn.execute("SELECT * FROM llm_profiles WHERE lower(name) = lower(?)", (str(target).strip(),)).fetchone()
    return _row_to_profile_dict(row) if row is not None else None


def save_llm_profile(
    *,
    name: str,
    provider: str,
    base_url: str,
    model: str,
    api_key_env: str = "",
    num_ctx: int = 4096,
    timeout_sec: int = 90,
    activate: bool = False,
    profile_id: int | None = None,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Укажите название профиля модели.")
    clean_model = model.strip()
    if not clean_model:
        raise ValueError("Укажите имя модели (например qwen3.5:4b или gpt-4o-mini).")
    now = _now_str()
    ctx = max(1024, min(int(num_ctx or 4096), 262144))
    tout = max(5, min(int(timeout_sec or 90), 600))

    with _connect(db_path) as conn:
        if activate:
            conn.execute("UPDATE llm_profiles SET is_active = 0")
        if profile_id is not None:
            existing = conn.execute("SELECT id, is_active FROM llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
            if existing is None:
                raise ValueError("Профиль не найден.")
            active_val = 1 if activate else int(existing["is_active"])
            conn.execute(
                """
                UPDATE llm_profiles
                SET name = ?, provider = ?, base_url = ?, model = ?, api_key_env = ?,
                    num_ctx = ?, timeout_sec = ?, is_active = ?, updated_at = ?
                WHERE id = ?
                """,
                (clean_name, provider.strip().lower(), base_url.strip(), clean_model, api_key_env.strip(), ctx, tout, active_val, now, int(profile_id)),
            )
            row = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
        else:
            existing_by_name = conn.execute("SELECT id, is_active FROM llm_profiles WHERE lower(name) = lower(?)", (clean_name,)).fetchone()
            if existing_by_name is not None:
                pid = int(existing_by_name["id"])
                active_val = 1 if activate else int(existing_by_name["is_active"])
                conn.execute(
                    """
                    UPDATE llm_profiles
                    SET provider = ?, base_url = ?, model = ?, api_key_env = ?,
                        num_ctx = ?, timeout_sec = ?, is_active = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (provider.strip().lower(), base_url.strip(), clean_model, api_key_env.strip(), ctx, tout, active_val, now, pid),
                )
                row = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (pid,)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO llm_profiles (name, provider, base_url, model, api_key_env, num_ctx, timeout_sec, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (clean_name, provider.strip().lower(), base_url.strip(), clean_model, api_key_env.strip(), ctx, tout, 1 if activate else 0, now, now),
                )
                row = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_profile_dict(row)


def set_active_llm_profile(
    profile_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object] | None:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        row = conn.execute("SELECT id FROM llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE llm_profiles SET is_active = 0")
        conn.execute("UPDATE llm_profiles SET is_active = 1, updated_at = ? WHERE id = ?", (now, int(profile_id)))
        updated = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
    return _row_to_profile_dict(updated)


def delete_llm_profile(
    profile_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[bool, str]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM llm_profiles WHERE id = ?", (int(profile_id),)).fetchone()
        if row is None:
            return False, "Профиль не найден."
        if int(row["is_active"]) == 1:
            return False, "Нельзя удалить активный профиль — сначала переключитесь на другой."
        conn.execute("DELETE FROM llm_profiles WHERE id = ?", (int(profile_id),))
    return True, f"Профиль '{row['name']}' удалён."


def record_eval_run(
    summary: dict[str, object],
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    now = _now_str()
    by_cat_json = json.dumps(summary.get("by_category") or {}, ensure_ascii=False)
    failed_json = json.dumps(summary.get("failed_cases") or [], ensure_ascii=False)
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO eval_runs
                (mode, profile_name, provider, model, trials, total_cases, passed_cases,
                 score_pct, regression_pct, capability_pct, pass_at_k_pct, pass_pow_k_pct,
                 p50_ms, p95_ms, avg_tok_s, by_category_json, failed_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(summary.get("mode", "offline")),
                str(summary.get("profile_name", "")),
                str(summary.get("provider", "")),
                str(summary.get("model", "")),
                int(summary.get("trials", 1) or 1),
                int(summary.get("total_cases", 0) or 0),
                int(summary.get("passed_cases", 0) or 0),
                float(summary.get("score_pct", 0.0) or 0.0),
                float(summary.get("regression_pct", 0.0) or 0.0),
                float(summary.get("capability_pct", 0.0) or 0.0),
                float(summary.get("pass_at_k_pct", 0.0) or 0.0),
                float(summary.get("pass_pow_k_pct", 0.0) or 0.0),
                int(summary.get("p50_ms", 0) or 0),
                int(summary.get("p95_ms", 0) or 0),
                float(summary.get("avg_tok_s", 0.0) or 0.0),
                by_cat_json,
                failed_json,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM eval_runs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_eval_run(row)


def _row_to_eval_run(row: sqlite3.Row) -> dict[str, object]:
    item = dict(row)
    try:
        item["by_category"] = json.loads(str(item.pop("by_category_json", "{}")))
    except json.JSONDecodeError:
        item["by_category"] = {}
    try:
        item["failed_cases"] = json.loads(str(item.pop("failed_json", "[]")))
    except json.JSONDecodeError:
        item["failed_cases"] = []
    return item


def list_eval_runs(
    *,
    limit: int = 20,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
    return [_row_to_eval_run(r) for r in rows]


# ---------------------------------------------------------------------------
# MCP-серверы (mcp_servers) и журнал аудита вызовов (mcp_audit_log) — v3.0
# ---------------------------------------------------------------------------


def _row_to_mcp_server(row: sqlite3.Row) -> dict[str, object]:
    item = dict(row)
    item["enabled"] = bool(item.get("enabled", 0))
    item["readonly_only"] = bool(item.get("readonly_only", 1))
    for json_col, out_key in (
        ("args_json", "args"),
        ("allowed_tools_json", "allowed_tools"),
        ("cached_tools_json", "cached_tools"),
    ):
        raw = str(item.pop(json_col, "[]") or "[]")
        try:
            parsed = json.loads(raw)
            item[out_key] = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            item[out_key] = []
    return item


def list_mcp_servers(
    *,
    only_enabled: bool = False,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        if only_enabled:
            rows = conn.execute("SELECT * FROM mcp_servers WHERE enabled = 1 ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM mcp_servers ORDER BY enabled DESC, id ASC").fetchall()
    return [_row_to_mcp_server(r) for r in rows]


def get_mcp_server(
    *,
    server_id: int | None = None,
    name: str | None = None,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object] | None:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        if server_id is not None:
            row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
        elif name:
            row = conn.execute("SELECT * FROM mcp_servers WHERE lower(name) = lower(?)", (name.strip(),)).fetchone()
        else:
            row = None
    return _row_to_mcp_server(row) if row is not None else None


def save_mcp_server(
    *,
    name: str,
    transport: str,
    command: str = "",
    args: list[str] | None = None,
    cwd: str = "",
    url: str = "",
    auth_env_var: str = "",
    enabled: bool = True,
    readonly_only: bool = True,
    allowed_tools: list[str] | None = None,
    server_id: int | None = None,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Укажите имя MCP-сервера (например krepkiy-oreshek).")
    clean_transport = transport.strip().lower()
    if clean_transport not in ("stdio", "streamable_http"):
        raise ValueError("Транспорт должен быть 'stdio' или 'streamable_http'.")
    args_list = [str(a) for a in (args or []) if str(a).strip()]
    allowed_list = [str(t).strip() for t in (allowed_tools or []) if str(t).strip()]
    args_json = json.dumps(args_list, ensure_ascii=False)
    allowed_json = json.dumps(allowed_list, ensure_ascii=False)
    now = _now_str()

    with _connect(db_path) as conn:
        if server_id is not None:
            existing = conn.execute("SELECT id FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
            if existing is None:
                raise ValueError("MCP-сервер не найден.")
            conn.execute(
                """
                UPDATE mcp_servers
                SET name = ?, transport = ?, command = ?, args_json = ?, cwd = ?, url = ?,
                    auth_env_var = ?, enabled = ?, readonly_only = ?, allowed_tools_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    clean_name,
                    clean_transport,
                    command.strip(),
                    args_json,
                    cwd.strip(),
                    url.strip(),
                    auth_env_var.strip(),
                    1 if enabled else 0,
                    1 if readonly_only else 0,
                    allowed_json,
                    now,
                    int(server_id),
                ),
            )
            row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
        else:
            existing_by_name = conn.execute(
                "SELECT id FROM mcp_servers WHERE lower(name) = lower(?)", (clean_name,)
            ).fetchone()
            if existing_by_name is not None:
                sid = int(existing_by_name["id"])
                conn.execute(
                    """
                    UPDATE mcp_servers
                    SET transport = ?, command = ?, args_json = ?, cwd = ?, url = ?,
                        auth_env_var = ?, enabled = ?, readonly_only = ?, allowed_tools_json = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_transport,
                        command.strip(),
                        args_json,
                        cwd.strip(),
                        url.strip(),
                        auth_env_var.strip(),
                        1 if enabled else 0,
                        1 if readonly_only else 0,
                        allowed_json,
                        now,
                        sid,
                    ),
                )
                row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (sid,)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO mcp_servers
                        (name, transport, command, args_json, cwd, url, auth_env_var,
                         enabled, readonly_only, allowed_tools_json, pinned_schema_sha256,
                         cached_tools_json, last_status, last_error, last_checked_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '[]', 'unverified', '', '', ?, ?)
                    """,
                    (
                        clean_name,
                        clean_transport,
                        command.strip(),
                        args_json,
                        cwd.strip(),
                        url.strip(),
                        auth_env_var.strip(),
                        1 if enabled else 0,
                        1 if readonly_only else 0,
                        allowed_json,
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_mcp_server(row)


def update_mcp_server_state(
    server_id: int,
    *,
    last_status: str,
    last_error: str = "",
    pinned_schema_sha256: str | None = None,
    cached_tools: list[dict[str, object]] | None = None,
    allowed_tools: list[str] | None = None,
    enabled: bool | None = None,
    readonly_only: bool | None = None,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object] | None:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
        if row is None:
            return None
        new_pin = pinned_schema_sha256 if pinned_schema_sha256 is not None else str(row["pinned_schema_sha256"])
        new_tools = (
            json.dumps(cached_tools, ensure_ascii=False)
            if cached_tools is not None
            else str(row["cached_tools_json"])
        )
        new_allowed = (
            json.dumps([str(t).strip() for t in allowed_tools if str(t).strip()], ensure_ascii=False)
            if allowed_tools is not None
            else str(row["allowed_tools_json"])
        )
        new_enabled = (1 if enabled else 0) if enabled is not None else int(row["enabled"])
        new_ro = (1 if readonly_only else 0) if readonly_only is not None else int(row["readonly_only"])
        conn.execute(
            """
            UPDATE mcp_servers
            SET last_status = ?, last_error = ?, pinned_schema_sha256 = ?,
                cached_tools_json = ?, allowed_tools_json = ?, enabled = ?, readonly_only = ?,
                last_checked_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                last_status[:40],
                last_error[:300],
                new_pin[:128],
                new_tools,
                new_allowed,
                new_enabled,
                new_ro,
                now,
                now,
                int(server_id),
            ),
        )
        updated = conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
    return _row_to_mcp_server(updated) if updated is not None else None


def delete_mcp_server(
    server_id: int,
    *,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> tuple[bool, str]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT name FROM mcp_servers WHERE id = ?", (int(server_id),)).fetchone()
        if row is None:
            return False, "MCP-сервер не найден."
        conn.execute("DELETE FROM mcp_servers WHERE id = ?", (int(server_id),))
    return True, f"MCP-сервер '{row['name']}' удалён."


def record_mcp_audit(
    *,
    server_name: str,
    tool_name: str,
    args_summary: str,
    status: str,
    latency_ms: int = 0,
    result_chars: int = 0,
    error_text: str = "",
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> dict[str, object]:
    init_db(db_path, legacy_json)
    now = _now_str()
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO mcp_audit_log
                (server_name, tool_name, args_summary, status, latency_ms, result_chars, error_text, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                server_name[:80],
                tool_name[:80],
                args_summary[:240],
                status[:32],
                max(0, int(latency_ms)),
                max(0, int(result_chars)),
                error_text[:300],
                now,
            ),
        )
        row = conn.execute("SELECT * FROM mcp_audit_log WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def list_mcp_audit(
    *,
    limit: int = 30,
    db_path: Path = DEFAULT_DB_FILE,
    legacy_json: Path | None = LEGACY_JSON_FILE,
) -> list[dict[str, object]]:
    init_db(db_path, legacy_json)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM mcp_audit_log ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
    return [dict(r) for r in rows]
