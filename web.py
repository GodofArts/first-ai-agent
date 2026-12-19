import json
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent
import apps_audit
import evals
import guardian
import llm_adapter
import mcp_client
import memory_store
import organizer
import pc_diag
import rag_store
import swarm_router

HOST = "127.0.0.1"
PORT = 8765
HTML_FILE = Path(__file__).with_name("index.html")
CHAT_HISTORY: list[dict[str, str]] = []
CHAT_LOCK = threading.Lock()
GUARDIAN = guardian.GuardianService(db_paths_provider=agent._db_paths)

OPENAI_GATEWAY_MODELS: list[dict[str, object]] = [
    {"id": "qwen-agent-auto", "specialist": "auto", "rag_only": False, "desc": "Оркестратор микро-роя + Cortex + Критик"},
    {"id": "qwen-agent-pc", "specialist": "pc", "rag_only": False, "desc": "Системный инженер Windows 11"},
    {"id": "qwen-agent-knowledge", "specialist": "knowledge", "rag_only": False, "desc": "Библиотекарь / Файлы / База знаний"},
    {"id": "qwen-agent-rag", "specialist": "knowledge", "rag_only": True, "desc": "Строгий режим базы знаний (только по документам)"},
    {"id": "qwen-agent-memory", "specialist": "memory", "rag_only": False, "desc": "Секретарь памяти Cortex"},
    {"id": "qwen-agent-analytics", "specialist": "analytics", "rag_only": False, "desc": "Аналитик / MCP (внешние базы, Read-Only)"},
    {"id": "qwen-agent-general", "specialist": "general", "rag_only": False, "desc": "Общий помощник (беседа, calc, time)"},
]


def _public_profiles_payload() -> dict[str, object]:
    db_path, legacy = agent._db_paths()
    rows = memory_store.list_llm_profiles(db_path=db_path, legacy_json=legacy)
    profiles = [
        llm_adapter.LLMProfile(
            id=int(r["id"]),
            name=str(r["name"]),
            provider=str(r["provider"]),
            base_url=str(r["base_url"]),
            model=str(r["model"]),
            api_key_env=str(r["api_key_env"]),
            num_ctx=int(r["num_ctx"]),
            timeout_sec=int(r["timeout_sec"]),
            is_active=bool(r["is_active"]),
        ).to_public_dict()
        for r in rows
    ]
    active = agent.get_active_llm_profile().to_public_dict()
    return {
        "profiles": profiles,
        "active": active,
        "providers": llm_adapter.list_providers_meta(),
        "presets": llm_adapter.PROVIDER_PRESETS,
        "gateway_url": f"http://{HOST}:{PORT}/v1",
        "gateway_models": [m["id"] for m in OPENAI_GATEWAY_MODELS],
    }


def _public_mcp_payload() -> dict[str, object]:
    db_path, legacy = agent._db_paths()
    rows = memory_store.list_mcp_servers(db_path=db_path, legacy_json=legacy)
    servers: list[dict[str, object]] = []
    for r in rows:
        item = dict(r)
        env_var = str(item.get("auth_env_var") or "")
        item["auth_configured"] = bool(llm_adapter.resolve_api_key(env_var)) if env_var else True
        servers.append(item)
    audit = memory_store.list_mcp_audit(limit=30, db_path=db_path, legacy_json=legacy)
    return {"servers": servers, "audit": audit}


def _extract_openai_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return str(content or "")


