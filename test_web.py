import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import agent
import organizer
import pc_diag
import web


class TestWebInterface(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_patcher = patch.object(agent, "MEMORY_FILE", Path(self.tmp_dir.name) / "memory.json")
        self.mem_patcher.start()
        web.CHAT_HISTORY.clear()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.AgentHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.mem_patcher.stop()
        self.tmp_dir.cleanup()

    def request_json(self, method: str, path: str, payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_index_returns_html(self) -> None:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode("utf-8")
            self.assertIn("Qwen Agent", html)

    def test_memory_endpoint_returns_list(self) -> None:
        agent.tool_remember("Тестовый факт")
        status, data = self.request_json("GET", "/api/memory")
        self.assertEqual(status, 200)
        self.assertEqual(data["memory"], ["Тестовый факт"])

    @patch("agent.run_agent")
    def test_chat_endpoint_returns_reply_and_memory(self, mock_run: object) -> None:
        mock_run.return_value = {
            "source": "ollama",
            "thought": "Нужен инструмент calc",
            "action": "calc",
            "observation": "84.0",
            "reply": "Будет 84.",
        }
        status, data = self.request_json("POST", "/api/chat", {"message": "12 * 7"})
        self.assertEqual(status, 200)
        self.assertEqual(data["reply"], "Будет 84.")
        self.assertEqual(data["action"], "calc")
        self.assertIsInstance(data["memory"], list)

    def test_chat_rejects_empty_message(self) -> None:
        status, data = self.request_json("POST", "/api/chat", {"message": "   "})
        self.assertEqual(status, 400)
        self.assertIn("error", data)

    def test_clear_resets_history(self) -> None:
        web.CHAT_HISTORY.append({"role": "user", "content": "привет"})
        status, data = self.request_json("POST", "/api/clear")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(web.CHAT_HISTORY, [])

    def test_memory_delete_endpoint(self) -> None:
        agent.tool_remember("Первый факт")
        agent.tool_remember("Второй факт")
        status, data = self.request_json("POST", "/api/memory/delete", {"index": 1})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["memory"], ["Второй факт"])

        bad_status, bad_data = self.request_json("POST", "/api/memory/delete", {})
        self.assertEqual(bad_status, 400)
        self.assertIn("error", bad_data)

    @patch("pc_diag.collect_diagnostics")
    def test_diagnostics_and_advice_endpoints(self, mock_diag: object) -> None:
        fake_snap = {
            "timestamp": "2026-12-15 17:00:00",
            "sysinfo": {"os": "Windows 11", "cpu_cores": 16, "cpu_percent": 4.0, "ram": {"total_gb": 16.0, "used_gb": 8.0, "avail_gb": 8.0, "percent": 50.0}, "disks": []},
            "gpu": None,
            "ollama_runtime": {"online": False, "models": []},
            "power_scheme": "Сбалансированная",
            "top_processes": [],
            "startup_items": [],
            "temp_summary": {"size_mb": 10.0, "files": 5, "partial": False},
            "alerts": [],
            "delta": None,
        }
        mock_diag.return_value = fake_snap
        status, data = self.request_json("GET", "/api/diagnostics")
        self.assertEqual(status, 200)
        self.assertEqual(data["diagnostics"]["power_scheme"], "Сбалансированная")

        with patch("agent.advise_performance_llm", return_value={"source": "ollama", "advice": "Всё отлично!"}):
            st2, d2 = self.request_json("POST", "/api/diagnostics/advice", {"snapshot": fake_snap})
            self.assertEqual(st2, 200)
            self.assertEqual(d2["advice"], "Всё отлично!")

    def test_sort_plan_apply_and_undo_endpoints(self) -> None:
        folder = Path(self.tmp_dir.name) / "WebSortBox"
        folder.mkdir()
        (folder / "doc.pdf").write_text("pdf", encoding="utf-8")
        plan_file = Path(self.tmp_dir.name) / "plan.json"
        undo_file = Path(self.tmp_dir.name) / "undo.json"

        with (
            patch.object(organizer, "PENDING_PLAN_FILE", plan_file),
            patch.object(organizer, "UNDO_LOG_FILE", undo_file),
            patch.object(organizer, "BLOCKED_DIR_NAMES", organizer.BLOCKED_DIR_NAMES - {"appdata"}),
        ):
            st1, d1 = self.request_json("POST", "/api/sort/plan", {"folder": str(folder)})
            self.assertEqual(st1, 200)
            self.assertEqual(d1["plan"]["total_files"], 1)

            st2, d2 = self.request_json("POST", "/api/sort/apply")
            self.assertEqual(st2, 200)
            self.assertEqual(d2["result"]["moved_count"], 1)
            self.assertTrue((folder / "Документы" / "doc.pdf").exists())

            st3, d3 = self.request_json("POST", "/api/sort/undo")
            self.assertEqual(st3, 200)
            self.assertEqual(d3["result"]["restored_count"], 1)
            self.assertTrue((folder / "doc.pdf").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
