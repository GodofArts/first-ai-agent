"""
Универсальный плагинный LLM-адаптер (Qwen Agent v2.7, 0 сторонних зависимостей).

Поддерживает из коробки 4 протокола, покрывающих все локальные, серверные и облачные LLM:
  1. ollama        — нативный Ollama API (/api/chat, JSON Schema, think=false, /api/tags).
  2. openai_compat — единый OpenAI-совместимый стандарт (Magnitude, LM Studio, llama.cpp,
                     vLLM, NVIDIA NIM, OpenRouter, OpenAI/Codex, GitHub Models, DeepSeek, Groq).
  3. anthropic     — нативный Anthropic Messages API (/v1/messages).
  4. gemini        — нативный Google Gemini REST API (generateContent).

Любой сторонний движок подключается без правки ядра через register_adapter(name, AdapterClass).
Безопасность: API-ключи читаются ТОЛЬКО из os.environ или локального .env (в .gitignore),
никогда не сохраняются в SQLite и не возвращаются наружу.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = BASE_DIR / ".env"

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)


# ---------------------------------------------------------------------------
# Иерархия ошибок и типизированные структуры данных
# ---------------------------------------------------------------------------


class LLMError(RuntimeError):
    """Базовая ошибка взаимодействия с LLM-провайдером."""


class LLMConfigError(LLMError):
    """Ошибка конфигурации профиля (неверный URL, провайдер или env-переменная ключа)."""


class LLMAuthError(LLMError):
    """Ошибка авторизации (401/403 или отсутствует API-ключ в .env)."""


class LLMConnectionError(LLMError):
    """Сервер модели недоступен (отказ соединения, DNS, сетевой сбой)."""


class LLMTimeoutError(LLMError):
    """Превышен таймаут ожидания ответа от модели."""


class LLMRateLimitError(LLMError):
    """Превышен лимит запросов (HTTP 429)."""


class LLMProtocolError(LLMError):
    """Некорректный формат ответа сервера или HTTP 4xx/5xx."""


@dataclass(frozen=True)
class LLMProfile:
    name: str
    provider: str
    base_url: str
    model: str
    api_key_env: str = ""
    num_ctx: int = 4096
    timeout_sec: int = 90
    id: int | None = None
    is_active: bool = False

    def to_public_dict(self, *, env_file: Path = DEFAULT_ENV_FILE) -> dict[str, object]:
        """Возвращает безопасное представление профиля (НИКОГДА не включает сам секретный ключ)."""
        key_env = self.api_key_env.strip()
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "api_key_env": key_env,
            "has_api_key": has_api_key(key_env, env_file=env_file) if key_env else True,
            "num_ctx": int(self.num_ctx),
            "timeout_sec": int(self.timeout_sec),
            "is_active": bool(self.is_active),
        }


@dataclass(frozen=True)
class LLMResponse:
    content: str
    provider: str
    model: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_per_sec: float = 0.0
    reasoning: str = ""
    finish_reason: str = "stop"


# ---------------------------------------------------------------------------
# Безопасная валидация URL, чтение .env и очистка <think>
# ---------------------------------------------------------------------------


def validate_base_url(url: str) -> str:
    clean = (url or "").strip().rstrip("/")
    if not clean:
        raise LLMConfigError("Укажите базовый URL сервера модели (например http://127.0.0.1:11434).")
    if any(ch in clean for ch in ("\r", "\n", " ")):
        raise LLMConfigError("URL содержит недопустимые пробелы или переводы строк.")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LLMConfigError("Поддерживаются только корректные http:// или https:// адреса.")
    return clean


def validate_env_var_name(env_name: str) -> str:
    clean = (env_name or "").strip()
    if not clean:
        return ""
    if clean.lower().startswith(("sk-", "gsk_", "xai-", "aiza")) or len(clean) > 64 or not ENV_NAME_RE.match(clean):
        raise LLMConfigError(
            "В поле ключа указывается только ИМЯ переменной окружения (например OPENAI_API_KEY), "
            "а не сам секретный ключ. Сам ключ храните в локальном файле .env."
        )
    return clean


def load_dotenv_map(env_file: Path = DEFAULT_ENV_FILE) -> dict[str, str]:
    """Читает локальный .env в словарь (не изменяя глобальный os.environ и не логируя значения)."""
    result: dict[str, str] = {}
    if not env_file or not env_file.is_file():
        return result
    try:
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if ENV_NAME_RE.match(key):
                result[key] = val
    except OSError:
        return result
    return result


def resolve_api_key(api_key_env: str, *, env_file: Path = DEFAULT_ENV_FILE) -> str:
    clean = (api_key_env or "").strip()
    if not clean:
        return ""
    validate_env_var_name(clean)
    val = os.environ.get(clean, "").strip()
    if val:
        return val
    return load_dotenv_map(env_file).get(clean, "").strip()


def has_api_key(api_key_env: str, *, env_file: Path = DEFAULT_ENV_FILE) -> bool:
    clean = (api_key_env or "").strip()
    if not clean:
        return True
    try:
        return bool(resolve_api_key(clean, env_file=env_file))
    except LLMConfigError:
        return False


def strip_think_tags(text: str) -> tuple[str, str]:
    """
    Отделяет рассуждения <think>...</think> (Qwen3/3.5/3.6, DeepSeek-R1) от чистого ответа,
    чтобы JSON-парсер маршрутизатора и финальный ответ не ломались.
    """
    raw = text or ""
    blocks = [m.strip() for m in THINK_TAG_RE.findall(raw) if m.strip()]
    clean = THINK_TAG_RE.sub("", raw).strip()
    return clean, "\n".join(blocks)


def _calc_tok_s(completion_tokens: int, latency_ms: int, eval_duration_ns: int = 0) -> float:
    if completion_tokens <= 0:
        return 0.0
    if eval_duration_ns > 0:
        sec = eval_duration_ns / 1_000_000_000.0
    else:
        sec = max(latency_ms / 1000.0, 0.001)
    return round(completion_tokens / sec, 1)


def _http_json(
    url: str,
    *,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as err:
        err_body = ""
        try:
            err_body = err.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        if err.code in (401, 403):
            raise LLMAuthError(f"Ошибка авторизации HTTP {err.code}: проверьте API-ключ в .env. {err_body}") from err
        if err.code == 429:
            raise LLMRateLimitError(f"Превышен лимит запросов HTTP 429: {err_body}") from err
        raise LLMProtocolError(f"HTTP {err.code}: {err_body or err.reason}") from err
    except TimeoutError as err:
        raise LLMTimeoutError(f"Таймаут ожидания ответа ({timeout} сек): {url}") from err
    except urllib.error.URLError as err:
        if isinstance(err.reason, TimeoutError):
            raise LLMTimeoutError(f"Таймаут ожидания ответа ({timeout} сек): {url}") from err
        raise LLMConnectionError(f"Не удалось подключиться к {url}: {err.reason}") from err
    except json.JSONDecodeError as err:
        raise LLMProtocolError(f"Сервер вернул некорректный JSON: {err}") from err


# ---------------------------------------------------------------------------
# Плагинный базовый класс и 4 встроенных адаптера
# ---------------------------------------------------------------------------


class BaseLLMAdapter:
    provider_id: str = "custom"
    label: str = "Кастомный адаптер"
    default_base_url: str = ""
    requires_api_key: bool = False

    def __init__(self, profile: LLMProfile, *, env_file: Path = DEFAULT_ENV_FILE) -> None:
        self.profile = profile
        self.env_file = env_file

    def _get_key(self, *, required: bool = False) -> str:
        key = resolve_api_key(self.profile.api_key_env, env_file=self.env_file) if self.profile.api_key_env else ""
        if required and not key:
            env_hint = self.profile.api_key_env or "API_KEY"
            raise LLMAuthError(f"API-ключ не найден в переменных среды или .env (ожидается переменная {env_hint}).")
        return key

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        format_schema: dict[str, object] | None = None,
        temperature: float = 0.0,
        num_predict: int = 300,
    ) -> LLMResponse:
        raise NotImplementedError

    def health_check(self) -> dict[str, object]:
        raise NotImplementedError


class OllamaAdapter(BaseLLMAdapter):
    provider_id = "ollama"
    label = "Ollama (нативный локальный/удалённый)"
    default_base_url = "http://127.0.0.1:11434"
    requires_api_key = False

    def _chat_url(self) -> str:
        base = validate_base_url(self.profile.base_url)
        if base.endswith("/api/chat"):
            return base
        return f"{base}/api/chat"

    def _tags_url(self) -> str:
        base = validate_base_url(self.profile.base_url)
        if base.endswith("/api/chat"):
            base = base[:-len("/api/chat")]
        return f"{base}/api/tags"

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        format_schema: dict[str, object] | None = None,
        temperature: float = 0.0,
        num_predict: int = 300,
    ) -> LLMResponse:
        url = self._chat_url()
        payload: dict[str, Any] = {
            "model": self.profile.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {
                "num_ctx": int(self.profile.num_ctx or 4096),
                "num_predict": int(num_predict),
                "temperature": float(temperature),
            },
        }
        if format_schema is not None:
            payload["format"] = format_schema
        elif json_mode:
            payload["format"] = "json"

        headers: dict[str, str] = {}
        key = self._get_key(required=False)
        if key:
            headers["Authorization"] = f"Bearer {key}"

        t0 = time.perf_counter()
        raw = _http_json(url, method="POST", payload=payload, headers=headers, timeout=int(self.profile.timeout_sec or 90))
        latency_ms = int(round((time.perf_counter() - t0) * 1000))

        msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
        raw_content = str(msg.get("content", ""))
        clean_content, think_part = strip_think_tags(raw_content)
        reasoning = str(msg.get("thinking", "") or think_part).strip()

        prompt_tokens = int(raw.get("prompt_eval_count", 0) or 0)
        completion_tokens = int(raw.get("eval_count", 0) or 0)
        eval_dur_ns = int(raw.get("eval_duration", 0) or 0)

        return LLMResponse(
            content=clean_content,
            provider=self.provider_id,
            model=self.profile.model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tokens_per_sec=_calc_tok_s(completion_tokens, latency_ms, eval_dur_ns),
            reasoning=reasoning,
            finish_reason=str(raw.get("done_reason") or "stop"),
        )

    def health_check(self) -> dict[str, object]:
        t0 = time.perf_counter()
        headers: dict[str, str] = {}
        key = self._get_key(required=False)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        raw = _http_json(self._tags_url(), method="GET", headers=headers, timeout=5)
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        models = [str(m.get("name", "")) for m in (raw.get("models") or []) if isinstance(m, dict) and m.get("name")]
        has_model = any(m == self.profile.model or m.startswith(f"{self.profile.model}:") for m in models)
        return {
            "ok": True,
            "provider": self.provider_id,
            "latency_ms": latency_ms,
            "models": models[:25],
            "model_found": has_model,
            "message": (
                f"Ollama доступна ({latency_ms} мс). Модель {self.profile.model} найдена."
                if has_model
                else f"Ollama доступна ({latency_ms} мс), но модель '{self.profile.model}' не найдена в списке ({len(models)} шт.)."
            ),
        }


class OpenAICompatAdapter(BaseLLMAdapter):
    provider_id = "openai_compat"
    label = "OpenAI-совместимый (Magnitude, LM Studio, llama.cpp, vLLM, OpenAI/Codex, DeepSeek, GitHub)"
    default_base_url = "http://127.0.0.1:8000/v1"
    requires_api_key = False

    def _v1_root(self) -> str:
        base = validate_base_url(self.profile.base_url)
        if base.endswith("/chat/completions"):
            return base[:-len("/chat/completions")]
        if base.endswith("/v1"):
            return base
        return f"{base}/v1"

    def _build_payload(
        self,
        messages: list[dict[str, str]],
        *,
        mode: str,
        format_schema: dict[str, object] | None,
        temperature: float,
        num_predict: int,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.profile.model,
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": int(num_predict),
            "stream": False,
        }
        if mode == "json_schema" and format_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "agent_output",
                    "strict": True,
                    "schema": format_schema,
                },
            }
        elif mode == "json_object":
            payload["response_format"] = {"type": "json_object"}
        return payload

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        format_schema: dict[str, object] | None = None,
        temperature: float = 0.0,
        num_predict: int = 300,
    ) -> LLMResponse:
        url = f"{self._v1_root()}/chat/completions"
        headers: dict[str, str] = {}
        key = self._get_key(required=bool(self.profile.api_key_env.strip()))
        if key:
            headers["Authorization"] = f"Bearer {key}"

        # Авто-откат Structured Output: json_schema -> json_object -> plain text JSON
        modes: list[str]
        if format_schema is not None:
            modes = ["json_schema", "json_object", "plain"]
        elif json_mode:
            modes = ["json_object", "plain"]
        else:
            modes = ["plain"]

        last_err: Exception | None = None
        raw: dict[str, Any] = {}
        t0 = time.perf_counter()
        for idx, mode in enumerate(modes):
            payload = self._build_payload(
                messages,
                mode=mode,
                format_schema=format_schema,
                temperature=temperature,
                num_predict=num_predict,
            )
            try:
                raw = _http_json(url, method="POST", payload=payload, headers=headers, timeout=int(self.profile.timeout_sec or 90))
                last_err = None
                break
            except LLMProtocolError as err:
                last_err = err
                # Если сервер не поддерживает response_format (HTTP 400/422) — пробуем более простой режим
                if idx + 1 < len(modes) and ("HTTP 400" in str(err) or "HTTP 422" in str(err)):
                    continue
                raise
        if last_err is not None:
            raise last_err

        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        choices = raw.get("choices") if isinstance(raw.get("choices"), list) else []
        if not choices or not isinstance(choices[0], dict):
            raise LLMProtocolError("Ответ OpenAI-совместимого сервера не содержит choices[0].")

        msg = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
        raw_content = str(msg.get("content") or "")
        clean_content, think_part = strip_think_tags(raw_content)
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or think_part).strip()

        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)

        return LLMResponse(
            content=clean_content,
            provider=self.provider_id,
            model=str(raw.get("model") or self.profile.model),
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tokens_per_sec=_calc_tok_s(completion_tokens, latency_ms),
            reasoning=reasoning,
            finish_reason=str(choices[0].get("finish_reason") or "stop"),
        )

    def health_check(self) -> dict[str, object]:
        t0 = time.perf_counter()
        headers: dict[str, str] = {}
        key = self._get_key(required=bool(self.profile.api_key_env.strip()))
        if key:
            headers["Authorization"] = f"Bearer {key}"
        raw = _http_json(f"{self._v1_root()}/models", method="GET", headers=headers, timeout=6)
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        data_list = raw.get("data") if isinstance(raw.get("data"), list) else []
        models = [str(m.get("id", "")) for m in data_list if isinstance(m, dict) and m.get("id")]
        has_model = (not models) or (self.profile.model in models)
        return {
            "ok": True,
            "provider": self.provider_id,
            "latency_ms": latency_ms,
            "models": models[:25],
            "model_found": has_model,
            "message": f"OpenAI-совместимый сервер доступен ({latency_ms} мс, моделей: {len(models)}).",
        }


class AnthropicAdapter(BaseLLMAdapter):
    provider_id = "anthropic"
    label = "Anthropic Claude (нативный Messages API)"
    default_base_url = "https://api.anthropic.com"
    requires_api_key = True

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        format_schema: dict[str, object] | None = None,
        temperature: float = 0.0,
        num_predict: int = 300,
    ) -> LLMResponse:
        base = validate_base_url(self.profile.base_url)
        url = base if base.endswith("/v1/messages") else f"{base}/v1/messages"
        key = self._get_key(required=True)

        system_parts: list[str] = []
        conv: list[dict[str, str]] = []
        for m in messages:
            role = str(m.get("role", "user"))
            content = str(m.get("content", ""))
            if role == "system":
                system_parts.append(content)
            else:
                conv.append({"role": "assistant" if role == "assistant" else "user", "content": content})
        if not conv:
            conv = [{"role": "user", "content": "Привет"}]
        if json_mode or format_schema is not None:
            system_parts.append("Верни ТОЛЬКО валидный JSON без пояснений и без markdown-разметки.")

        payload: dict[str, Any] = {
            "model": self.profile.model,
            "max_tokens": max(64, int(num_predict)),
            "temperature": float(temperature),
            "messages": conv,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)

        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        }
        t0 = time.perf_counter()
        raw = _http_json(url, method="POST", payload=payload, headers=headers, timeout=int(self.profile.timeout_sec or 90))
        latency_ms = int(round((time.perf_counter() - t0) * 1000))

        blocks = raw.get("content") if isinstance(raw.get("content"), list) else []
        text_parts = [str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        clean_content, think_part = strip_think_tags("".join(text_parts))

        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        prompt_tokens = int(usage.get("input_tokens", 0) or 0)
        completion_tokens = int(usage.get("output_tokens", 0) or 0)

        return LLMResponse(
            content=clean_content,
            provider=self.provider_id,
            model=str(raw.get("model") or self.profile.model),
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tokens_per_sec=_calc_tok_s(completion_tokens, latency_ms),
            reasoning=think_part,
            finish_reason=str(raw.get("stop_reason") or "stop"),
        )

    def health_check(self) -> dict[str, object]:
        key = self._get_key(required=True)
        base = validate_base_url(self.profile.base_url)
        url = f"{base}/v1/models"
        t0 = time.perf_counter()
        raw = _http_json(
            url,
            method="GET",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            timeout=6,
        )
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        data_list = raw.get("data") if isinstance(raw.get("data"), list) else []
        models = [str(m.get("id", "")) for m in data_list if isinstance(m, dict) and m.get("id")]
        return {
            "ok": True,
            "provider": self.provider_id,
            "latency_ms": latency_ms,
            "models": models[:20],
            "model_found": (not models) or (self.profile.model in models),
            "message": f"Anthropic API доступен ({latency_ms} мс, моделей: {len(models)}).",
        }


class GeminiAdapter(BaseLLMAdapter):
    provider_id = "gemini"
    label = "Google Gemini (нативный REST API)"
    default_base_url = "https://generativelanguage.googleapis.com"
    requires_api_key = True

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        format_schema: dict[str, object] | None = None,
        temperature: float = 0.0,
        num_predict: int = 300,
    ) -> LLMResponse:
        base = validate_base_url(self.profile.base_url)
        key = self._get_key(required=True)
        model_id = urllib.parse.quote(self.profile.model.strip(), safe="")
        url = f"{base}/v1beta/models/{model_id}:generateContent"

        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = str(m.get("role", "user"))
            content = str(m.get("content", ""))
            if role == "system":
                system_parts.append(content)
            else:
                g_role = "model" if role == "assistant" else "user"
                contents.append({"role": g_role, "parts": [{"text": content}]})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Привет"}]}]

        gen_cfg: dict[str, Any] = {
            "temperature": float(temperature),
            "maxOutputTokens": max(64, int(num_predict)),
        }
        if json_mode or format_schema is not None:
            gen_cfg["responseMimeType"] = "application/json"

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        t0 = time.perf_counter()
        raw = _http_json(
            url,
            method="POST",
            payload=payload,
            headers={"x-goog-api-key": key},
            timeout=int(self.profile.timeout_sec or 90),
        )
        latency_ms = int(round((time.perf_counter() - t0) * 1000))

        cands = raw.get("candidates") if isinstance(raw.get("candidates"), list) else []
        if not cands or not isinstance(cands[0], dict):
            raise LLMProtocolError("Ответ Gemini API не содержит candidates[0].")
        parts = ((cands[0].get("content") or {}).get("parts")) or []
        text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        clean_content, think_part = strip_think_tags(text)

        usage = raw.get("usageMetadata") if isinstance(raw.get("usageMetadata"), dict) else {}
        prompt_tokens = int(usage.get("promptTokenCount", 0) or 0)
        completion_tokens = int(usage.get("candidatesTokenCount", 0) or 0)

        return LLMResponse(
            content=clean_content,
            provider=self.provider_id,
            model=self.profile.model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            tokens_per_sec=_calc_tok_s(completion_tokens, latency_ms),
            reasoning=think_part,
            finish_reason=str(cands[0].get("finishReason") or "STOP"),
        )

    def health_check(self) -> dict[str, object]:
        key = self._get_key(required=True)
        base = validate_base_url(self.profile.base_url)
        t0 = time.perf_counter()
        raw = _http_json(
            f"{base}/v1beta/models",
            method="GET",
            headers={"x-goog-api-key": key},
            timeout=6,
        )
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        items = raw.get("models") if isinstance(raw.get("models"), list) else []
        models = [str(m.get("name", "")).replace("models/", "") for m in items if isinstance(m, dict) and m.get("name")]
        return {
            "ok": True,
            "provider": self.provider_id,
            "latency_ms": latency_ms,
            "models": models[:20],
            "model_found": (not models) or (self.profile.model in models),
            "message": f"Google Gemini API доступен ({latency_ms} мс, моделей: {len(models)}).",
        }


# ---------------------------------------------------------------------------
# Плагинный реестр адаптеров и готовые пресеты
# ---------------------------------------------------------------------------

ADAPTER_REGISTRY: dict[str, type[BaseLLMAdapter]] = {}


def register_adapter(provider_id: str, adapter_cls: type[BaseLLMAdapter]) -> None:
    """Регистрирует новый LLM-адаптер в плагинном реестре без изменения кода агента."""
    key = (provider_id or "").strip().lower()
    if not key or not issubclass(adapter_cls, BaseLLMAdapter):
        raise LLMConfigError("Адаптер должен наследовать BaseLLMAdapter и иметь непустой provider_id.")
    ADAPTER_REGISTRY[key] = adapter_cls


register_adapter("ollama", OllamaAdapter)
register_adapter("openai_compat", OpenAICompatAdapter)
register_adapter("anthropic", AnthropicAdapter)
register_adapter("gemini", GeminiAdapter)


PROVIDER_PRESETS: list[dict[str, object]] = [
    {
        "preset": "ollama_local",
        "label": "Ollama (локальный)",
        "provider": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "qwen3.5:4b",
        "api_key_env": "",
    },
    {
        "preset": "magnitude_local",
        "label": "Magnitude (Qwen3.6-35B-A3B локальный)",
        "provider": "openai_compat",
        "base_url": "http://127.0.0.1:8000/v1",
        "model": "qwen3.6-35b-a3b",
        "api_key_env": "",
    },
    {
        "preset": "lmstudio_local",
        "label": "LM Studio / llama.cpp server (локальный)",
        "provider": "openai_compat",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "api_key_env": "",
    },
    {
        "preset": "openai_codex",
        "label": "OpenAI / Codex модели",
        "provider": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_env": "OPENAI_API_KEY",
    },
    {
        "preset": "github_models",
        "label": "GitHub Models (Copilot экосистема)",
        "provider": "openai_compat",
        "base_url": "https://models.inference.ai.azure.com",
        "model": "gpt-4o-mini",
        "api_key_env": "GITHUB_TOKEN",
    },
    {
        "preset": "deepseek",
        "label": "DeepSeek API",
        "provider": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    {
        "preset": "anthropic",
        "label": "Anthropic Claude API",
        "provider": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-20250514",
        "api_key_env": "ANTHROPIC_API_KEY",
    },
    {
        "preset": "gemini",
        "label": "Google Gemini API",
        "provider": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "model": "gemini-2.5-flash",
        "api_key_env": "GEMINI_API_KEY",
    },
]


def list_providers_meta() -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for pid, cls in ADAPTER_REGISTRY.items():
        out.append(
            {
                "id": pid,
                "label": getattr(cls, "label", pid),
                "default_base_url": getattr(cls, "default_base_url", ""),
                "requires_api_key": bool(getattr(cls, "requires_api_key", False)),
            }
        )
    return out


def create_adapter(profile: LLMProfile, *, env_file: Path = DEFAULT_ENV_FILE) -> BaseLLMAdapter:
    provider = (profile.provider or "").strip().lower()
    cls = ADAPTER_REGISTRY.get(provider)
    if cls is None:
        supported = ", ".join(sorted(ADAPTER_REGISTRY.keys()))
        raise LLMConfigError(f"Неизвестный тип LLM-адаптера '{provider}'. Доступны: {supported}.")
    validate_base_url(profile.base_url)
    validate_env_var_name(profile.api_key_env)
    return cls(profile, env_file=env_file)


def chat_with_profile(
    profile: LLMProfile,
    messages: list[dict[str, str]],
    *,
    json_mode: bool = False,
    format_schema: dict[str, object] | None = None,
    temperature: float = 0.0,
    num_predict: int = 300,
    env_file: Path = DEFAULT_ENV_FILE,
) -> LLMResponse:
    adapter = create_adapter(profile, env_file=env_file)
    return adapter.chat(
        messages,
        json_mode=json_mode,
        format_schema=format_schema,
        temperature=temperature,
        num_predict=num_predict,
    )


def test_profile_connection(profile: LLMProfile, *, env_file: Path = DEFAULT_ENV_FILE) -> dict[str, object]:
    try:
        adapter = create_adapter(profile, env_file=env_file)
        return adapter.health_check()
    except LLMError as err:
        return {
            "ok": False,
            "provider": profile.provider,
            "latency_ms": 0,
            "models": [],
            "model_found": False,
            "message": str(err),
        }
