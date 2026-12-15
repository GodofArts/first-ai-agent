import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import agent
from agent import (
    build_system_prompt,
    choose_action,
    run_agent,
    tool_calc,
    tool_find,
    tool_forget,
    tool_list_files,
    tool_open_folder,
    tool_read_file,
    tool_recall,
    tool_remember,
    tool_sysinfo,
    tool_time,
)


def make_text_response(content: str) -> MagicMock:
    body = json.dumps({"message": {"content": content}}).encode("utf-8")
    mock_resp = MagicMock()
    mock_resp.read.return_value = body
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp


def make_json_response(action: str, arg: str) -> MagicMock:
    return make_text_response(json.dumps({"action": action, "arg": arg}))


class TestFirstAgent(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.mem_patcher = patch.object(agent, "MEMORY_FILE", Path(self.tmp_dir.name) / "memory.json")
        self.mem_patcher.start()

    def tearDown(self) -> None:
        self.mem_patcher.stop()
        self.tmp_dir.cleanup()

    def test_calc_math(self) -> None:
        self.assertEqual(tool_calc("(2 + 3) * 4"), "20.0")

    def test_calc_zero_division(self) -> None:
        self.assertIn("Ошибка вычисления", tool_calc("10 / 0"))

    def test_time_format(self) -> None:
        self.assertRegex(tool_time(), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_list_files_contains_agent(self) -> None:
        output = tool_list_files()
        self.assertIn("agent.py", output)
        self.assertIn(str(agent.BASE_DIR), output)

    def test_list_files_custom_folder_and_missing(self) -> None:
        sub = Path(self.tmp_dir.name) / "GamesTest"
        sub.mkdir()
        (sub / "demo.txt").write_text("hi", encoding="utf-8")
        (sub / "SubDir").mkdir()
        found = tool_list_files(str(sub))
        self.assertIn(str(sub), found)
        self.assertIn("demo.txt", found)
        self.assertIn("SubDir/", found)
        missing = tool_list_files(
            "definitely_missing_folder_99999",
            search_roots=[(Path(self.tmp_dir.name), 3)],
        )
        self.assertIn("не найдена", missing)

    def test_find_matches_ampersand_and_nested_game_folder(self) -> None:
        game_dir = Path(self.tmp_dir.name) / "Steam" / "steamapps" / "common" / "Mount & Blade II Bannerlord"
        (game_dir / "bin").mkdir(parents=True)
        roots = [(Path(self.tmp_dir.name), 5)]

        found = tool_find("Mount and Blade II Bannerlord", search_roots=roots)
        self.assertIn("[папка]", found)
        self.assertIn("Mount & Blade II Bannerlord", found)

        listed = tool_list_files("Mount and Blade II Bannerlord", search_roots=roots)
        self.assertIn("Mount & Blade II Bannerlord", listed)
        self.assertIn("bin/", listed)

    def test_read_file_reads_text_and_blocks_secrets_and_binaries(self) -> None:
        base = Path(self.tmp_dir.name)
        note = base / "note.txt"
        note.write_text("Привет, мир!\nСтрока 2", encoding="utf-8")
        res = tool_read_file(str(note))
        self.assertIn("Привет, мир!", res)

        env_file = base / ".env"
        env_file.write_text("SECRET=123", encoding="utf-8")
        self.assertIn("Отказ безопасности", tool_read_file(str(env_file)))

        ssh_key = base / "id_ed25519"
        ssh_key.write_text("PRIVATE KEY", encoding="utf-8")
        self.assertIn("Отказ безопасности", tool_read_file(str(ssh_key)))

        db_file = base / "clients.db"
        db_file.write_bytes(b"SQLite format 3\x00")
        self.assertIn("Отказ безопасности", tool_read_file(str(db_file)))

        xlsx_file = base / "sales.xlsx"
        xlsx_file.write_bytes(b"PK\x03\x04")
        self.assertIn("Отказ безопасности", tool_read_file(str(xlsx_file)))

        bin_file = base / "data.dat"
        bin_file.write_bytes(b"\x00\x01\x02\x03")
        self.assertIn("бинарный", tool_read_file(str(bin_file)))

    def test_sysinfo_returns_cpu_ram_and_disks(self) -> None:
        info = tool_sysinfo()
        self.assertIn("ОС:", info)
        self.assertIn("CPU:", info)
        self.assertIn("Диск", info)
        if os.name == "nt":
            self.assertIn("RAM:", info)

    def test_remember_recall_and_forget(self) -> None:
        self.assertEqual(tool_recall(), "Память пока пуста.")
        msg = tool_remember("Я изучаю ИИ на Python")
        self.assertIn("Запомнил (1)", msg)
        tool_remember("Люблю крепкий кофе")
        tool_remember("Живу в Череповце")
        self.assertIn("Я изучаю ИИ на Python", tool_recall())
        self.assertIn("Я изучаю ИИ на Python", build_system_prompt())

        del_idx = tool_forget("2")
        self.assertIn("Люблю крепкий кофе", del_idx)
        self.assertEqual(len(agent.load_memory()), 2)

        del_word = tool_forget("python")
        self.assertIn("Я изучаю ИИ на Python", del_word)
        self.assertEqual(agent.load_memory(), ["Живу в Череповце"])

        bad_idx = tool_forget("99")
        self.assertIn("нет", bad_idx)

    def test_remember_ignores_duplicate(self) -> None:
        tool_remember("Люблю кофе")
        tool_remember("Люблю кофе")
        self.assertEqual(agent.load_memory(), ["Люблю кофе"])

    def test_open_folder_allows_dir_and_rejects_file(self) -> None:
        folder = Path(self.tmp_dir.name) / "MyFolder"
        folder.mkdir()
        exe_file = folder / "game.exe"
        exe_file.write_bytes(b"MZ")

        self.assertIn("Отказ безопасности", tool_open_folder(str(exe_file)))

        with patch.object(os, "startfile", create=True) as mock_start:
            msg = tool_open_folder(str(folder))
            mock_start.assert_called_once_with(str(folder))
            self.assertIn("Открыл папку", msg)

    @patch("agent.urllib.request.urlopen")
    def test_agent_two_step_react_with_ollama(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = [
            make_json_response("calc", "15 * 3"),
            make_text_response("Пятнадцать умножить на три будет 45."),
        ]
        res = run_agent("умножь пятнадцать на три")
        self.assertEqual(mock_urlopen.call_count, 2)
        self.assertEqual(res["source"], "ollama")
        self.assertEqual(res["action"], "calc")
        self.assertEqual(res["observation"], "45.0")
        self.assertEqual(res["reply"], "Пятнадцать умножить на три будет 45.")
        self.assertEqual(len(res["steps"]), 1)

    @patch("agent.urllib.request.urlopen")
    def test_agent_multistep_react_find_then_files(self, mock_urlopen: MagicMock) -> None:
        demo_dir = Path(self.tmp_dir.name) / "DemoProj"
        demo_dir.mkdir()
        (demo_dir / "hello.py").write_text("print('hi')", encoding="utf-8")

        mock_urlopen.side_effect = [
            make_json_response("find", str(demo_dir)),
            make_json_response("files", str(demo_dir)),
            make_json_response("done", ""),
            make_text_response(f"Папка {demo_dir} найдена, внутри лежит hello.py."),
        ]
        res = run_agent("найди папку DemoProj и покажи её файлы")
        self.assertEqual(res["source"], "ollama")
        self.assertEqual(len(res["steps"]), 2)
        self.assertEqual(res["steps"][0]["action"], "find")
        self.assertEqual(res["steps"][1]["action"], "files")
        self.assertIn("hello.py", str(res["steps"][1]["observation"]))
        self.assertIn("hello.py", str(res["reply"]))

    @patch("agent.urllib.request.urlopen")
    def test_agent_stops_on_duplicate_step(self, mock_urlopen: MagicMock) -> None:
        demo_dir = Path(self.tmp_dir.name) / "LoopDir"
        demo_dir.mkdir()
        mock_urlopen.side_effect = [
            make_json_response("find", str(demo_dir)),
            make_json_response("find", str(demo_dir)),
            make_text_response(f"Папка найдена по пути {demo_dir}."),
        ]
        res = run_agent("где папка LoopDir?")
        self.assertEqual(len(res["steps"]), 1)
        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertIn("LoopDir", str(res["reply"]))

    @patch("agent.urllib.request.urlopen")
    def test_agent_falls_back_if_second_llm_call_fails(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.side_effect = [
            make_json_response("calc", "15 * 3"),
            urllib.error.URLError("timeout"),
        ]
        res = run_agent("умножь пятнадцать на три")
        self.assertEqual(res["action"], "calc")
        self.assertEqual(res["observation"], "45.0")
        self.assertEqual(res["reply"], "Результат (calc): 45.0")

    @patch("agent.urllib.request.urlopen", side_effect=urllib.error.URLError("offline"))
    def test_agent_rules_remember_and_history_limit(self, _: MagicMock) -> None:
        history: list[dict[str, str]] = []
        res1 = run_agent("Запомни: меня зовут GodofArts", history=history)
        self.assertEqual(res1["source"], "rules")
        self.assertEqual(res1["action"], "remember")
        for i in range(5):
            run_agent(f"привет {i}", history=history)
        self.assertEqual(len(history), agent.MAX_HISTORY)

    @patch("agent.urllib.request.urlopen")
    def test_agent_rejects_unknown_action_and_falls_back(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = make_json_response("hack_nasa", "")
        action, _, source = choose_action("который час?")
        self.assertEqual(source, "rules")
        self.assertEqual(action, "time")


if __name__ == "__main__":
    unittest.main(verbosity=2)
