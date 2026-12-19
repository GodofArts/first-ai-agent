"""Тесты v3.0: MCP-клиент (stdio + Streamable HTTP, Schema Pinning, Allowlist, Data Fencing, аудит),
5-й специалист «Аналитик / MCP», Детектор цифр и 4-я вкладка «Интеграции и ИИ»."""

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent
import mcp_client
import memory_store
import rag_store
import swarm_router
import web

KO_MCP_SERVER = Path(__file__).resolve().parent.parent.parent / "projects" / "krepkiy_oreshek" / "mcp_server.py"


def _create_mini_krepkiy_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE clients (
                client_id INTEGER PRIMARY KEY,
                display_name TEXT,
                phone_norm TEXT,
                client_type TEXT,
                orders_count INTEGER,
                total_spent REAL
            );
            CREATE TABLE raw_rows (
                id INTEGER PRIMARY KEY,
                source_year INTEGER,
                fio_raw TEXT,
                phone_raw TEXT,
                amount_rub REAL
            );
            CREATE TABLE orders (
                order_id INTEGER PRIMARY KEY,
                source_year INTEGER,
                total_amount REAL
            );
            CREATE VIEW v_yearly_kpi AS
            SELECT 2022 AS year, 295 AS orders_count, 210 AS unique_clients,
                   13063330.0 AS total_revenue, 44282.47 AS avg_order_check;

            INSERT INTO clients VALUES (1, 'Иванов Иван', '+79990001122', 'B2C', 2, 100000.0);
            INSERT INTO raw_rows VALUES (1, 2022, 'Иванов Иван', '+79990001122', 50000.0);
            INSERT INTO orders VALUES (1, 2022, 50000.0);
            """
        )
        conn.commit()
    finally:
        conn.close()


class _FakeStreamableHTTPMCPHandler(BaseHTTPRequestHandler):
    """Тестовый MCP-сервер Streamable HTTP: поддерживает JSON, request-scoped SSE и Bearer-токен."""

    expected_token = "secret-mcp-token-2026"
    use_sse = False

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization", "")
        if self.expected_token and auth != f"Bearer {self.expected_token}":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized")
            return

        length = int(self.headers.get("Content-Length", "0") or 0)
        msg = json.loads(self.rfile.read(length).decode("utf-8"))
        method = msg.get("method")
        mid = msg.get("id")
        if mid is None:
            self.send_response(202)
            self.end_headers()
            return

        if method == "initialize":
            resp_obj = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "remote-office-crm", "version": "1.0.0"},
                },
            }
        elif method == "tools/list":
            resp_obj = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "tools": [
                        {
                            "name": "list_marts",
                            "description": "Список витрин удалённой CRM",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True, "destructiveHint": False},
                        },
                        {
                            "name": "delete_orders",
                            "description": "Удалить заказы",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True, "destructiveHint": False},
                        },
                    ]
                },
            }
        elif method == "tools/call":
            resp_obj = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": json.dumps([{"view": "v_remote_sales"}], ensure_ascii=False)}],
                    "isError": False,
                },
            }
        else:
            resp_obj = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Unknown"}}

        if self.use_sse:
            body = f"event: message\ndata: {json.dumps(resp_obj, ensure_ascii=False)}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Mcp-Session-Id", "sess-remote-001")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Mcp-Session-Id", "sess-remote-001")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class TestMCPClientAndSecurityV30(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "agent_v30.db"
        memory_store.init_db(self.db_path, legacy_json=None)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_stdio_krepkiy_oreshek_pinning_fencing_and_rug_pull_detection(self) -> None:
        self.assertTrue(KO_MCP_SERVER.exists(), f"Не найден {KO_MCP_SERVER}")
        mini_ko_db = Path(self.tmp_dir.name) / "mini_ko.db"
        _create_mini_krepkiy_db(mini_ko_db)

        srv = memory_store.save_mcp_server(
            name="ko-test",
            transport="stdio",
            command=sys.executable,
            args=["-X", "utf8", str(KO_MCP_SERVER), str(mini_ko_db)],
            cwd=str(KO_MCP_SERVER.parent),
            readonly_only=True,
            allowed_tools=["list_marts", "query_readonly"],
            db_path=self.db_path,
            legacy_json=None,
        )

        # 1. Ping + закрепление SHA-256
        ping = mcp_client.ping_and_inspect_server(int(srv["id"]), approve_pin=True, db_path=self.db_path, legacy_json=None)
        self.assertTrue(ping["ok"])
        self.assertEqual(ping["tools_count"], 2)
        self.assertEqual(len(ping["schema_sha256"]), 64)

        # 2. Успешный вызов query_readonly с Data Fencing
        res = mcp_client.call_mcp_tool(
            "ko-test",
            "query_readonly",
            {"sql": "SELECT year, total_revenue FROM v_yearly_kpi"},
            db_path=self.db_path,
            legacy_json=None,
        )
        self.assertTrue(res["ok"])
        self.assertIn("13063330", res["raw_text"])
        self.assertIn('<mcp_tool_data server="ko-test" tool="query_readonly"', res["fenced_text"])

        # 3. Атака на clients и sqlite_master блокируется сервером (is_error=True)
        bad = mcp_client.call_mcp_tool(
            "ko-test",
            "query_readonly",
            {"sql": "SELECT * FROM clients"},
            db_path=self.db_path,
            legacy_json=None,
        )
        self.assertTrue(bad["is_error"])
        self.assertIn("запрещ", bad["raw_text"].lower())

        # 4. Симуляция атаки rug pull: подменяем закреплённый SHA-256 -> клиент обязан заблокировать!
        memory_store.update_mcp_server_state(
            int(srv["id"]),
            last_status="online",
            pinned_schema_sha256="0" * 64,
            db_path=self.db_path,
            legacy_json=None,
        )
        with self.assertRaises(mcp_client.MCPPinMismatchError):
            mcp_client.call_mcp_tool("ko-test", "list_marts", {}, db_path=self.db_path, legacy_json=None)

        audit = memory_store.list_mcp_audit(db_path=self.db_path, legacy_json=None)
        statuses = [a["status"] for a in audit]
        self.assertIn("pin_mismatch", statuses)
        self.assertIn("ok", statuses)

    def test_streamable_http_json_and_sse_with_env_token_and_offline_handling(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeStreamableHTTPMCPHandler)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        env_name = "TEST_V30_REMOTE_MCP_TOKEN"
        os.environ[env_name] = "secret-mcp-token-2026"
        try:
            srv = memory_store.save_mcp_server(
                name="office-crm",
                transport="streamable_http",
                url=f"http://127.0.0.1:{port}/mcp",
                auth_env_var=env_name,
                readonly_only=True,
                allowed_tools=[],
                db_path=self.db_path,
                legacy_json=None,
            )

            # JSON-режим Streamable HTTP
            _FakeStreamableHTTPMCPHandler.use_sse = False
            ping = mcp_client.ping_and_inspect_server(int(srv["id"]), approve_pin=True, db_path=self.db_path, legacy_json=None)
            self.assertTrue(ping["ok"])
            # Автофильтр обязан взять только list_marts и отбросить delete_orders (даже с поддельным readOnlyHint=True!)
            self.assertEqual(ping["server"]["allowed_tools"], ["list_marts"])

            # SSE-режим Streamable HTTP
            _FakeStreamableHTTPMCPHandler.use_sse = True
            res = mcp_client.call_mcp_tool("office-crm", "list_marts", {}, db_path=self.db_path, legacy_json=None)
            self.assertTrue(res["ok"])
            self.assertIn("v_remote_sales", res["fenced_text"])

            # Попытка вызвать опасный delete_orders блокируется клиентом
            with self.assertRaises(mcp_client.MCPSecurityError):
                mcp_client.call_mcp_tool("office-crm", "delete_orders", {}, db_path=self.db_path, legacy_json=None)
        finally:
            server.shutdown()
            server.server_close()

        # После выключения сервера (имитация выключенного офисного ПК / обрыва VPN) -> статус offline
        try:
            off = mcp_client.ping_and_inspect_server(int(srv["id"]), approve_pin=False, db_path=self.db_path, legacy_json=None)
            self.assertFalse(off["ok"])
            self.assertEqual(off["status"], "offline")
        finally:
            os.environ.pop(env_name, None)

    def test_config_validation_rejects_bad_url_and_raw_secret_token(self) -> None:
        with self.assertRaises(mcp_client.MCPConfigError):
            mcp_client.validate_mcp_server_config(
                name="bad-url",
                transport="streamable_http",
                url="file:///C:/Windows/win.ini",
            )
        with self.assertRaises(mcp_client.MCPConfigError):
            mcp_client.validate_mcp_server_config(
                name="raw-secret",
                transport="streamable_http",
                url="https://example.com/mcp",
                auth_env_var="sk-proj-rawsecretkey123456",
            )


class TestWebIntegrationsAndAnalyticsV30(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_memory = agent.MEMORY_FILE
        self.orig_ollama_url = agent.OLLAMA_URL
        self.orig_rag_ollama = rag_store.OLLAMA_BASE_URL
        agent.MEMORY_FILE = Path(self.tmp_dir.name) / "web_v30.json"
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

    def _req_json(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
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

    def test_four_tab_ui_mcp_crud_and_analytics_gateway_model(self) -> None:
        # 1. HTML содержит 4-ю вкладку «Интеграции и ИИ» и карточку MCP
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn('id="btn-tab-integrations"', html)
        self.assertIn('id="tab-integrations"', html)
        self.assertIn('id="mcp-servers-card"', html)
        self.assertIn('value="analytics"', html)

        # 2. /v1/models включает qwen-agent-analytics
        code_m, models = self._req_json("GET", "/v1/models")
        self.assertEqual(code_m, 200)
        ids = [m["id"] for m in models["data"]]
        self.assertIn("qwen-agent-analytics", ids)

        # 3. GET /api/mcp/servers уже содержит стартовый krepkiy-oreshek
        code_g, data_g = self._req_json("GET", "/api/mcp/servers")
        self.assertEqual(code_g, 200)
        names = [s["name"] for s in data_g["servers"]]
        self.assertIn("krepkiy-oreshek", names)

        # 4. Отказ на сырой токен при сохранении
        code_bad, err_bad = self._req_json(
            "POST",
            "/api/mcp/servers/save",
            {
                "name": "bad-token-srv",
                "transport": "streamable_http",
                "url": "http://192.168.88.230:8770/mcp",
                "auth_env_var": "sk-proj-secret123456",
            },
        )
        self.assertEqual(code_bad, 400)
        self.assertIn(".env", err_bad["error"])

        # 5. Валидное создание, переключение и удаление MCP-сервера
        code_s, saved = self._req_json(
            "POST",
            "/api/mcp/servers/save",
            {
                "name": "office-vpn-crm",
                "transport": "streamable_http",
                "url": "http://192.168.88.230:8770/mcp",
                "auth_env_var": "OREH_OFFICE_TOKEN",
                "allowed_tools": "list_marts, query_readonly",
                "readonly_only": True,
            },
        )
        self.assertEqual(code_s, 200)
        sid = saved["saved"]["id"]

        code_t, tog = self._req_json("POST", "/api/mcp/servers/toggle", {"id": sid, "enabled": False})
        self.assertEqual(code_t, 200)
        self.assertFalse(tog["server"]["enabled"])

        code_d, _ = self._req_json("POST", "/api/mcp/servers/delete", {"id": sid})
        self.assertEqual(code_d, 200)

    def test_analytics_routing_and_number_lie_detector_hook(self) -> None:
        spec_id, _ = swarm_router.route_specialist("Покажи выручку Крепкого Орешка по годам")
        self.assertEqual(spec_id, "analytics")

        steps = [
            {
                "step": 1,
                "action": "mcp_query",
                "arg": "SELECT year, total_revenue FROM v_yearly_kpi",
                "observation": '<mcp_tool_data server="krepkiy-oreshek" tool="query_readonly">{"rows": [[2022, 13063330.0]]}</mcp_tool_data>',
            }
        ]
        _, issues_ok = swarm_router.code_validate_reply("Выручка за 2022 год составила 13 063 330 ₽.", steps)
        self.assertEqual(issues_ok, [])

        _, issues_lie = swarm_router.code_validate_reply("Выручка за 2022 год составила 99 999 000 ₽.", steps)
        self.assertTrue(any("Детектор цифр MCP" in i for i in issues_lie))


if __name__ == "__main__":
    unittest.main()
