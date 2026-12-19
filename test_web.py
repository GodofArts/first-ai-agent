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
import apps_audit
import organizer
import pc_diag
import rag_store
import web


class TestWebInterface(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_patcher = patch.object(agent, "MEMORY_FILE", Path(self.tmp_dir.name) / "memory.json")
        self.ollama_patcher = patch.object(agent, "OLLAMA_URL", "http://127.0.0.1:1/api/chat")
        self.rag_ollama_patcher = patch.object(rag_store, "OLLAMA_BASE_URL", "http://127.0.0.1:1")
        self.mem_patcher.start()
        self.ollama_patcher.start()
        self.rag_ollama_patcher.start()
        web.CHAT_HISTORY.clear()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.AgentHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.rag_ollama_patcher.stop()
        self.ollama_patcher.stop()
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

    def test_apps_endpoints(self) -> None:
        fake_audit = {
            "scanned_at": "2026-12-15 18:10:00",
            "system_disk_gb": 454.6,
            "total_apps": 2,
            "ghost_count": 1,
            "anomaly_count": 1,
            "protected_count": 1,
            "live_count": 1,
            "declared_total_gb": 1328.5,
            "anomaly_declared_gb": 1328.0,
            "realistic_total_gb": 0.5,
            "warnings": [],
            "backups_dir": str(Path(self.tmp_dir.name) / "reg_backups"),
            "recent_cleanups": [],
            "apps": [
                {
                    "id": "HKLM32::SouthPark_is1",
                    "scope": "HKLM32",
                    "subkey": "SouthPark_is1",
                    "full_reg_path": r"HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\SouthPark_is1",
                    "requires_uac": True,
                    "name": "South Park",
                    "publisher": "dixen18",
                    "version": "",
                    "install_date": "",
                    "size_kb": 1392508928,
                    "size_gb": 1328.0,
                    "size_anomaly": True,
                    "install_location": r"C:\Games\South Park",
                    "uninstall_exe": r"C:\Games\South Park\unins000.exe",
                    "loc_exists": False,
                    "exe_exists": False,
                    "status": "ghost",
                    "status_label": "Призрак",
                    "can_clean": True,
                    "reason": "Папка установки и деинсталлятор отсутствуют на диске",
                }
            ],
        }
        with patch("apps_audit.collect_apps_audit", return_value=fake_audit):
            st, data = self.request_json("GET", "/api/apps")
            self.assertEqual(st, 200)
            self.assertEqual(data["audit"]["ghost_count"], 1)

            st_prev, d_prev = self.request_json("POST", "/api/apps/clean/preview", {"ids": ["HKLM32::SouthPark_is1"]})
            self.assertEqual(st_prev, 200)
            self.assertTrue(d_prev["preview"]["ok"])
            self.assertTrue(d_prev["preview"]["requires_uac"])

            st_bad, _ = self.request_json("POST", "/api/apps/clean/preview", {"ids": []})
            self.assertEqual(st_bad, 400)

        with patch("agent.advise_apps_llm", return_value={"source": "ollama", "advice": "Очисти призрака South Park."}):
            st_adv, d_adv = self.request_json("POST", "/api/apps/advice", {"audit": fake_audit})
            self.assertEqual(st_adv, 200)
            self.assertIn("South Park", d_adv["advice"])

        fake_exec = {"ok": True, "deleted_count": 1, "message": "Удалено 1", "audit": fake_audit}
        with patch("apps_audit.execute_ghost_cleanup", return_value=fake_exec):
            st_ex, d_ex = self.request_json("POST", "/api/apps/clean/execute", {"ids": ["HKLM32::SouthPark_is1"]})
            self.assertEqual(st_ex, 200)
            self.assertEqual(d_ex["result"]["deleted_count"], 1)

    @patch("agent.run_agent")
    def test_sessions_and_categorized_memory_endpoints(self, mock_run: object) -> None:
        mock_run.return_value = {
            "source": "ollama",
            "thought": "Инструмент не нужен",
            "action": "answer",
            "observation": "-",
            "reply": "Запомнил разговор про Череповец.",
            "steps": [],
        }
        st_new, d_new = self.request_json("POST", "/api/sessions", {})
        self.assertEqual(st_new, 200)
        sid = d_new["session"]["id"]

        st_chat, d_chat = self.request_json("POST", "/api/chat", {"message": "Привет из Череповца", "session_id": sid})
        self.assertEqual(st_chat, 200)
        self.assertEqual(d_chat["session_id"], sid)
        self.assertIn("Череповца", d_chat["session_title"])

        st_msgs, d_msgs = self.request_json("GET", f"/api/sessions/{sid}")
        self.assertEqual(st_msgs, 200)
        self.assertEqual(len(d_msgs["messages"]), 2)

        st_q, d_q = self.request_json("GET", "/api/sessions?q=%D1%87%D0%B5%D1%80%D0%B5%D0%BF%D0%BE%D0%B2")
        self.assertEqual(st_q, 200)
        self.assertEqual(len(d_q["sessions"]), 1)

        st_add, d_add = self.request_json("POST", "/api/memory/add", {"content": "Мой проект Крепкий Орешек", "category": "Проекты"})
        self.assertEqual(st_add, 200)
        self.assertTrue(d_add["created"])
        fact_id = d_add["fact"]["id"]
        self.assertEqual(d_add["fact"]["category"], "Проекты")

        with (
            patch("tools.get_system_metrics_dict", return_value={"os": "Windows 11", "cpu_cores": 16, "ram": {"total_gb": 16.0}, "disks": []}),
            patch("pc_diag.get_gpu_info", return_value={"name": "RTX 4050", "vram_total_mb": 6141}),
        ):
            st_lp, d_lp = self.request_json("POST", "/api/memory/laptop-profile")
            self.assertEqual(st_lp, 200)
            self.assertTrue(any("RTX 4050" in f["content"] for f in d_lp["facts"]))

        st_del_f, _ = self.request_json("POST", "/api/memory/delete", {"id": fact_id})
        self.assertEqual(st_del_f, 200)

        st_del_s, d_del_s = self.request_json("POST", "/api/sessions/delete", {"id": sid})
        self.assertEqual(st_del_s, 200)
        self.assertEqual(d_del_s["sessions"], [])

    def test_rag_endpoints_and_rag_only_chat(self) -> None:
        docs_dir = Path(self.tmp_dir.name) / "web_docs"
        docs_dir.mkdir()
        (docs_dir / "notes.md").write_text(
            "# Локальный ИИ\nНаш ноутбук оснащён видеокартой RTX 4050 с 6 ГБ VRAM.\n",
            encoding="utf-8",
        )
        junk_dir = docs_dir / "JunkBox"
        junk_dir.mkdir()
        (junk_dir / "noise.txt").write_text("Шум из папки JunkBox.\n", encoding="utf-8")

        with patch.object(rag_store, "CUSTOM_SCAN_ROOTS", [docs_dir]):
            st_idx, d_idx = self.request_json("POST", "/api/rag/reindex", {"with_embeddings": False})
            self.assertEqual(st_idx, 200)
            self.assertEqual(d_idx["result"]["indexed"], 2)
            self.assertEqual(d_idx["status"]["files_count"], 2)

            # Добавляем JunkBox в чёрный список — файл сразу вычищается из индекса
            st_add, d_add = self.request_json("POST", "/api/rag/blacklist/add", {"pattern": "JunkBox"})
            self.assertEqual(st_add, 200)
            self.assertEqual(d_add["result"]["purged_files"], 1)
            self.assertEqual(d_add["status"]["files_count"], 1)
            rule_id = d_add["result"]["rule"]["id"]

            # Точный поиск и проверка отсутствия ложных срабатываний на абракадабру
            st_s, d_s = self.request_json("POST", "/api/rag/search", {"query": "видеокартой RTX 4050"})
            self.assertEqual(st_s, 200)
            self.assertEqual(len(d_s["search"]["results"]), 1)
            self.assertEqual(d_s["search"]["results"][0]["rel_path"], "notes.md")

            fake_token = "-".join(["sk", "ant", "api03", "8YqkEbbaFLTgjt"])
            st_bad, d_bad = self.request_json("POST", "/api/rag/search", {"query": fake_token})
            self.assertEqual(st_bad, 200)
            self.assertEqual(d_bad["search"]["results"], [])

            # Чат в строгом режиме rag_only=True
            with patch(
                "agent.synthesize_rag_reply_llm",
                return_value="Установлена RTX 4050 с 6 ГБ VRAM [notes.md:1-2].",
            ):
                st_c, d_c = self.request_json("POST", "/api/chat", {"message": "видеокарта RTX 4050", "rag_only": True})
                self.assertEqual(st_c, 200)
                self.assertTrue(d_c["rag_only"])
                self.assertEqual(len(d_c["sources"]), 1)
                self.assertIn("RTX 4050", d_c["reply"])

            # Удаление правила из чёрного списка
            st_del, d_del = self.request_json("POST", "/api/rag/blacklist/delete", {"id": rule_id})
            self.assertEqual(st_del, 200)
            self.assertEqual(d_del["status"]["user_blacklist"], [])

    def test_v25_cortex_lesson_promote_and_specialist_chat(self) -> None:
        st_m, d_m = self.request_json("GET", "/api/memory")
        self.assertEqual(st_m, 200)
        self.assertIn("specialists", d_m)
        self.assertGreaterEqual(len(d_m["specialists"]), 5)

        # Записываем урок через /api/memory/lesson
        st_l, d_l = self.request_json(
            "POST", "/api/memory/lesson", {"content": "Всегда проверяй температуру GPU", "scope": "pc"}
        )
        self.assertEqual(st_l, 200)
        self.assertEqual(d_l["fact"]["layer"], "lesson")
        self.assertEqual(d_l["fact"]["scope"], "pc")

        # Добавляем заметку и повышаем её до Ядра через /api/memory/promote
        st_a, d_a = self.request_json(
            "POST", "/api/memory/add", {"content": "Важная временная заметка", "layer": "note", "scope": "all"}
        )
        self.assertEqual(st_a, 200)
        fid = d_a["fact"]["id"]
        self.assertEqual(d_a["fact"]["layer"], "note")

        st_p, d_p = self.request_json("POST", "/api/memory/promote", {"id": fid, "action": "core"})
        self.assertEqual(st_p, 200)
        self.assertEqual(d_p["fact"]["layer"], "core")

        # Чат с явным выбором специалиста и включённым Авто-критиком
        with patch(
            "agent.run_agent",
            return_value={
                "source": "ollama",
                "thought": "[Системный инженер] Нужен инструмент sysinfo",
                "action": "sysinfo",
                "observation": "Windows 11",
                "reply": "Система работает на Windows 11.",
                "steps": [{"step": 1, "action": "sysinfo", "arg": "", "observation": "Windows 11"}],
                "specialist": {"id": "pc", "name": "Системный инженер", "short": "ПК", "route_reason": "manual"},
                "critic": {"status": "ok", "issue": ""},
                "memory_slice_count": 2,
            },
        ) as mock_run:
            st_c, d_c = self.request_json("POST", "/api/chat", {"message": "Статус ПК", "specialist": "pc"})
            self.assertEqual(st_c, 200)
            self.assertEqual(d_c["specialist"]["id"], "pc")
            self.assertEqual(d_c["critic"]["status"], "ok")
            self.assertIn("Системный инженер", d_c["trace"])
            _, kwargs = mock_run.call_args
            self.assertEqual(kwargs.get("specialist"), "pc")
            self.assertTrue(kwargs.get("enable_critic"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
