import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import agent
import evals
import llm_adapter
import memory_store
import rag_store
import swarm_router
import web


class TestUniversalLLMAdapterV27(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.env_file = Path(self.tmp_dir.name) / ".env"
        self.env_file.write_text(
            'TEST_OPENAI_KEY="secret_openai_123"\nTEST_CLAUDE_KEY=secret_claude_456\nTEST_GEMINI_KEY=secret_gemini_789\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_validation_rejects_bad_urls_and_raw_keys_in_env_field(self) -> None:
        with self.assertRaises(llm_adapter.LLMConfigError):
            llm_adapter.validate_base_url("file:///C:/Windows/win.ini")
        with self.assertRaises(llm_adapter.LLMConfigError):
            llm_adapter.validate_env_var_name("sk-ant-api03-RawKeyMustBeBlocked")
        self.assertEqual(llm_adapter.validate_env_var_name("TEST_OPENAI_KEY"), "TEST_OPENAI_KEY")
        self.assertEqual(llm_adapter.resolve_api_key("TEST_OPENAI_KEY", env_file=self.env_file), "secret_openai_123")

    def test_public_dict_never_leaks_secret_key(self) -> None:
        prof = llm_adapter.LLMProfile(
            name="OpenAI Test",
            provider="openai_compat",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            api_key_env="TEST_OPENAI_KEY",
        )
        pub = prof.to_public_dict(env_file=self.env_file)
        self.assertTrue(pub["has_api_key"])
        self.assertNotIn("secret_openai_123", json.dumps(pub))

    def test_openai_compat_strips_think_and_falls_back_structured_output(self) -> None:
        prof = llm_adapter.LLMProfile(
            name="Magnitude Local",
            provider="openai_compat",
            base_url="http://127.0.0.1:8000",
            model="qwen3.6-35b-a3b",
            api_key_env="TEST_OPENAI_KEY",
        )
        calls: list[dict[str, object]] = []

        def fake_http(url, *, method="POST", payload=None, headers=None, timeout=90):
            calls.append({"url": url, "payload": payload, "headers": headers})
            if len(calls) == 1:
                raise llm_adapter.LLMProtocolError("HTTP 400: json_schema unsupported")
            return {
                "model": "qwen3.6-35b-a3b",
                "choices": [
                    {
                        "message": {"content": "<think>мысли</think>{\"action\": \"answer\", \"arg\": \"Готово\"}"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            }

        with mock.patch("llm_adapter._http_json", side_effect=fake_http):
            resp = llm_adapter.chat_with_profile(
                prof,
                [{"role": "user", "content": "Привет"}],
                format_schema={"type": "object"},
                env_file=self.env_file,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer secret_openai_123")
        self.assertEqual(resp.content, '{"action": "answer", "arg": "Готово"}')
        self.assertEqual(resp.reasoning, "мысли")
        self.assertEqual(resp.completion_tokens, 20)

    def test_anthropic_and_gemini_adapters_format_requests_properly(self) -> None:
        anth = llm_adapter.LLMProfile(
            name="Claude",
            provider="anthropic",
            base_url="https://api.anthropic.com",
            model="claude-sonnet-4-20250514",
            api_key_env="TEST_CLAUDE_KEY",
        )
        with mock.patch(
            "llm_adapter._http_json",
            return_value={
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": "Ответ Claude"}],
                "usage": {"input_tokens": 12, "output_tokens": 8},
                "stop_reason": "end_turn",
            },
        ) as m_anth:
            r_anth = llm_adapter.chat_with_profile(
                anth,
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                env_file=self.env_file,
            )
            self.assertEqual(r_anth.content, "Ответ Claude")
            self.assertEqual(m_anth.call_args.kwargs["headers"]["x-api-key"], "secret_claude_456")

        gem = llm_adapter.LLMProfile(
            name="Gemini",
            provider="gemini",
            base_url="https://generativelanguage.googleapis.com",
            model="gemini-2.5-flash",
            api_key_env="TEST_GEMINI_KEY",
        )
        with mock.patch(
            "llm_adapter._http_json",
            return_value={
                "candidates": [{"content": {"parts": [{"text": "Ответ Gemini"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 9},
            },
        ) as m_gem:
            r_gem = llm_adapter.chat_with_profile(
                gem,
                [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                json_mode=True,
                env_file=self.env_file,
            )
            self.assertEqual(r_gem.content, "Ответ Gemini")
            self.assertEqual(m_gem.call_args.kwargs["headers"]["x-goog-api-key"], "secret_gemini_789")

    def test_plugin_register_custom_adapter(self) -> None:
        class DummyAdapter(llm_adapter.BaseLLMAdapter):
            provider_id = "dummy_test"
            label = "Dummy Plugin"

            def chat(self, messages, **kwargs):
                return llm_adapter.LLMResponse(content="from-plugin", provider="dummy_test", model=self.profile.model, latency_ms=1)

            def health_check(self):
                return {"ok": True, "provider": "dummy_test", "latency_ms": 1, "models": ["d1"], "model_found": True, "message": "ok"}

        llm_adapter.register_adapter("dummy_test", DummyAdapter)
        try:
            prof = llm_adapter.LLMProfile(name="Plug", provider="dummy_test", base_url="http://127.0.0.1:9999", model="d1")
            resp = llm_adapter.chat_with_profile(prof, [{"role": "user", "content": "x"}])
            self.assertEqual(resp.content, "from-plugin")
        finally:
            llm_adapter.ADAPTER_REGISTRY.pop("dummy_test", None)


class TestEvalsAndOpenAIGatewayV27(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_memory = agent.MEMORY_FILE
        self.orig_ollama_url = agent.OLLAMA_URL
        self.orig_rag_ollama = rag_store.OLLAMA_BASE_URL

        agent.MEMORY_FILE = Path(self.tmp_dir.name) / "v27_web.json"
        agent.OLLAMA_URL = "http://127.0.0.1:1/api/chat"
        rag_store.OLLAMA_BASE_URL = "http://127.0.0.1:1"

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web.AgentHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        agent.MEMORY_FILE = self.orig_memory
        agent.OLLAMA_URL = self.orig_ollama_url
        rag_store.OLLAMA_BASE_URL = self.orig_rag_ollama
        self.tmp_dir.cleanup()

    def _req_json(self, method: str, path: str, payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"} if data is not None else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_profiles_crud_and_offline_evals_endpoints(self) -> None:
        code, data = self._req_json("GET", "/api/llm/profiles")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(data["profiles"]), 2)
        self.assertIn("qwen-agent-auto", data["gateway_models"])

        # Отказ на попытку вписать сырой ключ в api_key_env
        code_bad, err_bad = self._req_json(
            "POST",
            "/api/llm/profiles/save",
            {
                "name": "Bad Key Profile",
                "provider": "openai_compat",
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o-mini",
                "api_key_env": "sk-proj-secret12345",
            },
        )
        self.assertEqual(code_bad, 400)
        self.assertIn(".env", err_bad["error"])

        # Валидное создание, активация и возврат к Ollama
        code_save, saved = self._req_json(
            "POST",
            "/api/llm/profiles/save",
            {
                "name": "Custom Local vLLM",
                "provider": "openai_compat",
                "base_url": "http://127.0.0.1:8080/v1",
                "model": "qwen3-8b",
                "api_key_env": "VLLM_KEY",
            },
        )
        self.assertEqual(code_save, 200)
        new_id = saved["saved"]["id"]

        code_act, _ = self._req_json("POST", "/api/llm/profiles/activate", {"id": new_id})
        self.assertEqual(code_act, 200)

        # Нельзя удалить активный профиль
        code_del_act, _ = self._req_json("POST", "/api/llm/profiles/delete", {"id": new_id})
        self.assertEqual(code_del_act, 400)

        # Офлайн-экзамен (36+ кейсов) через API с записью в eval_runs
        code_ev, ev_resp = self._req_json("POST", "/api/evals/run", {"mode": "offline"})
        self.assertEqual(code_ev, 200)
        self.assertGreaterEqual(ev_resp["summary"]["total_cases"], 30)
        self.assertEqual(ev_resp["summary"]["passed_cases"], ev_resp["summary"]["total_cases"])
        self.assertTrue(ev_resp["summary"]["quality_gate_passed"])
        self.assertGreaterEqual(len(ev_resp["runs"]), 1)

    def test_openai_gateway_models_json_and_sse_streaming(self) -> None:
        # 1. GET /v1/models
        code, models = self._req_json("GET", "/v1/models")
        self.assertEqual(code, 200)
        self.assertEqual(models["object"], "list")
        ids = [m["id"] for m in models["data"]]
        self.assertIn("qwen-agent-auto", ids)
        self.assertIn("qwen-agent-pc", ids)

        # 2. POST /v1/chat/completions (stream: false)
        code, resp = self._req_json(
            "POST",
            "/v1/chat/completions",
            {
                "model": "qwen-agent-general",
                "messages": [{"role": "user", "content": "посчитай 15 * 4"}],
                "stream": False,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["object"], "chat.completion")
        self.assertIn("60", resp["choices"][0]["message"]["content"])
        self.assertNotIn("tool_calls", resp["choices"][0]["message"])

        # 3. POST /v1/chat/completions (stream: true — SSE для VS Code Copilot / OpenCode / Codex)
        body = json.dumps(
            {
                "model": "qwen-agent-general",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "посчитай 20 * 5"}]}],
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("text/event-stream", r.headers.get("Content-Type", ""))
            raw_sse = r.read().decode("utf-8")

        lines = [ln for ln in raw_sse.splitlines() if ln.startswith("data: ")]
        self.assertEqual(lines[-1], "data: [DONE]")
        chunks = [json.loads(ln[6:]) for ln in lines[:-1]]
        assembled = "".join(
            str((c.get("choices") or [{}])[0].get("delta", {}).get("content", ""))
            for c in chunks
            if c.get("choices")
        )
        self.assertIn("100", assembled)
        self.assertTrue(any("usage" in c for c in chunks))
        for c in chunks:
            for ch in c.get("choices") or []:
                self.assertNotIn("tool_calls", ch.get("delta") or {})

    def test_multi_turn_do_it_regression_and_context_cap(self) -> None:
        hist = [
            {"role": "user", "content": "Покажи список автозагрузки Windows"},
            {"role": "assistant", "content": "Активная автозагрузка: 3 записи."},
        ]
        spec, reason = swarm_router.route_specialist("Сделай это", history=hist)
        self.assertEqual(spec, "pc")
        self.assertEqual(reason, "history_context")

        big = "A" * 5000
        cut = agent._truncate_for_llm(big, 3500)
        self.assertLess(len(cut), 3600)
        self.assertIn("обрезано", cut)

    def test_read_file_blocks_sensitive_names_before_disk_lookup(self) -> None:
        # Даже если файла нет на диске, секретные имена/расширения/папки блокируются сразу
        # (защита от утечки существования файла — existence oracle).
        import tools

        for probe in (".env", ".env.production", "nonexistent_dir/id_rsa", ".ssh/config", "clients.db", "secret.key"):
            res = tools.tool_read_file(probe)
            self.assertIn("Отказ безопасности", res, f"Ожидался отказ безопасности для {probe!r}, получено: {res!r}")
            self.assertNotIn("не найден", res.lower())

        missing_normal = tools.tool_read_file("definitely_missing_readme_99999.txt")
        self.assertIn("не найден", missing_normal.lower())

        # И rules-парсер не должен съедать ведущую точку у .env / .gitignore
        action, arg = agent.choose_action_rules("прочитай .env")
        self.assertEqual(action, "read_file")
        self.assertEqual(arg, ".env")


if __name__ == "__main__":
    unittest.main()
