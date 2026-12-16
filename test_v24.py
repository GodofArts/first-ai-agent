import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import agent
import rag_store


def _create_sample_docx(path: Path, paragraphs: list[str]) -> None:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))


class TestLocalRagV24(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.db_path = self.root / "agent_memory.db"
        self.legacy_json = self.root / "memory.json"
        self.docs_dir = self.root / "profile_sim"
        self.docs_dir.mkdir()
        self.roots_patcher = patch.object(rag_store, "CUSTOM_SCAN_ROOTS", [self.docs_dir])
        self.roots_patcher.start()

    def tearDown(self) -> None:
        self.roots_patcher.stop()
        self.tmp_dir.cleanup()

    def test_strict_search_rejects_gibberish_and_fake_api_tokens(self) -> None:
        # В файле специально есть 'Antigravity', 'skipped', 'API' — старый поиск ошибочно срабатывал на 'sk-ant-api03-...'
        (self.docs_dir / "notes.md").write_text(
            "# Antigravity\nВ проекте Antigravity проверяем skipped файлы и ключи API перед git push.\n",
            encoding="utf-8",
        )
        rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)

        # Регрессия: токен с дефисами и бессмыслица НЕ должны давать ложных совпадений
        fake_token = "-".join(["sk", "ant", "api03", "8YqkEbbaFLTgjt"])
        for bad_q in (
            fake_token,
            "qwerty-asdf-999999",
            "ant",
            "квантовый синхрофазотрон",
        ):
            res = rag_store.search_docs(bad_q, use_embeddings=False, db_path=self.db_path, legacy_json=None)
            self.assertEqual(res["results"], [], f"Ложное срабатывание для '{bad_q}': {res['results']}")

        # Но настоящие запросы находятся точно
        ok1 = rag_store.search_docs("Antigravity git push", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(ok1["results"]), 1)
        ok2 = rag_store.search_docs("ключи API", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(ok2["results"]), 1)

    def test_blacklist_and_incremental_indexing_with_formats(self) -> None:
        # Разрешённые файлы: Markdown (UTF-8), текст (CP1251), Word .docx
        md_file = self.docs_dir / "plan.md"
        md_file.write_text(
            "# Учебный план\n\n## Уровень 5\nШаг 5.3 — Локальный RAG на SQLite FTS5 с цитатами.\n",
            encoding="utf-8",
        )
        cp_file = self.docs_dir / "legacy_note.txt"
        cp_file.write_bytes("Заметка в кодировке Windows: Череповец, Крепкий Орешек.\n".encode("cp1251"))
        docx_file = self.docs_dir / "manual.docx"
        _create_sample_docx(
            docx_file,
            [
                "Инструкция по видеокарте RTX 4050",
                "Для ускорения Ollama держите видеопамять свободной и не грейте ноутбук выше 85 градусов.",
            ],
        )

        # Папка, которую пользователь позже внесёт в свой чёрный список
        archive_dir = self.docs_dir / "Archive"
        archive_dir.mkdir()
        (archive_dir / "old_log.txt").write_text("Старый архивный журнал за 2019 год.\n", encoding="utf-8")

        # Системный чёрный список: секреты, БД, таблицы, .git, Games, reg_backups, project_clients
        (self.docs_dir / ".env").write_text("API_KEY=super_secret_token", encoding="utf-8")
        (self.docs_dir / "id_rsa").write_text("PRIVATE KEY DATA", encoding="utf-8")
        (self.docs_dir / "clients.xlsx").write_text("fake excel", encoding="utf-8")
        (self.docs_dir / "clients.csv").write_text("name,phone\nIvan,+7999", encoding="utf-8")
        (self.docs_dir / "local.db").write_text("sqlite", encoding="utf-8")
        for blocked_sub in (".git", "reg_backups", "Games", "project_clients", "Saved Games"):
            d = self.docs_dir / blocked_sub
            d.mkdir()
            (d / "inside.txt").write_text(f"hidden data inside {blocked_sub}", encoding="utf-8")

        res1 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["indexed"], 4)  # plan.md, legacy_note.txt, manual.docx, Archive/old_log.txt
        self.assertGreaterEqual(res1["skipped_secret"], 5)

        # Секреты и системные папки не должны попадать в индекс
        self.assertEqual(
            rag_store.search_docs("super_secret_token", use_embeddings=False, db_path=self.db_path, legacy_json=None)["results"],
            [],
        )
        self.assertEqual(
            rag_store.search_docs("hidden data", use_embeddings=False, db_path=self.db_path, legacy_json=None)["results"],
            [],
        )

        # Поиск по Markdown, CP1251 и Word .docx
        r_md = rag_store.search_docs("локальный RAG", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_md["results"]), 1)
        self.assertEqual(r_md["results"][0]["rel_path"], "plan.md")
        self.assertEqual(r_md["results"][0]["heading"], "Уровень 5")

        r_cp = rag_store.search_docs("ЧЕРЕПОВЕЦ", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_cp["results"]), 1)
        self.assertEqual(r_cp["results"][0]["rel_path"], "legacy_note.txt")

        r_docx = rag_store.search_docs("видеокарты RTX 4050", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_docx["results"]), 1)
        self.assertEqual(r_docx["results"][0]["rel_path"], "manual.docx")

        # Добавляем 'Archive' в пользовательский чёрный список -> old_log.txt сразу вычищается из индекса!
        add_bl = rag_store.add_blacklist_rule("Archive", db_path=self.db_path, legacy_json=None)
        self.assertTrue(add_bl["ok"])
        self.assertEqual(add_bl["purged_files"], 1)
        self.assertEqual(
            rag_store.search_docs("архивный журнал", use_embeddings=False, db_path=self.db_path, legacy_json=None)["results"],
            [],
        )

        # Повторный инкрементальный запуск без изменений -> 0 перезаписей, Archive пропущена
        res2 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(res2["indexed"], 0)
        self.assertEqual(res2["unchanged"], 3)
        self.assertEqual(res2["removed"], 0)

        # Убираем 'Archive' из чёрного списка -> при реиндексе файл снова возвращается
        rule_id = int(add_bl["rule"]["id"])
        del_bl = rag_store.delete_blacklist_rule(rule_id, db_path=self.db_path, legacy_json=None)
        self.assertTrue(del_bl["ok"])
        res3 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(res3["indexed"], 1)
        self.assertEqual(res3["unchanged"], 3)

    def test_hybrid_search_with_mocked_embeddings_and_graceful_fallback(self) -> None:
        (self.docs_dir / "security.md").write_text(
            "# Безопасность\nХраните ключи API в файле .env и исключайте их через .gitignore.\n",
            encoding="utf-8",
        )
        (self.docs_dir / "cooking.md").write_text(
            "# Кулинария\nРецепт омлета на завтрак за пять минут.\n",
            encoding="utf-8",
        )

        def fake_embed(texts: list[str], model: str, *, timeout: float = 20.0) -> list[list[float]]:
            vecs = []
            for t in texts:
                low = t.lower()
                if any(w in low for w in ("безопасн", "ключ", "секрет", "утечк")):
                    vecs.append([1.0, 0.0])
                else:
                    vecs.append([0.0, 1.0])
            return vecs

        with (
            patch("rag_store.detect_ollama_embed_model", return_value="bge-m3:latest"),
            patch("rag_store.fetch_embeddings", side_effect=fake_embed),
        ):
            idx_res = rag_store.reindex_all(with_embeddings=True, db_path=self.db_path, legacy_json=None)
            self.assertEqual(idx_res["embedded_chunks"], 2)
            self.assertIn("bge-m3", str(idx_res["search_mode"]))

            hyb = rag_store.search_docs(
                "как избежать утечки секретов", use_embeddings=True, db_path=self.db_path, legacy_json=None
            )
            self.assertEqual(hyb["mode"], "hybrid")
            self.assertGreaterEqual(len(hyb["results"]), 1)
            self.assertEqual(hyb["results"][0]["rel_path"], "security.md")

        with patch("rag_store.fetch_embeddings", return_value=None):
            fallback = rag_store.search_docs(
                "омлет завтрак", use_embeddings=True, db_path=self.db_path, legacy_json=None
            )
            self.assertEqual(fallback["mode"], "fts5")
            self.assertEqual(fallback["results"][0]["rel_path"], "cooking.md")

    def test_schema_migration_from_old_folder_id_preserves_memory(self) -> None:
        # Имитируем старую БД, где была таблица rag_files с folder_id
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript(
            """
            CREATE TABLE rag_folders (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE rag_files (id INTEGER PRIMARY KEY, folder_id INTEGER, path TEXT);
            """
        )
        conn.commit()
        conn.close()

        rag_store.init_rag_db(db_path=self.db_path, legacy_json=None)
        res = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertTrue(res["ok"])

    def test_scan_roots_add_delete_and_nested_dedupe(self) -> None:
        with patch.object(rag_store, "CUSTOM_SCAN_ROOTS", None):
            # Системная папка C:\Windows запрещена напрямую
            bad_res = rag_store.add_scan_root(r"C:\Windows", db_path=self.db_path, legacy_json=None)
            self.assertFalse(bad_res["ok"])

            # Но можно добавить пользовательскую папку или корень диска C:\
            ok_dir = rag_store.add_scan_root(str(self.docs_dir), label="Мои файлы", db_path=self.db_path, legacy_json=None)
            self.assertTrue(ok_dir["ok"])
            ok_c = rag_store.add_scan_root("C:\\", db_path=self.db_path, legacy_json=None)
            self.assertTrue(ok_c["ok"])
            self.assertIn("Весь диск", str(ok_c["root"]["label"]))

            # Вложенные корни (C:\ и C:\dev) схлопываются до C:\ без двойного обхода
            deduped = rag_store._dedupe_nested_roots(
                [{"path": "C:\\"}, {"path": r"C:\dev"}, {"path": str(self.docs_dir)}]
            )
            self.assertEqual([d["path"] for d in deduped], ["C:\\"])

            # Удаление зоны работает чисто
            del_c = rag_store.delete_scan_root(int(ok_c["root"]["id"]), db_path=self.db_path, legacy_json=None)
            self.assertTrue(del_c["ok"])

    def test_agent_search_docs_tool_and_strict_rag_only_mode(self) -> None:
        self.assertIn("search_docs", agent.TOOLS)
        self.assertIn("search_docs", agent.ROUTER_JSON_SCHEMA["properties"]["action"]["enum"])

        action, arg = agent.choose_action_rules("Найди в документах про Уровень 5")
        self.assertEqual(action, "search_docs")
        self.assertIn("Уровень 5", arg)

        (self.docs_dir / "guide.md").write_text(
            "# Правила проекта\nПеред каждым git push обязательно проверяйте git ls-files.\n",
            encoding="utf-8",
        )

        with patch.object(agent, "MEMORY_FILE", self.legacy_json):
            db_path, legacy = agent._db_paths()
            rag_store.reindex_all(with_embeddings=False, db_path=db_path, legacy_json=legacy)

            with patch(
                "agent.synthesize_rag_reply_llm",
                return_value="Перед каждым git push нужно проверить git ls-files [guide.md:1-2].",
            ):
                res = agent.run_agent("Что делать перед git push?", rag_only=True)
                self.assertEqual(res["action"], "search_docs")
                self.assertTrue(res["rag_only"])
                self.assertIn("guide.md", str(res["reply"]))
                self.assertEqual(len(res["sources"]), 1)
                self.assertEqual(res["sources"][0]["rel_path"], "guide.md")

            res_miss = agent.run_agent("-".join(["sk", "ant", "api03", "8YqkEbbaFLTgjt"]), rag_only=True)
            self.assertEqual(res_miss["sources"], [])
            self.assertIn("не найдено", str(res_miss["reply"]).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