class AgentHandler(BaseHTTPRequestHandler):
    def send_json(self, payload: dict[str, object], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def read_json_body(self) -> dict[str, object] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
            data = json.loads(raw) if raw else {}
            return data if isinstance(data, dict) else None
        except (ValueError, json.JSONDecodeError):
            return None

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception as err:
            traceback.print_exc()
            self.send_json({"error": f"Внутренняя ошибка сервера: {type(err).__name__}: {err}"}, status=500)

    def _handle_get(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if path == "/api/memory":
            active_prof = agent.get_active_llm_profile().to_public_dict()
            self.send_json(
                {
                    "model": active_prof["model"],
                    "active_profile": active_prof,
                    "memory": agent.load_memory(),
                    "facts": agent.load_facts(),
                    "categories": list(memory_store.CATEGORIES),
                    "layers": memory_store.LAYER_LABELS,
                    "scopes": list(memory_store.SCOPES),
                    "specialists": swarm_router.list_specialists_meta(),
                }
            )
            return
        if path == "/api/sessions":
            q = qs.get("q", [""])[0]
            db_path, legacy = agent._db_paths()
            sessions = memory_store.list_sessions(query=q, db_path=db_path, legacy_json=legacy)
            self.send_json({"sessions": sessions})
            return
        if path.startswith("/api/sessions/"):
            raw_id = path[len("/api/sessions/"):].strip("/")
            if not raw_id.isdigit():
                self.send_json({"error": "Некорректный ID сессии"}, status=400)
                return
            sid = int(raw_id)
            db_path, legacy = agent._db_paths()
            sess = memory_store.get_session(sid, db_path=db_path, legacy_json=legacy)
            if sess is None:
                self.send_json({"error": "Чат не найден"}, status=404)
                return
            msgs = memory_store.get_session_messages(sid, db_path=db_path, legacy_json=legacy)
            self.send_json({"session": sess, "messages": msgs})
            return
        if path == "/api/diagnostics":
            snapshot = pc_diag.collect_diagnostics()
            status = organizer.get_sort_status()
            self.send_json({"diagnostics": snapshot, "sort_status": status})
            return
        if path == "/api/apps":
            audit = apps_audit.collect_apps_audit()
            GUARDIAN.refresh_ghosts_from_audit(audit)
            self.send_json({"audit": audit, "guardian": GUARDIAN.get_status()})
            return
        if path == "/api/guardian/status":
            self.send_json({"guardian": GUARDIAN.get_status()})
            return
        if path == "/api/observability":
            db_path, legacy = agent._db_paths()
            obs = memory_store.get_observability_summary(db_path=db_path, legacy_json=legacy)
            self.send_json({"observability": obs, "guardian": GUARDIAN.get_status()})
            return
        if path == "/api/llm/profiles":
            self.send_json(_public_profiles_payload())
            return
        if path == "/api/mcp/servers":
            self.send_json(_public_mcp_payload())
            return
        if path == "/api/evals/history":
            db_path, legacy = agent._db_paths()
            runs = memory_store.list_eval_runs(limit=20, db_path=db_path, legacy_json=legacy)
            self.send_json(
                {
                    "runs": runs,
                    "offline_cases_count": len(evals.load_eval_cases()),
                    "live_cases_count": len(evals.LIVE_SCENARIOS),
                    "regression_gate_pct": evals.REGRESSION_GATE_PCT,
                }
            )
            return
        if path == "/v1/models":
            now_ts = int(time.time())
            self.send_json(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": str(m["id"]),
                            "object": "model",
                            "created": now_ts,
                            "owned_by": "qwen-local-agent",
                        }
                        for m in OPENAI_GATEWAY_MODELS
                    ],
                }
            )
            return
        if path == "/api/rag/status":
            probe = qs.get("probe", ["0"])[0] == "1"
            db_path, legacy = agent._db_paths()
            status = rag_store.get_status(db_path=db_path, legacy_json=legacy, probe_ollama=probe)
            self.send_json({"status": status})
            return
        self.send_json({"error": "Маршрут не найден"}, status=404)

    def do_POST(self) -> None:
        try:
            self._handle_post()
        except Exception as err:
            traceback.print_exc()
            self.send_json({"error": f"Внутренняя ошибка сервера: {type(err).__name__}: {err}"}, status=500)

    def _handle_post(self) -> None:
        if self.path == "/api/clear":
            with CHAT_LOCK:
                CHAT_HISTORY.clear()
                db_path, legacy = agent._db_paths()
                sess = memory_store.create_session(source="web", db_path=db_path, legacy_json=legacy)
                sessions = memory_store.list_sessions(db_path=db_path, legacy_json=legacy)
            self.send_json({"ok": True, "session": sess, "sessions": sessions})
            return

        if self.path == "/api/sessions":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            title = str(data.get("title", "")).strip() or memory_store.DEFAULT_SESSION_TITLE
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                sess = memory_store.create_session(title=title, source="web", db_path=db_path, legacy_json=legacy)
                sessions = memory_store.list_sessions(db_path=db_path, legacy_json=legacy)
            self.send_json({"ok": True, "session": sess, "sessions": sessions})
            return

        if self.path == "/api/sessions/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id чата"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                deleted = memory_store.delete_session(int(raw_id), db_path=db_path, legacy_json=legacy)
                sessions = memory_store.list_sessions(db_path=db_path, legacy_json=legacy)
            if not deleted:
                self.send_json({"error": "Чат не найден", "sessions": sessions}, status=404)
                return
            self.send_json({"ok": True, "sessions": sessions})
            return

        if self.path == "/api/memory/add":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            content = str(data.get("content", "")).strip()
            category = str(data.get("category", "")).strip() or None
            layer = str(data.get("layer", "")).strip() or None
            scope = str(data.get("scope", "")).strip() or None
            if not content:
                self.send_json({"error": "Введите текст факта для сохранения"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                fact, created, _ = memory_store.add_fact(
                    content, category=category, layer=layer, scope=scope, db_path=db_path, legacy_json=legacy
                )
                facts = agent.load_facts()
                memory = [str(f["content"]) for f in facts]
            self.send_json({"ok": True, "fact": fact, "created": created, "facts": facts, "memory": memory})
            return

        if self.path == "/api/memory/lesson":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            content = str(data.get("content", "")).strip()
            scope = str(data.get("scope", "")).strip() or None
            if not content:
                self.send_json({"error": "Введите текст урока для записи в Cortex"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                fact, created, _ = memory_store.add_lesson(
                    content, scope=scope, db_path=db_path, legacy_json=legacy
                )
                facts = agent.load_facts()
                memory = [str(f["content"]) for f in facts]
            msg = "Урок записан в Cortex." if created else "Такой урок уже есть в Cortex."
            self.send_json({"ok": True, "message": msg, "fact": fact, "created": created, "facts": facts, "memory": memory})
            return

        if self.path == "/api/memory/promote":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            action = str(data.get("action", "core")).strip().lower()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id факта"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                if action == "refresh":
                    ok, updated = memory_store.refresh_fact(int(raw_id), db_path=db_path, legacy_json=legacy)
                    msg = "Заметка обновлена и возвращена в активные."
                else:
                    ok, updated = memory_store.promote_fact_to_core(int(raw_id), db_path=db_path, legacy_json=legacy)
                    msg = "Факт закреплён в вечном слое «Ядро»."
                facts = agent.load_facts()
                memory = [str(f["content"]) for f in facts]
            if not ok:
                self.send_json({"error": "Факт не найден"}, status=404)
                return
            self.send_json({"ok": True, "message": msg, "fact": updated, "facts": facts, "memory": memory})
            return

        if self.path == "/api/memory/laptop-profile":
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = memory_store.refresh_laptop_profile(db_path=db_path, legacy_json=legacy)
            self.send_json(res)
            return

        if self.path == "/api/memory/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                if "id" in data and str(data["id"]).strip().isdigit():
                    ok, removed, rem = memory_store.delete_fact_by_id(
                        int(str(data["id"]).strip()), db_path=db_path, legacy_json=legacy
                    )
                    if not ok:
                        self.send_json({"error": "Факт не найден"}, status=404)
                        return
                    message = f"Удалил из памяти: {removed['content']}. Осталось фактов: {rem}."
                else:
                    target = ""
                    if "index" in data and str(data["index"]).strip():
                        target = str(data["index"]).strip()
                    elif "query" in data and str(data["query"]).strip():
                        target = str(data["query"]).strip()
                    if not target:
                        self.send_json({"error": "Укажите id, index или query для удаления"}, status=400)
                        return
                    message = agent.tool_forget(target)
                facts = agent.load_facts()
                memory = [str(f["content"]) for f in facts]
            self.send_json({"ok": True, "message": message, "facts": facts, "memory": memory})
            return

        if self.path == "/api/diagnostics/advice":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            snapshot = data.get("snapshot")
            if not isinstance(snapshot, dict):
                snapshot = pc_diag.collect_diagnostics(save_history=False)
            result = agent.advise_performance_llm(snapshot)
            self.send_json(result)
            return

        if self.path == "/api/sort/plan":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            folder = str(data.get("folder", "")).strip()
            if not folder:
                self.send_json({"error": "Укажите папку для предпросмотра сортировки"}, status=400)
                return
            with CHAT_LOCK:
                plan = organizer.build_sort_plan(folder)
                sort_status = organizer.get_sort_status()
            code = 200 if plan.get("ok") else 400
            self.send_json({"plan": plan, "sort_status": sort_status}, status=code)
            return

        if self.path == "/api/sort/apply":
            with CHAT_LOCK:
                res = organizer.apply_sort_plan()
                sort_status = organizer.get_sort_status()
            code = 200 if res.get("ok") else 400
            self.send_json({"result": res, "sort_status": sort_status}, status=code)
            return

        if self.path == "/api/sort/undo":
            with CHAT_LOCK:
                res = organizer.undo_last_sort()
                sort_status = organizer.get_sort_status()
            code = 200 if res.get("ok") else 400
            self.send_json({"result": res, "sort_status": sort_status}, status=code)
            return

        if self.path == "/api/apps/advice":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            audit = data.get("audit")
            if not isinstance(audit, dict):
                audit = apps_audit.collect_apps_audit()
            result = agent.advise_apps_llm(audit)
            self.send_json(result)
            return

        if self.path == "/api/apps/clean/preview":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            ids = data.get("ids")
            if not isinstance(ids, list) or not ids:
                self.send_json({"error": "Передайте непустой список ids для предпросмотра очистки"}, status=400)
                return
            preview = apps_audit.preview_ghost_cleanup([str(x) for x in ids])
            code = 200 if preview.get("ok") else 400
            self.send_json({"preview": preview}, status=code)
            return

        if self.path == "/api/apps/clean/execute":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            ids = data.get("ids")
            if not isinstance(ids, list) or not ids:
                self.send_json({"error": "Передайте непустой список ids для очистки"}, status=400)
                return
            with CHAT_LOCK:
                res = apps_audit.execute_ghost_cleanup([str(x) for x in ids])
            if isinstance(res.get("audit"), dict):
                GUARDIAN.refresh_ghosts_from_audit(res.get("audit"))  # type: ignore[arg-type]
            code = 200 if res.get("ok") else 400
            self.send_json(
                {"result": res, "audit": res.get("audit"), "guardian": GUARDIAN.get_status()},
                status=code,
            )
            return

        if self.path == "/api/guardian/check":
            data = self.read_json_body()
            if data is None:
                data = {}
            include_temp = bool(data.get("include_temp", True))
            include_ghosts = bool(data.get("include_ghosts", True))
            notify = bool(data.get("notify", True))
            status = GUARDIAN.run_check_now(
                include_health=True,
                include_temp=include_temp,
                include_ghosts=include_ghosts,
                notify=notify,
            )
            db_path, legacy = agent._db_paths()
            obs = memory_store.get_observability_summary(db_path=db_path, legacy_json=legacy)
            self.send_json({"ok": True, "guardian": status, "observability": obs})
            return

        if self.path == "/api/guardian/ack":
            data = self.read_json_body()
            if data is None:
                data = {}
            raw_id = str(data.get("id", "")).strip()
            event_id = int(raw_id) if raw_id.isdigit() else None
            db_path, legacy = agent._db_paths()
            count = memory_store.acknowledge_guardian_events(event_id, db_path=db_path, legacy_json=legacy)
            self.send_json({"ok": True, "acknowledged": count, "guardian": GUARDIAN.get_status()})
            return

        if self.path == "/api/guardian/settings":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            enabled = bool(data["enabled"]) if "enabled" in data else None
            toast_enabled = bool(data["toast_enabled"]) if "toast_enabled" in data else None
            settings = GUARDIAN.update_settings(enabled=enabled, toast_enabled=toast_enabled)
            self.send_json({"ok": True, "settings": settings, "guardian": GUARDIAN.get_status()})
            return

        if self.path == "/api/apps/backups/open":
            res = apps_audit.open_backups_folder()
            code = 200 if res.get("ok") else 400
            self.send_json(res, status=code)
            return

        if self.path == "/api/rag/roots/add":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            root_path = str(data.get("path", "")).strip()
            label = str(data.get("label", "")).strip()
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = rag_store.add_scan_root(root_path, label=label, db_path=db_path, legacy_json=legacy)
                status = rag_store.get_status(db_path=db_path, legacy_json=legacy)
            code = 200 if res.get("ok") else 400
            self.send_json({"result": res, "status": status}, status=code)
            return

        if self.path == "/api/rag/roots/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id зоны"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = rag_store.delete_scan_root(int(raw_id), db_path=db_path, legacy_json=legacy)
                status = rag_store.get_status(db_path=db_path, legacy_json=legacy)
            code = 200 if res.get("ok") else 404
            self.send_json({"result": res, "status": status}, status=code)
            return

        if self.path == "/api/rag/blacklist/add":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            pattern = str(data.get("pattern", "")).strip()
            note = str(data.get("note", "")).strip()
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = rag_store.add_blacklist_rule(pattern, note=note, db_path=db_path, legacy_json=legacy)
                status = rag_store.get_status(db_path=db_path, legacy_json=legacy)
            code = 200 if res.get("ok") else 400
            self.send_json({"result": res, "status": status}, status=code)
            return

        if self.path == "/api/rag/blacklist/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id правила"}, status=400)
                return
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = rag_store.delete_blacklist_rule(int(raw_id), db_path=db_path, legacy_json=legacy)
                status = rag_store.get_status(db_path=db_path, legacy_json=legacy)
            code = 200 if res.get("ok") else 404
            self.send_json({"result": res, "status": status}, status=code)
            return

        if self.path == "/api/rag/reindex":
            data = self.read_json_body()
            if data is None:
                data = {}
            with_embeddings = bool(data.get("with_embeddings", True))
            with CHAT_LOCK:
                db_path, legacy = agent._db_paths()
                res = rag_store.reindex_all(
                    with_embeddings=with_embeddings, db_path=db_path, legacy_json=legacy
                )
                status = rag_store.get_status(db_path=db_path, legacy_json=legacy)
            self.send_json({"result": res, "status": status})
            return

        if self.path == "/api/rag/search":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            query = str(data.get("query", "")).strip()
            if not query:
                self.send_json({"error": "Введите поисковый запрос для базы знаний"}, status=400)
                return
            try:
                limit = max(1, min(int(data.get("limit", 6)), 20))
            except (TypeError, ValueError):
                limit = 6
            db_path, legacy = agent._db_paths()
            search_res = rag_store.search_docs(query, limit=limit, db_path=db_path, legacy_json=legacy)
            self.send_json({"search": search_res})
            return

        if self.path == "/api/llm/profiles/save":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            try:
                provider = str(data.get("provider", "ollama")).strip().lower()
                base_url = llm_adapter.validate_base_url(str(data.get("base_url", "")))
                api_key_env = llm_adapter.validate_env_var_name(str(data.get("api_key_env", "")))
                if provider not in llm_adapter.ADAPTER_REGISTRY:
                    raise llm_adapter.LLMConfigError(f"Неизвестный адаптер '{provider}'.")
                raw_pid = str(data.get("id", "")).strip()
                pid = int(raw_pid) if raw_pid.isdigit() else None
                db_path, legacy = agent._db_paths()
                saved = memory_store.save_llm_profile(
                    name=str(data.get("name", "")),
                    provider=provider,
                    base_url=base_url,
                    model=str(data.get("model", "")),
                    api_key_env=api_key_env,
                    num_ctx=int(data.get("num_ctx", 4096) or 4096),
                    timeout_sec=int(data.get("timeout_sec", 90) or 90),
                    activate=bool(data.get("activate", False)),
                    profile_id=pid,
                    db_path=db_path,
                    legacy_json=legacy,
                )
            except (llm_adapter.LLMConfigError, ValueError, TypeError) as err:
                self.send_json({"error": str(err)}, status=400)
                return
            payload = _public_profiles_payload()
            payload["ok"] = True
            payload["saved"] = saved
            self.send_json(payload)
            return

        if self.path == "/api/llm/profiles/activate":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id профиля"}, status=400)
                return
            db_path, legacy = agent._db_paths()
            activated = memory_store.set_active_llm_profile(int(raw_id), db_path=db_path, legacy_json=legacy)
            if activated is None:
                self.send_json({"error": "Профиль не найден"}, status=404)
                return
            payload = _public_profiles_payload()
            payload["ok"] = True
            self.send_json(payload)
            return

        if self.path == "/api/llm/profiles/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            raw_id = str(data.get("id", "")).strip()
            if not raw_id.isdigit():
                self.send_json({"error": "Укажите числовой id профиля"}, status=400)
                return
            db_path, legacy = agent._db_paths()
            ok, msg = memory_store.delete_llm_profile(int(raw_id), db_path=db_path, legacy_json=legacy)
            payload = _public_profiles_payload()
            payload["ok"] = ok
            payload["message"] = msg
            self.send_json(payload, status=200 if ok else 400)
            return

        if self.path == "/api/llm/profiles/test":
            data = self.read_json_body()
            if data is None:
                data = {}
            raw_id = str(data.get("id", "")).strip()
            if raw_id.isdigit():
                db_path, legacy = agent._db_paths()
                row = memory_store.get_llm_profile_by_id_or_name(int(raw_id), db_path=db_path, legacy_json=legacy)
                if row is None:
                    self.send_json({"error": "Профиль не найден"}, status=404)
                    return
                prof = llm_adapter.LLMProfile(
                    id=int(row["id"]),
                    name=str(row["name"]),
                    provider=str(row["provider"]),
                    base_url=str(row["base_url"]),
                    model=str(row["model"]),
                    api_key_env=str(row["api_key_env"]),
                    num_ctx=int(row["num_ctx"]),
                    timeout_sec=int(row["timeout_sec"]),
                    is_active=bool(row["is_active"]),
                )
            elif data.get("base_url"):
                prof = llm_adapter.LLMProfile(
                    name=str(data.get("name", "Проверка")),
                    provider=str(data.get("provider", "ollama")),
                    base_url=str(data.get("base_url", "")),
                    model=str(data.get("model", "")),
                    api_key_env=str(data.get("api_key_env", "")),
                )
            else:
                prof = agent.get_active_llm_profile()
            res = llm_adapter.test_profile_connection(prof)
            self.send_json({"test": res})
            return

        if self.path == "/api/evals/run":
            data = self.read_json_body()
            if data is None:
                data = {}
            mode = str(data.get("mode", "offline")).strip().lower()
            try:
                trials = max(1, min(int(data.get("trials", 1) or 1), 3))
            except (TypeError, ValueError):
                trials = 1
            db_path, legacy = agent._db_paths()
            prof: llm_adapter.LLMProfile | None = None
            raw_pid = str(data.get("profile_id", "")).strip()
            if raw_pid.isdigit():
                row = memory_store.get_llm_profile_by_id_or_name(int(raw_pid), db_path=db_path, legacy_json=legacy)
                if row is not None:
                    prof = llm_adapter.LLMProfile(
                        id=int(row["id"]),
                        name=str(row["name"]),
                        provider=str(row["provider"]),
                        base_url=str(row["base_url"]),
                        model=str(row["model"]),
                        api_key_env=str(row["api_key_env"]),
                        num_ctx=int(row["num_ctx"]),
                        timeout_sec=int(row["timeout_sec"]),
                        is_active=bool(row["is_active"]),
                    )
            with CHAT_LOCK:
                summary = evals.run_eval_suite(
                    mode=mode,
                    trials=trials,
                    profile=prof,
                    save_to_db=True,
                    db_path=db_path,
                    legacy_json=legacy,
                )
                runs = memory_store.list_eval_runs(limit=20, db_path=db_path, legacy_json=legacy)
            self.send_json({"ok": True, "summary": summary, "runs": runs})
            return

        if self.path == "/api/mcp/servers/save":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            try:
                name = str(data.get("name", "")).strip()
                transport = str(data.get("transport", "stdio")).strip().lower()
                command = str(data.get("command", "")).strip()
                raw_args = data.get("args")
                if isinstance(raw_args, str):
                    args = [a for a in raw_args.splitlines() if a.strip()]
                elif isinstance(raw_args, list):
                    args = [str(a).strip() for a in raw_args if str(a).strip()]
                else:
                    args = []
                cwd = str(data.get("cwd", "")).strip()
                url = str(data.get("url", "")).strip()
                auth_env_var = str(data.get("auth_env_var", "")).strip()
                raw_allowed = data.get("allowed_tools")
                if isinstance(raw_allowed, str):
                    allowed_tools = [t.strip() for t in raw_allowed.split(",") if t.strip()]
                elif isinstance(raw_allowed, list):
                    allowed_tools = [str(t).strip() for t in raw_allowed if str(t).strip()]
                else:
                    allowed_tools = []
                enabled = bool(data.get("enabled", True))
                readonly_only = bool(data.get("readonly_only", True))
                sid_raw = str(data.get("id", "")).strip()
                server_id = int(sid_raw) if sid_raw.isdigit() else None

                mcp_client.validate_mcp_server_config(
                    name=name,
                    transport=transport,
                    command=command,
                    args=args,
                    url=url,
                    auth_env_var=auth_env_var,
                )
                db_path, legacy = agent._db_paths()
                saved = memory_store.save_mcp_server(
                    name=name,
                    transport=transport,
                    command=command,
                    args=args,
                    cwd=cwd,
                    url=url,
                    auth_env_var=auth_env_var,
                    enabled=enabled,
                    readonly_only=readonly_only,
                    allowed_tools=allowed_tools,
                    server_id=server_id,
                    db_path=db_path,
                    legacy_json=legacy,
                )
            except (mcp_client.MCPConfigError, ValueError) as err:
                self.send_json({"error": str(err)}, status=400)
                return
            payload = _public_mcp_payload()
            payload["ok"] = True
            payload["saved"] = saved
            self.send_json(payload)
            return

        if self.path == "/api/mcp/servers/ping":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            sid_raw = str(data.get("id", "")).strip()
            if not sid_raw.isdigit():
                self.send_json({"error": "Укажите числовой id MCP-сервера"}, status=400)
                return
            approve_pin = bool(data.get("approve_pin", True))
            db_path, legacy = agent._db_paths()
            try:
                res = mcp_client.ping_and_inspect_server(
                    int(sid_raw),
                    approve_pin=approve_pin,
                    db_path=db_path,
                    legacy_json=legacy,
                )
            except mcp_client.MCPConfigError as err:
                self.send_json({"error": str(err)}, status=404)
                return
            payload = _public_mcp_payload()
            payload["ping"] = res
            payload["ok"] = bool(res.get("ok"))
            self.send_json(payload)
            return

        if self.path == "/api/mcp/servers/toggle":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            sid_raw = str(data.get("id", "")).strip()
            if not sid_raw.isdigit():
                self.send_json({"error": "Укажите числовой id MCP-сервера"}, status=400)
                return
            enabled = bool(data["enabled"]) if "enabled" in data else None
            readonly_only = bool(data["readonly_only"]) if "readonly_only" in data else None
            allowed_tools = None
            if "allowed_tools" in data:
                raw_a = data["allowed_tools"]
                if isinstance(raw_a, str):
                    allowed_tools = [t.strip() for t in raw_a.split(",") if t.strip()]
                elif isinstance(raw_a, list):
                    allowed_tools = [str(t).strip() for t in raw_a if str(t).strip()]
            db_path, legacy = agent._db_paths()
            srv = memory_store.get_mcp_server(server_id=int(sid_raw), db_path=db_path, legacy_json=legacy)
            if srv is None:
                self.send_json({"error": "MCP-сервер не найден"}, status=404)
                return
            updated = memory_store.update_mcp_server_state(
                int(sid_raw),
                last_status=str(srv.get("last_status", "unverified")),
                last_error=str(srv.get("last_error", "")),
                enabled=enabled,
                readonly_only=readonly_only,
                allowed_tools=allowed_tools,
                db_path=db_path,
                legacy_json=legacy,
            )
            payload = _public_mcp_payload()
            payload["ok"] = True
            payload["server"] = updated
            self.send_json(payload)
            return

        if self.path == "/api/mcp/servers/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            sid_raw = str(data.get("id", "")).strip()
            if not sid_raw.isdigit():
                self.send_json({"error": "Укажите числовой id MCP-сервера"}, status=400)
                return
            db_path, legacy = agent._db_paths()
            ok, msg = memory_store.delete_mcp_server(int(sid_raw), db_path=db_path, legacy_json=legacy)
            payload = _public_mcp_payload()
            payload["ok"] = ok
            payload["message"] = msg
            self.send_json(payload, status=200 if ok else 404)
            return

        if self.path == "/v1/chat/completions":
            self._handle_openai_chat_completions()
            return

        if self.path != "/api/chat":
            self.send_json({"error": "Маршрут не найден"}, status=404)
            return

        data = self.read_json_body()
        if data is None:
            self.send_json({"error": "Некорректный JSON"}, status=400)
            return
        message = str(data.get("message", "")).strip()
        if not message:
            self.send_json({"error": "Пустое сообщение"}, status=400)
            return
        raw_sid = str(data.get("session_id", "")).strip()
        rag_only = bool(data.get("rag_only", False))
        specialist = str(data.get("specialist", "auto")).strip().lower() or "auto"
        enable_critic = bool(data.get("enable_critic", True))
        with CHAT_LOCK:
            db_path, legacy = agent._db_paths()
            session_id: int | None = None
            if raw_sid.isdigit():
                existing = memory_store.get_session(int(raw_sid), db_path=db_path, legacy_json=legacy)
                if existing is not None:
                    session_id = int(raw_sid)
            if session_id is None:
                created = memory_store.create_session(source="web", db_path=db_path, legacy_json=legacy)
                session_id = int(created["id"])

            llm_history = memory_store.get_recent_llm_history(
                session_id, limit=agent.MAX_HISTORY, db_path=db_path, legacy_json=legacy
            )
            t0 = time.perf_counter()
            result = agent.run_agent(
                message,
                history=llm_history,
                rag_only=rag_only,
                specialist=specialist,
                enable_critic=enable_critic,
            )
            latency_ms = int(round((time.perf_counter() - t0) * 1000))
            spec_info = result.get("specialist") if isinstance(result.get("specialist"), dict) else {}
            crit_info = result.get("critic") if isinstance(result.get("critic"), dict) else {}
            spec_tag = f" · {spec_info.get('name')}" if spec_info.get("name") else ""
            crit_st = str(crit_info.get("status", ""))
            crit_tag = f" · Критик: {crit_st}" if crit_st and crit_st != "skipped" else ""
            steps = result.get("steps")
            steps_count = len(steps) if isinstance(steps, list) else 0
            err_note = ""
            if str(result.get("source", "")) == "rules":
                err_note = "Ollama недоступна или сработал fallback rules"
            elif crit_st == "code_only":
                err_note = "Критик: только кодовая проверка (Ollama не ответила)"
            memory_store.record_agent_run(
                session_id=session_id,
                source=str(result.get("source", "ollama")),
                specialist_id=str(spec_info.get("id", "general")),
                specialist_name=str(spec_info.get("name", "")),
                critic_status=crit_st or "skipped",
                steps_count=steps_count,
                latency_ms=latency_ms,
                rag_only=rag_only,
                error_text=err_note,
                db_path=db_path,
                legacy_json=legacy,
            )
            if isinstance(steps, list) and len(steps) > 1:
                step_lines = [
                    f"Шаг {s['step']}: {s['action']}({json.dumps(s['arg'], ensure_ascii=False)}) -> {s['observation']}"
                    for s in steps
                ]
                trace_text = f"[{result['source']}{spec_tag}{crit_tag}] {result['thought']}\n" + "\n".join(step_lines)
            else:
                trace_text = (
                    f"[{result['source']}{spec_tag}{crit_tag}] {result['thought']} -> "
                    f"{result['action']} -> {result['observation']}"
                )
            turn_info = memory_store.append_turn(
                session_id,
                message,
                str(result.get("reply", "")),
                trace=trace_text,
                db_path=db_path,
                legacy_json=legacy,
            )
            facts = agent.load_facts()
            sessions = memory_store.list_sessions(db_path=db_path, legacy_json=legacy)

        result["session_id"] = session_id
        result["session_title"] = turn_info["title"]
        result["latency_ms"] = latency_ms
        result["trace"] = trace_text
        result["sessions"] = sessions
        result["facts"] = facts
        result["memory"] = [str(f["content"]) for f in facts]
        self.send_json(result)

    def _handle_openai_chat_completions(self) -> None:
        """
        Входящий OpenAI-совместимый шлюз (/v1/chat/completions) для VS Code Copilot BYOK,
        OpenCode, Codex CLI, Cline, Continue и Open WebUI.
        Поддерживает stream: false (JSON) и честный SSE stream: true (chat.completion.chunk + [DONE]).
        """
        data = self.read_json_body()
        if data is None:
            self.send_json({"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}}, status=400)
            return
        raw_messages = data.get("messages")
        if not isinstance(raw_messages, list) or not raw_messages:
            self.send_json({"error": {"message": "messages must be a non-empty list", "type": "invalid_request_error"}}, status=400)
            return

        req_model = str(data.get("model") or "qwen-agent-auto").strip()
        gw_match = next((m for m in OPENAI_GATEWAY_MODELS if m["id"] == req_model), None)
        specialist = str(gw_match["specialist"]) if gw_match else "auto"
        rag_only = bool(gw_match["rag_only"]) if gw_match else False

        history: list[dict[str, str]] = []
        last_user = ""
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "user")).strip().lower()
            text = _extract_openai_text(item.get("content", "")).strip()
            if not text or role == "system":
                continue
            if role == "user":
                if last_user:
                    history.append({"role": "user", "content": last_user})
                last_user = text
            elif role == "assistant":
                if last_user:
                    history.append({"role": "user", "content": last_user})
                    last_user = ""
                history.append({"role": "assistant", "content": text})

        if not last_user:
            self.send_json({"error": {"message": "No user message found", "type": "invalid_request_error"}}, status=400)
            return

        stream = bool(data.get("stream", False))
        stream_opts = data.get("stream_options") if isinstance(data.get("stream_options"), dict) else {}
        include_usage = bool(stream_opts.get("include_usage", False))

        with CHAT_LOCK:
            db_path, legacy = agent._db_paths()
            t0 = time.perf_counter()
            result = agent.run_agent(
                last_user,
                history=history[-agent.MAX_HISTORY:],
                rag_only=rag_only,
                specialist=specialist,
                enable_critic=True,
            )
            latency_ms = int(round((time.perf_counter() - t0) * 1000))
            spec_info = result.get("specialist") if isinstance(result.get("specialist"), dict) else {}
            crit_info = result.get("critic") if isinstance(result.get("critic"), dict) else {}
            steps = result.get("steps")
            memory_store.record_agent_run(
                session_id=None,
                source=f"v1:{result.get('source', 'ollama')}",
                specialist_id=str(spec_info.get("id", "general")),
                specialist_name=str(spec_info.get("name", "")),
                critic_status=str(crit_info.get("status", "skipped")),
                steps_count=len(steps) if isinstance(steps, list) else 0,
                latency_ms=latency_ms,
                rag_only=rag_only,
                error_text="",
                db_path=db_path,
                legacy_json=legacy,
            )

        reply = str(result.get("reply", ""))
        llm_meta = result.get("llm") if isinstance(result.get("llm"), dict) else {}
        prompt_tokens = int(llm_meta.get("prompt_tokens", 0) or max(1, len(last_user) // 4))
        completion_tokens = int(llm_meta.get("completion_tokens", 0) or max(1, len(reply) // 4))
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created_ts = int(time.time())

        if not stream:
            self.send_json(
                {
                    "id": cmpl_id,
                    "object": "chat.completion",
                    "created": created_ts,
                    "model": req_model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                }
            )
            return

        # Настоящий SSE-стриминг (требование VS Code Copilot BYOK, OpenCode, Codex CLI)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        def _send_sse(obj: dict[str, object]) -> None:
            line = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        # Первый чанк с ролью assistant (без пустого tool_calls: [])
        _send_sse(
            {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": req_model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
            }
        )
        chunk_size = 64
        for idx in range(0, len(reply), chunk_size):
            piece = reply[idx : idx + chunk_size]
            _send_sse(
                {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req_model,
                    "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                }
            )
        _send_sse(
            {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": req_model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )
        if include_usage:
            _send_sse(
                {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req_model,
                    "choices": [],
                    "usage": usage,
                }
            )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), AgentHandler)
    url = f"http://{HOST}:{PORT}"
    GUARDIAN.start()
    active_p = agent.get_active_llm_profile()
    print(f"Веб-интерфейс Qwen Agent v2.7 запущен: {url}")
    print(f"Активный LLM-профиль: {active_p.name} ({active_p.provider} / {active_p.model})")
    print(f"OpenAI-совместимый шлюз для VS Code / OpenCode / Codex: {url}/v1")
    print("Хранитель дома запущен в фоне (GPU/LLM в фоне не используются).")
    print("Для остановки нажмите Ctrl+C в этом окне.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        GUARDIAN.stop()
        server.server_close()


if __name__ == "__main__":
    main()
