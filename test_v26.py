import base64
import datetime
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import agent
import guardian
import memory_store
import rag_store
import web


class TestGuardianAndObservability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_v26.db"
        memory_store.init_db(self.db_path, legacy_json=None)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_guardian_event_dedup_cooldown_escalation_and_resolve(self) -> None:
        ev1, notify1 = memory_store.record_guardian_event(
            event_type="gpu_temp",
            dedup_key="gpu_temp",
            title="Повышенная температура GPU: 85 °C",
            details="RTX 4050: 85 °C",
            severity="warn",
            cooldown_minutes=60,
            db_path=self.db_path,
            legacy_json=None,
        )
        self.assertTrue(notify1)
        self.assertEqual(ev1["severity"], "warn")

        # Повторное событие в рамках cooldown не должно спамить уведомлением
        ev2, notify2 = memory_store.record_guardian_event(
            event_type="gpu_temp",
            dedup_key="gpu_temp",
            title="Повышенная температура GPU: 86 °C",
            details="RTX 4050: 86 °C",
            severity="warn",
            cooldown_minutes=60,
            db_path=self.db_path,
            legacy_json=None,
        )
        self.assertFalse(notify2)
        self.assertEqual(ev2["id"], ev1["id"])

        # Эскалация warn -> critical должна пробить cooldown и уведомить
        ev3, notify3 = memory_store.record_guardian_event(
            event_type="gpu_temp",
            dedup_key="gpu_temp",
            title="Критическая температура GPU: 92 °C",
            details="RTX 4050: 92 °C",
            severity="critical",
            cooldown_minutes=60,
            db_path=self.db_path,
            legacy_json=None,
        )
        self.assertTrue(notify3)
        self.assertEqual(ev3["severity"], "critical")

        # Снятие тревоги при нормализации температуры
        resolved_cnt = memory_store.resolve_guardian_events("gpu_temp", db_path=self.db_path, legacy_json=None)
        self.assertEqual(resolved_cnt, 1)
        active = memory_store.list_guardian_events(only_active=True, db_path=self.db_path, legacy_json=None)
        self.assertEqual(active, [])

    def test_evaluate_checks_silent_ghosts_vs_detected_ghosts(self) -> None:
        calm_health = {
            "timestamp": "2026-12-19 21:00:00",
            "gpu": {"name": "RTX 4050", "temp_c": 52.0, "vram_used_mb": 1200, "vram_total_mb": 6141, "util_percent": 5},
            "sysinfo": {
                "ram": {"used_gb": 7.0, "total_gb": 15.3, "avail_gb": 8.3, "percent": 45.8},
                "disks": [{"drive": "C:\\", "free_gb": 180.0, "total_gb": 475.0, "used_percent": 62.1}],
            },
            "power": {"on_battery": False, "battery_percent": 100, "label": "От сети (100%)"},
        }
        zero_ghosts = {"timestamp": "2026-12-19 21:00:00", "ghost_count": 0, "ghosts": [], "total_apps": 40, "is_admin": False}
        triggered, ok_keys = guardian.evaluate_checks(
            health=calm_health,
            temp_summary={"path": "C:\\Temp", "size_mb": 120.0, "files": 50},
            ghost_info=zero_ghosts,
        )
        self.assertEqual(triggered, [])
        self.assertIn("ghost_apps", ok_keys)
        self.assertEqual(guardian.format_silent_ghosts_notice(zero_ghosts), "")

        one_ghost = {
            "timestamp": "2026-12-19 21:05:00",
            "ghost_count": 1,
            "ghosts": [
                {
                    "id": "HKLM32:SouthPark",
                    "name": "South Park Ghost",
                    "size_gb": 1300.0,
                    "reason": "Папка установки отсутствует на диске",
                    "status": "ghost",
                    "can_clean": True,
                }
            ],
            "total_apps": 41,
            "is_admin": False,
        }
        triggered2, _ = guardian.evaluate_checks(health=calm_health, ghost_info=one_ghost)
        self.assertEqual(len(triggered2), 1)
        self.assertEqual(triggered2[0]["dedup_key"], "ghost_apps")
        notice = guardian.format_silent_ghosts_notice(one_ghost)
        self.assertIn("South Park Ghost", notice)
        self.assertIn(".reg-бэкапом", notice)

    def test_guardian_service_toast_and_auto_resolve_on_clean(self) -> None:
        toasts: list[tuple[str, str]] = []
        state = {"ghosts": 1, "gpu_temp": 86.0}

        def fake_health() -> dict[str, object]:
            return {
                "timestamp": "2026-12-19 21:10:00",
                "gpu": {"name": "RTX 4050", "temp_c": state["gpu_temp"], "vram_used_mb": 2000, "vram_total_mb": 6141, "util_percent": 40},
                "sysinfo": {
                    "ram": {"used_gb": 8.0, "total_gb": 15.3, "avail_gb": 7.3, "percent": 52.0},
                    "disks": [{"drive": "C:\\", "free_gb": 150.0, "total_gb": 475.0, "used_percent": 68.0}],
                },
                "power": {"on_battery": True, "battery_percent": 65, "label": "От батареи (65%)"},
            }

        def fake_ghosts() -> dict[str, object]:
            if state["ghosts"] == 0:
                return {"timestamp": "2026-12-19 21:15:00", "ghost_count": 0, "ghosts": [], "total_apps": 10, "is_admin": False}
            return {
                "timestamp": "2026-12-19 21:10:00",
                "ghost_count": 1,
                "ghosts": [{"id": "HKCU:OldGame", "name": "Old Ghost Game", "status": "ghost", "can_clean": True}],
                "total_apps": 11,
                "is_admin": False,
            }

        svc = guardian.GuardianService(
            db_paths_provider=lambda: (self.db_path, None),
            health_collector=fake_health,
            temp_collector=lambda: {"path": "C:\\Temp", "size_mb": 50.0, "files": 10},
            ghosts_collector=fake_ghosts,
            toast_sender=lambda t, m: (toasts.append((t, m)) or True),
            cooldown_minutes=60,
        )

        st1 = svc.run_check_now(include_health=True, include_temp=True, include_ghosts=True, notify=True)
        self.assertEqual(st1["active_count"], 2)
        self.assertEqual(st1["ghost_count"], 1)
        self.assertEqual(st1["intervals_min"]["health"], 15)  # режим батареи!
        self.assertEqual(len(toasts), 1)

        # Повторный запуск в пределах cooldown -> новых Toast быть не должно
        svc.run_check_now(include_health=True, include_temp=True, include_ghosts=True, notify=True)
        self.assertEqual(len(toasts), 1)

        # Проблемы устранены -> тревоги автоматически снимаются
        state["ghosts"] = 0
        state["gpu_temp"] = 50.0
        st2 = svc.run_check_now(include_health=True, include_temp=True, include_ghosts=True, notify=True)
        self.assertEqual(st2["active_count"], 0)
        self.assertEqual(st2["ghost_count"], 0)

    def test_toast_command_encodes_russian_in_utf16le(self) -> None:
        cmd = guardian.build_windows_toast_command("Qwen Agent · Перегрев", "Температура GPU 88 °C")
        self.assertEqual(cmd[0], "powershell")
        self.assertIn("-EncodedCommand", cmd)
        decoded = base64.b64decode(cmd[-1]).decode("utf-16le")
        self.assertIn("Перегрев", decoded)
        self.assertIn("Температура GPU 88 °C", decoded)

    def test_observability_runs_and_30_day_pruning(self) -> None:
        memory_store.record_agent_run(
            session_id=None,
            source="ollama",
            specialist_id="pc",
            specialist_name="Системный инженер",
            critic_status="ok",
            steps_count=1,
            latency_ms=1450,
            db_path=self.db_path,
            legacy_json=None,
        )
        memory_store.record_agent_run(
            session_id=None,
            source="rules",
            specialist_id="general",
            specialist_name="Общий помощник",
            critic_status="code_only",
            steps_count=0,
            latency_ms=250,
            error_text="Ollama offline",
            db_path=self.db_path,
            legacy_json=None,
        )
        # Искусственно состарим первую запись на 45 дней и проверим автоочистку
        old_dt = (datetime.datetime.now() - datetime.timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE agent_runs SET created_at = ? WHERE id = 1", (old_dt,))
            conn.commit()
        finally:
            conn.close()

        pruned = memory_store.prune_observability(days=30, db_path=self.db_path, legacy_json=None)
        self.assertEqual(pruned["deleted_runs"], 1)

        obs = memory_store.get_observability_summary(days=30, db_path=self.db_path, legacy_json=None)
        self.assertEqual(obs["total_runs"], 1)
        self.assertEqual(obs["fallback_or_error_runs"], 1)
        self.assertEqual(obs["critic_code_only"], 1)

    def test_tool_perf_silent_when_zero_ghosts_and_warns_when_found(self) -> None:
        fake_snap = {
            "timestamp": "2026-12-19 21:20:00",
            "sysinfo": {"os": "Windows 11", "cpu_cores": 16, "cpu_percent": 12.0, "ram": None, "disks": []},
            "gpu": None,
            "ollama_runtime": {"online": False, "models": []},
            "power_scheme": "Balanced",
            "top_processes": [],
            "startup_items": [],
            "temp_summary": {"path": "C:\\Temp", "size_mb": 10.0, "files": 2, "partial": False},
            "alerts": [],
            "delta": None,
        }
        with mock.patch("agent.pc_diag.collect_diagnostics", return_value=fake_snap):
            with mock.patch("agent._collect_silent_ghosts", return_value={"ghost_count": 0, "ghosts": []}):
                out_clean = agent.tool_perf("")
            self.assertNotIn("призрак", out_clean.lower())

            with mock.patch(
                "agent._collect_silent_ghosts",
                return_value={
                    "ghost_count": 1,
                    "ghosts": [{"name": "GhostCraft", "size_gb": 42.0, "reason": "папка отсутствует"}],
                },
            ):
                out_ghost = agent.tool_perf("")
            self.assertIn("GhostCraft", out_ghost)
            self.assertIn(".reg-бэкапом", out_ghost)


class TestWebV26Endpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_memory = agent.MEMORY_FILE
        self.orig_ollama_url = agent.OLLAMA_URL
        self.orig_rag_ollama = rag_store.OLLAMA_BASE_URL
        self.orig_guardian = web.GUARDIAN

        agent.MEMORY_FILE = Path(self.tmp_dir.name) / "web_v26_memory.json"
        agent.OLLAMA_URL = "http://127.0.0.1:1/api/chat"
        rag_store.OLLAMA_BASE_URL = "http://127.0.0.1:1"

        self.toasts: list[tuple[str, str]] = []
        web.GUARDIAN = guardian.GuardianService(
            db_paths_provider=agent._db_paths,
            health_collector=lambda: {
                "timestamp": "2026-12-19 21:30:00",
                "gpu": {"name": "RTX 4050", "temp_c": 51.0, "vram_used_mb": 800, "vram_total_mb": 6141, "util_percent": 3},
                "sysinfo": {
                    "ram": {"used_gb": 6.5, "total_gb": 15.3, "avail_gb": 8.8, "percent": 42.5},
                    "disks": [{"drive": "C:\\", "free_gb": 190.0, "total_gb": 475.0, "used_percent": 60.0}],
                },
                "power": {"on_battery": False, "battery_percent": 100, "label": "От сети (100%)"},
            },
            temp_collector=lambda: {"path": "C:\\Temp", "size_mb": 40.0, "files": 12},
            ghosts_collector=lambda: {"timestamp": "2026-12-19 21:30:00", "ghost_count": 0, "ghosts": [], "total_apps": 25, "is_admin": False},
            toast_sender=lambda t, m: (self.toasts.append((t, m)) or True),
        )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.AgentHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        web.GUARDIAN = self.orig_guardian
        agent.MEMORY_FILE = self.orig_memory
        agent.OLLAMA_URL = self.orig_ollama_url
        rag_store.OLLAMA_BASE_URL = self.orig_rag_ollama
        self.tmp_dir.cleanup()

    def _request_json(self, method: str, path: str, payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"} if data is not None else {},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_guardian_observability_and_three_tab_ui(self) -> None:
        # 1. HTML содержит ровно 3 чистые вкладки и не содержит старой вкладки tab-apps
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn("ПК и порядок", html)
        self.assertIn("Хранитель дома", html)
        self.assertIn("all-apps-details", html)
        self.assertIn("trace-details", html)
        self.assertNotIn('id="tab-apps"', html)

        # 2. Ручная проверка Хранителя
        code, chk = self._request_json("POST", "/api/guardian/check", {"include_temp": True, "include_ghosts": True})
        self.assertEqual(code, 200)
        self.assertEqual(chk["guardian"]["active_count"], 0)
        self.assertEqual(chk["guardian"]["ghost_count"], 0)
        self.assertEqual(self.toasts, [])

        # 3. Переключение настроек Хранителя
        code, stg = self._request_json("POST", "/api/guardian/settings", {"enabled": False, "toast_enabled": False})
        self.assertEqual(code, 200)
        self.assertFalse(stg["guardian"]["enabled"])
        self.assertFalse(stg["guardian"]["toast_enabled"])

        # 4. Запрос в чат автоматически пишет метрику в agent_runs (/api/observability)
        code, chat = self._request_json("POST", "/api/chat", {"message": "посчитай 15 * 4"})
        self.assertEqual(code, 200)
        self.assertIn("latency_ms", chat)

        code, obs_resp = self._request_json("GET", "/api/observability")
        self.assertEqual(code, 200)
        obs = obs_resp["observability"]
        self.assertGreaterEqual(obs["total_runs"], 1)
        self.assertEqual(obs["recent_runs"][0]["specialist_id"], "general")


if __name__ == "__main__":
    unittest.main()
