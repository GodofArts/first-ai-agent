import json
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent
import apps_audit
import guardian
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


class AgentHandler(BaseHTTPRequestHandler):
    def send_json(self, payload: dict[str, object], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
            self.send_json(
                {
                    "model": agent.OLLAMA_MODEL,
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

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), AgentHandler)
    url = f"http://{HOST}:{PORT}"
    GUARDIAN.start()
    print(f"Веб-интерфейс Qwen Agent v2.6 запущен: {url}")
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
