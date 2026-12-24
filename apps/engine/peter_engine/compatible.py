"""Assistants other than Claude: a model on this computer, or any service that speaks the chat-completions format.

Set PETER_AI_URL (such as http://localhost:11434/v1 for Ollama) and PETER_AI_MODEL, and PETER_AI_KEY where one is
needed. The tools and their limits are the same as for Claude: anything the model wants changed is only a proposal.
"""

from __future__ import annotations

import ipaddress
import json
import os
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx

ROUNDS = 40
TIMEOUT = httpx.Timeout(600, connect=10)  # a local model can take minutes over one answer


def settings() -> tuple[str, str, str] | None:
    url, model = os.environ.get("PETER_AI_URL", "").rstrip("/"), os.environ.get("PETER_AI_MODEL", "")
    return (url, model, os.environ.get("PETER_AI_KEY", "")) if url and model else None


def on_this_computer(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def chat(system: str, tools: list, history: list[dict]) -> Iterator[dict]:
    url, model, key = settings() or ("", "", "")
    use = {t.name: t for t in tools}
    offer = [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
        for t in tools
    ]
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}, *history]
    try:
        with httpx.Client(timeout=TIMEOUT, headers={"authorization": f"Bearer {key}"} if key else {}) as c:
            for _ in range(ROUNDS):
                r = c.post(f"{url}/chat/completions", json={"model": model, "messages": messages, "tools": offer})
                if r.is_error:
                    yield {"type": "error", "text": f"{model} returned an error ({r.status_code})."}
                    return
                choice = r.json()["choices"][0]
                said = choice["message"]
                calls = said.get("tool_calls") or []
                messages.append(
                    {"role": "assistant", "content": said.get("content") or ""}
                    | ({"tool_calls": calls} if calls else {})
                )
                if said.get("content"):
                    yield {"type": "text", "text": said["content"]}
                if not calls:
                    if choice.get("finish_reason") == "length":
                        yield {"type": "error", "text": "The answer stopped early because it was too long."}
                    return
                for call in calls:
                    name, given = call["function"]["name"], call["function"].get("arguments") or "{}"
                    yield {"type": "tool", "name": name, "input": given}
                    messages.append(
                        {"role": "tool", "tool_call_id": call.get("id", ""), "content": _run(use, name, given)}
                    )
        yield {"type": "error", "text": f"The answer stopped after {ROUNDS} steps."}
    except httpx.TransportError:
        yield {"type": "error", "text": f"Could not reach the assistant at {url}."}
    except (KeyError, IndexError, TypeError, ValueError):
        yield {"type": "error", "text": f"{model} sent a reply that could not be understood."}


def _run(use: dict, name: str, given: Any) -> str:
    """Smaller models get names and arguments wrong. They are told so and can try again."""
    if name not in use:
        return f"There is no tool called {name}. Use one of: {', '.join(use)}"
    try:
        args = json.loads(given) if isinstance(given, str) else given
        return str(use[name].call(args))
    except Exception as e:  # the model's mistake, or a query that failed: either way it needs to know
        return f"Did not work: {e}"
