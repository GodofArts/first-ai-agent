"""Универсальный безопасный MCP-клиент (JSON-RPC 2.0: stdio + Streamable HTTP) без внешних зависимостей.

Реализованные инженерные стандарты (Anthropic MCP Spec 2025/2026, OWASP MCP Top 10, NVIDIA, Google ADK):
- Два транспорта на stdlib Python: локальный `stdio` и сетевой `streamable_http` (JSON + SSE).
- Read-Only по умолчанию + белый список инструментов (Allowlist); аннотациям серверов слепо не доверяем.
- Schema Pinning (SHA-256 отпечаток манифеста инструментов) для защиты от подмены (rug pull / tool poisoning).
- Data Fencing (`<mcp_tool_data>...</mcp_tool_data>` + лимит символов) против Indirect Prompt Injection.
- Секреты (Bearer-токены) берутся только по имени переменной из `.env`, никогда не хранятся в SQLite.
- Полный аудит каждого вызова в таблице `mcp_audit_log`.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import llm_adapter
import memory_store

PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "qwen-local-agent-mcp-client", "version": "3.0.0"}

DEFAULT_STDIO_TIMEOUT_SEC = 15.0
DEFAULT_HTTP_TIMEOUT_SEC = 8.0
MAX_MCP_RESULT_CHARS = 3500

DANGEROUS_TOOL_RE = re.compile(
    r"(^|[_\-.])(delete|del|drop|remove|rm|write|update|insert|create|exec|execute|shell|cmd|"
    r"run_cmd|modify|alter|truncate|kill|shutdown|reboot|format|grant|revoke|upload|send_email|pay)($|[_\-.])",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Иерархия ошибок MCP-клиента
# ---------------------------------------------------------------------------


class MCPError(RuntimeError):
    """Базовая ошибка MCP-клиента."""


class MCPConfigError(MCPError):
    """Ошибка конфигурации MCP-сервера (URL, команда, имя переменной .env)."""


class MCPSecurityError(MCPError):
    """Отказ политики безопасности (Read-Only, Allowlist, опасное имя инструмента)."""


class MCPPinMismatchError(MCPSecurityError):
    """Схема инструментов MCP-сервера изменилась после закрепления SHA-256 (защита от rug pull)."""


class MCPConnectionError(MCPError):
    """Удалённый или локальный MCP-сервер недоступен (ПК выключен, VPN разорван и т.д.)."""


class MCPTimeoutError(MCPError):
    """Превышен таймаут ожидания ответа от MCP-сервера."""


# ---------------------------------------------------------------------------
# Валидация конфигурации, Schema Pinning, Allowlist и Data Fencing
# ---------------------------------------------------------------------------


def validate_mcp_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean:
        raise MCPConfigError("Для транспорта streamable_http укажите URL MCP-сервера.")
    if any(ch in clean for ch in ("\r", "\n", "\t", " ")):
        raise MCPConfigError("URL MCP-сервера не должен содержать пробелы или переносы строк.")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise MCPConfigError("Разрешены только HTTP/HTTPS URL (например http://192.168.88.230:8770/mcp).")
    return clean


def validate_mcp_server_config(
    *,
    name: str,
    transport: str,
    command: str = "",
    args: list[str] | None = None,
    url: str = "",
    auth_env_var: str = "",
) -> None:
    if not (name or "").strip():
        raise MCPConfigError("Укажите короткое имя MCP-сервера (например krepkiy-oreshek).")
    tr = (transport or "").strip().lower()
    if tr not in ("stdio", "streamable_http"):
        raise MCPConfigError("Транспорт должен быть 'stdio' (локальный) или 'streamable_http' (сетевой).")
    if tr == "stdio":
        if not (command or "").strip():
            raise MCPConfigError("Для stdio-сервера укажите команду запуска (например python).")
    else:
        validate_mcp_url(url)
    if (auth_env_var or "").strip():
        try:
            llm_adapter.validate_env_var_name(auth_env_var)
        except llm_adapter.LLMConfigError as err:
            raise MCPConfigError(str(err)) from err


def compute_tools_schema_hash(tools_list: list[dict[str, Any]]) -> str:
    """Вычисляет детерминированный SHA-256 хэш манифеста инструментов (Schema Pinning)."""
    canonical: list[dict[str, Any]] = []
    for item in tools_list:
        if not isinstance(item, dict):
            continue
        canonical.append(
            {
                "name": str(item.get("name", "")),
                "description": str(item.get("description", "")),
                "inputSchema": item.get("inputSchema") or {},
                "annotations": item.get("annotations") or {},
            }
        )
    canonical.sort(key=lambda x: x["name"])
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def is_tool_name_dangerous(tool_name: str) -> bool:
    return bool(DANGEROUS_TOOL_RE.search((tool_name or "").strip()))


def filter_safe_readonly_tool_names(tools_list: list[dict[str, Any]]) -> list[str]:
    """Подбирает список безопасных read-only инструментов при первичном одобрении сервера."""
    safe: list[str] = []
    for item in tools_list:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        if not name or is_tool_name_dangerous(name):
            continue
        ann = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
        if ann.get("destructiveHint") is True:
            continue
        safe.append(name)
    return safe


def check_tool_allowed(
    server_cfg: dict[str, Any],
    tool_name: str,
    tool_meta: dict[str, Any] | None = None,
) -> None:
    """Строгая проверка политики безопасности клиента (Default Deny + Read-Only + Allowlist)."""
    srv_name = str(server_cfg.get("name", "mcp"))
    if not server_cfg.get("enabled", False):
        raise MCPSecurityError(f"MCP-сервер '{srv_name}' отключён в настройках.")

    clean_tool = (tool_name or "").strip()
    if not clean_tool:
        raise MCPSecurityError("Не указано имя MCP-инструмента.")

    readonly_only = bool(server_cfg.get("readonly_only", True))
    allowed = [str(t).strip() for t in (server_cfg.get("allowed_tools") or []) if str(t).strip()]

    # 1. Белый список: если задан — инструмент обязан быть в нём (даже если readOnlyHint=True!)
    if allowed and clean_tool not in allowed:
        raise MCPSecurityError(
            f"Инструмент '{clean_tool}' не входит в белый список сервера '{srv_name}' "
            f"(разрешено: {', '.join(allowed)})."
        )

    # 2. Режим Read-Only: двойная проверка имени и аннотаций (не доверяем серверу слепо)
    if readonly_only:
        if is_tool_name_dangerous(clean_tool):
            raise MCPSecurityError(
                f"Отказ безопасности (Read-Only): инструмент '{clean_tool}' похож на изменяющую/опасную операцию."
            )
        ann = (tool_meta or {}).get("annotations") if isinstance(tool_meta, dict) else None
        if isinstance(ann, dict) and ann.get("destructiveHint") is True:
            raise MCPSecurityError(
                f"Отказ безопасности (Read-Only): инструмент '{clean_tool}' помечен как destructive."
            )
        if not allowed:
            # Default Deny: без явного белого списка разрешаем только readOnlyHint=True
            if not (isinstance(ann, dict) and ann.get("readOnlyHint") is True):
                raise MCPSecurityError(
                    f"Отказ безопасности (Default Deny): инструмент '{clean_tool}' не внесён в белый список "
                    f"и не подтверждён как read-only."
                )


def fence_mcp_data(
    server_name: str,
    tool_name: str,
    raw_text: str,
    *,
    max_chars: int = MAX_MCP_RESULT_CHARS,
) -> str:
    """Оборачивает данные MCP в защитную рамку (Data Fencing) против Indirect Prompt Injection."""
    safe_server = re.sub(r'["<>\r\n]', "", str(server_name or "mcp"))[:64]
    safe_tool = re.sub(r'["<>\r\n]', "", str(tool_name or "tool"))[:64]
    cleaned = str(raw_text or "").replace("</mcp_tool_data>", "[/mcp_tool_data]")
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + f"\n... [данные MCP обрезаны до {max_chars} символов]"
    return (
        f'<mcp_tool_data server="{safe_server}" tool="{safe_tool}" trust="untrusted_data">\n'
        f"{cleaned}\n"
        f"</mcp_tool_data>"
    )


def _extract_mcp_text_content(result_obj: Any) -> str:
    """Извлекает читаемый текст из MCP CallToolResult (`content: [{type: 'text', text: ...}]`)."""
    if not isinstance(result_obj, dict):
        return json.dumps(result_obj, ensure_ascii=False)
    content = result_obj.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and "text" in block:
                    parts.append(str(block["text"]))
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
            else:
                parts.append(str(block))
        return "\n".join(parts).strip()
    return json.dumps(result_obj, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Транспорт 1: Локальный MCP over Stdio (Windows-безопасный с таймаутом)
# ---------------------------------------------------------------------------


class StdioMCPSession:
    """Короткоживущая изолированная stdio-сессия MCP без «зомби»-процессов на Windows."""

    def __init__(
        self,
        command: str,
        args: list[str],
        *,
        cwd: str = "",
        timeout_sec: float = DEFAULT_STDIO_TIMEOUT_SEC,
    ) -> None:
        self.command = command
        self.args = list(args)
        self.cwd = cwd.strip() or None
        self.timeout_sec = max(2.0, float(timeout_sec))
        self._proc: subprocess.Popen[str] | None = None
        self._out_q: queue.Queue[str | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._next_id = 1
        self.server_info: dict[str, Any] = {}

    def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                self._out_q.put(line)
        except Exception:
            pass
        finally:
            self._out_q.put(None)

    def __enter__(self) -> "StdioMCPSession":
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "shell": False,
        }
        if self.cwd and Path(self.cwd).is_dir():
            kwargs["cwd"] = self.cwd
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        kwargs["env"] = env

        try:
            self._proc = subprocess.Popen([self.command, *self.args], **kwargs)
        except OSError as err:
            raise MCPConnectionError(f"Не удалось запустить локальный MCP-сервер ({self.command}): {err}") from err

        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader_thread.start()

        # Обязательный MCP handshake: initialize -> notifications/initialized
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        if isinstance(init_res, dict):
            self.server_info = dict(init_res.get("serverInfo") or {})
        self.notify("notifications/initialized", {})
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    def _send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise MCPConnectionError("Stdio MCP-сессия не запущена.")
        try:
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self._proc.stdin.flush()
        except OSError as err:
            raise MCPConnectionError(f"Обрыв записи в локальный MCP-сервер: {err}") from err

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

        deadline = time.monotonic() + self.timeout_sec
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise MCPTimeoutError(f"Локальный MCP-сервер не ответил на '{method}' за {self.timeout_sec:.0f}с.")
            try:
                line = self._out_q.get(timeout=min(rem, 0.5))
            except queue.Empty:
                continue
            if line is None:
                err_tail = ""
                if self._proc and self._proc.stderr:
                    try:
                        err_tail = self._proc.stderr.read().strip()[:250]
                    except Exception:
                        pass
                raise MCPConnectionError(
                    f"Локальный MCP-сервер завершился до ответа на '{method}'."
                    + (f" stderr: {err_tail}" if err_tail else "")
                )
            stripped = line.strip()
            if not stripped:
                continue
            try:
                resp = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(resp, dict) or resp.get("id") != req_id:
                continue
            if "error" in resp and resp["error"] is not None:
                err_obj = resp["error"]
                err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                raise MCPError(f"Ошибка MCP ({method}): {err_msg}")
            return resp.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        res = self.request("tools/list", {})
        tools_list = res.get("tools") if isinstance(res, dict) else []
        return [t for t in tools_list if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        res = self.request("tools/call", {"name": name, "arguments": arguments})
        is_err = bool(res.get("isError", False)) if isinstance(res, dict) else False
        return _extract_mcp_text_content(res), is_err


# ---------------------------------------------------------------------------
# Транспорт 2: Сетевой MCP Streamable HTTP (JSON + request-scoped SSE)
# ---------------------------------------------------------------------------


def _parse_streamable_http_body(raw_body: str, content_type: str, expected_id: int) -> dict[str, Any]:
    ct = (content_type or "").lower()
    if "text/event-stream" in ct:
        last_obj: dict[str, Any] | None = None
        for line in raw_body.splitlines():
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                obj = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                last_obj = obj
                if obj.get("id") == expected_id:
                    return obj
        if last_obj is not None:
            return last_obj
        raise MCPError("Streamable HTTP вернул пустой SSE-поток без JSON-RPC ответа.")

    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError as err:
        raise MCPError(f"Удалённый MCP-сервер вернул невалидный JSON: {raw_body[:160]}") from err
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and item.get("id") == expected_id:
                return item
        if parsed and isinstance(parsed[0], dict):
            return parsed[0]
    if isinstance(parsed, dict):
        return parsed
    raise MCPError("Неожиданный формат ответа от удалённого MCP-сервера.")


class StreamableHTTPMCPSession:
    """Клиент современного стандарта MCP Streamable HTTP (2025/2026) на Python stdlib."""

    def __init__(
        self,
        url: str,
        *,
        auth_env_var: str = "",
        timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    ) -> None:
        self.url = validate_mcp_url(url)
        self.auth_env_var = (auth_env_var or "").strip()
        self.timeout_sec = max(2.0, float(timeout_sec))
        self.session_id: str = ""
        self.server_info: dict[str, Any] = {}
        self._next_id = 1

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.auth_env_var:
            token = llm_adapter.resolve_api_key(self.auth_env_var)
            if not token:
                raise MCPConfigError(
                    f"Не найден токен доступа в переменной окружения/.env '{self.auth_env_var}'."
                )
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def __enter__(self) -> "StreamableHTTPMCPSession":
        init_res = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        if isinstance(init_res, dict):
            self.server_info = dict(init_res.get("serverInfo") or {})
        try:
            self.notify("notifications/initialized", {})
        except MCPError:
            # Некоторые stateless HTTP MCP-серверы не требуют отдельного уведомления
            pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        req = urllib.request.Request(
            self.url,
            data=json.dumps(msg, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec):
                pass
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params

        req = urllib.request.Request(
            self.url,
            data=json.dumps(msg, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid.strip()
                ct = resp.headers.get("Content-Type", "application/json")
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                raise MCPSecurityError(f"Удалённый MCP-сервер отклонил авторизацию (HTTP {err.code}).") from err
            body = ""
            try:
                body = err.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            raise MCPConnectionError(f"Ошибка HTTP {err.code} от удалённого MCP-сервера: {body}") from err
        except TimeoutError as err:
            raise MCPTimeoutError(
                f"Удалённый MCP-сервер ({self.url}) не ответил за {self.timeout_sec:.0f}с "
                f"(возможно, офисный ПК выключен или VPN отключён)."
            ) from err
        except (urllib.error.URLError, OSError) as err:
            raise MCPConnectionError(
                f"Удалённый MCP-сервер ({self.url}) недоступен — проверьте VPN и работу сервера ({err})."
            ) from err

        obj = _parse_streamable_http_body(raw, ct, req_id)
        if "error" in obj and obj["error"] is not None:
            err_obj = obj["error"]
            err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
            raise MCPError(f"Ошибка удалённого MCP ({method}): {err_msg}")
        return obj.get("result")

    def list_tools(self) -> list[dict[str, Any]]:
        res = self.request("tools/list", {})
        tools_list = res.get("tools") if isinstance(res, dict) else []
        return [t for t in tools_list if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        res = self.request("tools/call", {"name": name, "arguments": arguments})
        is_err = bool(res.get("isError", False)) if isinstance(res, dict) else False
        return _extract_mcp_text_content(res), is_err


def _open_session(server_cfg: dict[str, Any]):
    tr = str(server_cfg.get("transport", "stdio")).lower()
    if tr == "stdio":
        return StdioMCPSession(
            command=str(server_cfg.get("command", "")),
            args=[str(a) for a in (server_cfg.get("args") or [])],
            cwd=str(server_cfg.get("cwd", "")),
        )
    if tr == "streamable_http":
        return StreamableHTTPMCPSession(
            url=str(server_cfg.get("url", "")),
            auth_env_var=str(server_cfg.get("auth_env_var", "")),
        )
    raise MCPConfigError(f"Неизвестный транспорт MCP: {tr}")


# ---------------------------------------------------------------------------
# Высокоуровневые операции: Ping/Approve Schema + Защищённый вызов + Аудит
# ---------------------------------------------------------------------------


def ping_and_inspect_server(
    server_id: int,
    *,
    approve_pin: bool = True,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, Any]:
    """Проверяет связь с MCP-сервером, забирает tools/list и при approve_pin закрепляет SHA-256."""
    srv = memory_store.get_mcp_server(server_id=server_id, db_path=db_path, legacy_json=legacy_json)
    if srv is None:
        raise MCPConfigError("MCP-сервер не найден.")

    t0 = time.perf_counter()
    try:
        with _open_session(srv) as sess:
            tools_list = sess.list_tools()
            schema_hash = compute_tools_schema_hash(tools_list)
            latency_ms = int((time.perf_counter() - t0) * 1000)

            old_pin = str(srv.get("pinned_schema_sha256") or "")
            pin_changed = bool(old_pin and old_pin != schema_hash)

            new_allowed = list(srv.get("allowed_tools") or [])
            if not new_allowed and approve_pin:
                new_allowed = filter_safe_readonly_tool_names(tools_list)

            status = "online"
            err_msg = ""
            pin_to_save: str | None = schema_hash if approve_pin else None
            if pin_changed and not approve_pin:
                status = "pin_mismatch"
                err_msg = "Схема инструментов изменилась! Требуется повторное одобрение пользователем."

            updated = memory_store.update_mcp_server_state(
                server_id,
                last_status=status,
                last_error=err_msg,
                pinned_schema_sha256=pin_to_save,
                cached_tools=tools_list,
                allowed_tools=new_allowed,
                db_path=db_path,
                legacy_json=legacy_json,
            )
            memory_store.record_mcp_audit(
                server_name=str(srv["name"]),
                tool_name="tools/list (ping)",
                args_summary=f"approve_pin={approve_pin}",
                status="ok" if status == "online" else status,
                latency_ms=latency_ms,
                result_chars=len(json.dumps(tools_list, ensure_ascii=False)),
                error_text=err_msg,
                db_path=db_path,
                legacy_json=legacy_json,
            )
            return {
                "ok": status == "online",
                "status": status,
                "latency_ms": latency_ms,
                "server_info": sess.server_info,
                "tools_count": len(tools_list),
                "schema_sha256": schema_hash,
                "pin_changed": pin_changed,
                "server": updated,
            }
    except MCPError as err:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        st = "offline" if isinstance(err, (MCPConnectionError, MCPTimeoutError)) else "error"
        updated = memory_store.update_mcp_server_state(
            server_id,
            last_status=st,
            last_error=str(err),
            db_path=db_path,
            legacy_json=legacy_json,
        )
        memory_store.record_mcp_audit(
            server_name=str(srv["name"]),
            tool_name="tools/list (ping)",
            args_summary="",
            status=st,
            latency_ms=latency_ms,
            error_text=str(err),
            db_path=db_path,
            legacy_json=legacy_json,
        )
        return {
            "ok": False,
            "status": st,
            "latency_ms": latency_ms,
            "error": str(err),
            "server": updated,
        }


def call_mcp_tool(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    fence: bool = True,
    db_path: Path = memory_store.DEFAULT_DB_FILE,
    legacy_json: Path | None = memory_store.LEGACY_JSON_FILE,
) -> dict[str, Any]:
    """Вызывает инструмент MCP-сервера с полной цепочкой проверок: Allowlist -> Pinning -> Fence -> Audit."""
    srv = memory_store.get_mcp_server(name=server_name, db_path=db_path, legacy_json=legacy_json)
    if srv is None:
        raise MCPConfigError(f"MCP-сервер '{server_name}' не зарегистрирован.")

    args = dict(arguments or {})
    args_summary = json.dumps(args, ensure_ascii=False)[:220]
    t0 = time.perf_counter()

    # Предварительная проверка политики безопасности (до запуска процесса/сети!)
    try:
        cached_meta = next(
            (t for t in (srv.get("cached_tools") or []) if isinstance(t, dict) and t.get("name") == tool_name),
            None,
        )
        check_tool_allowed(srv, tool_name, cached_meta)
    except MCPSecurityError as err:
        memory_store.record_mcp_audit(
            server_name=str(srv["name"]),
            tool_name=tool_name,
            args_summary=args_summary,
            status="blocked",
            latency_ms=int((time.perf_counter() - t0) * 1000),
            error_text=str(err),
            db_path=db_path,
            legacy_json=legacy_json,
        )
        raise

    try:
        with _open_session(srv) as sess:
            live_tools = sess.list_tools()
            live_hash = compute_tools_schema_hash(live_tools)
            pinned_hash = str(srv.get("pinned_schema_sha256") or "")

            # Защита от rug pull: если схема была закреплена и изменилась — блокируем!
            if pinned_hash and live_hash != pinned_hash:
                msg = (
                    f"Схема инструментов MCP-сервера '{srv['name']}' изменилась после закрепления! "
                    f"Вызов заблокирован (защита от подмены). Перепроверьте сервер во вкладке «Интеграции и ИИ»."
                )
                memory_store.update_mcp_server_state(
                    int(srv["id"]),
                    last_status="pin_mismatch",
                    last_error=msg,
                    cached_tools=live_tools,
                    db_path=db_path,
                    legacy_json=legacy_json,
                )
                memory_store.record_mcp_audit(
                    server_name=str(srv["name"]),
                    tool_name=tool_name,
                    args_summary=args_summary,
                    status="pin_mismatch",
                    latency_ms=int((time.perf_counter() - t0) * 1000),
                    error_text=msg,
                    db_path=db_path,
                    legacy_json=legacy_json,
                )
                raise MCPPinMismatchError(msg)

            # Первичное автозакрепление, если сервер ещё не проверялся, но инструмент в белом списке
            if not pinned_hash:
                memory_store.update_mcp_server_state(
                    int(srv["id"]),
                    last_status="online",
                    last_error="",
                    pinned_schema_sha256=live_hash,
                    cached_tools=live_tools,
                    db_path=db_path,
                    legacy_json=legacy_json,
                )

            live_meta = next((t for t in live_tools if t.get("name") == tool_name), None)
            if live_meta is None:
                raise MCPError(f"Инструмент '{tool_name}' отсутствует на MCP-сервере '{srv['name']}'.")
            check_tool_allowed(srv, tool_name, live_meta)

            raw_text, is_error = sess.call_tool(tool_name, args)
            latency_ms = int((time.perf_counter() - t0) * 1000)

            memory_store.update_mcp_server_state(
                int(srv["id"]),
                last_status="online",
                last_error="",
                db_path=db_path,
                legacy_json=legacy_json,
            )
            memory_store.record_mcp_audit(
                server_name=str(srv["name"]),
                tool_name=tool_name,
                args_summary=args_summary,
                status="error" if is_error else "ok",
                latency_ms=latency_ms,
                result_chars=len(raw_text),
                error_text=raw_text[:280] if is_error else "",
                db_path=db_path,
                legacy_json=legacy_json,
            )

            fenced = fence_mcp_data(str(srv["name"]), tool_name, raw_text) if fence else raw_text
            return {
                "ok": not is_error,
                "is_error": is_error,
                "server": str(srv["name"]),
                "tool": tool_name,
                "latency_ms": latency_ms,
                "raw_text": raw_text,
                "fenced_text": fenced,
                "schema_sha256": live_hash,
            }
    except MCPSecurityError:
        raise
    except MCPError as err:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        st = "offline" if isinstance(err, (MCPConnectionError, MCPTimeoutError)) else "error"
        memory_store.update_mcp_server_state(
            int(srv["id"]),
            last_status=st,
            last_error=str(err),
            db_path=db_path,
            legacy_json=legacy_json,
        )
        memory_store.record_mcp_audit(
            server_name=str(srv["name"]),
            tool_name=tool_name,
            args_summary=args_summary,
            status=st,
            latency_ms=latency_ms,
            error_text=str(err),
            db_path=db_path,
            legacy_json=legacy_json,
        )
        raise
