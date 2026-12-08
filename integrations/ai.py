"""Local Ollama HTTP integration client (Python 3.11 standard library)."""

from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener, urlopen


class OllamaError(RuntimeError):
    """Base error for Ollama integration failures."""


class OllamaUnavailableError(OllamaError):
    """Raised when the local Ollama server or configured model is unreachable."""


class OllamaResponseError(ValueError):
    """Raised when Ollama returns malformed JSON or violates the expected schema."""


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _default_http_transport(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = Request(url, data=body_bytes, headers=headers, method=method)

    parsed = urlparse(url)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        opener = build_opener(ProxyHandler({}))
        ctx = opener.open(req, timeout=timeout)
    else:
        ctx = urlopen(req, timeout=timeout)

    with ctx as resp:
        raw = resp.read().decode("utf-8")
        return int(getattr(resp, "status", 200)), json.loads(raw or "{}")


class OllamaClient:
    """Lightweight HTTP client for local Ollama inference on CPU-constrained hardware."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen2.5-coder:3b",
        timeout: int = 90,
        keep_alive: str = "2m",
        temperature: float = 0.2,
        num_ctx: int = 2048,
        transport_fn: Callable[[str, str, dict[str, Any] | None, float], tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = int(timeout)
        self.keep_alive = keep_alive
        self.temperature = float(temperature)
        self.num_ctx = int(num_ctx)
        self._transport = transport_fn or _default_http_transport

    def check_status(self, timeout: float = 3.0) -> dict[str, Any]:
        """Check whether Ollama is reachable and whether the configured model is installed."""
        url = f"{self.base_url}/api/tags"
        try:
            _, data = self._transport("GET", url, None, timeout)
            models = [str(m.get("name") or "") for m in (data.get("models") or []) if m.get("name")]
            available = self.model in models or any(
                m.split(":")[0] == self.model for m in models
            )
            return {
                "reachable": True,
                "base_url": self.base_url,
                "configured_model": self.model,
                "model_available": available,
                "installed_models": models,
                "error": None if available else f"Model '{self.model}' not found in Ollama.",
            }
        except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            return {
                "reachable": False,
                "base_url": self.base_url,
                "configured_model": self.model,
                "model_available": False,
                "installed_models": [],
                "error": f"Ollama unreachable: {exc}",
            }

    def generate_json(
        self,
        *,
        prompt: str,
        system: str = "",
        schema_validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Generate structured JSON from Ollama and validate the returned object."""
        url = f"{self.base_url}/api/generate"
        payload = {
            "model": self.model,
            "prompt": prompt,
            "system": system,
            "stream": False,
            "format": "json",
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
            },
        }
        try:
            status_code, outer = self._transport("POST", url, payload, float(self.timeout))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else str(exc)
            if exc.code in (404, 502, 503):
                raise OllamaUnavailableError(f"Ollama returned HTTP {exc.code}: {detail}") from exc
            raise OllamaError(f"Ollama HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise OllamaUnavailableError(f"Could not connect to Ollama at {self.base_url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise OllamaResponseError("Ollama returned invalid outer JSON.") from exc

        if status_code >= 400:
            raise OllamaError(f"Ollama returned unexpected status {status_code}.")

        if "error" in outer and outer["error"]:
            raise OllamaError(f"Ollama error: {outer['error']}")

        raw_response = outer.get("response")
        if not isinstance(raw_response, str) or not raw_response.strip():
            raise OllamaResponseError("Ollama returned an empty response.")

        cleaned = _strip_json_fences(raw_response)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise OllamaResponseError(f"Model output was not valid JSON: {exc}") from exc

        if not isinstance(parsed, dict):
            raise OllamaResponseError("Model JSON output must be a JSON object.")

        if schema_validator is not None:
            return schema_validator(parsed)
        return parsed

    def unload_model(self) -> bool:
        """Ask Ollama to unload the model immediately (keep_alive=0) to free RAM."""
        url = f"{self.base_url}/api/generate"
        payload = {
            "model": self.model,
            "prompt": "",
            "stream": False,
            "keep_alive": 0,
        }
        try:
            self._transport("POST", url, payload, 3.0)
            return True
        except Exception:
            return False
