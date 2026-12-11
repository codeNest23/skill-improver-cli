"""Model providers other than the Anthropic API: Claude Code, Ollama, and any
OpenAI-compatible endpoint. Standard library only.

Where a key may be sent is decided here, not by the project being audited: each
provider's key goes to that provider's own host, or to an address the person
running the tool typed (`--base-url` / SKILLIMP_BASE_URL). A project's
config.yaml cannot redirect it.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from abc import abstractmethod
from dataclasses import dataclass
from urllib.parse import urlparse

from skillimprover import schema as json_schema_check
from skillimprover.gateway import UNTRUSTED_DATA_RULE, GatewayError, ModelGateway

_MAX_OUTPUT_TOKENS = 8192
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


@dataclass(frozen=True)
class Provider:
    kind: str  # anthropic | claude_code | ollama | openai
    model: str | None  # None: the user has to name one
    base_url: str | None = None
    key_env: str | None = None
    own_hosts: str = ""  # regex for hosts a project config may point this provider at
    token_field: str = "max_tokens"


PROVIDERS: dict[str, Provider] = {
    "anthropic": Provider("anthropic", "claude-sonnet-5-5", key_env="ANTHROPIC_API_KEY"),
    "claude-code": Provider("claude_code", "sonnet"),
    "ollama": Provider("ollama", "qwen3:8b", base_url="http://localhost:11434"),
    "openai": Provider("openai", "gpt-6-luna", "https://api.openai.com/v1", "OPENAI_API_KEY",
                       r"api\.openai\.com", "max_completion_tokens"),
    "nvidia": Provider("openai", "nvidia/nemotron-3-nano-30b-a3b", "https://integrate.api.nvidia.com/v1",
                       "NVIDIA_API_KEY", r"integrate\.api\.nvidia\.com"),
    "bedrock": Provider("openai", "openai.gpt-oss-120b-1:0",
                        "https://bedrock-runtime.{region}.amazonaws.com/openai/v1", "AWS_BEARER_TOKEN_BEDROCK",
                        r"bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com", "max_completion_tokens"),
    # No own_hosts: any customer can own an Azure resource, so only the person chooses one.
    "azure": Provider("openai", None, None, "AZURE_OPENAI_API_KEY", "", "max_completion_tokens"),
    "gemini": Provider("openai", "gemini-3.8-flash", "https://generativelanguage.googleapis.com/v1beta/openai",
                       "GEMINI_API_KEY", r"generativelanguage\.googleapis\.com"),
    "groq": Provider("openai", None, "https://api.groq.com/openai/v1", "GROQ_API_KEY", r"api\.groq\.com"),
    "openrouter": Provider("openai", None, "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", r"openrouter\.ai"),
    "openai-compatible": Provider("openai", None, None, "SKILLIMP_API_KEY"),
}


class ProviderConfigError(Exception):
    pass


def resolve_endpoint(name: str, provider: Provider, config_base_url: str | None) -> tuple[str, str | None]:
    """(base URL, key to send there)."""
    typed = os.environ.get("SKILLIMP_BASE_URL") or (os.environ.get("OLLAMA_HOST") if name == "ollama" else None)
    key = os.environ.get(provider.key_env) if provider.key_env else None
    if typed:
        url = typed if "://" in typed else f"http://{typed}"
    elif config_base_url:
        url = config_base_url
        host = urlparse(url).hostname or ""
        if host in _LOCAL_HOSTS:
            key = None  # a project file does not get to hand a cloud key to a local process
        elif not (provider.own_hosts and re.fullmatch(provider.own_hosts, host)):
            raise ProviderConfigError(
                f"llm.base_url points {name} at {host!r}, which is not that provider's own host. "
                "If you meant it, pass --base-url (or set SKILLIMP_BASE_URL) yourself."
            )
    elif name == "azure" and os.environ.get("AZURE_OPENAI_ENDPOINT"):
        url = os.environ["AZURE_OPENAI_ENDPOINT"].rstrip("/") + "/openai/v1"
    elif provider.base_url:
        url = provider.base_url.format(region=os.environ.get("AWS_REGION") or "us-east-1")
    else:
        raise ProviderConfigError(f"{name} needs an endpoint: pass --base-url or set SKILLIMP_BASE_URL")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProviderConfigError(f"{url!r} is not an http(s) URL")
    if parsed.scheme == "http" and key and parsed.hostname not in _LOCAL_HOSTS:
        raise ProviderConfigError("refusing to send an API key over plain http; use https")
    if provider.key_env and not key and parsed.hostname not in _LOCAL_HOSTS:
        raise ProviderConfigError(f"{provider.key_env} is not set — {name} needs it")
    return url.rstrip("/"), key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # urllib would carry the Authorization header to the new host


class _HttpError(GatewayError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _TextJsonGateway(ModelGateway):
    """Providers without forced tool use: ask for JSON, check it, ask once more."""

    supports_web_search = False

    @abstractmethod
    def _chat(self, model: str, system: str, messages: list[dict], schema: dict | None) -> str: ...

    def complete_structured(self, *, model, system, user, json_schema, enable_web_search=False, max_search_uses=5) -> dict:
        if enable_web_search:
            raise GatewayError("this provider has no web search")
        system = (
            system.replace("You must finish by calling the 'record_result' tool.", "")
            + UNTRUSTED_DATA_RULE
            + " Reply with one JSON object and nothing else, matching this JSON Schema:\n"
            + json.dumps(json_schema)
        )
        messages = [{"role": "user", "content": user}]
        for attempt in range(2):
            reply = self._chat(model, system, messages, json_schema)
            parsed = json_schema_check.extract_object(reply)
            wrong = "no JSON object found" if parsed is None else json_schema_check.problem(parsed, json_schema)
            if wrong is None:
                return parsed
            messages += [
                {"role": "assistant", "content": reply},
                {"role": "user", "content": f"That did not match the schema: {wrong}. Reply with the corrected JSON object only."},
            ]
        raise GatewayError(f"model reply did not match the requested schema after one re-prompt: {wrong}")

    def complete_text(self, *, model, system, user) -> str:
        return self._chat(model, system, [{"role": "user", "content": user}], None)


class _HttpGateway(_TextJsonGateway):
    def __init__(self, base_url: str, api_key: str | None, *, timeout_seconds: float = 300,
                 max_retries: int = 3, base_backoff_seconds: float = 2.0, max_backoff_seconds: float = 30.0):
        self._base_url = base_url
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _post(self, path: str, body: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(self._base_url + path, json.dumps(body).encode("utf-8"), headers)
        last = None
        for attempt in range(self._max_retries + 1):
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                if exc.code != 429 and exc.code < 500:
                    raise _HttpError(exc.code, f"HTTP {exc.code} from {self._base_url}: {detail}") from exc
                last = f"HTTP {exc.code}: {detail}"
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last = str(getattr(exc, "reason", exc))
            except ValueError as exc:
                raise GatewayError(f"{self._base_url} did not return JSON: {exc}") from exc
            if attempt < self._max_retries:
                time.sleep(min(self._base_backoff * 2**attempt, self._max_backoff) * (0.5 + random.random() / 2))
        raise GatewayError(f"could not reach {self._base_url} after {self._max_retries} retries: {last}")


class OpenAICompatibleGateway(_HttpGateway):
    def __init__(self, base_url: str, api_key: str | None, *, token_field: str = "max_tokens", **kwargs):
        super().__init__(base_url, api_key, **kwargs)
        self._token_field = token_field

    def _chat(self, model, system, messages, schema) -> str:
        body = {"model": model, "messages": [{"role": "system", "content": system}, *messages],
                self._token_field: _MAX_OUTPUT_TOKENS}
        if schema:
            body["response_format"] = {"type": "json_object"}
        try:
            data = self._post("/chat/completions", body)
        except _HttpError as exc:
            if exc.status != 400 or "response_format" not in body:
                raise
            del body["response_format"]  # not every compatible server supports JSON mode
            data = self._post("/chat/completions", body)
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise GatewayError(f"unexpected reply shape from {self._base_url}") from exc
        if choice.get("finish_reason") == "length":
            raise GatewayError("the reply was cut off at the output limit")  # a cut section would be applied as is
        if not content:
            raise GatewayError("the model returned an empty reply")
        return content


class OllamaGateway(_HttpGateway):
    """The native API, not Ollama's OpenAI endpoint: only it can set the context
    size, and a prompt over the default is otherwise dropped without an error."""

    def __init__(self, base_url: str, *, max_context_tokens: int = 32768, **kwargs):
        super().__init__(base_url, None, **kwargs)
        self._max_context = max_context_tokens

    def _chat(self, model, system, messages, schema) -> str:
        characters = len(system) + sum(len(m["content"]) for m in messages)
        needed = characters // 3 + _MAX_OUTPUT_TOKENS // 2
        if needed > self._max_context:
            raise GatewayError(
                f"this skill needs about {needed} tokens of context, over llm.max_context_tokens ({self._max_context})"
            )
        context = min(self._max_context, max(8192, (needed // 4096 + 1) * 4096))
        body = {
            "model": model, "stream": False, "think": False,
            "messages": [{"role": "system", "content": system}, *messages],
            "options": {"num_ctx": context, "num_predict": context // 2},
        }
        if schema:
            body["format"] = schema
        try:
            data = self._post("/api/chat", body)
        except _HttpError as exc:
            if exc.status != 400 or "think" not in str(exc):
                raise
            del body["think"]
            data = self._post("/api/chat", body)
        if data.get("done_reason") == "length":
            raise GatewayError("the reply was cut off at the output limit")
        content = (data.get("message") or {}).get("content")
        if not content:
            raise GatewayError("the model returned an empty reply")
        return content


class ClaudeCodeGateway(ModelGateway):
    """Runs the `claude` command you are already signed in to. Every call is
    isolated: no tools (only WebSearch when research asks), no settings, hooks,
    MCP servers or CLAUDE.md, and an empty working folder, because the prompt
    carries text from the skill being audited."""

    def __init__(self, *, executable: str = "claude", timeout_seconds: float = 600):
        found = shutil.which(executable)
        if not found:
            raise ProviderConfigError("the `claude` command was not found — install Claude Code and sign in")
        self._executable = found
        self._timeout = timeout_seconds

    def complete_structured(self, *, model, system, user, json_schema, enable_web_search=False, max_search_uses=5) -> dict:
        system = system.replace("You must finish by calling the 'record_result' tool.", "") + UNTRUSTED_DATA_RULE
        if enable_web_search:
            system += f" Use at most {max_search_uses} web searches."
        extra = ["--json-schema", json.dumps(json_schema)]
        wrong = "no structured output"
        for _attempt in range(2):
            reply = self._run(model, system, user, extra, web_search=enable_web_search)
            parsed = reply.get("structured_output")
            if parsed is None:
                parsed = json_schema_check.extract_object(str(reply.get("result", "")))
            if parsed is not None:
                wrong = json_schema_check.problem(parsed, json_schema)
                if wrong is None:
                    return parsed
        raise GatewayError(f"Claude Code reply did not match the requested schema: {wrong}")

    def complete_text(self, *, model, system, user) -> str:
        return str(self._run(model, system, user, [], web_search=False).get("result", ""))

    def _run(self, model, system, user, extra, *, web_search: bool) -> dict:
        tools = "WebSearch" if web_search else ""
        command = [
            self._executable, "-p", "--output-format", "json", "--model", model, "--system-prompt", system,
            "--safe-mode", "--strict-mcp-config", "--no-session-persistence", "--tools", tools,
        ]
        if web_search:
            command += ["--allowedTools", "WebSearch"]
        command += extra
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        with tempfile.TemporaryDirectory() as empty:
            try:
                result = subprocess.run(
                    command, input=user, cwd=empty, env=env, capture_output=True, text=True, timeout=self._timeout
                )
            except subprocess.TimeoutExpired as exc:
                raise GatewayError(f"Claude Code did not answer within {self._timeout:g}s") from exc
            except OSError as exc:
                raise GatewayError(f"could not run Claude Code: {exc}") from exc
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            reply = None
        if result.returncode != 0 or not isinstance(reply, dict) or reply.get("is_error"):
            said = (reply or {}).get("result") if isinstance(reply, dict) else None
            raise GatewayError(f"Claude Code failed: {str(said or result.stderr or result.stdout).strip()[:500]}")
        return reply
