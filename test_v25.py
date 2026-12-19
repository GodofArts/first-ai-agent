import datetime
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import memory_store
import swarm_router


class TestMicroSwarmAndCortexV25(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "agent_memory.db"
        self.legacy_json = self.root / "memory.json"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_cortex_migration_from_v24_preserves_facts_and_assigns_layers(self) -> None:
        # Имитируем БД из v2.4 без колонок layer/scope/archived
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'Заметки',
                content TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO facts (category, content, source, created_at, updated_at)
            VALUES
                ('Профиль', 'Меня зовут Сава', 'user', '2026-10-01 10:00:00', '2026-10-01 10:00:00'),
                ('Ноутбук', 'Паспорт ноутбука — RTX 4050', 'laptop_profile', '2026-10-01 10:00:00', '2026-10-01 10:00:00'),
                ('Заметки', 'Купить кабель HDMI', 'user', '2026-10-01 10:00:00', '2026-10-01 10:00:00');
            """
        )
        conn.commit()
        conn.close()

        facts = memory_store.list_facts(db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(facts), 3)
        by_text = {str(f["content"]): f for f in facts}
        self.assertEqual(by_text["Меня зовут Сава"]["layer"], "core")
        self.assertEqual(by_text["Паспорт ноутбука — RTX 4050"]["layer"], "core")
        self.assertEqual(by_text["Паспорт ноутбука — RTX 4050"]["scope"], "pc")
        self.assertEqual(by_text["Купить кабель HDMI"]["layer"], "note")

    def test_cortex_decay_promote_refresh_and_specialist_filtering(self) -> None:
        memory_store.add_fact("Меня зовут Сава", category="Профиль", layer="core", scope="all", db_path=self.db_path, legacy_json=None)
        memory_store.add_fact("GPU RTX 4050 6 ГБ", category="Ноутбук", layer="core", scope="pc", db_path=self.db_path, legacy_json=None)
        memory_store.add_fact("Проект Крепкий Орешек", category="Проекты", layer="core", scope="knowledge", db_path=self.db_path, legacy_json=None)
        memory_store.add_lesson("Никогда не удаляй живые игры с битым размером", scope="pc", db_path=self.db_path, legacy_json=None)
        old_note, _, _ = memory_store.add_fact("Временная заметка про тест", category="Заметки", layer="note", scope="all", db_path=self.db_path, legacy_json=None)
        assert old_note is not None

        # Состариваем заметку на 45 дней (> 30 дней) — она должна уйти в затухший архив
        old_dt = (datetime.datetime.now() - datetime.timedelta(days=45)).strftime("%Y-%m-%d %H:%M:%S")
        with memory_store._connect(self.db_path) as conn:
            conn.execute("UPDATE facts SET updated_at = ? WHERE id = ?", (old_dt, int(old_note["id"])))

        # Фильтрация для Системного инженера ('pc'): видит all + pc (активные), НЕ видит knowledge и НЕ видит старую заметку
        pc_slice = memory_store.get_facts_for_specialist("pc", db_path=self.db_path, legacy_json=None)
        pc_texts = [str(f["content"]) for f in pc_slice]
        self.assertIn("Меня зовут Сава", pc_texts)
        self.assertIn("GPU RTX 4050 6 ГБ", pc_texts)
        self.assertIn("Никогда не удаляй живые игры с битым размером", pc_texts)
        self.assertNotIn("Проект Крепкий Орешек", pc_texts)
        self.assertNotIn("Временная заметка про тест", pc_texts)

        # Освежаем заметку -> возвращается в активные; закрепляем в Ядро -> становится вечной
        ok_ref, refreshed = memory_store.refresh_fact(int(old_note["id"]), db_path=self.db_path, legacy_json=None)
        self.assertTrue(ok_ref and refreshed is not None and refreshed["is_active"])

        ok_prom, promoted = memory_store.promote_fact_to_core(int(old_note["id"]), db_path=self.db_path, legacy_json=None)
        self.assertTrue(ok_prom and promoted is not None and promoted["layer"] == "core")

    def test_swarm_orchestrator_routing_and_narrow_schemas(self) -> None:
        self.assertEqual(swarm_router.route_specialist("Проверь температуру GPU и процессы")[0], "pc")
        self.assertEqual(swarm_router.route_specialist("Найди в документах Уровень 5")[0], "knowledge")
        self.assertEqual(swarm_router.route_specialist("Урок: отвечай кратко")[0], "memory")
        self.assertEqual(swarm_router.route_specialist("Сколько будет 14 * 8?")[0], "general")
        self.assertEqual(swarm_router.route_specialist("Любой вопрос", forced="pc"), ("pc", "manual"))
        self.assertEqual(swarm_router.route_specialist("Любой вопрос", rag_only=True), ("knowledge", "rag_only"))

        # У Системного инженера в JSON Schema только 3 системных инструмента + answer/done (а не все 18!)
        pc_schema = swarm_router.build_specialist_schema("pc")
        pc_enum = pc_schema["properties"]["action"]["enum"]
        self.assertEqual(sorted(pc_enum), ["answer", "apps_audit", "done", "perf", "sysinfo"])

        # Неоднозначный запрос идёт к LLM-диспетчеру
        spec_id, reason = swarm_router.route_specialist(
            "Помоги навести порядок в моей жизни",
            llm_dispatch_fn=lambda _m, _s: json.dumps({"specialist": "memory"}),
        )
        self.assertEqual((spec_id, reason), ("memory", "llm_dispatcher"))

    def test_hooks_and_auto_critic_fixes_hallucination_and_missing_citation(self) -> None:
        # 1. Кодовый Hook дописывает забытый источник RAG
        sources = [{"citation": "LEARNING_PLAN.md:60-65", "rel_path": "LEARNING_PLAN.md"}]
        steps = [{"step": 1, "action": "search_docs", "arg": "Уровень 5", "observation": "Шаг 5.5 — Микро-рой."}]
        checked, issues = swarm_router.code_validate_reply(
            "В Уровне 5 есть Шаг 5.5 про микро-рой.", steps, sources=sources, rag_only=True
        )
        self.assertIn("LEARNING_PLAN.md:60-65", checked)
        self.assertTrue(len(issues) >= 1)

        # 2. LLM-критик находит и исправляет неточность в числе
        calc_steps = [{"step": 1, "action": "calc", "arg": "15 * 3", "observation": "45.0"}]
        crit = swarm_router.critic_review(
            "Сколько будет 15 * 3?",
            "Будет 46.",
            calc_steps,
            llm_critic_fn=lambda _m, _s: json.dumps(
                {"verdict": "fixed", "issue": "Переврано число 45 -> 46", "reply": "15 умножить на 3 будет 45."}
            ),
        )
        self.assertEqual(crit["status"], "fixed")
        self.assertIn("45", crit["reply"])
        self.assertIn("46", crit["issue"])

        # 3. При падении LLM-критика — чистый откат на code_only без исключения
        crit_fb = swarm_router.critic_review(
            "Сколько будет 15 * 3?",
            "Будет 45.",
            calc_steps,
            llm_critic_fn=lambda _m, _s: (_ for _ in ()).throw(OSError("offline")),
        )
        self.assertEqual(crit_fb["status"], "code_only")
        self.assertEqual(crit_fb["reply"], "Будет 45.")

    def test_agent_learn_lesson_tool_and_run_agent_with_critic(self) -> None:
        self.assertIn("learn_lesson", agent.TOOLS)
        action, arg = agent.choose_action_rules("Урок: всегда указывай единицы измерения в ГБ")
        self.assertEqual(action, "learn_lesson")
        self.assertIn("единицы измерения", arg)

        with patch.object(agent, "MEMORY_FILE", self.legacy_json):
            out = agent.tool_learn_lesson("Всегда указывай температуру RTX 4050 в градусах")
            self.assertIn("Записал урок", out)
            prompt_pc = agent.build_system_prompt(specialist="pc")
            self.assertIn("Важные уроки", prompt_pc)
            self.assertIn("температуру RTX 4050", prompt_pc)

            # Прогоняем run_agent с enable_critic=True при замоканной LLM
            with (
                patch("agent.choose_action_llm", return_value=("calc", "12 * 4")),
                patch("agent.synthesize_reply_llm", return_value="12 * 4 = 49"),
                patch(
                    "agent._call_ollama_json_helper",
                    return_value=json.dumps({"verdict": "fixed", "issue": "49 вместо 48", "reply": "12 * 4 = 48."}),
                ),
            ):
                res = agent.run_agent("Сколько будет 12 * 4?", enable_critic=True)
                self.assertEqual(res["specialist"]["id"], "general")
                self.assertEqual(res["critic"]["status"], "fixed")
                self.assertEqual(res["reply"], "12 * 4 = 48.")

    def test_rules_fallback_returns_role_specific_answers(self) -> None:
        a_pc = agent.choose_action_rules("Что ты умеешь?", specialist_id="pc")[1]
        a_kn = agent.choose_action_rules("Что ты умеешь?", specialist_id="knowledge")[1]
        a_mem = agent.choose_action_rules("Что ты умеешь?", specialist_id="memory")[1]
        a_gen = agent.choose_action_rules("Чем ты отличаешься от Оркестратора?", specialist_id="general")[1]
        self.assertIn("Системный инженер", a_pc)
        self.assertIn("Библиотекарь", a_kn)
        self.assertIn("Секретарь", a_mem)
        self.assertIn("Оркестратор", a_gen)
        self.assertEqual(len({a_pc, a_kn, a_mem, a_gen}), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
