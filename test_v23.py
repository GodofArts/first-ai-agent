import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import memory_store


class TestSQLiteMemoryStoreV23(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "agent_memory.db"
        self.legacy_json = Path(self.tmp_dir.name) / "memory.json"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_one_time_migration_from_legacy_json_and_no_resurrection(self) -> None:
        self.legacy_json.write_text(
            json.dumps(["Меня зовут Сава", "У меня ноутбук RTX 4050"], ensure_ascii=False),
            encoding="utf-8",
        )
        facts = memory_store.list_facts(db_path=self.db_path, legacy_json=self.legacy_json)
        self.assertEqual(len(facts), 2)
        cats = {f["content"]: f["category"] for f in facts}
        self.assertEqual(cats["Меня зовут Сава"], "Профиль")
        self.assertEqual(cats["У меня ноутбук RTX 4050"], "Ноутбук")

        # Удаляем все факты — повторное чтение НЕ должно воскрешать старый memory.json
        for f in facts:
            memory_store.delete_fact_by_id(int(f["id"]), db_path=self.db_path, legacy_json=self.legacy_json)
        self.assertEqual(memory_store.list_facts(db_path=self.db_path, legacy_json=self.legacy_json), [])

    def test_refresh_laptop_profile_is_idempotent(self) -> None:
        fake_metrics = {
            "os": "Windows 11",
            "cpu_cores": 16,
            "ram": {"total_gb": 15.3},
            "disks": [{"drive": "C:\\", "free_gb": 130.0, "total_gb": 454.6}],
        }
        fake_gpu = {"name": "NVIDIA GeForce RTX 4050 Laptop GPU", "vram_total_mb": 6141}

        res1 = memory_store.refresh_laptop_profile(
            db_path=self.db_path, legacy_json=None, metrics=fake_metrics, gpu_info=fake_gpu
        )
        res2 = memory_store.refresh_laptop_profile(
            db_path=self.db_path, legacy_json=None, metrics=fake_metrics, gpu_info=fake_gpu
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(len(res1["facts"]), len(res2["facts"]))
        self.assertTrue(all(f["category"] == "Ноутбук" for f in res2["facts"]))
        self.assertTrue(any("RTX 4050" in str(f["content"]) for f in res2["facts"]))

    def test_sessions_persistence_and_cyrillic_search(self) -> None:
        sess = memory_store.create_session(source="web", db_path=self.db_path, legacy_json=None)
        sid = int(sess["id"])
        memory_store.append_turn(
            sid,
            "Почему игра South Park весит 1.3 ТБ?",
            "Это призрачная запись в реестре Windows с битым полем EstimatedSize.",
            trace="[ollama] apps_audit",
            db_path=self.db_path,
            legacy_json=None,
        )
        memory_store.add_fact("Мой главный проект — Крепкий Орешек", category="Проекты", db_path=self.db_path, legacy_json=None)

        # Проверяем авто-заголовок и сохранение сообщений
        loaded_sess = memory_store.get_session(sid, db_path=self.db_path, legacy_json=None)
        assert loaded_sess is not None
        self.assertIn("South Park", str(loaded_sess["title"]))
        msgs = memory_store.get_session_messages(sid, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(msgs), 2)

        # Поиск по русским словам в другом регистре и по части слова ("призрачн" -> "призрачная")
        res_cyr = memory_store.search_history("ПРИЗРАЧН", db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(res_cyr["messages"]), 1)
        self.assertIn("EstimatedSize", str(res_cyr["messages"][0]["content"]))

        res_fact = memory_store.search_history("орешек", db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(res_fact["facts"]), 1)

        # Удаление сессии каскадно очищает сообщения и FTS
        self.assertTrue(memory_store.delete_session(sid, db_path=self.db_path, legacy_json=None))
        self.assertEqual(memory_store.get_session_messages(sid, db_path=self.db_path, legacy_json=None), [])
        res_after = memory_store.search_history("South Park", db_path=self.db_path, legacy_json=None)
        self.assertEqual(res_after["messages"], [])

    def test_agent_search_history_tool_and_rules_router(self) -> None:
        self.assertIn("search_history", agent.TOOLS)
        self.assertIn("search_history", agent.ROUTER_JSON_SCHEMA["properties"]["action"]["enum"])
        action, arg = agent.choose_action_rules("Найди в истории про South Park")
        self.assertEqual(action, "search_history")
        self.assertEqual(arg, "South Park")

        with patch.object(agent, "MEMORY_FILE", self.legacy_json):
            agent.tool_remember("Я живу в Череповце")
            out = agent.tool_search_history("череповце")
            self.assertIn("Череповце", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
