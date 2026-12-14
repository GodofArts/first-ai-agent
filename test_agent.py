import unittest

from agent import run_agent, tool_calc, tool_list_files, tool_time


class TestFirstAgent(unittest.TestCase):
    def test_calc_math(self) -> None:
        self.assertEqual(tool_calc("(2 + 3) * 4"), "20.0")

    def test_calc_zero_division(self) -> None:
        self.assertIn("Ошибка вычисления", tool_calc("10 / 0"))

    def test_time_format(self) -> None:
        self.assertRegex(tool_time(), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_list_files_contains_agent(self) -> None:
        self.assertIn("agent.py", tool_list_files())

    def test_agent_chooses_calc(self) -> None:
        res = run_agent("посчитай 15 * 3")
        self.assertEqual(res["action"], "calc")
        self.assertEqual(res["observation"], "45.0")

    def test_agent_chooses_time(self) -> None:
        res = run_agent("который час?")
        self.assertEqual(res["action"], "time")

    def test_agent_chooses_files(self) -> None:
        res = run_agent("покажи список файлов")
        self.assertEqual(res["action"], "files")
        self.assertIn("test_agent.py", res["observation"])

    def test_agent_fallback(self) -> None:
        res = run_agent("привет")
        self.assertEqual(res["action"], "answer")


if __name__ == "__main__":
    unittest.main(verbosity=2)
