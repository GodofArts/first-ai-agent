import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import agent
import organizer
import pc_diag


class TestOrganizerV21(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.plan_file = self.root / "sort_plan.json"
        self.undo_file = self.root / "sort_undo.json"
        self.sandbox_folder = self.root / "MyDownloads"
        self.sandbox_folder.mkdir()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_blacklist_blocks_dangerous_paths(self) -> None:
        # Корень диска
        ok_root, _ = organizer.is_folder_allowed_for_sort(Path("C:/"))
        self.assertFalse(ok_root)

        # Рабочая папка проектов C:\dev\Antigravity
        ok_ws, _ = organizer.is_folder_allowed_for_sort(agent.WORKSPACE_DIR)
        self.assertFalse(ok_ws)

        # Защищённые сегменты: MSI, AMD, Windows, project_clients, AppData
        for name in ("Windows", "MSI", "AMD", "project_clients", "AppData"):
            d = self.root / name
            d.mkdir(exist_ok=True)
            ok, msg = organizer.is_folder_allowed_for_sort(d)
            self.assertFalse(ok, f"Ожидался отказ для {name}")
            self.assertIn("Отказ безопасности", msg)

        # Папка с .git внутри
        git_repo = self.root / "SomeRepo"
        (git_repo / ".git").mkdir(parents=True)
        ok_git, _ = organizer.is_folder_allowed_for_sort(git_repo)
        self.assertFalse(ok_git)

    def test_full_cycle_dry_run_apply_collision_and_undo(self) -> None:
        # Создаём файлы разных категорий + защищённые ярлыки/подпапки
        (self.sandbox_folder / "report.pdf").write_text("pdf", encoding="utf-8")
        (self.sandbox_folder / "sales.xlsx").write_text("xlsx", encoding="utf-8")
        (self.sandbox_folder / "photo.png").write_text("png", encoding="utf-8")
        (self.sandbox_folder / "archive.zip").write_text("zip", encoding="utf-8")
        (self.sandbox_folder / "script.py").write_text("print(1)", encoding="utf-8")
        (self.sandbox_folder / "setup.exe").write_text("exe", encoding="utf-8")
        (self.sandbox_folder / "unknown.xyz").write_text("other", encoding="utf-8")
        # Эти файлы НЕ должны трогаться
        (self.sandbox_folder / "Qwen Agent.lnk").write_text("lnk", encoding="utf-8")
        (self.sandbox_folder / "desktop.ini").write_text("ini", encoding="utf-8")
        (self.sandbox_folder / "file.crdownload").write_text("part", encoding="utf-8")
        sub = self.sandbox_folder / "KeepSubfolder"
        sub.mkdir()
        (sub / "inside.txt").write_text("keep", encoding="utf-8")

        # Заранее создаём коллизию имени в папке Документы
        docs_dir = self.sandbox_folder / "Документы"
        docs_dir.mkdir()
        (docs_dir / "report.pdf").write_text("EXISTING_OLD_REPORT", encoding="utf-8")

        # 1. Dry-run: план строится, файлы НЕ перемещаются
        # (tempfile на Windows лежит в AppData\Local\Temp, поэтому в этом тесте снимаем только блокировку appdata;
        # сама блокировка AppData отдельно проверена в test_blacklist_blocks_dangerous_paths)
        with patch.object(organizer, "BLOCKED_DIR_NAMES", organizer.BLOCKED_DIR_NAMES - {"appdata"}):
            plan = organizer.build_sort_plan(str(self.sandbox_folder), plan_file=self.plan_file)
            self.assertTrue(plan["ok"], plan.get("error"))
            self.assertEqual(plan["total_files"], 7)
            self.assertEqual(plan["skipped_count"], 3)
            self.assertTrue((self.sandbox_folder / "report.pdf").exists())
            self.assertTrue((self.sandbox_folder / "photo.png").exists())

            # 2. Apply: файлы разложены, коллизия переименована в report (2).pdf, ярлыки и подпапка на месте
            applied = organizer.apply_sort_plan(plan_file=self.plan_file, undo_file=self.undo_file)
            self.assertTrue(applied["ok"], applied.get("error"))
            self.assertEqual(applied["moved_count"], 7)
            self.assertFalse(self.plan_file.exists())
            self.assertTrue(self.undo_file.exists())

            # Существующий файл не перезаписан!
            self.assertEqual((docs_dir / "report.pdf").read_text(encoding="utf-8"), "EXISTING_OLD_REPORT")
            self.assertTrue((docs_dir / "report (2).pdf").exists())
            self.assertTrue((self.sandbox_folder / "Таблицы" / "sales.xlsx").exists())
            self.assertTrue((self.sandbox_folder / "Картинки" / "photo.png").exists())
            self.assertTrue((self.sandbox_folder / "Архивы" / "archive.zip").exists())
            self.assertTrue((self.sandbox_folder / "Код" / "script.py").exists())
            self.assertTrue((self.sandbox_folder / "Установщики" / "setup.exe").exists())
            self.assertTrue((self.sandbox_folder / "Другое" / "unknown.xyz").exists())

            # Ярлыки и подпапка не тронуты
            self.assertTrue((self.sandbox_folder / "Qwen Agent.lnk").exists())
            self.assertTrue((self.sandbox_folder / "desktop.ini").exists())
            self.assertTrue((self.sandbox_folder / "file.crdownload").exists())
            self.assertTrue((sub / "inside.txt").exists())

            # 3. Undo: всё возвращается назад, пустые созданные папки удаляются, а Документы (непустая!) остаётся
            undone = organizer.undo_last_sort(undo_file=self.undo_file)
            self.assertTrue(undone["ok"], undone.get("error"))
            self.assertEqual(undone["restored_count"], 7)
            self.assertFalse(self.undo_file.exists())
            self.assertTrue((self.sandbox_folder / "report.pdf").exists())
            self.assertTrue((self.sandbox_folder / "photo.png").exists())
            self.assertFalse((self.sandbox_folder / "Картинки").exists())
            self.assertTrue((docs_dir / "report.pdf").exists())


class TestPcDiagV21(unittest.TestCase):
    def test_decode_win_bytes_handles_cp866_and_cp1251(self) -> None:
        cp866_raw = "GUID схемы питания: (Сбалансированная)".encode("cp866")
        self.assertIn("Сбалансированная", pc_diag._decode_win_bytes(cp866_raw))
        cp1251_raw = "Высокая производительность".encode("cp1251")
        self.assertIn("производительность", pc_diag._decode_win_bytes(cp1251_raw))

    def test_aggregate_processes_groups_duplicates(self) -> None:
        raw = [
            {"Name": "msedge", "WorkingSet64": 200 * 1024 * 1024, "CPU": 10.5},
            {"Name": "msedge", "WorkingSet64": 300 * 1024 * 1024, "CPU": 5.0},
            {"Name": "python", "WorkingSet64": 100 * 1024 * 1024, "CPU": 1.2},
            {"Name": "Idle", "WorkingSet64": 8192, "CPU": 0},
        ]
        rows = pc_diag.aggregate_processes(raw, limit=5)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "msedge")
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(rows[0]["ram_mb"], 500.0)
        self.assertEqual(rows[0]["cpu_sec"], 15.5)

    def test_alerts_and_history_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hist_file = Path(tmp) / "pc_history.json"
            snap1 = {
                "timestamp": "2026-12-15 10:00:00",
                "sysinfo": {
                    "os": "Windows 11",
                    "cpu_cores": 16,
                    "cpu_percent": 5.0,
                    "ram": {"total_gb": 16.0, "used_gb": 10.0, "avail_gb": 6.0, "percent": 62.5},
                    "disks": [{"drive": "C:\\", "total_gb": 500.0, "free_gb": 150.0, "used_percent": 70.0}],
                },
                "gpu": {"name": "RTX 4050", "vram_used_mb": 3400.0, "vram_total_mb": 6141.0, "vram_percent": 55.4, "util_percent": 10.0, "temp_c": 52.0},
                "ollama_runtime": {"online": True, "models": [{"name": "qwen3.5:4b", "vram_mb": 3300.0, "gpu_percent": 100.0}]},
                "power_scheme": "Сбалансированная",
                "top_processes": [{"name": "msedge", "count": 5, "ram_mb": 1200.0, "cpu_sec": 30.0}],
                "startup_items": [],
                "temp_summary": {"size_mb": 200.0, "files": 100, "partial": False},
            }
            delta1 = pc_diag.record_and_compare_history(snap1, history_file=hist_file)
            self.assertIsNone(delta1)

            snap2 = dict(snap1)
            snap2["timestamp"] = "2026-12-15 12:00:00"
            snap2["sysinfo"] = {
                "os": "Windows 11",
                "cpu_cores": 16,
                "cpu_percent": 20.0,
                "ram": {"total_gb": 16.0, "used_gb": 13.0, "avail_gb": 3.0, "percent": 81.2},
                "disks": [{"drive": "C:\\", "total_gb": 500.0, "free_gb": 146.5, "used_percent": 70.7}],
            }
            snap2["ollama_runtime"] = {
                "online": True,
                "models": [{"name": "qwen3.5:4b", "vram_mb": 2000.0, "gpu_percent": 60.0}],
            }
            alerts = pc_diag.build_alerts(snap2)
            self.assertTrue(any("RAM" in a for a in alerts))
            self.assertTrue(any("60%" in a for a in alerts))

            delta2 = pc_diag.record_and_compare_history(snap2, history_file=hist_file)
            self.assertIsNotNone(delta2)
            self.assertAlmostEqual(float(delta2["ram_delta_pct"]), 18.7, places=1)
            self.assertAlmostEqual(float(delta2["disk_c_delta_gb"]), -3.5, places=1)

            snap2["alerts"] = alerts
            snap2["delta"] = delta2
            text = pc_diag.format_diagnostics_text(snap2)
            self.assertIn("RTX 4050", text)
            self.assertIn("Динамика с прошлого замера", text)

    def test_router_schema_and_sort_plan_not_chainable(self) -> None:
        self.assertNotIn("sort_plan", agent.CHAINABLE_TOOLS)
        enum_actions = agent.ROUTER_JSON_SCHEMA["properties"]["action"]["enum"]
        for expected in ("perf", "sort_plan", "sort_apply", "sort_undo", "find", "done", "answer"):
            self.assertIn(expected, enum_actions)

    @patch("agent.urllib.request.urlopen", side_effect=OSError("offline"))
    def test_advise_performance_fallback(self, _: MagicMock) -> None:
        snap = {
            "timestamp": "2026-12-15 12:00:00",
            "alerts": ["Высокая загрузка RAM (82%)"],
            "top_processes": [{"name": "chrome", "count": 10, "ram_mb": 2500.0, "cpu_sec": 50.0}],
        }
        res = agent.advise_performance_llm(snap)
        self.assertEqual(res["source"], "rules")
        self.assertIn("Высокая загрузка RAM", res["advice"])
        self.assertIn("MSI/AMD", res["advice"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
