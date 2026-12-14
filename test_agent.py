import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from agent import choose_action, run_agent, tool_calc, tool_list_files, tool_time


def make_mock_response(action: str, arg: str) -> MagicMock:
    body = json.dumps({"message": {"content": json.dumps({"action": action, "arg": arg})}}).encode("utf-8")
    mock_resp = MagicMock()
    mock_resp.read.return_value = body
    mock_resp.__enter__.return_value = mock_resp
    return mock_resp


class TestFirstAgent(unittest.TestCase):
    def test_calc_math(self) -> None:
        self.assertEqual(tool_calc("(2 + 3) * 4"), "20.0")

    def test_calc_zero_division(self) -> None:
        self.assertIn("Ошибка вычисления", tool_calc("10 / 0"))

    def test_time_format(self) -> None:
        self.assertRegex(tool_time(), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_list_files_contains_agent(self) -> None:
        self.assertIn("agent.py", tool_list_files())

    @patch("agent.urllib.request.urlopen")
    def test_agent_uses_ollama_response(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = make_mock_response("calc", "15 * 3")
        res = run_agent("умножь пятнадцать на три")
        self.assertEqual(res["source"], "ollama")
        self.assertEqual(res["action"], "calc")
        self.assertEqual(res["observation"], "45.0")

    @patch("agent.urllib.request.urlopen", side_effect=urllib.error.URLError("offline"))
    def test_agent_falls_back_to_rules_when_offline(self, _: MagicMock) -> None:
        res = run_agent("посчитай 15 * 3")
        self.assertEqual(res["source"], "rules")
        self.assertEqual(res["action"], "calc")
        self.assertEqual(res["observation"], "45.0")

    @patch("agent.urllib.request.urlopen")
    def test_agent_rejects_unknown_action_and_falls_back(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = make_mock_response("hack_nasa", "")
        action, _, source = choose_action("который час?")
        self.assertEqual(source, "rules")
        self.assertEqual(action, "time")

    @patch("agent.urllib.request.urlopen", side_effect=urllib.error.URLError("offline"))
    def test_agent_fallback_answer(self, _: MagicMock) -> None:
        res = run_agent("привет")
        self.assertEqual(res["action"], "answer")


if __name__ == "__main__":
    unittest.main(verbosity=2)
