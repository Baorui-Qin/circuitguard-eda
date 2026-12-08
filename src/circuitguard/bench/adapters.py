"""Model adapters used by the CircuitGuard vendor benchmark."""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable


_ANTHROPIC_DECISION_PREFILL = '{\n  "decision": "'


@dataclass
class ModelResponse:
    """Normalized response returned by every benchmark adapter."""

    content: str
    latency_ms: float
    model_id: str
    vendor: str
    usage: dict[str, int]
    raw: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class ModelAdapter(ABC):
    """Interface implemented by benchmark model backends."""

    vendor: str
    model_id: str

    @abstractmethod
    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> ModelResponse:
        """Generate one response for a chat-message sequence."""


def _messages_as_prompt(messages: list[dict[str, str]]) -> str:
    """Render chat messages as a plain-text CLI transcript."""

    return "\n\n".join(
        f"{str(message.get('role', 'user')).upper()}:\n"
        f"{message.get('content', '')}"
        for message in messages
    )


def _as_text(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _integer_usage(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {
        key: item
        for key, item in value.items()
        if isinstance(key, str) and isinstance(item, int) and not isinstance(item, bool)
    }


class OpenAICompatAdapter(ModelAdapter):
    """Minimal OpenAI-compatible chat-completions client using urllib."""

    def __init__(
        self,
        base_url: str,
        model_id: str,
        vendor: str,
        api_key: str = "EMPTY",
        timeout_s: float = 120.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_id = model_id
        self.vendor = vendor
        self.api_key = api_key
        self.timeout_s = timeout_s

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> ModelResponse:
        started = time.perf_counter()
        raw: dict[str, Any] = {}
        try:
            payload: dict[str, Any] = {
                "model": self.model_id,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if response_format is not None:
                payload["response_format"] = response_format
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            hostname = urllib.parse.urlparse(self.base_url).hostname
            if hostname in {"127.0.0.1", "localhost", "::1"}:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                response = opener.open(request, timeout=self.timeout_s)
            else:
                response = urllib.request.urlopen(request, timeout=self.timeout_s)
            with response as http_response:
                response_body = http_response.read().decode("utf-8")
            decoded = json.loads(response_body)
            if not isinstance(decoded, dict):
                raise ValueError("chat-completions response is not a JSON object")
            raw = decoded
            choices = decoded.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise ValueError("chat-completions response has no choices")
            if isinstance(choices[0], dict):
                raw.setdefault("truncated", choices[0].get("finish_reason") == "length")
            message = choices[0].get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, str):
                raise ValueError("chat-completions response has no text content")
            return ModelResponse(
                content=content,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model_id=self.model_id,
                vendor=self.vendor,
                usage=_integer_usage(decoded.get("usage")),
                raw=raw,
            )
        except urllib.error.HTTPError as exc:
            detail = _as_text(exc.read())
            raw = {"status": exc.code, "body": detail}
            error = f"HTTP {exc.code}: {detail}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        return ModelResponse(
            content="",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            model_id=self.model_id,
            vendor=self.vendor,
            usage={},
            raw=raw,
            error=error,
        )


class AnthropicCompatAdapter(ModelAdapter):
    """Minimal Anthropic Messages API client using urllib."""

    def __init__(
        self,
        base_url: str | None = None,
        model_id: str = "step-5",
        vendor: str = "StepFun",
        api_key: str | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        ).rstrip("/")
        self.model_id = model_id
        self.vendor = vendor
        self.api_key = api_key or (
            os.environ.get("ANTHROPIC_AUTH_TOKEN")
            or os.environ.get("ANTHROPIC_API_KEY")
            or ""
        )
        self.timeout_s = timeout_s

    def _send_anthropic_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "Authorization": f"Bearer {self.api_key}",
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        hostname = urllib.parse.urlparse(self.base_url).hostname
        if hostname in {"127.0.0.1", "localhost", "::1"}:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            response = opener.open(request, timeout=self.timeout_s)
        else:
            for attempt in range(4):
                try:
                    if attempt == 0:
                        response = urllib.request.urlopen(request, timeout=self.timeout_s)
                    else:
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        response = opener.open(request, timeout=self.timeout_s)
                    break
                except urllib.error.HTTPError:
                    raise
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt == 3:
                        raise
                    time.sleep(0.5 * (attempt + 1))
        with response as http_response:
            response_body = http_response.read().decode("utf-8")
        decoded = json.loads(response_body)
        if not isinstance(decoded, dict):
            raise ValueError("messages response is not a JSON object")
        return decoded

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> ModelResponse:
        started = time.perf_counter()
        raw: dict[str, Any] = {}
        try:
            system = "\n\n".join(
                message.get("content", "")
                for message in messages
                if message.get("role") == "system"
            )
            api_messages = [
                {
                    "role": message.get("role", "user"),
                    "content": message.get("content", ""),
                }
                for message in messages
                if message.get("role") != "system"
            ]
            prefill_used = False
            if (
                isinstance(response_format, dict)
                and response_format.get("type") == "json_schema"
            ):
                prefill_used = True
                required_keys = [
                    str(key)
                    for key in (response_format.get("required_keys") or [])
                    if isinstance(key, str) and key.strip()
                ]
                decision_enum = [
                    str(value)
                    for value in (
                        response_format.get("decision_enum")
                        or ["APPROVE", "FAIL", "UNKNOWN", "NEED_EVIDENCE"]
                    )
                    if isinstance(value, str) and value.strip()
                ]
                if required_keys:
                    instruction = (
                        "Output ONLY one compact JSON object with exact keys: "
                        f"{', '.join(required_keys)} (decision must be one of "
                        f"{', '.join(decision_enum)}); no <think> essay before JSON."
                    )
                    system = f"{system}\n\n{instruction}" if system else instruction
                api_messages.append(
                    {"role": "assistant", "content": _ANTHROPIC_DECISION_PREFILL}
                )
            payload: dict[str, Any] = {
                "model": self.model_id,
                "system": system,
                "messages": api_messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            try:
                decoded = self._send_anthropic_request(payload)
            except urllib.error.HTTPError as exc:
                if not prefill_used or exc.code != 400:
                    raise
                api_messages = api_messages[:-1]
                payload["messages"] = api_messages
                prefill_used = False
                decoded = self._send_anthropic_request(payload)
            raw = decoded
            elapsed_s = max(time.perf_counter() - started, 1e-9)
            usage_dict = _integer_usage(decoded.get("usage"))
            raw.setdefault("truncated", decoded.get("stop_reason") == "max_tokens")
            if usage_dict.get("output_tokens", 0) > 0:
                raw.setdefault(
                    "output_tok_per_s",
                    round(usage_dict["output_tokens"] / elapsed_s, 2),
                )
            blocks = decoded.get("content")
            if not isinstance(blocks, list):
                raise ValueError("messages response has no content blocks")
            content = "".join(
                block["text"]
                for block in blocks
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
            if prefill_used and not content.lstrip().startswith("{"):
                content = f"{_ANTHROPIC_DECISION_PREFILL}{content}"
            return ModelResponse(
                content=content,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model_id=self.model_id,
                vendor=self.vendor,
                usage=usage_dict,
                raw=raw,
            )
        except urllib.error.HTTPError as exc:
            detail = _as_text(exc.read())
            raw = {"status": exc.code, "body": detail}
            error = f"HTTP {exc.code}: {detail}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        return ModelResponse(
            content="",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            model_id=self.model_id,
            vendor=self.vendor,
            usage={},
            raw=raw,
            error=error,
        )


class _CliAdapter(ModelAdapter):
    """Shared subprocess implementation for stdin-driven CLI adapters."""

    command: tuple[str, ...]

    def __init__(self, model_id: str, vendor: str, timeout_s: float) -> None:
        self.model_id = model_id
        self.vendor = vendor
        self.timeout_s = timeout_s

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> ModelResponse:
        # The CLIs own their sampling controls; benchmark arguments are accepted
        # to satisfy the common adapter interface.
        del temperature, max_tokens, response_format
        started = time.perf_counter()
        raw: dict[str, Any] = {"command": list(self.command)}
        try:
            completed = subprocess.run(
                list(self.command),
                input=_messages_as_prompt(messages),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
            )
            stdout = _as_text(completed.stdout)
            stderr = _as_text(completed.stderr)
            raw.update(
                {
                    "returncode": completed.returncode,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            )
            error = None
            if completed.returncode != 0:
                error = f"exit {completed.returncode}: {stderr.strip() or stdout.strip()}"
            return ModelResponse(
                content=stdout.strip(),
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model_id=self.model_id,
                vendor=self.vendor,
                usage={},
                raw=raw,
                error=error,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = _as_text(exc.stdout)
            stderr = _as_text(exc.stderr)
            raw.update({"stdout": stdout, "stderr": stderr, "timeout_s": self.timeout_s})
            error = f"TimeoutExpired: command exceeded {self.timeout_s:g}s"
        except OSError as exc:
            error = f"{type(exc).__name__}: {exc}"
        return ModelResponse(
            content="",
            latency_ms=(time.perf_counter() - started) * 1000.0,
            model_id=self.model_id,
            vendor=self.vendor,
            usage={},
            raw=raw,
            error=error,
        )


class ClaudeCliAdapter(_CliAdapter):
    """Adapter for ``claude -p --output-format text``."""

    command = ("claude", "-p", "--tools", "", "--output-format", "text")

    def __init__(
        self,
        model_id: str = "step-5",
        vendor: str = "StepFun/Claude-CLI",
        timeout_s: float = 120.0,
    ) -> None:
        super().__init__(model_id, vendor, timeout_s)


class CodexCliAdapter(_CliAdapter):
    """Adapter for a read-only, non-interactive Codex CLI invocation."""

    command = (
        "codex",
        "exec",
        "-c",
        "mcp_servers.node_repl.enabled=false",
        "-c",
        "model_reasoning_effort=low",
        "-s",
        "read-only",
        "--skip-git-repo-check",
        "-",
    )

    def __init__(
        self,
        model_id: str = "gpt-6.2-astra",
        vendor: str = "OpenAI/Codex-CLI",
        timeout_s: float = 180.0,
    ) -> None:
        super().__init__(model_id, vendor, timeout_s)


class CallableAdapter(ModelAdapter):
    """Wrap a callable for deterministic benchmark tests."""

    def __init__(
        self,
        vendor: str,
        model_id: str,
        fn: Callable[..., ModelResponse | str],
    ) -> None:
        self.vendor = vendor
        self.model_id = model_id
        self.fn = fn

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        response_format: dict[str, Any] | None = None,
    ) -> ModelResponse:
        started = time.perf_counter()
        try:
            options: dict[str, Any] = {
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            try:
                parameters = inspect.signature(self.fn).parameters.values()
            except (ValueError, TypeError):
                options = {}
            else:
                parameters = list(parameters)
                accepts_kwargs = any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters
                )
                if not accepts_kwargs:
                    accepted = {
                        parameter.name
                        for parameter in parameters
                        if parameter.kind
                        in {
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            inspect.Parameter.KEYWORD_ONLY,
                        }
                    }
                    options = {
                        key: value for key, value in options.items() if key in accepted
                    }
                if response_format is not None and (
                    accepts_kwargs
                    or any(
                        parameter.name == "response_format"
                        and parameter.kind
                        in {
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            inspect.Parameter.KEYWORD_ONLY,
                        }
                        for parameter in parameters
                    )
                ):
                    options["response_format"] = response_format
            result = self.fn(messages, **options)
            if isinstance(result, ModelResponse):
                return result
            if isinstance(result, str):
                return ModelResponse(
                    content=result,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model_id=self.model_id,
                    vendor=self.vendor,
                    usage={},
                )
            raise TypeError("callable must return ModelResponse or str")
        except Exception as exc:
            return ModelResponse(
                content="",
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model_id=self.model_id,
                vendor=self.vendor,
                usage={},
                error=f"{type(exc).__name__}: {exc}",
            )
