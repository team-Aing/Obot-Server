"""Classifies a question as `search` or `aggregate` with the answer LLM."""

import json

from .llm import LLMError, strip_code_fence

SYSTEM_PROMPT = (
    "You classify questions about a dataset.\n"
    "- aggregate: counts, sums, averages, max/min, sorting, ranking, "
    "or full lists of records matching conditions.\n"
    "- search: anything else, such as finding or describing specific records.\n"
    'Reply with JSON only: {"route": "search"} or {"route": "aggregate"}.'
)


def _examples(docs: list, key: str) -> list:
    out = []
    for d in docs:
        out += [str(s) for s in (d.routing or {}).get(key) or []]
    return out


def route(llm, question: str, docs: list) -> str:
    """Anything unreadable falls back to `search`."""
    shots = ""
    for label, key in (("search", "search_examples"), ("aggregate", "aggregate_examples")):
        shots += "".join(f"Example ({label}): {s}\n" for s in _examples(docs, key))
    system = f"{SYSTEM_PROMPT}\n\n{shots}".rstrip()
    try:
        reply = llm.chat(system, [{"role": "user", "content": question}], json_mode=True)
        value = json.loads(strip_code_fence(reply))["route"]
    except (LLMError, ValueError, TypeError, KeyError):
        return "search"
    return "aggregate" if value == "aggregate" else "search"
