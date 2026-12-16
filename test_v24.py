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
        self.docs_dir = self.root / "my_notes"
        self.docs_dir.mkdir()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_folder_whitelist_blocks_system_and_privacy_paths(self) -> None:
        res_win = rag_store.add_folder(r"C:\Windows", db_path=self.db_path, legacy_json=None)
        self.assertFalse(res_win["ok"])

        res_root = rag_store.add_folder("C:\\", db_path=self.db_path, legacy_json=None)
        self.assertFalse(res_root["ok"])

        ssh_dir = self.root / ".ssh"
        ssh_dir.mkdir()
        res_ssh = rag_store.add_folder(str(ssh_dir), db_path=self.db_path, legacy_json=None)
        self.assertFalse(res_ssh["ok"])

        res_ok = rag_store.add_folder(str(self.docs_dir), label="Заметки", db_path=self.db_path, legacy_json=None)
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["created"])

        # Дубль не создаёт вторую запись
        res_dup = rag_store.add_folder(str(self.docs_dir), db_path=self.db_path, legacy_json=None)
        self.assertTrue(res_dup["ok"])
        self.assertFalse(res_dup["created"])

    def test_indexing_formats_privacy_filter_and_incremental_updates(self) -> None:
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

        # Запрещённые файлы и папки: секреты, БД, клиентские таблицы, .git, reg_backups
        (self.docs_dir / ".env").write_text("API_KEY=super_secret_token", encoding="utf-8")
        (self.docs_dir / "id_rsa").write_text("PRIVATE KEY DATA", encoding="utf-8")
        (self.docs_dir / "clients.xlsx").write_text("fake excel", encoding="utf-8")
        (self.docs_dir / "clients.csv").write_text("name,phone\nIvan,+7999", encoding="utf-8")
        (self.docs_dir / "local.db").write_text("sqlite", encoding="utf-8")
        git_dir = self.docs_dir / ".git"
        git_dir.mkdir()
        (git_dir / "config.txt").write_text("git internal secret", encoding="utf-8")
        reg_dir = self.docs_dir / "reg_backups"
        reg_dir.mkdir()
        (reg_dir / "backup.txt").write_text("registry backup", encoding="utf-8")

        rag_store.add_folder(str(self.docs_dir), db_path=self.db_path, legacy_json=None)
        res1 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["indexed"], 3)
        self.assertEqual(res1["files_total"], 3)
        self.assertGreaterEqual(res1["skipped_secret"], 5)

        # Секреты не должны находиться вообще
        sec_search = rag_store.search_docs("super_secret_token", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(sec_search["results"], [])

        # Поиск по Markdown, CP1251 и Word .docx
        r_md = rag_store.search_docs("локальный RAG", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_md["results"]), 1)
        self.assertEqual(r_md["results"][0]["rel_path"], "plan.md")
        self.assertEqual(r_md["results"][0]["heading"], "Уровень 5")
        self.assertGreaterEqual(r_md["results"][0]["start_line"], 1)

        r_cp = rag_store.search_docs("ЧЕРЕПОВЕЦ", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_cp["results"]), 1)
        self.assertEqual(r_cp["results"][0]["rel_path"], "legacy_note.txt")

        r_docx = rag_store.search_docs("видеокарты RTX 4050", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(len(r_docx["results"]), 1)
        self.assertEqual(r_docx["results"][0]["rel_path"], "manual.docx")

        # Повторный инкрементальный запуск без изменений -> 0 перезаписей
        res2 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(res2["indexed"], 0)
        self.assertEqual(res2["unchanged"], 3)
        self.assertEqual(res2["removed"], 0)

        # Изменяем 1 файл и удаляем 1 файл -> инкрементально обновляется ровно 1 и удаляется 1
        md_file.write_text(
            "# Учебный план\n\n## Уровень 5\nОбновлённый пункт про векторные эмбеддинги.\n",
            encoding="utf-8",
        )
        cp_file.unlink()
        res3 = rag_store.reindex_all(with_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(res3["indexed"], 1)
        self.assertEqual(res3["unchanged"], 1)
        self.assertEqual(res3["removed"], 1)
        self.assertEqual(res3["files_total"], 2)

        r_removed = rag_store.search_docs("Череповец", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(r_removed["results"], [])

        # Удаление папки каскадно чистит все файлы и FTS5
        folders = rag_store.list_folders(db_path=self.db_path, legacy_json=None)
        del_res = rag_store.delete_folder(int(folders[0]["id"]), db_path=self.db_path, legacy_json=None)
        self.assertTrue(del_res["ok"])
        r_empty = rag_store.search_docs("эмбеддинги", use_embeddings=False, db_path=self.db_path, legacy_json=None)
        self.assertEqual(r_empty["total_chunks"], 0)
        self.assertEqual(r_empty["results"], [])

    def test_hybrid_search_with_mocked_embeddings_and_graceful_fallback(self) -> None:
        (self.docs_dir / "security.md").write_text(
            "# Безопасность\nХраните ключи API в файле .env и исключайте их через .gitignore.\n",
            encoding="utf-8",
        )
        (self.docs_dir / "cooking.md").write_text(
            "# Кулинария\nРецепт омлета на завтрак за пять минут.\n",
            encoding="utf-8",
        )
        rag_store.add_folder(str(self.docs_dir), db_path=self.db_path, legacy_json=None)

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

            # Семантический запрос без точного совпадения слов должен найти security.md через векторы
            hyb = rag_store.search_docs(
                "как избежать утечки секретов", use_embeddings=True, db_path=self.db_path, legacy_json=None
            )
            self.assertEqual(hyb["mode"], "hybrid")
            self.assertGreaterEqual(len(hyb["results"]), 1)
            self.assertEqual(hyb["results"][0]["rel_path"], "security.md")

        # Если Ollama недоступна при поиске — плавный откат на FTS5 без падения
        with patch("rag_store.fetch_embeddings", return_value=None):
            fallback = rag_store.search_docs(
                "омлет завтрак", use_embeddings=True, db_path=self.db_path, legacy_json=None
            )
            self.assertEqual(fallback["mode"], "fts5")
            self.assertEqual(fallback["results"][0]["rel_path"], "cooking.md")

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
            rag_store.add_folder(str(self.docs_dir), db_path=db_path, legacy_json=legacy)
            rag_store.reindex_all(with_embeddings=False, db_path=db_path, legacy_json=legacy)

            # Строгий RAG-режим с замоканным ответом LLM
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

            # Запрос на тему, которой нет в документах -> честный отказ без вызова LLM
            res_miss = agent.run_agent("Рецепт борща на Марсе", rag_only=True)
            self.assertEqual(res_miss["sources"], [])
            self.assertIn("не найдено", str(res_miss["reply"]).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
