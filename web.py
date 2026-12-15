import json
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent
import apps_audit
import organizer
import pc_diag

HOST = "127.0.0.1"
PORT = 8765
HTML_FILE = Path(__file__).with_name("index.html")
CHAT_HISTORY: list[dict[str, str]] = []
CHAT_LOCK = threading.Lock()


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
        if self.path in ("/", "/index.html"):
            html = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/api/memory":
            self.send_json({"model": agent.OLLAMA_MODEL, "memory": agent.load_memory()})
            return
        if self.path == "/api/diagnostics":
            snapshot = pc_diag.collect_diagnostics()
            status = organizer.get_sort_status()
            self.send_json({"diagnostics": snapshot, "sort_status": status})
            return
        if self.path == "/api/apps":
            audit = apps_audit.collect_apps_audit()
            self.send_json({"audit": audit})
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
            self.send_json({"ok": True})
            return

        if self.path == "/api/memory/delete":
            data = self.read_json_body()
            if data is None:
                self.send_json({"error": "Некорректный JSON"}, status=400)
                return
            target = ""
            if "index" in data and str(data["index"]).strip():
                target = str(data["index"]).strip()
            elif "query" in data and str(data["query"]).strip():
                target = str(data["query"]).strip()
            if not target:
                self.send_json({"error": "Укажите index или query для удаления"}, status=400)
                return
            with CHAT_LOCK:
                message = agent.tool_forget(target)
                memory = agent.load_memory()
            self.send_json({"ok": True, "message": message, "memory": memory})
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
            code = 200 if res.get("ok") else 400
            self.send_json({"result": res, "audit": res.get("audit")}, status=code)
            return

        if self.path == "/api/apps/backups/open":
            res = apps_audit.open_backups_folder()
            code = 200 if res.get("ok") else 400
            self.send_json(res, status=code)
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
        with CHAT_LOCK:
            result = agent.run_agent(message, history=CHAT_HISTORY)
        result["memory"] = agent.load_memory()
        self.send_json(result)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), AgentHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"Веб-интерфейс Qwen Agent v2.2 запущен: {url}")
    print("Для остановки нажмите Ctrl+C в этом окне.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
