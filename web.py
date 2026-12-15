import json
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent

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

    def do_GET(self) -> None:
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
        self.send_json({"error": "Маршрут не найден"}, status=404)

    def do_POST(self) -> None:
        if self.path == "/api/clear":
            with CHAT_LOCK:
                CHAT_HISTORY.clear()
            self.send_json({"ok": True})
            return
        if self.path == "/api/memory/delete":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                data = json.loads(raw) if raw else {}
            except (ValueError, json.JSONDecodeError):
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
        if self.path != "/api/chat":
            self.send_json({"error": "Маршрут не найден"}, status=404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw) if raw else {}
        except (ValueError, json.JSONDecodeError):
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
    print(f"Веб-интерфейс Qwen Agent запущен: {url}")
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
