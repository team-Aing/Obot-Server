"""Anthropic Messages API."""

import os

from . import JSON_INSTRUCTION, MAX_TOKENS, LLMError, post_json, strip_code_fence


def _normalize(messages: list) -> list:
    """Anthropic needs a leading user turn and alternating roles: merge repeats."""
    out = []
    for m in messages:
        if not out and m["role"] == "assistant":
            continue
        if out and out[-1]["role"] == m["role"]:
            out[-1] = {"role": m["role"], "content": f"{out[-1]['content']}\n\n{m['content']}"}
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return out


class AnthropicClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.model = os.getenv("OBOT_LLM_MODEL") or "claude-sonnet-5-5"

    def chat(self, system: str, messages: list, json_mode: bool = False) -> str:
        if json_mode:
            system = f"{system}\n\n{JSON_INSTRUCTION}"
        data = post_json(
            "anthropic",
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
            {
                "model": self.model,
                "system": system,
                "messages": _normalize(messages),
                "max_tokens": MAX_TOKENS,
            },
        )
        try:
            text = "".join(b["text"] for b in data["content"] if b.get("type") == "text")
        except (KeyError, TypeError, AttributeError):
            raise LLMError("anthropic: response is malformed") from None
        return strip_code_fence(text) if json_mode else text
